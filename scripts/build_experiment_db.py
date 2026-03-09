import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "experiment.db"
SCHEMA_PATH = DATA_DIR / "experiment_schema.sql"
SEED_PATH = DATA_DIR / "experiment_seed.sql"


def main() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    try:
        with SCHEMA_PATH.open("r", encoding="utf-8") as f:
            conn.executescript(f.read())
        with SEED_PATH.open("r", encoding="utf-8") as f:
            conn.executescript(f.read())
        conn.commit()
    finally:
        conn.close()

    print(f"Database created: {DB_PATH}")


if __name__ == "__main__":
    main()
