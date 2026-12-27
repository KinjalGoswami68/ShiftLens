"""
The server's storage for the engine pipeline (shiftlens.engine.pipeline): one open Postgres
connection, calling the existing database.py functions unchanged. Local mode has its own
SQLite store with the same methods (phase 28, L2).
"""
import database


class PgStore:
    def __init__(self, conn):
        self.conn = conn

    def output_exists(self, bot_id, request_id):
        return database.output_exists(self.conn, bot_id, request_id)

    def get_learning(self, bot_id):
        return database.get_learning(self.conn, bot_id)

    def save_learning(self, bot_id, state, threshold, low, high, anchor_ids=None):
        return database.save_learning(self.conn, bot_id, state, threshold, low, high, anchor_ids=anchor_ids)

    def accepted_rows(self, bot_id, limit, older_than_hours=None):
        return database.accepted_rows(self.conn, bot_id, limit=limit, older_than_hours=older_than_hours)

    def rows_by_ids(self, ids):
        return database.rows_by_ids(self.conn, ids)

    def incident_open(self, bot_id):
        return database.incident_open(self.conn, bot_id)

    def save_output(self, bot_id, **kw):
        return database.save_output(self.conn, company_id=bot_id, **kw)

    def save_alert(self, bot_id, alert_type, message):
        return database.save_alert(self.conn, company_id=bot_id, alert_type=alert_type, message=message)

    def count_version_rows(self, bot_id, field, value):
        return database.count_version_rows(self.conn, bot_id, field, value)

    def version_alert_exists(self, bot_id, field, value):
        return database.version_alert_exists(self.conn, bot_id, field, value)

    def version_group(self, bot_id, field, value):
        return database.version_group(self.conn, bot_id, field, value)

    def current_incident(self, bot_id, flap_hours):
        return database.current_incident(self.conn, bot_id, flap_hours=flap_hours)

    def save_incident(self, bot_id, inc):
        return database.save_incident(self.conn, bot_id, inc)

    def window_counts(self, bot_id):
        return database.window_counts(self.conn, bot_id)
