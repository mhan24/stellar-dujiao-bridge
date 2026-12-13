"""Install the checkout trigger once, after a verified SQLite online backup."""

from __future__ import annotations

import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

SQL = Path(__file__).with_name("install.sql").read_text()
TRIGGER = SQL[SQL.index("CREATE TRIGGER ") :].split("END;")[0] + "END"


def verify(db: sqlite3.Connection) -> None:
    db.execute(
        "SELECT o.order_no, o.deleted_at, q.unit_eur FROM orders o JOIN stellar_order_quotes q ON q.order_id=o.id LIMIT 0"
    )
    # SQLite defers resolution of column references in trigger bodies until INSERT.
    db.execute("EXPLAIN INSERT INTO order_items(order_id, product_id, sku_id, quantity, cost_price) VALUES(1,1,1,1,1)")


def install(path: Path, backups: Path) -> Path | None:
    uri = path.resolve(strict=True).as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=15)) as db:
        current = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='stellar_capture_order_quote'"
        ).fetchone()
        if current and current[0] == TRIGGER:
            verify(db)
            return None
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='order_items'").fetchone():
            raise RuntimeError("Expected an existing Dujiao database with order_items")
        with tempfile.NamedTemporaryFile(dir=backups, prefix="dujiao-before-quotes-", suffix=".db", delete=False) as f:
            backup = Path(f.name)
        try:
            with closing(sqlite3.connect(backup)) as dest:
                db.backup(dest)
                if dest.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise RuntimeError("SQLite backup verification failed")
        except Exception:
            backup.unlink(missing_ok=True)
            raise
        print(f"Verified checkout backup: {backup}")
        # Keep the script's transaction open until the trigger compiles successfully.
        with db:
            db.executescript(SQL.rstrip().removesuffix("COMMIT;"))
            verify(db)
        return backup


if __name__ == "__main__":
    install(Path(os.environ["DUJIAO_DB_PATH"]), Path("/backups"))
    print("Dujiao checkout quote trigger ready")
