import os

from sqlalchemy import create_engine

# Default targets the docker-compose Postgres from the host machine.
DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    "postgresql://postgres:example@localhost:5432/mydatabase",
)

# Pin the driver explicitly. Newer SQLAlchemy versions map a bare
# "postgresql://" to psycopg (v3); this project ships psycopg2.
if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = "postgresql+psycopg2://" + DATABASE_URL[len("postgresql://"):]

# Every session is read-only at the Postgres level: any INSERT/UPDATE/DELETE
# fails inside the database, regardless of what the calling code (or an LLM
# driving it) asks for. A dedicated SELECT-only role replaces this later;
# until then this is the guarantee.
engine = create_engine(
    DATABASE_URL,
    connect_args={"options": "-c default_transaction_read_only=on"},
)
