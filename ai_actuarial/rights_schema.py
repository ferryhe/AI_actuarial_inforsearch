"""Install the optional rights tables without changing either frozen runtime's core version."""

from hashlib import sha256
from pathlib import Path


def initialize(cursor, component):
    cursor.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(current_schema() || ':rights-schema',0))"
    )
    cursor.execute(
        "CREATE TABLE IF NOT EXISTS rights_schema_migrations (component TEXT PRIMARY KEY, "
        "version INTEGER NOT NULL, checksum TEXT NOT NULL)"
    )
    cursor.execute(
        "SELECT version,checksum FROM rights_schema_migrations WHERE component=%s", (component,)
    )
    applied = cursor.fetchone()
    payload = (Path(__file__).with_name("rights_migrations") / f"{component}_0001.sql").read_bytes()
    checksum = sha256(payload).hexdigest()
    if applied:
        if tuple(applied) != (1, checksum):
            raise RuntimeError("rights schema does not match this release")
        return
    cursor.execute(payload.decode())
    cursor.execute("INSERT INTO rights_schema_migrations VALUES(%s,1,%s)", (component, checksum))
