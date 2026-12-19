"""
Undo migration 12 (phase 25: agent runs).

    .venv/Scripts/python scripts/migration_12_down.py --schema m12_trial --yes
    .venv/Scripts/python scripts/migration_12_down.py --yes                      # public

Before running it on public:
  1. back up (scripts/backup_db.py): the down step drops the agent_runs table (every stored run
     and its steps), and only the backup keeps it;
  2. roll the code back first (redeploy the commit before phase 25): code with migration 12 in it
     re-applies it at the next start.

The final answers of the runs stay in outputs (they are ordinary answers there).
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import database  # noqa: E402  (loads .env)


def statements(schema):
    s = f'"{schema}"'
    return [
        f"DROP TABLE IF EXISTS {s}.agent_runs",
        f"DELETE FROM {s}.schema_migrations WHERE version = 12",
    ]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--schema", default="public")
    ap.add_argument("--yes", action="store_true", help="required: this drops the agent_runs table")
    args = ap.parse_args()
    if not args.yes:
        sys.exit("Refusing without --yes. Back up first (scripts/backup_db.py).")
    with database.connection() as conn:         # one transaction: all or nothing
        cur = conn.cursor()
        for sql in statements(args.schema):
            cur.execute(sql)
    print(f"migration 12 undone in schema {args.schema}")


if __name__ == "__main__":
    main()
