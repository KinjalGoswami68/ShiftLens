"""
Undo migration 13 (phase 44: release label and repository address per answer).

    .venv/Scripts/python scripts/migration_13_down.py --schema m13_trial --yes
    .venv/Scripts/python scripts/migration_13_down.py --yes                      # public

Before running it on public:
  1. back up (scripts/backup_db.py): the down step drops outputs.release_label and
     outputs.repo_url, and only the backup keeps them;
  2. roll the code back first (redeploy the commit before phase 44): code with migration 13 in it
     re-applies it at the next start.

Nothing else depends on the two columns: detection never reads them, so dropping them changes
no incident.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import database  # noqa: E402  (loads .env)


def statements(schema):
    s = f'"{schema}"'
    return [
        f"ALTER TABLE {s}.outputs DROP COLUMN IF EXISTS repo_url",
        f"ALTER TABLE {s}.outputs DROP COLUMN IF EXISTS release_label",
        f"DELETE FROM {s}.schema_migrations WHERE version = 13",
    ]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--schema", default="public")
    ap.add_argument("--yes", action="store_true", help="required: this drops two columns")
    args = ap.parse_args()
    if not args.yes:
        sys.exit("Refusing without --yes. Back up first (scripts/backup_db.py).")
    with database.connection() as conn:         # one transaction: all or nothing
        cur = conn.cursor()
        for sql in statements(args.schema):
            cur.execute(sql)
    print(f"migration 13 undone in schema {args.schema}")


if __name__ == "__main__":
    main()
