"""
Undo migration 10 (phase 24: alert destination per bot, Discord webhook).

    .venv/Scripts/python scripts/migration_10_down.py --schema m10_trial --yes
    .venv/Scripts/python scripts/migration_10_down.py --yes                      # public

Before running it on public:
  1. back up (scripts/backup_db.py): the down step drops bot_settings.discord_webhook and
     alert_destination, and only the backup keeps them;
  2. undo migration 11 first if it is applied (scripts/migration_11_down.py);
  3. roll the code back first (redeploy the commit before phase 24): code with migration 10 in it
     re-applies it at the next start.

Slack webhooks stay in bot_settings.slack_webhook, so bots that used Slack keep getting alerts
from the old code. Bots that had chosen Discord fall back to no alerts (dashboard only).
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import database  # noqa: E402  (loads .env)


def statements(schema):
    s = f'"{schema}"'
    return [
        f"ALTER TABLE {s}.bot_settings DROP CONSTRAINT IF EXISTS bot_settings_alert_destination_check",
        f"ALTER TABLE {s}.bot_settings DROP COLUMN IF EXISTS discord_webhook",
        f"ALTER TABLE {s}.bot_settings DROP COLUMN IF EXISTS alert_destination",
        f"DELETE FROM {s}.schema_migrations WHERE version = 10",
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
    print(f"migration 10 undone in schema {args.schema}")


if __name__ == "__main__":
    main()
