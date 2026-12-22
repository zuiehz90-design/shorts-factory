"""SQLite connection management and SQL migration runner.

The application uses Python's standard ``sqlite3`` driver directly. Each unit
of work opens a short-lived connection with foreign keys enabled, WAL journaling
and a busy timeout so the API and future background workers can share one
local database file safely.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).resolve().with_name("migrations")
_MIGRATION_FILE_RE = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")


class MigrationError(RuntimeError):
    """Raised when a schema migration cannot be applied."""


@dataclass(frozen=True, slots=True)
class DatabaseStatus:
    connected: bool
    schema_version: int | None
    expected_schema_version: int
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.connected and self.schema_version == self.expected_schema_version


def _migration_files() -> list[tuple[int, Path]]:
    migrations: list[tuple[int, Path]] = []
    versions: set[int] = set()
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        match = _MIGRATION_FILE_RE.match(path.name)
        if not match:
            raise MigrationError(
                f"Invalid migration filename {path.name!r}; expected NNN_name.sql"
            )
        version = int(match.group(1))
        if version in versions:
            raise MigrationError(f"Duplicate migration version {version:03d}")
        versions.add(version)
        migrations.append((version, path))
    return migrations


def latest_migration_version() -> int:
    migrations = _migration_files()
    return migrations[-1][0] if migrations else 0


class Database:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=5.0, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            yield conn
        finally:
            conn.close()

    def migrate(self) -> int:
        """Apply all pending migrations atomically, one file at a time.

        Returns the latest applied schema version.
        """
        migrations = _migration_files()
        with self.connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                )
                """
            )
            applied = {
                int(row["version"])
                for row in conn.execute("SELECT version FROM schema_migrations")
            }

            for version, path in migrations:
                if version in applied:
                    continue
                sql = path.read_text(encoding="utf-8")
                safe_name = path.name.replace("'", "''")
                script = (
                    "BEGIN IMMEDIATE;\n"
                    f"{sql}\n"
                    "INSERT INTO schema_migrations (version, name, applied_at) "
                    f"VALUES ({version}, '{safe_name}', "
                    "strftime('%Y-%m-%dT%H:%M:%fZ', 'now'));\n"
                    "COMMIT;\n"
                )
                try:
                    conn.executescript(script)
                except sqlite3.Error as exc:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise MigrationError(f"Migration {path.name} failed: {exc}") from exc

            row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS version FROM schema_migrations"
            ).fetchone()
            return int(row["version"])

    def health(self) -> DatabaseStatus:
        expected = latest_migration_version()
        try:
            with self.connection() as conn:
                conn.execute("SELECT 1").fetchone()
                row = conn.execute(
                    "SELECT COALESCE(MAX(version), 0) AS version FROM schema_migrations"
                ).fetchone()
                return DatabaseStatus(
                    connected=True,
                    schema_version=int(row["version"]),
                    expected_schema_version=expected,
                )
        except sqlite3.Error as exc:
            return DatabaseStatus(
                connected=False,
                schema_version=None,
                expected_schema_version=expected,
                error=str(exc),
            )
