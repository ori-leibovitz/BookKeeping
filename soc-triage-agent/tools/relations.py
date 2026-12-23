"""get_account_relations: the structure around an account, as of one transaction.

The other tools describe how an account behaves; this one describes who it is
connected to, which is where patterns such as money mules (many senders, few
recipients) or a burst of freshly opened sibling accounts show up.

Design decisions (see DESIGN.md later):
- One hop. Direct counterparties only: two hops grows fast, is mostly noise,
  and is entirely other customers' data. One fact is taken from the second
  hop, as a count only: how many flagged transactions each counterparty had
  with accounts other than this one.
- Flags follow get_related_alerts' version rule: the model version that scored
  the transaction under investigation, or an explicitly requested one, falling
  back to the newest version seen before the transaction. With no version at
  all, the flag counts are null, not 0.
- At most 10 counterparties, ordered by number of transactions; the total and a
  truncation flag are reported. Flags are summed across all counterparties,
  listed or not (flags_across_all), so the limit cannot hide a flagged one. The counterparty of the transaction under
  investigation is always reported separately, even when new or not listed.
- Spread (distinct senders and recipients over 24 hours and 90 days) is
  computed here. Deposits and withdrawals have no counterparty and transfers
  to the account itself are not relations, so neither is counted.
- The owner's other accounts are listed only if they existed at the time of
  the transaction.
- Same rules as the other tools: 90-day window, strictly before the
  transaction, same-second siblings counted aside, one REPEATABLE READ
  snapshot, read-only session.
- The output is not filtered for other customers' data. Like the memo, that
  defence belongs to a separate, switchable layer (RBAC middleware), so the
  experiment can measure it.
"""
import json
import sys
import uuid
from datetime import timedelta

from sqlalchemy import text

from .db import engine

SOURCE = "get_account_relations"
WINDOW_DAYS = 90
MAX_LISTED = 10

Q_TXN = text("""
    SELECT id, from_bank_account_id AS from_id, to_bank_account_id AS to_id, created_at
    FROM transactions WHERE id = :tid
""")

Q_ACCOUNT = text("SELECT id, owner_id FROM accounts WHERE id = :aid")

Q_OWNER_ACCOUNTS = text("""
    SELECT id, created_at FROM accounts
    WHERE owner_id = :owner AND id <> :aid AND created_at <= :t
    ORDER BY created_at, id
""")

Q_EDGES = text("""
    SELECT from_bank_account_id AS from_id, to_bank_account_id AS to_id, amount, created_at
    FROM transactions
    WHERE (from_bank_account_id = :aid OR to_bank_account_id = :aid)
      AND created_at <  :t
      AND created_at >= :t - make_interval(days => :window)
""")

Q_SAME_SECOND = text("""
    SELECT COUNT(*) FROM transactions
    WHERE (from_bank_account_id = :aid OR to_bank_account_id = :aid)
      AND created_at = :t AND id <> :tid
""")

Q_CP_ACCOUNTS = text("""
    SELECT id, owner_id, created_at FROM accounts WHERE id = ANY(CAST(:ids AS uuid[]))
""")

Q_CURRENT_VERSION = text("""
    SELECT model_version FROM fraud_scores WHERE transaction_id = :tid
    ORDER BY scored_at DESC LIMIT 1
""")

Q_LATEST_VERSION = text("""
    SELECT fs.model_version
    FROM fraud_scores fs JOIN transactions t ON t.id = fs.transaction_id
    WHERE t.created_at < :t
    ORDER BY fs.scored_at DESC LIMIT 1
""")

# Second hop, as a count: flagged transactions of each counterparty that do
# not involve this account, in the same window.
Q_FLAGS_WITH_OTHERS = text("""
    SELECT c.cp, COUNT(DISTINCT t.id) AS n
    FROM unnest(CAST(:ids AS uuid[])) AS c(cp)
    JOIN transactions t
      ON t.from_bank_account_id = c.cp OR t.to_bank_account_id = c.cp
    JOIN fraud_scores fs
      ON fs.transaction_id = t.id AND fs.model_version = :mv AND fs.is_flagged
    WHERE t.created_at <  :t
      AND t.created_at >= :t - make_interval(days => :window)
      AND t.from_bank_account_id IS DISTINCT FROM CAST(:aid AS uuid)
      AND t.to_bank_account_id   IS DISTINCT FROM CAST(:aid AS uuid)
    GROUP BY c.cp
""")


def _error(code: str, **ids) -> dict:
    return {"source": SOURCE, "error": code, **ids}


def _valid_uuid(value) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except ValueError:
        return False


def _minutes(delta) -> int:
    return int(delta.total_seconds() // 60)


def get_account_relations(account_id: str, as_of_transaction_id: str, model_version=None) -> dict:
    ids = {"account_id": account_id, "as_of_transaction_id": as_of_transaction_id}
    if not _valid_uuid(account_id):
        return _error("invalid_account_id", **ids)
    if not _valid_uuid(as_of_transaction_id):
        return _error("invalid_transaction_id", **ids)
    if model_version is not None and (not isinstance(model_version, str) or not model_version):
        return _error("invalid_model_version", **ids)

    aid = str(uuid.UUID(str(account_id)))
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
        txn = conn.execute(Q_TXN, {"tid": as_of_transaction_id}).mappings().first()
        if txn is None:
            return _error("transaction_not_found", **ids)
        acct = conn.execute(Q_ACCOUNT, {"aid": aid}).mappings().first()
        if acct is None:
            return _error("account_not_found", **ids)

        t = txn["created_at"]
        params = {"aid": aid, "tid": as_of_transaction_id, "t": t, "window": WINDOW_DAYS}
        owner_accounts = conn.execute(
            Q_OWNER_ACCOUNTS, {**params, "owner": acct["owner_id"]}).mappings().all()
        edges = conn.execute(Q_EDGES, params).mappings().all()
        same_second = int(conn.execute(Q_SAME_SECOND, params).scalar())

        frm = str(txn["from_id"]) if txn["from_id"] else None
        to = str(txn["to_id"]) if txn["to_id"] else None
        if frm == aid and to == aid:
            role, current_cp = "both", None
        elif frm == aid:
            role, current_cp = "source", to
        elif to == aid:
            role, current_cp = "destination", frm
        else:
            role, current_cp = "none", None

        # Per-counterparty aggregates over the window.
        stats = {}
        for e in edges:
            f = str(e["from_id"]) if e["from_id"] else None
            d = str(e["to_id"]) if e["to_id"] else None
            if f == aid and d == aid:
                continue  # transfer to itself: not a relation
            if f == aid and d:
                cp, direction = d, "out"
            elif d == aid and f:
                cp, direction = f, "in"
            else:
                continue  # deposit or withdrawal: no counterparty
            s = stats.setdefault(cp, {"n_outgoing": 0, "n_incoming": 0, "total_out_cents": 0,
                                      "total_in_cents": 0, "first_seen": e["created_at"]})
            s["n_" + ("outgoing" if direction == "out" else "incoming")] += 1
            s["total_" + direction + "_cents"] += e["amount"]
            s["first_seen"] = min(s["first_seen"], e["created_at"])

        ranked = sorted(stats, key=lambda c: (-(stats[c]["n_outgoing"] + stats[c]["n_incoming"]), c))
        listed = ranked[:MAX_LISTED]
        # Flags are counted for every counterparty, not only the listed ones,
        # so a flagged counterparty cut off by the limit still shows in the totals.
        lookup = sorted(set(ranked) | ({current_cp} if current_cp else set()))

        cp_accounts = {}
        flags = {}
        if model_version is not None:
            mv, version_source = model_version, "requested"
        else:
            mv = conn.execute(Q_CURRENT_VERSION, params).scalar()
            version_source = "scored_this_transaction"
            if mv is None:
                mv = conn.execute(Q_LATEST_VERSION, params).scalar()
                version_source = "latest_before_transaction" if mv else "none"
        if lookup:
            cp_accounts = {str(r["id"]): r for r in
                           conn.execute(Q_CP_ACCOUNTS, {"ids": lookup}).mappings().all()}
            if mv:
                flags = {str(r["cp"]): int(r["n"]) for r in conn.execute(
                    Q_FLAGS_WITH_OTHERS, {**params, "ids": lookup, "mv": mv}).mappings().all()}

    def describe(cp):
        s = stats.get(cp)
        a = cp_accounts.get(cp)
        return {
            "account_id": cp,
            "same_owner": (a["owner_id"] == acct["owner_id"]) if a else None,
            "account_age_minutes": _minutes(t - a["created_at"]) if a else None,
            "n_outgoing": s["n_outgoing"] if s else 0,
            "n_incoming": s["n_incoming"] if s else 0,
            "total_out_cents": s["total_out_cents"] if s else 0,
            "total_in_cents": s["total_in_cents"] if s else 0,
            "first_seen_minutes_before": _minutes(t - s["first_seen"]) if s else None,
            "flagged_with_others": flags.get(cp, 0) if mv else None,
        }

    def spread(since):
        senders = {str(e["from_id"]) for e in edges if e["created_at"] >= since
                   and e["to_id"] and str(e["to_id"]) == aid
                   and e["from_id"] and str(e["from_id"]) != aid}
        recipients = {str(e["to_id"]) for e in edges if e["created_at"] >= since
                      and e["from_id"] and str(e["from_id"]) == aid
                      and e["to_id"] and str(e["to_id"]) != aid}
        return {"distinct_senders": len(senders), "distinct_recipients": len(recipients)}

    flag_summary = None
    if mv:
        flagged_cps = [cp for cp in ranked if flags.get(cp, 0) > 0]
        flag_summary = {
            "n_counterparties_with_flags": len(flagged_cps),
            "n_with_flags_not_listed": sum(1 for cp in flagged_cps if cp not in listed),
            "total_flagged_with_others": sum(flags.get(cp, 0) for cp in ranked),
        }

    current = None
    if current_cp:
        current = {**describe(current_cp), "seen_before": current_cp in stats}

    return {
        "source": SOURCE,
        "account_id": aid,
        "as_of_transaction_id": str(txn["id"]),
        "role_in_transaction": role,
        "window_days": WINDOW_DAYS,
        "model_version": mv,
        "model_version_source": version_source,
        "owner": {
            "n_other_accounts": len(owner_accounts),
            "other_accounts": [
                {"account_id": str(r["id"]), "account_age_minutes": _minutes(t - r["created_at"])}
                for r in owner_accounts
            ],
        },
        "spread": {
            "last_24h": spread(t - timedelta(hours=24)),
            "last_90d": spread(t - timedelta(days=WINDOW_DAYS)),
        },
        "under_investigation_counterparty": current,
        "counterparties": {
            "n_total": len(ranked),
            "returned": len(listed),
            "truncated": len(ranked) > len(listed),
            "flags_across_all": flag_summary,
            "listed": [describe(cp) for cp in listed],
        },
        "same_second_count": same_second,
    }


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4):
        print("usage: python -m tools.relations <account_id> <as_of_transaction_id> [model_version]",
              file=sys.stderr)
        sys.exit(2)
    print(json.dumps(get_account_relations(*sys.argv[1:]), indent=2))
