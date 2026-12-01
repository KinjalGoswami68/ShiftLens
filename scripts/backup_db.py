"""
Back up every table of one schema to the laptop before a migration (phase 18 rule: back up
before every migration).

    .venv/Scripts/python scripts/backup_db.py            # schema public
    .venv/Scripts/python scripts/backup_db.py --schema m9_trial

Writes backups/<UTC time>-<schema>/ (git-ignored): one CSV per table (COPY ... TO STDOUT, the
exact stored values), plus meta.json with row counts, applied migrations, table rights, row-level
policies and default rights, so a rollback can be checked against it. Prints counts only, never
row contents. The files hold user data: keep them on this machine, never commit or share them.

Restore one table (only if a rollback needs it), in psql or a script:
    COPY <schema>.<table> FROM STDIN WITH (FORMAT csv, HEADER true)
"""
import argparse
import io
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import database  # noqa: E402  (loads .env)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--schema", default="public")
    args = ap.parse_args()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = Path(__file__).resolve().parent.parent / "backups" / f"{stamp}-{args.schema}"
    out.mkdir(parents=True)
    meta = {"schema": args.schema, "taken_at": stamp, "tables": {}}
    with database.connection() as conn:
        cur = conn.cursor()
        # Supabase stops statements after 2 min; copying outputs (embeddings) from India takes longer.
        # SET LOCAL: this transaction only, gone when the backup ends.
        cur.execute("SET LOCAL statement_timeout = '15min'")
        cur.execute("""SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                       WHERE n.nspname = %s AND c.relkind = 'r' ORDER BY 1""", (args.schema,))
        tables = [t for (t,) in cur.fetchall()]
        for t in tables:
            # Into memory first, then to disk: copying straight into a file was slow enough on this
            # laptop (disk scanning) that the connection dropped after ~60 s mid-copy of outputs.
            # Bytes as sent by the server (UTF-8). Tables are small (tens of MB at most).
            buf = io.BytesIO()
            cur.copy_expert(f'COPY "{args.schema}"."{t}" TO STDOUT WITH (FORMAT csv, HEADER true)', buf)
            (out / f"{t}.csv").write_bytes(buf.getvalue())
            cur.execute(f'SELECT count(*) FROM "{args.schema}"."{t}"')
            meta["tables"][t] = cur.fetchone()[0]
        if "schema_migrations" in tables:
            cur.execute(f'SELECT version, name FROM "{args.schema}".schema_migrations ORDER BY version')
            meta["migrations"] = cur.fetchall()
        cur.execute("""SELECT grantee, table_name, string_agg(privilege_type, ',' ORDER BY privilege_type)
                       FROM information_schema.role_table_grants WHERE table_schema = %s
                       GROUP BY 1, 2 ORDER BY 2, 1""", (args.schema,))
        meta["table_rights"] = cur.fetchall()
        cur.execute("""SELECT tablename, policyname, roles::text, cmd FROM pg_policies
                       WHERE schemaname = %s ORDER BY 1, 2""", (args.schema,))
        meta["policies"] = cur.fetchall()
        cur.execute("""SELECT defaclrole::regrole::text, defaclobjtype::text, defaclacl::text FROM pg_default_acl d
                       JOIN pg_namespace n ON n.oid = d.defaclnamespace WHERE n.nspname = %s""", (args.schema,))
        meta["default_rights"] = cur.fetchall()
        conn.rollback()
    (out / "meta.json").write_text(json.dumps(meta, indent=2, default=str), encoding="utf-8")
    print(f"backup of schema {args.schema}: {len(tables)} tables, {sum(meta['tables'].values())} rows -> {out}")
    for t, n in meta["tables"].items():
        print(f"  {t}: {n}")


if __name__ == "__main__":
    main()
