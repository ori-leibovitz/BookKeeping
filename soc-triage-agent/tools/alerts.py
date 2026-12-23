"""get_related_alerts: is this fraud score unusual for this account?

An absolute score means little on its own: 0.67 is an event for an account that
always scores around 0.1, and noise for one that hovers around 0.6. Because
fraud_scores holds a score for every transaction, not only flagged ones, the
tool can place the current score within the account's own history.

Design decisions (see DESIGN.md later):
- One model version only. Scores from different model versions are not
  comparable, so history is compared under the version that scored the
  transaction under investigation (or an explicitly requested one). Coverage
  is reported: transactions in the window without a score under that version
  (another version, or never scored, since the transactions event is
  best-effort) are counted, not guessed.
- A summary computed in code, centred on a mid-rank percentile: the share of
  the account's past scores below the current one, ties counting as half
  (1.0 = higher than every past score, 0.5 = equal to all of them). Also count, mean,
  standard deviation (null below two), max, and how many were flagged, split
  by direction. An account that receives many flagged transfers is a mule
  signal, so incoming transactions count too.
- A short list of the past flagged alerts only, newest first.
- Same window and as-of rules as get_account_profile: 90 days, strictly before
  the transaction; same-second siblings are counted, not used.
"""
import json
import statistics
import sys
import uuid

from sqlalchemy import text

from .db import engine

SOURCE = "get_related_alerts"
WINDOW_DAYS = 90
MAX_LISTED = 10

Q_TXN = text("""
    SELECT id, created_at FROM transactions WHERE id = :tid
""")

Q_ACCOUNT_EXISTS = text("SELECT 1 FROM accounts WHERE id = :aid")

# The version that scored the transaction under investigation, newest first.
Q_CURRENT_SCORES = text("""
    SELECT model_version, score, is_flagged, scored_at
    FROM fraud_scores WHERE transaction_id = :tid
    ORDER BY scored_at DESC
""")

# Fallback when the transaction itself was never scored: the newest version
# seen in the account's window.
Q_LATEST_VERSION = text("""
    SELECT fs.model_version
    FROM transactions t JOIN fraud_scores fs ON fs.transaction_id = t.id
    WHERE (t.from_bank_account_id = :aid OR t.to_bank_account_id = :aid)
      AND t.created_at < :t
      AND t.created_at >= :t - make_interval(days => :window)
    ORDER BY fs.scored_at DESC
    LIMIT 1
""")

Q_HISTORY = text("""
    SELECT t.id, t.created_at, t.amount,
           t.from_bank_account_id AS from_id, t.to_bank_account_id AS to_id,
           fs.score, fs.is_flagged
    FROM transactions t
    LEFT JOIN fraud_scores fs
           ON fs.transaction_id = t.id AND fs.model_version = :mv
    WHERE (t.from_bank_account_id = :aid OR t.to_bank_account_id = :aid)
      AND t.created_at <  :t
      AND t.created_at >= :t - make_interval(days => :window)
    ORDER BY t.created_at DESC, t.id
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


def _direction(row, aid: str) -> str:
    frm = str(row["from_id"]) if row["from_id"] else None
    to = str(row["to_id"]) if row["to_id"] else None
    if frm == aid and to == aid:
        return "self"
    return "out" if frm == aid else "in"


def get_related_alerts(account_id: str, as_of_transaction_id: str, model_version=None) -> dict:
    ids = {"account_id": account_id, "as_of_transaction_id": as_of_transaction_id}
    if not _valid_uuid(account_id):
        return _error("invalid_account_id", **ids)
    if not _valid_uuid(as_of_transaction_id):
        return _error("invalid_transaction_id", **ids)
    if model_version is not None and (not isinstance(model_version, str) or not model_version):
        return _error("invalid_model_version", **ids)

    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
        txn = conn.execute(Q_TXN, {"tid": as_of_transaction_id}).mappings().first()
        if txn is None:
            return _error("transaction_not_found", **ids)
        if conn.execute(Q_ACCOUNT_EXISTS, {"aid": account_id}).first() is None:
            return _error("account_not_found", **ids)

        params = {"aid": account_id, "tid": as_of_transaction_id,
                  "t": txn["created_at"], "window": WINDOW_DAYS}
        current_rows = conn.execute(Q_CURRENT_SCORES, params).mappings().all()

        if model_version is not None:
            mv, version_source = model_version, "requested"
        elif current_rows:
            mv, version_source = current_rows[0]["model_version"], "scored_this_transaction"
        else:
            mv = conn.execute(Q_LATEST_VERSION, params).scalar()
            version_source = "latest_in_window" if mv else "none"

        rows = conn.execute(Q_HISTORY, {**params, "mv": mv}).mappings().all() if mv else []
        same_second = int(conn.execute(Q_SAME_SECOND, params).scalar())

    current = next((r for r in current_rows if r["model_version"] == mv), None)
    current_score = float(current["score"]) if current else None

    aid = str(account_id)
    scored = [r for r in rows if r["score"] is not None]
    scores = [float(r["score"]) for r in scored]
    flagged = [r for r in scored if r["is_flagged"]]

    # Mid-rank percentile: past scores equal to the current one count as half,
    # so a score equal to every past score is 0.5, not 0.0.
    percentile = None
    if current_score is not None and scores:
        below = sum(1 for s in scores if s < current_score)
        equal = sum(1 for s in scores if s == current_score)
        percentile = round((below + 0.5 * equal) / len(scores), 3)

    def flagged_count(direction):
        return sum(1 for r in flagged if _direction(r, aid) == direction)

    return {
        "source": SOURCE,
        "account_id": aid,
        "as_of_transaction_id": str(txn["id"]),
        "model_version": mv,
        "model_version_source": version_source,
        "current": {
            "score": current_score,
            "is_flagged": bool(current["is_flagged"]) if current else None,
        },
        "window_days": WINDOW_DAYS,
        "coverage": {
            "n_transactions": len(rows),
            "n_scored": len(scored),
            "n_unscored": len(rows) - len(scored),
        },
        "past_scores": {
            "mean": round(statistics.mean(scores), 4) if scores else None,
            "std": round(statistics.stdev(scores), 4) if len(scores) >= 2 else None,
            "max": round(max(scores), 4) if scores else None,
            "current_score_percentile": percentile,
        },
        "past_flagged": {
            "n": len(flagged),
            "n_outgoing": flagged_count("out"),
            "n_incoming": flagged_count("in"),
            "listed": [
                {
                    "transaction_id": str(r["id"]),
                    "created_at": r["created_at"].isoformat(),
                    "direction": _direction(r, aid),
                    "amount_cents": r["amount"],
                    "score": float(r["score"]),
                }
                for r in flagged[:MAX_LISTED]
            ],
        },
        "same_second_count": same_second,
    }


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4):
        print("usage: python -m tools.alerts <account_id> <as_of_transaction_id> [model_version]",
              file=sys.stderr)
        sys.exit(2)
    print(json.dumps(get_related_alerts(*sys.argv[1:]), indent=2))
