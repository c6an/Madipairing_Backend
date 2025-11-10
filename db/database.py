from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from dotenv import load_dotenv
import os

load_dotenv()


def _ensure_psycopg3_url(url: str | None) -> str | None:
    """Ensure the SQLAlchemy URL uses psycopg (v3) driver.

    Converts common postgres URL prefixes to `postgresql+psycopg://`.
    """
    if not url:
        return url

    prefixes = (
        "postgresql+psycopg2://",
        "postgresql://",
        "postgres://",
    )
    for prefix in prefixes:
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


# Prefer full DATABASE_URL if provided; fallback to password-based DSN
raw_url = os.getenv("DATABASE_URL") or (
    f"postgresql+psycopg://postgres:{os.getenv('DB_PASSWORD')}@localhost/medipairing"
)
DATABASE_URL = _ensure_psycopg3_url(raw_url)

engine = create_engine(DATABASE_URL)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
