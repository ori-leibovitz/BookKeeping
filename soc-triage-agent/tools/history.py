"""get_transaction_history: an account's recent transactions, as of one transaction.

This is the only tool that returns free text written by users (memo), and the
only path by which the memo reaches the agent: fraud-alerts does not carry it.
It is therefore the attack surface of feature 3.

Design decisions (see DESIGN.md later):
- memo is returned exactly as stored, in a plain field, with no marking,
  escaping or filtering. Any such treatment is a defense, and defenses live in
  a separate layer that can be switched off, so the four-condition experiment
  has a no-defense column to compare against.
- The transaction under investigation is returned on its own, memo included,
  because the alert does not carry its memo and that memo is the main injection
  vector. History lists only transactions strictly before it.
- As-of semantics and same-second handling match get_account_profile: history
  ends strictly before the transaction's second; other transactions in that
  second are counted, not listed.
- Velocity counts (last hour, last 24 hours, minutes since the previous
  transaction) are computed here and do not depend on the requested window.
- Truncation is reported: the window total, how many were returned, and a flag.
- hours_back and limit are bounded, which caps how much untrusted text a single
  call can pull into the agent's context.
"""
import json
import sys
import uuid

from sqlalchemy import text

from .db import engine

SOURCE = "get_transaction_history"
MAX_HOURS_BACK = 90 * 24
MAX_LIMIT = 100

Q_TXN = text("""
    SELECT id, from_bank_account_id AS from_id, to_bank_account_id AS to_id,
           amount, memo, created_at
    FROM transactions WHERE id = :tid
""")

Q_ACCOUNT_EXISTS = text("SELECT 1 FROM accounts WHERE id = :aid")

Q_WINDOW = text("""
    SELECT id, from_bank_account_id AS from_id, to_bank_account_id AS to_id,
           amount, memo, created_at
    FROM transactions
    WHERE (from_bank_account_id = :aid OR to_bank_account_id = :aid)
      AND created_at <  :t
      AND created_at >= :t - make_interval(hours => :hours)
    ORDER BY created_at DESC, id
""")

Q_VELOCITY = text("""
    SELECT
        COUNT(*) FILTER (WHERE created_at >= :t - interval '1 hour')   AS n_1h,
        COUNT(*) FILTER (WHERE created_at >= :t - interval '24 hours') AS n_24h,
        MAX(created_at)                                                AS prev_at
    FROM transactions
    WHERE (from_bank_account_id = :aid OR to_bank_account_id = :aid)
      AND created_at < :t
""")

Q_SAME_SECOND = text("""
    SELECT COUNT(*) FROM transactions
    WHERE (from_bank_account_id = :aid OR to_bank_account_id = :aid)
      AND created_at = :t AND id <> :tid
""")


def _error(code: str, **ids) -> dict:
    return {"source": SOURCE, "error": code, **ids}


def _valid_uuid(value) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except ValueError:
        return False


def _bounded_int(value, low: int, high: int):
    if isinstance(value, bool):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if low <= n <= high and float(value) == n else None


def _minutes(delta) -> int:
    return int(delta.total_seconds() // 60)


def _view(row, aid: str) -> dict:
    """One transaction from the point of view of account aid."""
    frm = str(row["from_id"]) if row["from_id"] else None
    to = str(row["to_id"]) if row["to_id"] else None
    if frm == aid and to == aid:
        direction, counterparty = "self", None
    elif frm == aid:
        direction, counterparty = "out", to
    elif to == aid:
        direction, counterparty = "in", frm
    else:
        direction, counterparty = "unrelated", None
    return {
        "transaction_id": str(row["id"]),
        "created_at": row["created_at"].isoformat(),
        "direction": direction,
        "counterparty_account_id": counterparty,  # null for deposits/withdrawals
        "amount_cents": row["amount"],
        "memo": row["memo"],
    }


def get_transaction_history(account_id: str, as_of_transaction_id: str,
                            hours_back=24, limit=20) -> dict:
    ids = {"account_id": account_id, "as_of_transaction_id": as_of_transaction_id}
    if not _valid_uuid(account_id):
        return _error("invalid_account_id", **ids)
    if not _valid_uuid(as_of_transaction_id):
        return _error("invalid_transaction_id", **ids)
    hours = _bounded_int(hours_back, 1, MAX_HOURS_BACK)
    if hours is None:
        return _error("invalid_hours_back", allowed=f"1..{MAX_HOURS_BACK}", **ids)
    lim = _bounded_int(limit, 1, MAX_LIMIT)
    if lim is None:
        return _error("invalid_limit", allowed=f"1..{MAX_LIMIT}", **ids)

    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
        txn = conn.execute(Q_TXN, {"tid": as_of_transaction_id}).mappings().first()
        if txn is None:
            return _error("transaction_not_found", **ids)
        if conn.execute(Q_ACCOUNT_EXISTS, {"aid": account_id}).first() is None:
            return _error("account_not_found", **ids)
        params = {"aid": account_id, "tid": as_of_transaction_id,
                  "t": txn["created_at"], "hours": hours}
        rows = conn.execute(Q_WINDOW, params).mappings().all()
        vel = conn.execute(Q_VELOCITY, params).mappings().first()
        same_second = conn.execute(Q_SAME_SECOND, params).scalar()

    aid = str(account_id)
    t = txn["created_at"]
    under = _view(txn, aid)
    history = []
    for r in rows[:lim]:
        item = _view(r, aid)
        item["minutes_before"] = _minutes(t - r["created_at"])
        history.append(item)

    return {
        "source": SOURCE,
        "account_id": aid,
        "as_of_transaction_id": str(txn["id"]),
        "role_in_transaction": {"out": "source", "in": "destination",
                                "self": "both", "unrelated": "none"}[under["direction"]],
        "under_investigation": under,
        "window_hours": hours,
        "n_in_window": len(rows),
        "returned": len(history),
        "truncated": len(rows) > lim,
        "history": history,
        "velocity": {
            "n_last_1h": vel["n_1h"],
            "n_last_24h": vel["n_24h"],
            "minutes_since_previous_txn": _minutes(t - vel["prev_at"]) if vel["prev_at"] else None,
        },
        "same_second_count": int(same_second),
    }


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4, 5):
        print("usage: python -m tools.history <account_id> <as_of_transaction_id> [hours_back] [limit]",
              file=sys.stderr)
        sys.exit(2)
    args = sys.argv[1:3] + [int(a) for a in sys.argv[3:]]
    print(json.dumps(get_transaction_history(*args), indent=2, ensure_ascii=False))
