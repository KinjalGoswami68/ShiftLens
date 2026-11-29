"""
Undo migration 9 (phase 18: bot owners, account events, the app role's rights and row-level
rules, the removed rights of Supabase's public API roles).

    .venv/Scripts/python scripts/migration_9_down.py --schema m9_trial --yes
    .venv/Scripts/python scripts/migration_9_down.py --yes                      # public

Before running it on public:
  1. back up (scripts/backup_db.py): the down step drops companies.owner_id (who owns which bot)
     and the account_events table, and only the backup keeps them;
  2. roll the code back first (redeploy the commit before phase 18): code with migration 9 in it
     re-applies it at the next start.

What it restores for anon / authenticated is Supabase's default (all rights on tables and
sequences, EXECUTE on functions), which is what the project had before; row-level security stays
on with no policies for them, so they still read no rows. The shiftlens_app role itself is kept
(it owns nothing and, after this, has no rights in the schema); --drop-role removes it when no
other schema still uses it.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import database  # noqa: E402  (loads .env)

POLICY_TABLES = ("companies", "outputs", "alerts", "incidents", "investigations", "bot_settings", "digests",
                 "baseline_reviews", "munito_topics", "weekly_reports", "llm_usage", "account_events")
POLICIES = ("shiftlens_app_rows", "shiftlens_app_insert", "shiftlens_app_update", "shiftlens_app_delete")


def statements(schema, drop_role):
    s = f'"{schema}"'
    out = []
    for t in POLICY_TABLES:
        for p in POLICIES:
            out.append(f"""DO $d$ BEGIN
                IF to_regclass('{schema}.{t}') IS NOT NULL THEN EXECUTE 'DROP POLICY IF EXISTS {p} ON {s}.{t}'; END IF;
            END $d$""")
    out += [
        f"""DO $d$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'shiftlens_app') THEN
                EXECUTE 'REVOKE ALL ON ALL TABLES IN SCHEMA {s} FROM shiftlens_app';
                EXECUTE 'REVOKE ALL ON ALL SEQUENCES IN SCHEMA {s} FROM shiftlens_app';
                EXECUTE 'REVOKE USAGE ON SCHEMA {s} FROM shiftlens_app';
            END IF; END $d$""",
        f"DROP TABLE IF EXISTS {s}.account_events",
        f"DROP INDEX IF EXISTS {s}.companies_owner_idx",
        f"ALTER TABLE {s}.companies DROP COLUMN IF EXISTS owner_id",
        f"""DO $d$ DECLARE r text; BEGIN
              FOREACH r IN ARRAY ARRAY['anon', 'authenticated'] LOOP
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
                  EXECUTE format('GRANT ALL ON ALL TABLES IN SCHEMA %I TO %I', '{schema}', r);
                  EXECUTE format('GRANT ALL ON ALL SEQUENCES IN SCHEMA %I TO %I', '{schema}', r);
                  EXECUTE format('GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA %I TO %I', '{schema}', r);
                  EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT ALL ON TABLES TO %I', '{schema}', r);
                  EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT ALL ON SEQUENCES TO %I', '{schema}', r);
                  EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I GRANT EXECUTE ON FUNCTIONS TO %I', '{schema}', r);
                END IF;
              END LOOP; END $d$""",
        f"DELETE FROM {s}.schema_migrations WHERE version = 9",
    ]
    if drop_role:
        out.append("DROP ROLE IF EXISTS shiftlens_app")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--schema", default="public")
    ap.add_argument("--drop-role", action="store_true")
    ap.add_argument("--yes", action="store_true", help="required: this drops columns and a table")
    args = ap.parse_args()
    if not args.yes:
        sys.exit("Refusing without --yes. Back up first (scripts/backup_db.py).")
    with database.connection() as conn:         # one transaction: all or nothing
        cur = conn.cursor()
        for sql in statements(args.schema, args.drop_role):
            cur.execute(sql)
    print(f"migration 9 undone in schema {args.schema}")


if __name__ == "__main__":
    main()
