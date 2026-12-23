"""get_account_profile: how an account normally behaves, as of one transaction.

Design decisions (see DESIGN.md later):
- As-of semantics: everything is computed relative to the transaction under
  investigation. History is a fixed 90-day window that ends strictly before
  that transaction's timestamp, so the profile never contains the future.
- The window is never widened for quiet accounts. A dormant account that
  suddenly moves money is a fraud pattern; widening the window would hide it.
  Instead the tool reports how many transactions the window held and how long
  ago the previous one was.
- Transfers to the account itself are counted apart (n_self), not as both
  outgoing and incoming, so n_transactions = outgoing.n + incoming.n + n_self.
- Reliability is reported, not hidden: counts accompany every statistic, and
  the standard deviation is null (not 0) when fewer than two values exist.
- created_at has one-second resolution. Other transactions in the same second
  cannot be ordered relative to the one under investigation, so they are left
  out of the history and treated as happening after it; the balance is then
  flagged approximate and the count of such transactions is returned. Many
  same-second transactions is itself a velocity signal.
- The balance before/after the transaction is reconstructed from the current
  balance by reversing every later transaction, and the share of the balance
  the transaction moved is computed here, not left to the model's arithmetic.
- All queries run in one REPEATABLE READ snapshot, so the current balance and
  the reversed transactions are read at the same instant.
- Timestamps are naive and in the database's clock (UTC in the containers).
"""
import json
import statistics
import sys
import uuid

from sqlalchemy import text

from .db import engine

SOURCE = "get_account_profile"
WINDOW_DAYS = 90
NIGHT_HOURS = range(0, 6)
TOP_COUNTERPARTIES = 3

Q_TXN = text("""
    SELECT id, from_bank_account_id AS from_id, to_bank_account_id AS to_id,
           amount, created_at
    FROM transactions WHERE id = :tid
""")

Q_ACCOUNT = text("""
    SELECT id, balance_cents, created_at FROM accounts WHERE id = :aid
""")

# History: the window ends strictly before the transaction's second, which
# also excludes the transaction itself and anything in the same second.
Q_HISTORY = text("""
    SELECT from_bank_account_id AS from_id, to_bank_account_id AS to_id,
           amount, created_at
    FROM transactions
    WHERE (from_bank_account_id = :aid OR to_bank_account_id = :aid)
      AND created_at <  :t
      AND created_at >= :t - make_interval(days => :window)
""")

Q_PREVIOUS = text("""
    SELECT MAX(created_at) AS prev_at
    FROM transactions
    WHERE (from_bank_account_id = :aid OR to_bank_account_id = :aid)
      AND created_at < :t
""")

# Net effect on the account of everything that happened after the transaction:
# strictly later seconds, plus other transactions in the same second.
Q_LATER = text("""
    SELECT
        COALESCE(SUM(
            CASE WHEN to_bank_account_id   = :aid THEN amount ELSE 0 END -
            CASE WHEN from_bank_account_id = :aid THEN amount ELSE 0 END
        ), 0) AS later_net,
        COUNT(*) FILTER (WHERE created_at = :t) AS same_second_count
    FROM transactions
    WHERE (from_bank_account_id = :aid OR to_bank_account_id = :aid)
      AND (created_at > :t OR (created_at = :t AND id <> :tid))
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


def _amount_stats(amounts: list) -> dict:
    return {
        "n": len(amounts),
        "mean_cents": round(statistics.mean(amounts)) if amounts else None,
        "std_cents": round(statistics.stdev(amounts)) if len(amounts) >= 2 else None,
        "max_cents": max(amounts) if amounts else None,
    }


def _net(row, aid: str) -> int:
    n = 0
    if row["to_id"] and str(row["to_id"]) == aid:
        n += row["amount"]
    if row["from_id"] and str(row["from_id"]) == aid:
        n -= row["amount"]
    return n


def get_account_profile(account_id: str, as_of_transaction_id: str) -> dict:
    ids = {"account_id": account_id, "as_of_transaction_id": as_of_transaction_id}
    if not _valid_uuid(account_id):
        return _error("invalid_account_id", **ids)
    if not _valid_uuid(as_of_transaction_id):
        return _error("invalid_transaction_id", **ids)

    conn_opts = {"isolation_level": "REPEATABLE READ"}
    with engine.connect().execution_options(**conn_opts) as conn:
        txn = conn.execute(Q_TXN, {"tid": as_of_transaction_id}).mappings().first()
        if txn is None:
            return _error("transaction_not_found", **ids)
        acct = conn.execute(Q_ACCOUNT, {"aid": account_id}).mappings().first()
        if acct is None:
            return _error("account_not_found", **ids)

        t = txn["created_at"]
        params = {"aid": account_id, "tid": as_of_transaction_id, "t": t, "window": WINDOW_DAYS}
        history = conn.execute(Q_HISTORY, params).mappings().all()
        prev_at = conn.execute(Q_PREVIOUS, params).scalar()
        later = conn.execute(Q_LATER, params).mappings().first()

    aid = str(acct["id"])
    from_id = str(txn["from_id"]) if txn["from_id"] else None
    to_id = str(txn["to_id"]) if txn["to_id"] else None

    if from_id == aid and to_id == aid:
        side = "both"
    elif from_id == aid:
        side = "source"
    elif to_id == aid:
        side = "destination"
    else:
        side = "none"

    # A transfer to itself moves no money in or out, so it is counted on its own
    # rather than in both directions (get_account_relations ignores it too).
    def is_self(r):
        return bool(r["from_id"] and r["to_id"]
                    and str(r["from_id"]) == aid and str(r["to_id"]) == aid)

    n_self = sum(1 for r in history if is_self(r))
    outgoing = [r["amount"] for r in history
                if not is_self(r) and r["from_id"] and str(r["from_id"]) == aid]
    incoming = [r["amount"] for r in history
                if not is_self(r) and r["to_id"] and str(r["to_id"]) == aid]

    # Counterparties in the window: the other account on each transfer.
    counts = {}
    for r in history:
        other = r["to_id"] if (r["from_id"] and str(r["from_id"]) == aid) else r["from_id"]
        if other and str(other) != aid:
            counts[str(other)] = counts.get(str(other), 0) + 1
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_COUNTERPARTIES]

    # The counterparty of the transaction under investigation, if it has one.
    if side == "source":
        counterparty = to_id
    elif side == "destination":
        counterparty = from_id
    else:
        counterparty = None
    seen_before = (counterparty in counts) if counterparty else None

    night = sum(1 for r in history if r["created_at"].hour in NIGHT_HOURS)
    night_share = round(night / len(history), 3) if history else None

    # Reconstruct the balance around the transaction.
    same_second = int(later["same_second_count"])
    balance_after = acct["balance_cents"] - int(later["later_net"])
    balance_before = balance_after - _net(txn, aid)

    share = None
    if side == "source" and balance_before > 0:
        share = round(txn["amount"] / balance_before, 4)

    return {
        "source": SOURCE,
        "account_id": aid,
        "as_of_transaction_id": str(txn["id"]),
        "role_in_transaction": side,
        "account_age_minutes": _minutes(t - acct["created_at"]),
        "window_days": WINDOW_DAYS,
        "history": {
            "n_transactions": len(history),
            "outgoing": _amount_stats(outgoing),
            "incoming": _amount_stats(incoming),
            "n_self": n_self,
            "night_share": night_share,
            "top_counterparties": [{"account_id": a, "n": n} for a, n in top],
            "counterparty_seen_before": seen_before,
            "minutes_since_previous_txn": _minutes(t - prev_at) if prev_at else None,
        },
        "balance": {
            "before_cents": balance_before,
            "after_cents": balance_after,
            "share_of_balance_moved": share,
            "is_approximate": same_second > 0,
            "same_second_count": same_second,
        },
    }


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print("usage: python -m tools.profile <account_id> <as_of_transaction_id>", file=sys.stderr)
        sys.exit(2)
    print(json.dumps(get_account_profile(sys.argv[1], sys.argv[2]), indent=2))
