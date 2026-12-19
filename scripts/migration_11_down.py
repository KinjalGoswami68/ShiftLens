"""
Undo migration 11 (phase 24: plain webhook URL and signing secret). Run it before
migration_10_down.py when undoing both.

    .venv/Scripts/python scripts/migration_11_down.py --schema m10_trial --yes
    .venv/Scripts/python scripts/migration_11_down.py --yes                      # public

Before running it on public:
  1. back up (scripts/backup_db.py): the down step drops bot_settings.alert_webhook and
     alert_webhook_secret, and only the backup keeps them;
  2. roll the code back first (redeploy the commit before phase 24): code with migration 10 in it
     re-applies it at the next start.

Bots that had chosen the plain webhook get no alerts (dashboard only) until their owner chooses
again; their alert_destination is set back to NULL so the code of migration 10 reads them as
"no destination".
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import database  # noqa: E402  (loads .env)


def statements(schema):
    s = f'"{schema}"'
    return [
        f"UPDATE {s}.bot_settings SET alert_destination = NULL WHERE alert_destination = 'webhook'",
        f"ALTER TABLE {s}.bot_settings DROP COLUMN IF EXISTS alert_webhook_secret",
        f"ALTER TABLE {s}.bot_settings DROP COLUMN IF EXISTS alert_webhook",
        f"DELETE FROM {s}.schema_migrations WHERE version = 11",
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
    print(f"migration 11 undone in schema {args.schema}")


if __name__ == "__main__":
    main()
