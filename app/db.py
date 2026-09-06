import os
from sqlmodel import SQLModel, create_engine, Session

# CALIBRARR_DATA_DIR is the current name; ARRSIZE_DATA_DIR is honored as a
# fallback so anyone upgrading an existing ArrSize deployment doesn't need to
# touch their compose file for this alone.
DATA_DIR = os.environ.get("CALIBRARR_DATA_DIR") or os.environ.get("ARRSIZE_DATA_DIR", "/data")
os.makedirs(DATA_DIR, exist_ok=True)

# If an existing ArrSize install's database is present, keep using it rather
# than silently starting a fresh, empty "calibrarr.db" next to it.
_legacy_db = os.path.join(DATA_DIR, "arrsize.db")
_new_db = os.path.join(DATA_DIR, "calibrarr.db")
DB_PATH = _legacy_db if os.path.exists(_legacy_db) and not os.path.exists(_new_db) else _new_db

engine = create_engine(f"sqlite:///{DB_PATH}", connect_args={"check_same_thread": False})


def init_db():
    from app import models  # noqa: F401  (ensure models are registered)
    SQLModel.metadata.create_all(engine)
    _migrate()


def _migrate():
    """Lightweight ALTER TABLE migration for columns added after initial release.
    SQLModel.metadata.create_all only creates missing *tables*, not missing
    columns on existing ones, so new nullable columns need a manual add."""
    migrations = {
        "outlierflag": [
            ("tier_inlier_min", "FLOAT"),
            ("tier_inlier_max", "FLOAT"),
            ("season_number", "INTEGER"),
            ("episode_number", "INTEGER"),
            ("video_codec", "TEXT"),
        ],
        "tiercalculation": [
            ("chauvenet_z", "FLOAT"),
            ("core_size", "INTEGER"),
        ],
    }
    with engine.connect() as conn:
        for table, columns in migrations.items():
            existing = {row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")}
            for col_name, col_type in columns:
                if col_name not in existing:
                    conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type}")
        conn.commit()


def get_session():
    with Session(engine) as session:
        yield session
