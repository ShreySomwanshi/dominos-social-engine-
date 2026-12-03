import os
from contextlib import contextmanager
import psycopg
from psycopg.rows import dict_row


def get_database_url() -> str:
    """Build the PostgreSQL connection string (supports Supabase DATABASE_URL or local Docker env)."""
    direct_url = os.getenv("DATABASE_URL", "").strip()
    if direct_url:
        if "sslmode=" not in direct_url and "@postgres:" not in direct_url and "@localhost" not in direct_url and "@127.0.0.1" not in direct_url:
            sep = "&" if "?" in direct_url else "?"
            direct_url = f"{direct_url}{sep}sslmode=require"
        return direct_url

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
