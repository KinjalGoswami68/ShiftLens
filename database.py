# database.py

import hashlib
import json
import os
import re
import secrets
import time
import tempfile
import uuid
from contextlib import contextmanager

import _engine_path  # noqa: F401

from dotenv import load_dotenv

# Load .env for local runs. load_dotenv() does NOT override variables that
# already exist, so on Render the dashboard's Environment values always win.
load_dotenv()

# Seconds allowed for one connect to the Supabase pooler. Measured from the
# laptop (India -> Singapore, ~143 ms RTT): a connect is ~8 round trips,
# median ~1.1 s, worst seen 4.6 s. 15 s leaves room for spikes while still
# failing long before the OS TCP timeout (minutes).
CONNECT_TIMEOUT = 15

# A connect can fail transiently (seen locally: "SSL error: unexpected eof
# while reading", "server closed the connection unexpectedly"). Retrying the
# CONNECT is safe because nothing has run yet. We never retry a transaction.
CONNECT_ATTEMPTS    = 2
CONNECT_RETRY_DELAY = 0.5   # seconds


def get_connection(timeout=CONNECT_TIMEOUT):
    """
    Open a new Postgres connection.

    DATABASE_URL is read here, at call time, not at import time, so a value
    loaded or changed after this module was imported is still picked up.
    `timeout` (seconds) bounds the connect; without it libpq can wait on the
    OS TCP timeout, which is minutes.
    """
    import psycopg2

    url = os.environ.get("DATABASE_URL", "")
    if not url:
        raise ValueError(
            "DATABASE_URL environment variable not set. "
            "Add it in Render Environment tab or in a local .env file."
        )

    return psycopg2.connect(url, connect_timeout=timeout, **ssl_settings())


_ca_path_cache = None


def ssl_settings():
    """
    TLS for Postgres (decided in M4, see CLAUDE.md):
      - verify-full when Supabase's CA certificate is supplied, either as PEM
        text in DATABASE_CA_CERT or as a file path in DATABASE_CA_CERT_FILE
        (e.g. a Render Secret File). Encrypts and checks certificate + host name.
      - otherwise require: always encrypted, certificate not checked.
    These override any sslmode inside DATABASE_URL.
    """
    global _ca_path_cache
    # A throwaway Postgres on this machine (the isolation tests, locally and in CI) has no TLS.
    # Only for localhost: Supabase is never reached this way.
    from urllib.parse import urlparse
    if (urlparse(os.environ.get("DATABASE_URL", "")).hostname or "") in ("localhost", "127.0.0.1"):
        return {"sslmode": "disable"}
    path = os.environ.get("DATABASE_CA_CERT_FILE", "").strip()
    pem  = os.environ.get("DATABASE_CA_CERT", "").strip()
    if not path and pem:
        if _ca_path_cache is None:
            f = tempfile.NamedTemporaryFile("w", suffix=".crt", delete=False)
            f.write(pem.replace("\\n", "\n") + "\n")   # tolerate a one-line value with \n
            f.close()
            _ca_path_cache = f.name
        path = _ca_path_cache
    if path:
        return {"sslmode": "verify-full", "sslrootcert": path}
    return {"sslmode": "require"}


def ssl_mode():
    return ssl_settings()["sslmode"]


def _connect_with_retry(timeout):
    """get_connection(), retried once on OperationalError after a short pause."""
    import psycopg2

    for attempt in range(1, CONNECT_ATTEMPTS + 1):
        try:
            return get_connection(timeout=timeout)
        except psycopg2.OperationalError as e:
            if attempt == CONNECT_ATTEMPTS:
                raise
            print(f"DB connect attempt {attempt} failed, retrying: {safe_error(e)}", flush=True)
            time.sleep(CONNECT_RETRY_DELAY)


# Requests on behalf of one signed-in user or one bot key run as this role (phase 18): it has no
# BYPASSRLS, so the row-level rules of migration 9 limit every query to that user's bots (or that
# one bot), on top of the ownership checks in the code. Background jobs, which work across bots,
# keep running as the connecting role.
APP_ROLE = "shiftlens_app"


def _apply_scope(conn, scope):
    """scope = ("user", uuid) or ("bot", company_id). Transaction-local: SET LOCAL and
    set_config(..., true) end with the transaction, so this works through the session pooler
    and in transaction mode alike."""
    kind, value = scope
    cursor = conn.cursor()
    if kind == "user":
        cursor.execute("SELECT set_config('shiftlens.user_id', %s, true), set_config('shiftlens.company_id', '', true)",
                       (str(uuid.UUID(str(value))),))
    elif kind == "bot":
        cursor.execute("SELECT set_config('shiftlens.company_id', %s, true), set_config('shiftlens.user_id', '', true)",
                       (str(int(value)),))
    else:
        raise ValueError(f"unknown scope {kind!r}")
    cursor.execute(f"SET LOCAL ROLE {APP_ROLE}")


@contextmanager
def connection(timeout=CONNECT_TIMEOUT, scope=None):
    """
    One connection for one unit of work (normally: one HTTP request).
    With `scope`, the block runs as APP_ROLE limited to that user or bot (see _apply_scope).

        with connection() as conn:
            company = get_company_by_api_key(conn, key)
            save_output(conn, ...)
            save_alert(conn, ...)
        # <- committed and closed here

    Every query in the block shares the same connection, so a request pays
    for one TCP+TLS handshake to the pooler instead of one per query.
    The block is one transaction: it commits only if the block finishes
    without an exception, otherwise everything in it is rolled back (no
    output saved without its alert). The connection is always closed.
    Do slow non-DB work (Slack, HTTP calls) AFTER the block, not inside it.
    Only the connect is retried (once); the block itself never is.
    """
    conn = _connect_with_retry(timeout)
    try:
        if scope is not None:
            _apply_scope(conn, scope)
        yield conn
        conn.commit()
    except BaseException:
        # If the server dropped the connection, rollback() itself fails with
        # InterfaceError; ignore that so the original error (usually an
        # OperationalError -> HTTP 503 with Retry-After) is what propagates.
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def ping(timeout=CONNECT_TIMEOUT):
    """Cheapest possible liveness check: connect, SELECT 1, close."""
    with connection(timeout=timeout) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT 1")
        cursor.fetchone()


_URI_RE      = re.compile(r"postgres(?:ql)?://\S+", re.IGNORECASE)
_PASSWORD_RE = re.compile(r"password\s*=\s*\S+", re.IGNORECASE)


def safe_error(exc):
    """
    One-line description of a DB exception that is safe to log.
    Keeps the class name and the first line of the message, and redacts
    anything that looks like a connection URI or a password=... pair.
    """
    first_line = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
    first_line = _URI_RE.sub("<redacted-uri>", first_line)
    first_line = _PASSWORD_RE.sub("password=<redacted>", first_line)
    return f"{type(exc).__name__}: {first_line}"


def create_tables(timeout=CONNECT_TIMEOUT):

    with connection(timeout=timeout) as conn:
        cursor = conn.cursor()

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS companies (
                id           SERIAL PRIMARY KEY,
                company_name TEXT    NOT NULL,
                api_key      TEXT    NOT NULL UNIQUE,
                created_at   TEXT    NOT NULL,
                plan         TEXT    NOT NULL DEFAULT 'free'
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS outputs (
                id            SERIAL PRIMARY KEY,
                company_id    INTEGER NOT NULL,
                prompt        TEXT    NOT NULL,
                response      TEXT    NOT NULL,
                quality_score REAL    NOT NULL,
                is_anomaly    INTEGER NOT NULL DEFAULT 0,
                similarity    REAL,
                timestamp     TEXT    NOT NULL,
                FOREIGN KEY   (company_id) REFERENCES companies(id)
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS alerts (
                id         SERIAL PRIMARY KEY,
                company_id INTEGER NOT NULL,
                alert_type TEXT    NOT NULL,
                message    TEXT    NOT NULL,
                timestamp  TEXT    NOT NULL,
                FOREIGN KEY (company_id) REFERENCES companies(id)
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version    INTEGER PRIMARY KEY,
                name       TEXT        NOT NULL,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)

    # Each migration runs in its own transaction, under an advisory lock so two
    # instances starting at once (old + new during a Render deploy) never both
    # apply it. Applied versions are recorded, so each runs exactly once.
    for version, name, statements in MIGRATIONS:
        with connection(timeout=timeout) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK_ID,))
            cursor.execute("SELECT 1 FROM schema_migrations WHERE version = %s", (version,))
            if cursor.fetchone():
                continue
            for sql in statements:
                cursor.execute(sql)
            cursor.execute(
                "INSERT INTO schema_migrations (version, name) VALUES (%s, %s)", (version, name)
            )
            print(f"Applied migration {version}: {name}", flush=True)

    with connection(timeout=timeout) as conn:
        cursor = conn.cursor()
        # Row Level Security with no policies: Supabase's public API roles
        # (anon, authenticated via PostgREST) can read nothing. The app connects
        # as `postgres`, the table owner with BYPASSRLS, so it is unaffected.
        # Only ALTER tables where RLS is off: ALTER takes an exclusive lock.
        cursor.execute("""
            SELECT c.relname
            FROM   pg_class c
            JOIN   pg_namespace n ON n.oid = c.relnamespace
            WHERE  n.nspname = 'public'
            AND    c.relname = ANY(%s)
            AND    NOT c.relrowsecurity
        """, (list(RLS_TABLES),))
        for (table,) in cursor.fetchall():
            cursor.execute(f'ALTER TABLE public."{table}" ENABLE ROW LEVEL SECURITY')
            print(f"Row Level Security enabled on {table}.", flush=True)

    print("Database tables ready.", flush=True)


# Every table in the public schema; each must have RLS on (CLAUDE.md).
RLS_TABLES = ("companies", "outputs", "alerts", "schema_migrations", "investigations", "incidents", "llm_usage",
              "bot_settings", "digests", "baseline_reviews",
              "munito_state", "munito_usage", "munito_topics", "weekly_reports", "account_events")

MIGRATION_LOCK_ID = 727274   # arbitrary constant for pg_advisory_xact_lock

# (version, name, [SQL statements]). Append only; never edit an applied one.
# Every statement must also work on a fresh database created by create_tables().
MIGRATIONS = [
    (1, "m3: stored prompt/response embeddings", [
        "ALTER TABLE outputs ADD COLUMN IF NOT EXISTS prompt_embedding   REAL[]",
        "ALTER TABLE outputs ADD COLUMN IF NOT EXISTS response_embedding REAL[]",
    ]),
    (2, "m4: schema v2 (optional metadata, timestamptz, hashed API keys)", [
        # Optional client metadata. NULL means unknown.
        "ALTER TABLE outputs ADD COLUMN IF NOT EXISTS request_id     TEXT",
        "ALTER TABLE outputs ADD COLUMN IF NOT EXISTS prompt_version TEXT",
        "ALTER TABLE outputs ADD COLUMN IF NOT EXISTS model_version  TEXT",
        "ALTER TABLE outputs ADD COLUMN IF NOT EXISTS status         TEXT",
        "ALTER TABLE outputs ADD COLUMN IF NOT EXISTS latency_ms     INTEGER",
        "ALTER TABLE outputs ADD COLUMN IF NOT EXISTS session_hash   TEXT",
        # quality_score becomes optional and display-only.
        "ALTER TABLE outputs ALTER COLUMN quality_score DROP NOT NULL",
        # Server-set UTC timestamps. Old text values were written by servers
        # whose clock was UTC (Render, Supabase); read them as UTC.
        """ALTER TABLE outputs ALTER COLUMN "timestamp" TYPE TIMESTAMPTZ
           USING ("timestamp"::timestamp AT TIME ZONE 'UTC')""",
        """ALTER TABLE outputs ALTER COLUMN "timestamp" SET DEFAULT now()""",
        """ALTER TABLE alerts ALTER COLUMN "timestamp" TYPE TIMESTAMPTZ
           USING ("timestamp"::timestamp AT TIME ZONE 'UTC')""",
        """ALTER TABLE alerts ALTER COLUMN "timestamp" SET DEFAULT now()""",
        """ALTER TABLE companies ALTER COLUMN created_at TYPE TIMESTAMPTZ
           USING (created_at::timestamp AT TIME ZONE 'UTC')""",
        "ALTER TABLE companies ALTER COLUMN created_at SET DEFAULT now()",
        # API keys: keep only SHA-256 + a 6-char prefix for display.
        "ALTER TABLE companies ADD COLUMN IF NOT EXISTS api_key_hash   TEXT",
        "ALTER TABLE companies ADD COLUMN IF NOT EXISTS api_key_prefix TEXT",
        """UPDATE companies
           SET    api_key_hash = encode(sha256(convert_to(api_key, 'UTF8')), 'hex'),
                  api_key_prefix = left(api_key, 6)
           WHERE  api_key IS NOT NULL AND api_key_hash IS NULL""",
        "ALTER TABLE companies ALTER COLUMN api_key DROP NOT NULL",
        "UPDATE companies SET api_key = NULL WHERE api_key_hash IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS companies_api_key_hash_key ON companies (api_key_hash)",
        # Idempotent ingest: a client retry with the same request_id is a no-op.
        """CREATE UNIQUE INDEX IF NOT EXISTS outputs_company_request_key
           ON outputs (company_id, request_id) WHERE request_id IS NOT NULL""",
        """CREATE INDEX IF NOT EXISTS outputs_company_time_idx
           ON outputs (company_id, "timestamp")""",
    ]),
    (3, "m9: investigations", [
        """CREATE TABLE IF NOT EXISTS investigations (
               id              SERIAL PRIMARY KEY,
               company_id      INTEGER     NOT NULL REFERENCES companies(id),
               created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
               finished_at     TIMESTAMPTZ,
               status          TEXT        NOT NULL,   -- running | done | failed
               incident_start  TIMESTAMPTZ,
               cause           TEXT,
               confidence      REAL,
               written_by      TEXT,                   -- model name, or 'rules'
               fallback_reason TEXT,
               report          JSONB,
               slack_sent      BOOLEAN     NOT NULL DEFAULT false
           )""",
        """CREATE INDEX IF NOT EXISTS investigations_company_time_idx
           ON investigations (company_id, created_at)""",
        "ALTER TABLE investigations ENABLE ROW LEVEL SECURITY",
    ]),
    (4, "m6: learning state per company", [
        "ALTER TABLE companies ADD COLUMN IF NOT EXISTS learning_state   TEXT NOT NULL DEFAULT 'learning'",
        "ALTER TABLE companies ADD COLUMN IF NOT EXISTS ready_at         TIMESTAMPTZ",
        "ALTER TABLE companies ADD COLUMN IF NOT EXISTS anchor_ids       INTEGER[]",
        "ALTER TABLE companies ADD COLUMN IF NOT EXISTS threshold        REAL",
        "ALTER TABLE companies ADD COLUMN IF NOT EXISTS threshold_low    REAL",
        "ALTER TABLE companies ADD COLUMN IF NOT EXISTS threshold_high   REAL",
        "ALTER TABLE companies ADD COLUMN IF NOT EXISTS state_checked_at TIMESTAMPTZ",
    ]),
    (5, "m8: incidents", [
        "ALTER TABLE outputs ADD COLUMN IF NOT EXISTS is_nonanswer BOOLEAN",
        """CREATE TABLE IF NOT EXISTS incidents (
               id             SERIAL PRIMARY KEY,
               company_id     INTEGER     NOT NULL REFERENCES companies(id),
               status         TEXT        NOT NULL,
               severity       INTEGER     NOT NULL,
               opened_at      TIMESTAMPTZ NOT NULL,
               last_signal_at TIMESTAMPTZ NOT NULL,
               closed_at      TIMESTAMPTZ,
               flapping       BOOLEAN     NOT NULL DEFAULT false,
               reopen_count   INTEGER     NOT NULL DEFAULT 0,
               signal_count   INTEGER     NOT NULL DEFAULT 0,
               reasons        JSONB       NOT NULL DEFAULT '[]',
               slack_messages INTEGER     NOT NULL DEFAULT 0
           )""",
        "CREATE INDEX IF NOT EXISTS incidents_company_idx ON incidents (company_id, opened_at)",
        "ALTER TABLE incidents ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE investigations ADD COLUMN IF NOT EXISTS incident_id INTEGER REFERENCES incidents(id)",
    ]),
    # Counts only, never question or answer text. company_id 0 = no company (try-it runs).
    (6, "m13: LLM usage ledger for the Groq free-tier caps", [
        """CREATE TABLE IF NOT EXISTS llm_usage (
               day        DATE    NOT NULL,
               model      TEXT    NOT NULL,
               kind       TEXT    NOT NULL,
               company_id INTEGER NOT NULL DEFAULT 0,
               units      INTEGER NOT NULL DEFAULT 0,
               requests   INTEGER NOT NULL DEFAULT 0,
               tokens     INTEGER NOT NULL DEFAULT 0,
               PRIMARY KEY (day, model, kind, company_id)
           )""",
        "ALTER TABLE llm_usage ENABLE ROW LEVEL SECURITY",
    ]),
    # Day-1 quality, spot-checks, per-bot settings, digests, baseline reviews. RAG context is
    # never stored; the Slack webhook is never returned by the API or logged.
    (7, "m14: day-1 quality, spot-checks, bot settings, digests, baseline reviews", [
        "ALTER TABLE outputs ADD COLUMN IF NOT EXISTS qa_relevance REAL",
        "ALTER TABLE outputs ADD COLUMN IF NOT EXISTS quality_flags TEXT[]",
        "ALTER TABLE outputs ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'live'",
        "ALTER TABLE outputs ADD COLUMN IF NOT EXISTS spot_check JSONB",
        """CREATE TABLE IF NOT EXISTS bot_settings (
               company_id    INTEGER PRIMARY KEY REFERENCES companies(id),
               slack_webhook TEXT,
               updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
           )""",
        "ALTER TABLE bot_settings ENABLE ROW LEVEL SECURITY",
        """CREATE TABLE IF NOT EXISTS digests (
               company_id INTEGER     NOT NULL REFERENCES companies(id),
               day        DATE        NOT NULL,
               body       JSONB       NOT NULL,
               slack_sent BOOLEAN     NOT NULL DEFAULT false,
               created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
               PRIMARY KEY (company_id, day)
           )""",
        "ALTER TABLE digests ENABLE ROW LEVEL SECURITY",
        """CREATE TABLE IF NOT EXISTS baseline_reviews (
               company_id INTEGER PRIMARY KEY REFERENCES companies(id),
               created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
               body       JSONB NOT NULL
           )""",
        "ALTER TABLE baseline_reviews ENABLE ROW LEVEL SECURITY",
    ]),
    # Munito AI (munito.py): new optional features only. Spend is counts and dollars, never text.
    # The new tables cascade on delete, so delete_company() needs no change. coverage_check is a
    # separate field: spot_check (the Groq sample) is never written by Munito code.
    (8, "m15: Munito spend ledger and state, coverage checks, topic names, weekly reports", [
        """CREATE TABLE IF NOT EXISTS munito_state (
               id             INTEGER PRIMARY KEY CHECK (id = 1),
               total_usd      NUMERIC(12, 6) NOT NULL DEFAULT 0,
               stopped_reason TEXT,
               stopped_at     TIMESTAMPTZ,
               paused_day     DATE,
               paused_reason  TEXT,
               last_error     TEXT,
               last_error_at  TIMESTAMPTZ,
               usage_tier     TEXT,
               updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
           )""",
        "ALTER TABLE munito_state ENABLE ROW LEVEL SECURITY",
        """CREATE TABLE IF NOT EXISTS munito_usage (
               day           DATE           NOT NULL,
               feature       TEXT           NOT NULL,
               model         TEXT           NOT NULL,
               calls         INTEGER        NOT NULL DEFAULT 0,
               input_tokens  BIGINT         NOT NULL DEFAULT 0,
               output_tokens BIGINT         NOT NULL DEFAULT 0,
               usd           NUMERIC(12, 6) NOT NULL DEFAULT 0,
               PRIMARY KEY (day, feature, model)
           )""",
        "ALTER TABLE munito_usage ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE outputs ADD COLUMN IF NOT EXISTS coverage_check JSONB",
        """CREATE TABLE IF NOT EXISTS munito_topics (
               investigation_id INTEGER NOT NULL REFERENCES investigations(id) ON DELETE CASCADE,
               cluster_id       TEXT    NOT NULL,
               company_id       INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
               name             TEXT    NOT NULL,
               model            TEXT    NOT NULL,
               created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
               PRIMARY KEY (investigation_id, cluster_id)
           )""",
        "ALTER TABLE munito_topics ENABLE ROW LEVEL SECURITY",
        """CREATE TABLE IF NOT EXISTS weekly_reports (
               company_id INTEGER     NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
               week       DATE        NOT NULL,   -- Monday (IST) the reported week ends on
               body       JSONB       NOT NULL,
               slack_sent BOOLEAN     NOT NULL DEFAULT false,
               created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
               PRIMARY KEY (company_id, week)
           )""",
        "ALTER TABLE weekly_reports ENABLE ROW LEVEL SECURITY",
    ]),
    # Reversible: scripts/migration_9_down.py undoes every statement (back up first:
    # scripts/backup_db.py). Statements use current_schema(), so a scratch-schema test run
    # (PGOPTIONS="-c search_path=<schema>") never touches public.
    (9, "m18: bot owners, account events, app role with row-level rules, no table rights for anon/authenticated", [
        "ALTER TABLE companies ADD COLUMN IF NOT EXISTS owner_id UUID",
        "CREATE INDEX IF NOT EXISTS companies_owner_idx ON companies (owner_id)",
        """CREATE TABLE IF NOT EXISTS account_events (
               id         BIGSERIAL   PRIMARY KEY,
               user_id    UUID        NOT NULL,
               company_id INTEGER,              -- no foreign key: the event outlives a deleted bot
               action     TEXT        NOT NULL,
               detail     JSONB,
               created_at TIMESTAMPTZ NOT NULL DEFAULT now()
           )""",
        "CREATE INDEX IF NOT EXISTS account_events_user_idx ON account_events (user_id, created_at)",
        "ALTER TABLE account_events ENABLE ROW LEVEL SECURITY",
        # Supabase's public API roles: no table, sequence or function rights at all (RLS already
        # hid every row, but the grants included TRUNCATE, which RLS does not cover). Also for
        # tables created later. A plain Postgres (tests) has no such roles: skipped.
        """DO $mig$
           DECLARE r text; s text := current_schema();
           BEGIN
             FOREACH r IN ARRAY ARRAY['anon', 'authenticated'] LOOP
               IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
                 EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA %I FROM %I', s, r);
                 EXECUTE format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA %I FROM %I', s, r);
                 EXECUTE format('REVOKE ALL ON ALL FUNCTIONS IN SCHEMA %I FROM %I', s, r);
                 EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I REVOKE ALL ON TABLES FROM %I', s, r);
                 EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I REVOKE ALL ON SEQUENCES FROM %I', s, r);
                 EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA %I REVOKE ALL ON FUNCTIONS FROM %I', s, r);
               END IF;
             END LOOP;
           END $mig$""",
        # The app role used for requests on behalf of a user or a bot key (database.APP_ROLE).
        """DO $mig$
           DECLARE s text := current_schema(); t text;
           BEGIN
             IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'shiftlens_app') THEN
               CREATE ROLE shiftlens_app NOLOGIN NOINHERIT NOBYPASSRLS;
             END IF;
             EXECUTE format('GRANT shiftlens_app TO %I WITH INHERIT FALSE, SET TRUE', current_user);
             EXECUTE format('GRANT USAGE ON SCHEMA %I TO shiftlens_app', s);
             EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA %I TO shiftlens_app', s);
             -- companies: its own rows; may change the key and learning columns, never the owner
             EXECUTE format('GRANT SELECT, DELETE ON %I.companies TO shiftlens_app', s);
             EXECUTE format('GRANT UPDATE (api_key_hash, api_key_prefix, learning_state, ready_at, anchor_ids, '
                            'threshold, threshold_low, threshold_high, state_checked_at) ON %I.companies TO shiftlens_app', s);
             EXECUTE format('DROP POLICY IF EXISTS shiftlens_app_rows ON %I.companies', s);
             EXECUTE format('CREATE POLICY shiftlens_app_rows ON %I.companies FOR ALL TO shiftlens_app USING ('
                            'id = nullif(current_setting(%L, true), %L)::int '
                            'OR owner_id = nullif(current_setting(%L, true), %L)::uuid)',
                            s, 'shiftlens.company_id', '', 'shiftlens.user_id', '');
             -- everything that belongs to a bot: only rows of the companies visible above
             FOREACH t IN ARRAY ARRAY['outputs', 'alerts', 'incidents', 'investigations', 'bot_settings',
                                      'digests', 'baseline_reviews', 'munito_topics', 'weekly_reports'] LOOP
               EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO shiftlens_app', s, t);
               EXECUTE format('DROP POLICY IF EXISTS shiftlens_app_rows ON %I.%I', s, t);
               EXECUTE format('CREATE POLICY shiftlens_app_rows ON %I.%I FOR ALL TO shiftlens_app '
                              'USING (company_id IN (SELECT id FROM %I.companies)) '
                              'WITH CHECK (company_id IN (SELECT id FROM %I.companies))', s, t, s, s);
             END LOOP;
             -- counts only (no text); the daily Groq caps add up every bot's rows, so reading and
             -- counting cover all rows, while deleting is limited to the visible bots (bot deletion)
             EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.llm_usage TO shiftlens_app', s);
             EXECUTE format('DROP POLICY IF EXISTS shiftlens_app_rows ON %I.llm_usage', s);
             EXECUTE format('DROP POLICY IF EXISTS shiftlens_app_delete ON %I.llm_usage', s);
             EXECUTE format('CREATE POLICY shiftlens_app_rows ON %I.llm_usage FOR SELECT TO shiftlens_app USING (true)', s);
             EXECUTE format('CREATE POLICY shiftlens_app_insert ON %I.llm_usage FOR INSERT TO shiftlens_app WITH CHECK (true)', s);
             EXECUTE format('CREATE POLICY shiftlens_app_update ON %I.llm_usage FOR UPDATE TO shiftlens_app USING (true) WITH CHECK (true)', s);
             EXECUTE format('CREATE POLICY shiftlens_app_delete ON %I.llm_usage FOR DELETE TO shiftlens_app '
                            'USING (company_id IN (SELECT id FROM %I.companies))', s, s);
             -- the signed-in user's own account events
             EXECUTE format('GRANT SELECT, INSERT ON %I.account_events TO shiftlens_app', s);
             EXECUTE format('DROP POLICY IF EXISTS shiftlens_app_rows ON %I.account_events', s);
             EXECUTE format('CREATE POLICY shiftlens_app_rows ON %I.account_events FOR ALL TO shiftlens_app '
                            'USING (user_id = nullif(current_setting(%L, true), %L)::uuid) '
                            'WITH CHECK (user_id = nullif(current_setting(%L, true), %L)::uuid)',
                            s, 'shiftlens.user_id', '', 'shiftlens.user_id', '');
           END $mig$""",
    ]),
    (10, "phase 24: one alert destination per bot (slack | discord | webhook), Discord webhook stored encrypted", [
        "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS alert_destination TEXT",
        "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS discord_webhook TEXT",
        """DO $mig$ BEGIN
             IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'bot_settings_alert_destination_check'
                            AND conrelid = to_regclass('bot_settings')) THEN
               ALTER TABLE bot_settings ADD CONSTRAINT bot_settings_alert_destination_check
                 CHECK (alert_destination IN ('slack', 'discord', 'webhook'));
             END IF;
           END $mig$""",
        # bots that already had a Slack webhook keep getting alerts there
        "UPDATE bot_settings SET alert_destination = 'slack' WHERE slack_webhook IS NOT NULL AND alert_destination IS NULL",
    ]),
    (11, "phase 24: plain webhook destination (URL and per-bot signing secret, both stored encrypted)", [
        "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS alert_webhook TEXT",
        "ALTER TABLE bot_settings ADD COLUMN IF NOT EXISTS alert_webhook_secret TEXT",
    ]),
    (12, "phase 25: agent runs (one row per run, its steps as compact JSON), same row rules as phase 18", [
        """CREATE TABLE IF NOT EXISTS agent_runs (
               id             BIGSERIAL   PRIMARY KEY,
               company_id     INTEGER     NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
               output_id      INTEGER     REFERENCES outputs(id) ON DELETE SET NULL,  -- the run's final answer
               request_id     TEXT        NOT NULL,
               created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
               status         TEXT        NOT NULL DEFAULT 'ok',
               prompt_version TEXT,
               model_version  TEXT,
               tools_version  TEXT,
               model_calls    SMALLINT    NOT NULL DEFAULT 0,
               steps_count    SMALLINT    NOT NULL DEFAULT 0,
               failed_steps   SMALLINT    NOT NULL DEFAULT 0,
               max_repeat     SMALLINT    NOT NULL DEFAULT 0,      -- most calls of one tool with the same arguments
               duration_ms    INTEGER,
               steps          JSONB       NOT NULL DEFAULT '[]',   -- [[tool, ok, ms, source, args_hash], ...]
               UNIQUE (company_id, request_id)
           )""",
        "CREATE INDEX IF NOT EXISTS agent_runs_company_time_idx ON agent_runs (company_id, created_at DESC)",
        "ALTER TABLE agent_runs ENABLE ROW LEVEL SECURITY",
        """DO $mig$
           DECLARE s text := current_schema(); r text;
           BEGIN
             FOREACH r IN ARRAY ARRAY['anon', 'authenticated'] LOOP
               IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
                 EXECUTE format('REVOKE ALL ON %I.agent_runs FROM %I', s, r);
                 EXECUTE format('REVOKE ALL ON SEQUENCE %I.agent_runs_id_seq FROM %I', s, r);
               END IF;
             END LOOP;
             IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'shiftlens_app') THEN
               EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.agent_runs TO shiftlens_app', s);
               EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE %I.agent_runs_id_seq TO shiftlens_app', s);
               EXECUTE format('DROP POLICY IF EXISTS shiftlens_app_rows ON %I.agent_runs', s);
               EXECUTE format('CREATE POLICY shiftlens_app_rows ON %I.agent_runs FOR ALL TO shiftlens_app '
                              'USING (company_id IN (SELECT id FROM %I.companies)) '
                              'WITH CHECK (company_id IN (SELECT id FROM %I.companies))', s, s, s);
             END IF;
           END $mig$""",
    ]),
    # Reversible: scripts/migration_13_down.py drops both columns (back up first).
    (13, "phase 44: release label (deployed commit or deploy id) and repository address per answer, context only", [
        "ALTER TABLE outputs ADD COLUMN IF NOT EXISTS release_label TEXT",
        "ALTER TABLE outputs ADD COLUMN IF NOT EXISTS repo_url TEXT",
    ]),
]


# ---------------------------------------------------------------------------
# Data functions. Each takes an open `conn` from connection() and does NOT
# commit or close it; the caller's `with connection()` block does that.
# ---------------------------------------------------------------------------

def hash_api_key(api_key):
    """SHA-256 hex of an API key. Keys are 128 random bits, so no salt is needed."""
    return hashlib.sha256(api_key.strip().encode("utf-8")).hexdigest()


def record_llm_usage(conn, model, kind, company_id=0, units=0, requests=0, tokens=0):
    """Add to today's (UTC) counters. `units` = questions or tries asked; `requests` /
    `tokens` = LLM calls and their total tokens (Groq `usage.total_tokens`). Groq's daily
    limits reset at 00:00 UTC, so the day is the UTC date."""
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO llm_usage (day, model, kind, company_id, units, requests, tokens)
        VALUES ((now() AT TIME ZONE 'utc')::date, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (day, model, kind, company_id) DO UPDATE SET
            units = llm_usage.units + EXCLUDED.units,
            requests = llm_usage.requests + EXCLUDED.requests,
            tokens = llm_usage.tokens + EXCLUDED.tokens""",
        (model, kind, int(company_id or 0), int(units), int(requests), int(tokens)))


def llm_usage_today(conn, model=None, kind=None, company_id=None):
    """Today's (UTC) totals, optionally filtered: {"units", "requests", "tokens"}."""
    where, args = ["day = (now() AT TIME ZONE 'utc')::date"], []
    for col, val in (("model", model), ("kind", kind), ("company_id", company_id)):
        if val is not None:
            where.append(f"{col} = %s"); args.append(val)
    cursor = conn.cursor()
    cursor.execute(f"""SELECT coalesce(sum(units), 0), coalesce(sum(requests), 0), coalesce(sum(tokens), 0)
                       FROM llm_usage WHERE {' AND '.join(where)}""", args)
    u, r, t = cursor.fetchone()
    return {"units": int(u), "requests": int(r), "tokens": int(t)}


def _webhook_context(company_id):
    return f"bot_settings.slack_webhook:{int(company_id)}"


def set_slack_webhook(conn, company_id, url):
    """A bot's own Slack webhook (None removes it), stored encrypted (secretbox; needs
    SHIFTLENS_DATA_KEY). Never returned by the API or logged. Since phase 24 this sets Slack as
    the bot's alert destination; removing it leaves another destination (Discord) alone."""
    if url:
        set_alert_destination(conn, company_id, "slack", url)
    elif get_alert_destination(conn, company_id)[0] in (None, "slack"):
        set_alert_destination(conn, company_id, None, None)


def get_slack_webhook(conn, company_id):
    cursor = conn.cursor()
    cursor.execute("SELECT slack_webhook FROM bot_settings WHERE company_id = %s", (int(company_id),))
    row = cursor.fetchone()
    if not row or not row[0]:
        return None
    import secretbox
    return secretbox.decrypt(row[0], _webhook_context(company_id))


# Phase 24: one alert destination per bot. Each URL is encrypted and bound to its column and bot.
ALERT_DESTINATIONS = ("slack", "discord", "webhook")
_ALERT_COLUMNS = {"slack": "slack_webhook", "discord": "discord_webhook", "webhook": "alert_webhook"}
_SECRET_COLUMN = "alert_webhook_secret"            # the plain webhook's signing secret (HMAC)


def _alert_context(destination, company_id):
    return f"bot_settings.{_ALERT_COLUMNS[destination]}:{int(company_id)}"


def set_alert_destination(conn, company_id, destination, url, secret=None):
    """Where this bot's alerts go: destination in ALERT_DESTINATIONS with its URL (and, for
    "webhook", its signing secret), or None to remove. Only the chosen destination's URL is kept;
    the others are cleared, so a bot never holds secrets it does not use."""
    import secretbox
    cid = int(company_id)
    values = {col: None for col in (*_ALERT_COLUMNS.values(), _SECRET_COLUMN)}
    if destination:
        if destination not in ALERT_DESTINATIONS or not url or (destination == "webhook") != bool(secret):
            raise ValueError("unknown destination, missing URL, or a webhook without its secret")
        values[_ALERT_COLUMNS[destination]] = secretbox.encrypt(url, _alert_context(destination, cid))
        if secret:
            values[_SECRET_COLUMN] = secretbox.encrypt(secret, f"bot_settings.{_SECRET_COLUMN}:{cid}")
    cols = list(values)
    cursor = conn.cursor()
    cursor.execute(f"""INSERT INTO bot_settings (company_id, alert_destination, {", ".join(cols)}, updated_at)
                       VALUES (%s, %s, {", ".join(["%s"] * len(cols))}, now())
                       ON CONFLICT (company_id) DO UPDATE SET alert_destination = EXCLUDED.alert_destination,
                       {", ".join(f"{c} = EXCLUDED.{c}" for c in cols)}, updated_at = now()""",
                   (cid, destination or None, *values.values()))


def get_alert_destination(conn, company_id):
    """(destination, url) of this bot's alerts, or (None, None). A row from before migration 10
    with only a Slack webhook counts as Slack."""
    cursor = conn.cursor()
    cursor.execute(f"""SELECT alert_destination, {", ".join(_ALERT_COLUMNS.values())}
                       FROM bot_settings WHERE company_id = %s""", (int(company_id),))
    row = cursor.fetchone()
    if not row:
        return None, None
    dest, stored = row[0], dict(zip(_ALERT_COLUMNS, row[1:]))
    if dest is None and stored["slack"]:
        dest = "slack"
    if dest not in _ALERT_COLUMNS or not stored.get(dest):
        return None, None
    import secretbox
    return dest, secretbox.decrypt(stored[dest], _alert_context(dest, company_id))


# ---- agent runs (phase 25) ---------------------------------------------------------------------
# One row per run; steps as compact arrays [tool, ok, ms, source, args_hash] (ok: true/false/null,
# source: "exact" from the developer's code, "guessed" by the SDK from a tool result's text).

def save_run(conn, company_id, output_id, run):
    """Store one run; returns its id, or None if this request_id is already stored."""
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO agent_runs (company_id, output_id, request_id, status, prompt_version, model_version,
                                tools_version, model_calls, steps_count, failed_steps, max_repeat, duration_ms, steps)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (company_id, request_id) DO NOTHING RETURNING id
    """, (int(company_id), output_id, run["request_id"], run["status"], run.get("prompt_version"),
          run.get("model_version"), run.get("tools_version"), run["model_calls"], run["steps_count"],
          run["failed_steps"], run["max_repeat"], run.get("duration_ms"), json.dumps(run["steps"])))
    row = cursor.fetchone()
    return row[0] if row else None


_RUN_COLS = """r.id, r.request_id, r.created_at, r.status, r.prompt_version, r.model_version, r.tools_version,
               r.model_calls, r.steps_count, r.failed_steps, r.max_repeat, r.duration_ms, r.steps"""


def _run(row, full=False):
    steps = row[12] or []
    out = {"id": row[0], "request_id": row[1], "created_at": row[2], "status": row[3], "prompt_version": row[4],
           "model_version": row[5], "tools_version": row[6], "model_calls": row[7], "steps_count": row[8],
           "failed_steps": row[9], "max_repeat": row[10], "duration_ms": row[11],
           "tools": list(dict.fromkeys(st[0] for st in steps))}
    if full:
        out["steps"] = [{"tool": st[0], "ok": st[1], "ms": st[2], "status_source": st[3], "args_hash": st[4]}
                        for st in steps]
    return out


def list_runs(conn, company_id, limit=50):
    """Newest first, each with the start of its question and whether its answer was flagged."""
    cursor = conn.cursor()
    cursor.execute(f"""SELECT {_RUN_COLS}, left(o.prompt, 200), o.is_anomaly
                       FROM agent_runs r LEFT JOIN outputs o ON o.id = r.output_id AND o.company_id = r.company_id
                       WHERE r.company_id = %s
                       ORDER BY r.created_at DESC, r.id DESC LIMIT %s""", (int(company_id), int(limit)))
    out = []
    for row in cursor.fetchall():
        run = _run(row)
        run.update({"question": row[13], "flagged": bool(row[14])})
        out.append(run)
    return out


def get_run(conn, company_id, run_id):
    """One run with its steps, question and final answer; None if not this bot's."""
    cursor = conn.cursor()
    cursor.execute(f"""SELECT {_RUN_COLS}, o.prompt, o.response, o.quality_flags, o.similarity, o.is_anomaly
                       FROM agent_runs r LEFT JOIN outputs o ON o.id = r.output_id AND o.company_id = r.company_id
                       WHERE r.company_id = %s AND r.id = %s""", (int(company_id), int(run_id)))
    row = cursor.fetchone()
    if not row:
        return None
    out = _run(row, full=True)
    out.update({"question": row[13], "answer": row[14], "quality_flags": list(row[15] or []),
                "distance": None if row[16] is None else round(1.0 - float(row[16]), 4),
                "flagged": bool(row[17])})
    return out


def run_rows(conn, company_id, limit, cutoff=None, before_id=None):
    """Runs for the run checks (sdk/shiftlens/engine/runwatch.py), newest first, same shape as the
    local store's run_rows: [{id, created_at, prompt_version, model_version, tools_version, steps}].
    Only runs created at or before `cutoff`, or stored before run `before_id` (by time, then id).
    Uses agent_runs_company_time_idx."""
    where, args = ["company_id = %s"], [int(company_id)]
    if cutoff is not None:
        where.append("created_at <= %s")
        args.append(cutoff)
    if before_id is not None:
        where.append("(created_at, id) < (SELECT created_at, id FROM agent_runs WHERE id = %s AND company_id = %s)")
        args += [int(before_id), int(company_id)]
    cursor = conn.cursor()
    cursor.execute(f"""SELECT id, created_at, prompt_version, model_version, tools_version, steps FROM agent_runs
                       WHERE {' AND '.join(where)} ORDER BY created_at DESC, id DESC LIMIT %s""", (*args, int(limit)))
    return [{"id": r[0], "created_at": r[1], "prompt_version": r[2], "model_version": r[3], "tools_version": r[4],
             "steps": r[5] or []} for r in cursor.fetchall()]


def count_runs(conn, company_id):
    cursor = conn.cursor()
    cursor.execute("SELECT count(*) FROM agent_runs WHERE company_id = %s", (int(company_id),))
    return cursor.fetchone()[0]


class AgentRunStore:
    """What runwatch.after_run reads, over one open connection. cache_key is fixed so the run
    watch's per-bot cache survives across requests (a new store object per request)."""
    cache_key = "postgres"

    def __init__(self, conn, clock=None):
        from datetime import datetime, timezone
        self.conn = conn
        self._now = clock or (lambda: datetime.now(timezone.utc))

    def run_rows(self, bot_id, limit, older_than_hours=None, before_id=None):
        from datetime import timedelta
        cutoff = None if older_than_hours is None else self._now() - timedelta(hours=float(older_than_hours))
        return run_rows(self.conn, bot_id, limit, cutoff=cutoff, before_id=before_id)

    def count_runs(self, bot_id):
        return count_runs(self.conn, bot_id)


def get_webhook_secret(conn, company_id):
    """The plain webhook's signing secret, or None."""
    cursor = conn.cursor()
    cursor.execute(f"SELECT {_SECRET_COLUMN} FROM bot_settings WHERE company_id = %s", (int(company_id),))
    row = cursor.fetchone()
    if not row or not row[0]:
        return None
    import secretbox
    return secretbox.decrypt(row[0], f"bot_settings.{_SECRET_COLUMN}:{int(company_id)}")


def rows_for_review(conn, ids):
    """The baseline answers to review: id, request id, prompt, response, flags, spot-check."""
    if not ids:
        return []
    cursor = conn.cursor()
    cursor.execute("""SELECT id, coalesce(request_id, 'out-' || id), prompt, response, coalesce(quality_flags, '{}'), spot_check
                      FROM outputs WHERE id = ANY(%s) ORDER BY "timestamp" """, (list(map(int, ids)),))
    return [{"id": r[0], "request_id": r[1], "prompt": r[2], "response": r[3], "quality_flags": list(r[4]), "spot_check": r[5]}
            for r in cursor.fetchall()]


def save_baseline_review(conn, company_id, body):
    cursor = conn.cursor()
    cursor.execute("""INSERT INTO baseline_reviews (company_id, body) VALUES (%s, %s)
                      ON CONFLICT (company_id) DO UPDATE SET body = EXCLUDED.body, created_at = now()""",
                   (int(company_id), json.dumps(body)))


def get_baseline_review(conn, company_id):
    cursor = conn.cursor()
    cursor.execute("SELECT created_at, body FROM baseline_reviews WHERE company_id = %s", (int(company_id),))
    row = cursor.fetchone()
    return None if not row else {"created_at": row[0], **row[1]}


def active_bots(conn, since):
    """Bots with live answers since `since`: [(id, name, learning_state)]."""
    cursor = conn.cursor()
    cursor.execute("""SELECT c.id, c.company_name, c.learning_state FROM companies c
                      WHERE EXISTS (SELECT 1 FROM outputs o WHERE o.company_id = c.id AND o.source = 'live'
                                    AND o."timestamp" >= %s) ORDER BY c.id""", (since,))
    return cursor.fetchall()


def digest_stats(conn, company_id, since, until):
    """Numbers for the daily digest over [since, until)."""
    import spotcheck
    cursor = conn.cursor()
    cursor.execute("""SELECT count(*), count(*) FILTER (WHERE is_anomaly = 1), count(*) FILTER (WHERE is_nonanswer),
                             coalesce(avg(length(response)), 0),
                             count(*) FILTER (WHERE spot_check IS NOT NULL),
                             count(*) FILTER (WHERE """ + spotcheck.PROBLEM_SQL + """),
                             count(*) FILTER (WHERE spot_check->>'verdict' = 'partly_supported')
                      FROM outputs WHERE company_id = %s AND source = 'live' AND "timestamp" >= %s AND "timestamp" < %s""",
                   (int(company_id), since, until))
    n, flagged, nonans, avg_len, checked, problems, partly = cursor.fetchone()
    cursor.execute("""SELECT f, count(*) FROM outputs, unnest(coalesce(quality_flags, '{}')) AS f
                      WHERE company_id = %s AND source = 'live' AND "timestamp" >= %s AND "timestamp" < %s GROUP BY f""",
                   (int(company_id), since, until))
    q = {f: int(c) for f, c in cursor.fetchall()}
    cursor.execute("""SELECT coalesce(request_id, 'out-' || id) FROM outputs
                      WHERE company_id = %s AND "timestamp" >= %s AND "timestamp" < %s
                      AND """ + spotcheck.PROBLEM_SQL + """ ORDER BY "timestamp" DESC LIMIT 3""",
                   (int(company_id), since, until))
    return {"answers": n, "flagged": flagged, "nonanswers": nonans, "avg_len": float(avg_len), "quality": q,
            "spot_checked": checked, "spot_problems": problems, "spot_partly": partly,
            "spot_examples": [r[0] for r in cursor.fetchall()]}


def incidents_between(conn, company_id, since, until):
    cursor = conn.cursor()
    cursor.execute("""SELECT i.id, (SELECT cause FROM investigations v WHERE v.incident_id = i.id ORDER BY v.id DESC LIMIT 1)
                      FROM incidents i WHERE i.company_id = %s AND i.opened_at >= %s AND i.opened_at < %s ORDER BY i.id""",
                   (int(company_id), since, until))
    return [{"id": r[0], "cause": r[1]} for r in cursor.fetchall()]


def save_digest(conn, company_id, day, body):
    """Store today's digest; False if one already exists (another instance or a restart sent it)."""
    cursor = conn.cursor()
    cursor.execute("""INSERT INTO digests (company_id, day, body) VALUES (%s, %s, %s)
                      ON CONFLICT (company_id, day) DO NOTHING RETURNING day""", (int(company_id), day, json.dumps(body)))
    return cursor.fetchone() is not None


def mark_digest_sent(conn, company_id, day):
    conn.cursor().execute("UPDATE digests SET slack_sent = true WHERE company_id = %s AND day = %s", (int(company_id), day))


def list_digests(conn, company_id, limit=7):
    cursor = conn.cursor()
    cursor.execute("""SELECT day, body, slack_sent FROM digests WHERE company_id = %s ORDER BY day DESC LIMIT %s""",
                   (int(company_id), int(limit)))
    return [{"day": r[0].isoformat(), **r[1], "slack_sent": r[2]} for r in cursor.fetchall()]


def save_spot_check(conn, output_id, result):
    """Store a spot-check verdict on its answer (never the context it was checked against)."""
    cursor = conn.cursor()
    cursor.execute("UPDATE outputs SET spot_check = %s WHERE id = %s", (json.dumps(result), int(output_id)))


def registrations_last_24h(conn):
    """(count, oldest created_at) of companies registered in the last 24 hours.
    Used for the 50-per-day registration cap; deleted companies no longer count."""
    cursor = conn.cursor()
    cursor.execute("""SELECT count(*), min(created_at) FROM companies
                      WHERE created_at > now() - interval '24 hours'""")
    return cursor.fetchone()


def empty_companies(conn, older_than_days=7):
    """Companies with no stored answers, registered more than older_than_days ago and not on
    anyone's account: [(id, company_name, created_at)]. Candidates for the daily cleanup.
    A bot someone added to their account is never removed by the cleanup (phase 18)."""
    cursor = conn.cursor()
    cursor.execute("""
        SELECT c.id, c.company_name, c.created_at FROM companies c
        WHERE c.created_at < now() - make_interval(days => %s)
          AND c.owner_id IS NULL
          AND NOT EXISTS (SELECT 1 FROM outputs o WHERE o.company_id = c.id)
        ORDER BY c.id""", (int(older_than_days),))
    return cursor.fetchall()


def register_company(conn, company_name):
    """
    Register a new company. The API key is returned once and only its hash and
    a 6-character prefix are stored, so it cannot be recovered later.
    """
    api_key = new_api_key()

    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO companies
        (company_name, api_key_hash, api_key_prefix, plan)
        VALUES (%s, %s, %s, %s)
        RETURNING id
    """, (company_name.strip(), hash_api_key(api_key), api_key[:6], "free"))

    row_id = cursor.fetchone()[0]

    return {
        "company_id": row_id,
        "api_key"   : api_key
    }


def get_company_by_api_key(conn, api_key):
    """
    Find the company for an API key (by its SHA-256). Used on every request.

    Fallback: a key stored in plain text (registered by an older server version
    during a deploy overlap) is matched once, then hashed and cleared.
    """
    if not api_key or not api_key.strip():
        return None

    key_hash = hash_api_key(api_key)
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, company_name, plan
        FROM companies
        WHERE api_key_hash = %s
    """, (key_hash,))
    row = cursor.fetchone()

    if row is None:
        cursor.execute("""
            UPDATE companies
            SET    api_key_hash = %s, api_key_prefix = left(api_key, 6), api_key = NULL
            WHERE  api_key = %s AND api_key_hash IS NULL
            RETURNING id, company_name, plan
        """, (key_hash, api_key.strip()))
        row = cursor.fetchone()

    if row is None:
        return None

    return {
        "id"          : row[0],
        "company_name": row[1],
        "plan"        : row[2]
    }


def delete_company(conn, company_id):
    """Delete a company and all its outputs and alerts. Returns row counts."""
    cursor = conn.cursor()
    counts = {}
    # lock the company first: a concurrent insert (history import, a live /ingest) waits on
    # this row and then fails on the foreign key, instead of slipping a row in between our
    # DELETE FROM outputs and DELETE FROM companies
    cursor.execute("SELECT id FROM companies WHERE id = %s FOR UPDATE", (int(company_id),))
    for table in ("investigations", "incidents", "alerts", "agent_runs", "outputs", "llm_usage",
                  "bot_settings", "digests", "baseline_reviews"):
        cursor.execute(f"DELETE FROM {table} WHERE company_id = %s", (int(company_id),))
        counts[table] = cursor.rowcount
    cursor.execute("DELETE FROM companies WHERE id = %s", (int(company_id),))
    counts["companies"] = cursor.rowcount   # munito_topics and weekly_reports go with it (ON DELETE CASCADE)
    return counts


# ---- accounts (phase 18) ---------------------------------------------------------------------
# Ownership: companies.owner_id is the Supabase Auth user id. The functions below that take a
# user id only touch that user's bots; the routes also run them under the user's scope
# (connection(scope=("user", id))), so the row-level rules apply as a second check.

def bots_for_user(conn, user_id):
    """[{id, name, state, key_prefix, key_active, created_at, open_incidents}] for this user."""
    cursor = conn.cursor()
    cursor.execute("""
        SELECT c.id, c.company_name, coalesce(c.learning_state, 'learning'), c.api_key_prefix,
               c.api_key_hash IS NOT NULL, c.created_at,
               (SELECT count(*) FROM incidents i WHERE i.company_id = c.id AND i.status <> 'resolved')
        FROM companies c WHERE c.owner_id = %s ORDER BY c.id""", (str(user_id),))
    keys = ("id", "name", "state", "key_prefix", "key_active", "created_at", "open_incidents")
    return [dict(zip(keys, r)) for r in cursor.fetchall()]


def owned_bot(conn, user_id, bot_id):
    """{id, company_name} if this user owns this bot, else None (same answer for a bot that does
    not exist and one that belongs to someone else)."""
    cursor = conn.cursor()
    cursor.execute("SELECT id, company_name FROM companies WHERE id = %s AND owner_id = %s",
                   (int(bot_id), str(user_id)))
    row = cursor.fetchone()
    return {"id": row[0], "company_name": row[1]} if row else None


def claim_bot(conn, user_id, api_key):
    """Give the bot behind `api_key` to this user, if it has no owner yet.
    Returns ("claimed" | "already_yours" | "not_found", bot or None). A key of a bot that belongs
    to someone else answers "not_found" too, so a key cannot be used to learn who owns what.
    Runs as the connecting role: the user cannot see an unowned bot under their own scope."""
    if not api_key or not api_key.strip():
        return "not_found", None
    cursor = conn.cursor()
    cursor.execute("SELECT id, company_name, owner_id FROM companies WHERE api_key_hash = %s FOR UPDATE",
                   (hash_api_key(api_key),))
    row = cursor.fetchone()
    if not row:
        return "not_found", None
    bot = {"id": row[0], "company_name": row[1]}
    if row[2] is not None:
        return ("already_yours", bot) if str(row[2]) == str(user_id) else ("not_found", None)
    cursor.execute("UPDATE companies SET owner_id = %s WHERE id = %s AND owner_id IS NULL", (str(user_id), row[0]))
    return "claimed", bot


def set_bot_key(conn, bot_id, api_key):
    """Replace a bot's key hash (rotate), or remove it with api_key=None (revoke: the SDK's key
    stops working at once; the bot and its data stay, reachable from the owner's account)."""
    cursor = conn.cursor()
    cursor.execute("UPDATE companies SET api_key_hash = %s, api_key_prefix = %s WHERE id = %s",
                   (hash_api_key(api_key) if api_key else None, api_key[:6] if api_key else None, int(bot_id)))
    return cursor.rowcount


def new_api_key():
    return "sk-" + secrets.token_hex(16)


def add_account_event(conn, user_id, action, company_id=None, detail=None):
    """One line of the user's own activity log (sign-in, claim, key rotated or revoked, deletion).
    No answer text, no keys, no webhooks: only the action, the bot id and small counts."""
    cursor = conn.cursor()
    cursor.execute("INSERT INTO account_events (user_id, company_id, action, detail) VALUES (%s, %s, %s, %s)",
                   (str(user_id), None if company_id is None else int(company_id), action,
                    None if detail is None else json.dumps(detail)))


def add_account_event_once(conn, user_id, action, within_s, detail=None):
    """Like add_account_event, but skipped when the same user already has this action in the last
    `within_s` seconds (a page that calls twice logs one line). The advisory lock (this transaction
    only) makes two calls at the same moment wait for each other. Returns True if a line was added."""
    cursor = conn.cursor()
    cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"account_event:{user_id}:{action}",))
    cursor.execute("""INSERT INTO account_events (user_id, action, detail)
                      SELECT %s, %s, %s
                      WHERE NOT EXISTS (SELECT 1 FROM account_events WHERE user_id = %s AND action = %s
                                        AND created_at > now() - make_interval(secs => %s))""",
                   (str(user_id), action, None if detail is None else json.dumps(detail),
                    str(user_id), action, float(within_s)))
    return cursor.rowcount == 1


def list_account_events(conn, user_id, limit=100):
    cursor = conn.cursor()
    cursor.execute("""SELECT action, company_id, detail, created_at FROM account_events
                      WHERE user_id = %s ORDER BY id DESC LIMIT %s""", (str(user_id), int(limit)))
    return [{"action": r[0], "bot_id": r[1], "detail": r[2], "at": r[3]} for r in cursor.fetchall()]


def _vec(v):
    """numpy vector -> list of Python floats for a REAL[] column (None stays None)."""
    return None if v is None else [float(x) for x in v]


def save_output(conn, company_id, prompt, response,
                quality_score, is_anomaly, similarity=None,
                prompt_embedding=None, response_embedding=None, meta=None):
    """
    Save one monitored AI output. The timestamp is set by the database (UTC).
    `meta`: optional request_id, prompt_version, model_version, status,
    latency_ms, session_hash. Returns the new id, or None if this company
    already has a row with the same request_id (a client retry).
    """
    meta = meta or {}
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO outputs
        (company_id, prompt, response, quality_score,
         is_anomaly, similarity,
         prompt_embedding, response_embedding,
         request_id, prompt_version, model_version, status, latency_ms, session_hash, is_nonanswer,
         qa_relevance, quality_flags, source, "timestamp", release_label, repo_url)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, coalesce(%s, now()), %s, %s)
        ON CONFLICT (company_id, request_id) WHERE request_id IS NOT NULL DO NOTHING
        RETURNING id
    """, (
        int(company_id),
        str(prompt),
        str(response),
        float(quality_score) if quality_score is not None else None,
        int(is_anomaly),
        float(similarity) if similarity is not None else None,
        _vec(prompt_embedding),
        _vec(response_embedding),
        meta.get("request_id"),
        meta.get("prompt_version"),
        meta.get("model_version"),
        meta.get("status"),
        meta.get("latency_ms"),
        meta.get("session_hash"),
        meta.get("is_nonanswer"),
        meta.get("qa_relevance"),
        meta.get("quality_flags"),
        meta.get("source") or "live",
        meta.get("timestamp"),        # history import only; live answers get the database's now()
        meta.get("release"),
        meta.get("repo_url"),
    ))

    row = cursor.fetchone()
    return row[0] if row else None


def output_exists(conn, company_id, request_id):
    """True if this company already stored a row with this request_id."""
    if not request_id:
        return False
    cursor = conn.cursor()
    cursor.execute(
        "SELECT 1 FROM outputs WHERE company_id = %s AND request_id = %s",
        (int(company_id), request_id),
    )
    return cursor.fetchone() is not None


def get_rows_missing_embeddings(conn, limit=200, company_id=None):
    """(id, prompt, response) of rows that have no stored embeddings yet."""
    cursor = conn.cursor()
    sql = """
        SELECT id, prompt, response FROM outputs
        WHERE  (prompt_embedding IS NULL OR response_embedding IS NULL)
        AND    btrim(coalesce(response, '')) <> '' AND lower(coalesce(status, '')) NOT IN ('error', 'timeout', 'failed', 'failure')      -- failed calls and empty answers are never embedded
    """
    args = []
    if company_id is not None:
        sql += " AND company_id = %s"
        args.append(int(company_id))
    sql += " ORDER BY id LIMIT %s"
    args.append(int(limit))
    cursor.execute(sql, args)
    return cursor.fetchall()


def set_embeddings(conn, rows):
    """rows: iterable of (output_id, prompt_vector, response_vector)."""
    cursor = conn.cursor()
    for output_id, pv, rv in rows:
        cursor.execute(
            "UPDATE outputs SET prompt_embedding = %s, response_embedding = %s WHERE id = %s",
            (_vec(pv), _vec(rv), int(output_id)),
        )


def save_alert(conn, company_id, alert_type, message):
    """Save a fired alert (timestamp set by the database, UTC). Returns its id."""
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO alerts
        (company_id, alert_type, message)
        VALUES (%s, %s, %s)
        RETURNING id
    """, (int(company_id), str(alert_type), str(message)))
    return cursor.fetchone()[0]


def get_baseline_outputs(conn, company_id, limit=500):
    """Company's good outputs for the baseline: list of (id, response, response_embedding).

    response_embedding is a list of floats, or None for rows not yet backfilled.
    """
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, response, response_embedding
        FROM outputs
        WHERE company_id    = %s
        AND   is_anomaly    = 0
        AND   (quality_score IS NULL OR quality_score > 6.0)
        AND   btrim(coalesce(response, '')) <> '' AND lower(coalesce(status, '')) NOT IN ('error', 'timeout', 'failed', 'failure')
        ORDER BY timestamp ASC
        LIMIT %s
    """, (int(company_id), int(limit)))

    return cursor.fetchall()


def get_output_count(conn, company_id):
    """Get total number of outputs for a company."""
    cursor = conn.cursor()
    cursor.execute(
        "SELECT COUNT(*) FROM outputs WHERE company_id = %s",
        (int(company_id),)
    )
    return cursor.fetchone()[0]


def get_good_output_count(conn, company_id):
    """Get count of good quality outputs for warmup check."""
    cursor = conn.cursor()
    cursor.execute("""
        SELECT COUNT(*)
        FROM outputs
        WHERE company_id    = %s
        AND   is_anomaly    = 0
        AND   (quality_score IS NULL OR quality_score > 6.0)
    """, (int(company_id),))
    return cursor.fetchone()[0]


def get_company_outputs(conn, company_id, limit=100):
    """Get recent outputs for a company."""
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, prompt, response, quality_score,
               is_anomaly, similarity, timestamp
        FROM outputs
        WHERE company_id = %s
        ORDER BY timestamp DESC
        LIMIT %s
    """, (int(company_id), int(limit)))

    return cursor.fetchall()


def get_company_alerts(conn, company_id, limit=50):
    """Get recent alerts for a company."""
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, alert_type, message, timestamp
        FROM alerts
        WHERE company_id = %s
        ORDER BY timestamp DESC
        LIMIT %s
    """, (int(company_id), int(limit)))

    return cursor.fetchall()


def get_recent_scores(conn, company_id, limit=50):
    """Get recent quality scores oldest first."""
    cursor = conn.cursor()
    cursor.execute("""
        SELECT quality_score
        FROM outputs
        WHERE company_id = %s
        AND   quality_score IS NOT NULL
        ORDER BY timestamp DESC
        LIMIT %s
    """, (int(company_id), int(limit)))

    scores = [float(row[0]) for row in cursor.fetchall()]
    scores.reverse()
    return scores


def get_company_stats(conn, company_id):
    """Get summary statistics for a company."""
    cursor = conn.cursor()

    cursor.execute(
        "SELECT COUNT(*) FROM outputs WHERE company_id = %s",
        (int(company_id),)
    )
    total = cursor.fetchone()[0]

    cursor.execute(
        "SELECT COUNT(*) FROM outputs WHERE company_id = %s AND is_anomaly = 1",
        (int(company_id),)
    )
    anomalies = cursor.fetchone()[0]

    cursor.execute(
        "SELECT AVG(quality_score) FROM outputs WHERE company_id = %s",
        (int(company_id),)
    )
    avg_raw   = cursor.fetchone()[0]
    avg_score = round(float(avg_raw), 2) if avg_raw is not None else 0.0

    cursor.execute(
        "SELECT COUNT(*) FROM alerts WHERE company_id = %s",
        (int(company_id),)
    )
    alert_count = cursor.fetchone()[0]

    cursor.execute("""
        SELECT COUNT(*) FROM outputs
        WHERE company_id = %s
        AND is_anomaly = 0
        AND (quality_score IS NULL OR quality_score > 6.0)
    """, (int(company_id),))
    good_count = cursor.fetchone()[0]

    return {
        "total_outputs"  : total,
        "total_anomalies": anomalies,
        "avg_score"      : avg_score,
        "total_alerts"   : alert_count,
        "good_outputs"   : good_count
    }


def get_all_companies(conn):
    """Get all registered companies."""
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, company_name, created_at, plan
        FROM companies
        ORDER BY created_at DESC
    """)
    return cursor.fetchall()


# ---------------------------------------------------------------------------
# Investigations (M9)
# ---------------------------------------------------------------------------

INVESTIGATION_LOCK_ID = 727275   # serialises slot claims across threads/instances


def count_recent_flagged(conn, company_id, minutes=30):
    """Flagged outputs for this company in the last `minutes`."""
    cursor = conn.cursor()
    cursor.execute("""
        SELECT count(*) FROM outputs
        WHERE company_id = %s AND is_anomaly = 1
        AND   "timestamp" > now() - make_interval(mins => %s)
    """, (int(company_id), int(minutes)))
    return cursor.fetchone()[0]


def claim_investigation_slot(conn, company_id, per_company_minutes=30, daily_cap=20):
    """
    Insert a 'running' investigation if the caps allow it, else return
    (None, reason). Caps: one per company per `per_company_minutes`, and
    `daily_cap` in total over the last 24 h, so false alarms cannot use up
    the Groq free tier. Runs under an advisory lock so two threads or two
    instances cannot both claim.
    """
    cursor = conn.cursor()
    cursor.execute("SELECT pg_advisory_xact_lock(%s)", (INVESTIGATION_LOCK_ID,))
    cursor.execute("""
        SELECT count(*) FROM investigations
        WHERE company_id = %s AND created_at > now() - make_interval(mins => %s)
    """, (int(company_id), int(per_company_minutes)))
    if cursor.fetchone()[0] > 0:
        return None, f"company already investigated in the last {per_company_minutes} min"
    cursor.execute("SELECT count(*) FROM investigations WHERE created_at > now() - interval '24 hours'")
    if cursor.fetchone()[0] >= daily_cap:
        return None, f"daily cap of {daily_cap} investigations reached"
    cursor.execute(
        "INSERT INTO investigations (company_id, status) VALUES (%s, 'running') RETURNING id",
        (int(company_id),),
    )
    return cursor.fetchone()[0], None


def finish_investigation(conn, investigation_id, status, report=None, incident_start=None,
                         cause=None, confidence=None, written_by=None, fallback_reason=None,
                         slack_sent=False):
    import json as _json
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE investigations
        SET status = %s, finished_at = now(), report = %s, incident_start = %s, cause = %s,
            confidence = %s, written_by = %s, fallback_reason = %s, slack_sent = %s
        WHERE id = %s
    """, (status, _json.dumps(report) if report is not None else None, incident_start, cause,
          confidence, written_by, fallback_reason, bool(slack_sent), int(investigation_id)))


def change_point(rows):
    """Moved word for word to shiftlens.engine.notes (phase 33, L3b): local notes use it too.
    Imported when called (phase 40), so this module loads without numpy: keepalive-db.yml installs
    psycopg2 and python-dotenv only."""
    from shiftlens.engine.notes import change_point as engine_change_point
    return engine_change_point(rows)


_WINDOW_COLS = """id, request_id, "timestamp", prompt, response, is_anomaly, similarity, status,
                  prompt_version, model_version, latency_ms, prompt_embedding, response_embedding,
                  release_label, repo_url"""


def _window_rows(cursor):
    keys = ["id", "request_id", "ts", "prompt", "response", "is_anomaly", "similarity", "status",
            "prompt_version", "model_version", "latency_ms", "prompt_embedding", "response_embedding",
            "release_label", "repo_url"]
    return [dict(zip(keys, r)) for r in cursor.fetchall()]


def fetch_window(conn, company_id, lookback_minutes=30, baseline_limit=300, incident_limit=300, start=None,
                 signal_since=None):
    """
    Data for an investigation. incident_start = first flagged row in the last
    `lookback_minutes`. Returns (incident_start, baseline_rows, incident_rows):
    baseline = up to `baseline_limit` rows before incident_start, incident =
    rows from incident_start on. Each row is a dict (see _window_rows).
    """
    cursor = conn.cursor()
    if start is None and signal_since is not None:
        # M8 incident: start where behaviour changed, not at a stray flag. Change
        # point = the affected answer (flagged, non-answer, or with a day-1 quality flag, M14)
        # that maximises (affected rate from it on) - (affected rate before it).
        cursor.execute("""
            SELECT "timestamp", (is_anomaly = 1 OR coalesce(is_nonanswer, false)
                                 OR cardinality(coalesce(quality_flags, '{}')) > 0) FROM outputs
            WHERE company_id = %s AND "timestamp" >= %s ORDER BY "timestamp"
        """, (int(company_id), signal_since))
        start = change_point(cursor.fetchall())
    if start is None:   # explicit start: a version regression (first row on the new version)
        cursor.execute("""
            SELECT min("timestamp") FROM outputs
            WHERE company_id = %s AND (is_anomaly = 1 OR cardinality(coalesce(quality_flags, '{}')) > 0)
            AND   "timestamp" > now() - make_interval(mins => %s)
        """, (int(company_id), int(lookback_minutes)))
        start = cursor.fetchone()[0]
    if start is None:
        return None, [], []
    cursor.execute(f"""
        SELECT {_WINDOW_COLS} FROM outputs
        WHERE company_id = %s AND "timestamp" < %s
        ORDER BY "timestamp" DESC LIMIT %s
    """, (int(company_id), start, int(baseline_limit)))
    baseline = list(reversed(_window_rows(cursor)))
    cursor.execute(f"""
        SELECT {_WINDOW_COLS} FROM outputs
        WHERE company_id = %s AND "timestamp" >= %s
        ORDER BY "timestamp" ASC LIMIT %s
    """, (int(company_id), start, int(incident_limit)))
    return start, baseline, _window_rows(cursor)


def get_past_investigations(conn, company_id, days=30, exclude_id=None):
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, created_at, cause, confidence FROM investigations
        WHERE company_id = %s AND status = 'done' AND created_at > now() - make_interval(days => %s)
        AND   (%s IS NULL OR id <> %s)
        ORDER BY created_at DESC LIMIT 20
    """, (int(company_id), int(days), exclude_id, exclude_id))
    return [{"id": r[0], "created_at": r[1], "cause": r[2], "confidence": r[3]} for r in cursor.fetchall()]


VERSION_FIELDS = ("prompt_version", "model_version")   # whitelisted column names
# shown on the incident page; the release is context only (no version check runs on it)
TIMELINE_COLUMNS = (("prompt_version", "prompt_version"), ("model_version", "model_version"),
                    ("release", "release_label"))


def count_version_rows(conn, company_id, field, value):
    assert field in VERSION_FIELDS
    cursor = conn.cursor()
    cursor.execute(f"SELECT count(*) FROM outputs WHERE company_id = %s AND {field} = %s",
                   (int(company_id), value))
    return cursor.fetchone()[0]


def version_group(conn, company_id, field, value, group_limit=50, baseline_limit=300):
    """(first_seen, baseline_rows, group_rows) for a version value: baseline = rows
    before its first appearance that are not on it, group = its first rows."""
    assert field in VERSION_FIELDS
    cursor = conn.cursor()
    cursor.execute(f'SELECT min("timestamp") FROM outputs WHERE company_id = %s AND {field} = %s',
                   (int(company_id), value))
    first = cursor.fetchone()[0]
    if first is None:
        return None, [], []
    cursor.execute(f"""
        SELECT {_WINDOW_COLS} FROM outputs
        WHERE company_id = %s AND "timestamp" < %s AND {field} IS DISTINCT FROM %s
        ORDER BY "timestamp" DESC LIMIT %s
    """, (int(company_id), first, value, int(baseline_limit)))
    baseline = list(reversed(_window_rows(cursor)))
    cursor.execute(f"""
        SELECT {_WINDOW_COLS} FROM outputs
        WHERE company_id = %s AND {field} = %s
        ORDER BY "timestamp" ASC LIMIT %s
    """, (int(company_id), value, int(group_limit)))
    return first, baseline, _window_rows(cursor)


def version_alert_exists(conn, company_id, field, value):
    """Has a version_regression alert already been raised for this field/value?"""
    cursor = conn.cursor()
    cursor.execute("""SELECT 1 FROM alerts WHERE company_id = %s AND alert_type = 'version_regression'
                      AND strpos(message, %s) > 0 LIMIT 1""",
                   (int(company_id), f"[{field}={value}]"))
    return cursor.fetchone() is not None



# ---------------------------------------------------------------------------
# Learning state (M6)
# ---------------------------------------------------------------------------

def get_learning(conn, company_id):
    cursor = conn.cursor()
    cursor.execute("""SELECT learning_state, ready_at, anchor_ids, threshold, threshold_low, threshold_high
                      FROM companies WHERE id = %s""", (int(company_id),))
    r = cursor.fetchone()
    keys = ("state", "ready_at", "anchor_ids", "threshold", "threshold_low", "threshold_high")
    return dict(zip(keys, r)) if r else None


def save_learning(conn, company_id, state, threshold=None, low=None, high=None, anchor_ids=None):
    """Store the assessed state. ready_at and anchor_ids are written only on the
    first move to 'ready' (the frozen anchor never changes afterwards)."""
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE companies
        SET learning_state = %s, threshold = %s, threshold_low = %s, threshold_high = %s,
            state_checked_at = now(),
            ready_at   = CASE WHEN %s = 'ready' AND ready_at IS NULL THEN now() ELSE ready_at END,
            anchor_ids = CASE WHEN %s = 'ready' AND anchor_ids IS NULL THEN %s ELSE anchor_ids END
        WHERE id = %s
    """, (state, threshold, low, high, state, state, anchor_ids, int(company_id)))


def accepted_rows(conn, company_id, limit=500, older_than_hours=None):
    """Most recent accepted (not flagged) answers with vectors:
    (id, ts, vector, response, latency_ms)."""
    cursor = conn.cursor()
    sql = """SELECT id, "timestamp", response_embedding, response, latency_ms FROM outputs
             WHERE company_id = %s AND is_anomaly = 0 AND response_embedding IS NOT NULL
             AND btrim(coalesce(response, '')) <> '' AND lower(coalesce(status, '')) NOT IN ('error', 'timeout', 'failed', 'failure')"""            # phase 25: never failed calls or empty answers
    args = [int(company_id)]
    if older_than_hours is not None:
        sql += """ AND "timestamp" < now() - make_interval(hours => %s)"""
        args.append(int(older_than_hours))
    sql += """ ORDER BY "timestamp" DESC LIMIT %s"""
    args.append(int(limit))
    cursor.execute(sql, args)
    return cursor.fetchall()


def rows_by_ids(conn, ids):
    if not ids:
        return []
    cursor = conn.cursor()
    cursor.execute("""SELECT id, "timestamp", response_embedding, response, latency_ms FROM outputs
                      WHERE id = ANY(%s) AND response_embedding IS NOT NULL""", (list(ids),))
    return cursor.fetchall()


def incident_open(conn, company_id, hours=2):
    """Until M8 has real incidents: an investigation in the last `hours` counts as open."""
    cursor = conn.cursor()
    cursor.execute("""SELECT 1 FROM investigations WHERE company_id = %s
                      AND created_at > now() - make_interval(hours => %s) LIMIT 1""",
                   (int(company_id), int(hours)))
    return cursor.fetchone() is not None


# ---------------------------------------------------------------------------
# Incidents (M8)
# ---------------------------------------------------------------------------

_INC_COLS = ("id", "company_id", "status", "severity", "opened_at", "last_signal_at", "closed_at",
             "flapping", "reopen_count", "signal_count", "reasons", "slack_messages")


def _inc(row):
    return dict(zip(_INC_COLS, row)) if row else None


def current_incident(conn, company_id, flap_hours=2):
    """The company's open incident, or the latest one resolved within `flap_hours`
    (a new signal reopens it as flapping). None otherwise."""
    cursor = conn.cursor()
    cursor.execute(f"""SELECT {", ".join(_INC_COLS)} FROM incidents
                       WHERE company_id = %s AND (status = 'open'
                             OR closed_at > now() - make_interval(hours => %s))
                       ORDER BY opened_at DESC LIMIT 1""", (int(company_id), int(flap_hours)))
    return _inc(cursor.fetchone())


def save_incident(conn, company_id, inc):
    """Insert (id None) or update an incident dict; returns its id."""
    import json as _json
    cursor = conn.cursor()
    vals = (inc["status"], inc["severity"], inc["opened_at"], inc["last_signal_at"], inc["closed_at"],
            inc["flapping"], inc["reopen_count"], inc["signal_count"], _json.dumps(inc["reasons"]),
            inc["slack_messages"])
    if inc.get("id") is None:
        cursor.execute("""INSERT INTO incidents (status, severity, opened_at, last_signal_at, closed_at, flapping,
                          reopen_count, signal_count, reasons, slack_messages, company_id)
                          VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                       vals + (int(company_id),))
        return cursor.fetchone()[0]
    cursor.execute("""UPDATE incidents SET status=%s, severity=%s, opened_at=%s, last_signal_at=%s, closed_at=%s,
                      flapping=%s, reopen_count=%s, signal_count=%s, reasons=%s, slack_messages=%s
                      WHERE id=%s""", vals + (int(inc["id"]),))
    return inc["id"]


def bump_incident_slack(conn, incident_id):
    cursor = conn.cursor()
    cursor.execute("UPDATE incidents SET slack_messages = slack_messages + 1 WHERE id = %s RETURNING slack_messages",
                   (int(incident_id),))
    r = cursor.fetchone()
    return r[0] if r else None


def open_incidents(conn):
    cursor = conn.cursor()
    cursor.execute(f"SELECT {', '.join(_INC_COLS)} FROM incidents WHERE status = 'open'")
    return [_inc(r) for r in cursor.fetchall()]


def window_counts(conn, company_id, minutes=30, usual_days=7):
    """Counts over the last `minutes` for the incident rules, plus the company's
    usual flagged share over the previous `usual_days` days."""
    cursor = conn.cursor()
    cursor.execute("""
        SELECT count(*),
               count(*) FILTER (WHERE is_anomaly = 1),
               count(*) FILTER (WHERE is_nonanswer),
               count(*) FILTER (WHERE lower(coalesce(status, '')) IN ('error', 'timeout', 'failed', 'failure'))
        FROM outputs WHERE company_id = %s AND "timestamp" > now() - make_interval(mins => %s)
    """, (int(company_id), int(minutes)))
    n, flagged, nonanswers, hard = cursor.fetchone()
    cursor.execute("""SELECT coalesce(quality_flags, '{}') FROM outputs
                      WHERE company_id = %s AND "timestamp" > now() - make_interval(mins => %s) AND source = 'live'""",
                   (int(company_id), int(minutes)))
    quality_window = [list(r[0]) for r in cursor.fetchall()]
    cursor.execute("""
        SELECT avg(is_anomaly)::float FROM outputs
        WHERE company_id = %s AND "timestamp" > now() - make_interval(days => %s)
        AND   "timestamp" <= now() - make_interval(mins => %s)
    """, (int(company_id), int(usual_days), int(minutes)))
    usual = cursor.fetchone()[0]
    return {"answers": n, "flagged": flagged, "nonanswers": nonanswers, "hard_failures": hard,
            "usual_flag_rate": float(usual) if usual is not None else 0.0, "quality_flags": quality_window}


def link_investigation(conn, investigation_id, incident_id, slack_sent):
    cursor = conn.cursor()
    cursor.execute("UPDATE investigations SET incident_id = %s, slack_sent = %s WHERE id = %s",
                   (int(incident_id), bool(slack_sent), int(investigation_id)))


def company_name_by_id(conn, company_id):
    cursor = conn.cursor()
    cursor.execute("SELECT company_name FROM companies WHERE id = %s", (int(company_id),))
    r = cursor.fetchone()
    return r[0] if r else f"company {company_id}"


# ---------------------------------------------------------------------------
# Read API for the UI (M8): every query is scoped to one company_id.
# ---------------------------------------------------------------------------

def list_incidents(conn, company_id, limit=50):
    cursor = conn.cursor()
    cursor.execute("""
        SELECT i.id, i.status, i.severity, i.opened_at, i.closed_at, i.flapping, i.reopen_count,
               i.reasons, v.cause, v.confidence
        FROM incidents i
        LEFT JOIN LATERAL (SELECT cause, confidence FROM investigations
                           WHERE incident_id = i.id ORDER BY id DESC LIMIT 1) v ON true
        WHERE i.company_id = %s ORDER BY i.opened_at DESC LIMIT %s
    """, (int(company_id), int(limit)))
    keys = ("id", "status", "severity", "opened_at", "closed_at", "flapping", "reopen_count",
            "reasons", "cause", "confidence")
    return [dict(zip(keys, r)) for r in cursor.fetchall()]


def get_incident(conn, company_id, incident_id):
    cursor = conn.cursor()
    cursor.execute(f"SELECT {', '.join(_INC_COLS)} FROM incidents WHERE id = %s AND company_id = %s",
                   (int(incident_id), int(company_id)))
    inc = _inc(cursor.fetchone())
    if not inc:
        return None
    cursor.execute("""SELECT id, cause, confidence, written_by, fallback_reason, report, created_at
                      FROM investigations WHERE incident_id = %s ORDER BY id DESC LIMIT 1""", (inc["id"],))
    r = cursor.fetchone()
    inc["investigation"] = None if not r else dict(zip(
        ("id", "cause", "confidence", "written_by", "fallback_reason", "report", "created_at"), r))
    return inc


def distance_series(conn, company_id, start, end, limit=600):
    """Per-answer points for a chart: time, distance to normal, flags, versions."""
    cursor = conn.cursor()
    cursor.execute("""
        SELECT "timestamp", request_id, id, similarity, is_anomaly, is_nonanswer, prompt_version, model_version,
               lower(coalesce(status, '')) IN ('error', 'timeout', 'failed', 'failure'), btrim(coalesce(response, '')) = '',
               release_label, repo_url
        FROM outputs WHERE company_id = %s AND "timestamp" BETWEEN %s AND %s
        ORDER BY "timestamp" LIMIT %s
    """, (int(company_id), start, end, int(limit)))
    return [{"t": r[0], "request_id": r[1] or f"out-{r[2]}",
             "distance": None if r[3] is None else round(1.0 - float(r[3]), 4),
             "flagged": bool(r[4]), "nonanswer": bool(r[5]), "prompt_version": r[6], "model_version": r[7],
             "error": bool(r[8]), "empty": bool(r[9]) and not r[8], "release": r[10], "repo_url": r[11]}
            for r in cursor.fetchall()]


def version_timeline(conn, company_id, days=30):
    """First and last appearance of every prompt_version / model_version / release value (the
    release is shown as context only: no check runs on it)."""
    cursor = conn.cursor()
    out = []
    for field, column in TIMELINE_COLUMNS:
        cursor.execute(f"""
            SELECT {column}, min("timestamp"), max("timestamp"), count(*) FROM outputs
            WHERE company_id = %s AND {column} IS NOT NULL AND "timestamp" > now() - make_interval(days => %s)
            GROUP BY {column} ORDER BY min("timestamp")
        """, (int(company_id), int(days)))
        out += [{"field": field, "value": r[0], "first_seen": r[1], "last_seen": r[2], "answers": r[3]}
                for r in cursor.fetchall()]
    return sorted(out, key=lambda x: x["first_seen"])


def bot_counts(conn, company_id):
    cursor = conn.cursor()
    cursor.execute("""
        SELECT count(*),
               count(*) FILTER (WHERE "timestamp" > now() - interval '24 hours'),
               count(*) FILTER (WHERE "timestamp" > now() - interval '24 hours' AND is_anomaly = 1),
               count(*) FILTER (WHERE "timestamp" > now() - interval '24 hours' AND is_nonanswer
                                AND lower(coalesce(status, '')) NOT IN ('error', 'timeout', 'failed', 'failure')),
               max("timestamp"),
               count(*) FILTER (WHERE "timestamp" > now() - interval '24 hours'
                                AND lower(coalesce(status, '')) IN ('error', 'timeout', 'failed', 'failure')),
               count(*) FILTER (WHERE "timestamp" > now() - interval '24 hours' AND btrim(coalesce(response, '')) = ''
                                AND lower(coalesce(status, '')) NOT IN ('error', 'timeout', 'failed', 'failure'))
        FROM outputs WHERE company_id = %s
    """, (int(company_id),))
    total, day, flagged, nonans, last, errors, empty = cursor.fetchone()
    cursor.execute("SELECT count(*) FROM incidents WHERE company_id = %s AND status = 'open'", (int(company_id),))
    open_n = cursor.fetchone()[0]
    return {"answers_total": total, "answers_24h": day, "flagged_24h": flagged, "nonanswers_24h": nonans,
            "flagged_rate_24h": round(flagged / day, 4) if day else None, "last_answer_at": last,
            "errors_24h": errors, "empty_24h": empty,
            "open_incidents": open_n}
