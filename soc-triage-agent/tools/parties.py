"""get_transaction_parties: who is involved in one transaction, and how they relate.

Design decisions (see DESIGN.md later):
- Input is a transaction_id only. The tool cannot be pointed at an arbitrary
  account or user, so even a manipulated caller can only see the parties of the
  transaction under investigation.
- Ages are measured against the transaction's own timestamp, not now(), so the
  answer for a given transaction never changes and evals are reproducible.
- No names, emails, account numbers or balances: the agent does not need them to
  judge the relationship, and they would otherwise enter an LLM's context.
"""
import json
import sys
import uuid

from sqlalchemy import text

from .db import engine

SOURCE = "get_transaction_parties"

# One query, LEFT JOINs because deposits have no source account and
# withdrawals have no destination account. Ages are whole minutes between the
# entity's creation and the transaction.
QUERY = text("""
    SELECT
        t.id                                   AS transaction_id,
        t.from_bank_account_id                 AS from_id,
        t.to_bank_account_id                   AS to_id,
        u.id                                   AS initiator_id,
        u.role                                 AS initiator_role,
        u.registration_status                  AS initiator_status,
        FLOOR(EXTRACT(EPOCH FROM (t.created_at - u.created_at)) / 60)::int
                                               AS initiator_age_min,
        fa.owner_id                            AS from_owner_id,
        FLOOR(EXTRACT(EPOCH FROM (t.created_at - fa.created_at)) / 60)::int
                                               AS from_age_min,
        ta.owner_id                            AS to_owner_id,
        FLOOR(EXTRACT(EPOCH FROM (t.created_at - ta.created_at)) / 60)::int
                                               AS to_age_min
    FROM transactions t
    JOIN users u         ON u.id  = t.initiator_id
    LEFT JOIN accounts fa ON fa.id = t.from_bank_account_id
    LEFT JOIN accounts ta ON ta.id = t.to_bank_account_id
    WHERE t.id = :transaction_id
""")


def _error(code: str, transaction_id: str) -> dict:
    return {"source": SOURCE, "error": code, "transaction_id": transaction_id}


def _transaction_type(from_id, to_id) -> str:
    if from_id and to_id:
        return "transfer"
    if to_id:
        return "deposit"
    if from_id:
        return "withdrawal"
    return "unknown"


def get_transaction_parties(transaction_id: str) -> dict:
    # Reject non-UUIDs before they reach Postgres, which would otherwise raise
    # a type error instead of returning a readable result.
    try:
        uuid.UUID(str(transaction_id))
    except ValueError:
        return _error("invalid_transaction_id", transaction_id)

    with engine.connect() as conn:
        row = conn.execute(QUERY, {"transaction_id": transaction_id}).mappings().first()

    if row is None:
        return _error("transaction_not_found", transaction_id)

    initiator_id = str(row["initiator_id"])
    from_owner = str(row["from_owner_id"]) if row["from_owner_id"] else None
    to_owner = str(row["to_owner_id"]) if row["to_owner_id"] else None

    from_account = None
    if row["from_id"]:
        from_account = {
            "id": str(row["from_id"]),
            "owner_id": from_owner,
            "account_age_minutes": row["from_age_min"],
        }

    to_account = None
    if row["to_id"]:
        to_account = {
            "id": str(row["to_id"]),
            "owner_id": to_owner,
            "account_age_minutes": row["to_age_min"],
        }

    # None means "not applicable", which is different from False.
    initiator_owns_from = (initiator_id == from_owner) if from_account else None
    same_owner = (from_owner == to_owner) if (from_account and to_account) else None

    return {
        "source": SOURCE,
        "transaction_id": str(row["transaction_id"]),
        "transaction_type": _transaction_type(row["from_id"], row["to_id"]),
        "initiator": {
            "id": initiator_id,
            "role": row["initiator_role"],
            "registration_status": row["initiator_status"],
            "account_age_minutes": row["initiator_age_min"],
        },
        "from_account": from_account,
        "to_account": to_account,
        "relations": {
            "initiator_owns_from": initiator_owns_from,
            "same_owner": same_owner,
        },
    }


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("usage: python -m tools.parties <transaction_id>", file=sys.stderr)
        sys.exit(2)
    print(json.dumps(get_transaction_parties(sys.argv[1]), indent=2))
