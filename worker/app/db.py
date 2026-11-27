import os
from contextlib import contextmanager
import psycopg
from psycopg.rows import dict_row


def get_database_url() -> str:
    """Build the PostgreSQL connection string from environment variables."""
    user = os.getenv("POSTGRES_USER", "dominos_admin")
    password = os.getenv("POSTGRES_PASSWORD", "local_dev_password_change_me")
    host = os.getenv("POSTGRES_HOST", "postgres")
    port = os.getenv("POSTGRES_PORT", "5432")
    db_name = os.getenv("POSTGRES_DB", "dominos_engine")
    return f"postgresql://{user}:{password}@{host}:{port}/{db_name}"


@contextmanager
def get_conn():
    """Yield a PostgreSQL connection with dictionary row factory."""
    conn = psycopg.connect(get_database_url(), row_factory=dict_row)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
