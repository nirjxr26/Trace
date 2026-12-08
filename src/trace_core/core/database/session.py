"""Database engine factory and session management."""

import uuid
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, urlsplit

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from trace_core.core.settings import settings

_SCHEMA_READY_KEY = "trace_schema_ready"


def _schema_head() -> int:
    from trace_core.core.database.migrations import MIGRATIONS

    return MIGRATIONS[-1][0] if MIGRATIONS else 0


def create_db_engine(database_url: str | None = None) -> Engine:
    """Create a configured SQLAlchemy engine."""
    url = database_url or settings.database_url

    connect_args: dict[str, Any] = {}
    engine_kwargs: dict[str, Any] = {
        "echo": settings.sql_echo,
    }

    if url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
        engine = create_engine(url, connect_args=connect_args, **engine_kwargs)

        # SQLite connection settings: WAL journaling, busy timeout, transaction
        # isolation, and foreign keys.
        @event.listens_for(engine, "connect")
        def set_sqlite_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
            dbapi_connection.isolation_level = "IMMEDIATE"
            cursor = dbapi_connection.cursor()
            if ":memory:" not in url:
                cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        return engine

    # PostgreSQL / other production DBs
    engine_kwargs["pool_pre_ping"] = True
    engine_kwargs["pool_size"] = settings.db_pool_size
    engine_kwargs["max_overflow"] = settings.db_max_overflow
    engine_kwargs["pool_recycle"] = settings.db_pool_recycle
    engine_kwargs["pool_timeout"] = settings.db_pool_timeout
    engine = create_engine(url, connect_args=connect_args, **engine_kwargs)

    @event.listens_for(engine, "connect")
    def set_postgres_timeout(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute(
                "SELECT set_config('statement_timeout', %s, false)", (str(settings.db_statement_timeout_ms),)
            )
        finally:
            cursor.close()

    return engine


class DatabaseSessionManager:
    """Manages database engine, schema creation, and sessions."""

    def __init__(self, database_url: str | None = None):
        self._url = database_url or settings.database_url
        self._engine: Engine | None = None
        self._session_factory: sessionmaker[Session] | None = None
        self._ready = False
        # Unique per manager instance: completion caches keyed by URL alone leak
        # across distinct same-URL databases (e.g. per-test :memory: DBs).
        self._instance_key = uuid.uuid4().hex[:12]
        self._identity = f"{sanitized_db_identity(self._url)}|{self._instance_key}"

    @property
    def url(self) -> str:
        return self._url

    @property
    def identity(self) -> str:
        """Credential-free URL plus the per-instance key. Safe as a cache key."""
        return self._identity

    @property
    def engine(self) -> Engine:
        if self._engine is None:
            self._engine = create_db_engine(self._url)
        return self._engine

    @property
    def session_factory(self) -> sessionmaker[Session]:
        if self._session_factory is None:
            self._session_factory = sessionmaker(
                bind=self.engine,
                autoflush=False,
                expire_on_commit=False,
            )
        return self._session_factory

    def check_connection(self) -> tuple[bool, str]:
        """Verify database connectivity. Returns (is_healthy, status_message)."""
        from sqlalchemy import text

        try:
            with self.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return True, "Database connection successful"
        except Exception as exc:
            import structlog

            structlog.get_logger().warning("Database connection failed", error=str(exc))
            return False, "Connection failed: database unreachable. Check service status or TRACE_DATABASE_URL."

    def init_schema(self) -> None:
        """Create database tables and apply pending migrations."""
        self._apply_schema()

    def _apply_schema(self) -> None:
        from trace_core.core.database.migrations import apply_migrations

        apply_migrations(self.engine)
        with self.engine.connect() as conn:
            conn.info[_SCHEMA_READY_KEY] = _schema_head()

    def ensure_ready(self) -> None:
        from trace_core.updates.errors import UpdateInProgressError
        from trace_core.updates.migration import is_owner, marker_state

        state, active = marker_state()
        if state == "unreadable":
            raise UpdateInProgressError(
                "could not read the update marker, so an unfinished update cannot be ruled out. "
                "It was left in place. Run `trace recovery` once nothing else is using this install."
            )
        if state == "corrupt":
            raise UpdateInProgressError("update marker is corrupt; run trace recovery before starting")
        if state == "active" and active is not None and not is_owner(str(active.get("transaction_id"))):
            raise UpdateInProgressError(
                "an update didn't finish on this computer. Run `trace recovery` to put things back. "
                "An update may have changed the database or the active release, so recovery will "
                "report what it can confirm rather than promise your records are untouched."
            )
        memory = ":memory:" in self._url
        # Readiness is per manager: the engine is fixed for this instance, and a shared
        # URL-keyed cache let a second manager skip migrations for a different database.
        # Correctness still relies on migrations._migration_lock serializing bootstraps.
        if not memory and self._ready:
            return
        db_path = sqlite_file_path(self._url)
        if db_path is not None:
            from trace_core.core.fs import ensure_dir

            ensure_dir(db_path.parent)
        head = _schema_head()
        with self.engine.connect() as conn:
            if conn.info.get(_SCHEMA_READY_KEY) == head:
                from trace_core.core.database.migrations import _reassert_audit_protection

                _reassert_audit_protection(self.engine)
                self._ready = True
                return
        self._apply_schema()
        self._ready = True

    @contextmanager
    def session(self) -> Generator[Session, None, None]:
        """Context-managed session providing transaction boundary."""
        self.ensure_ready()
        session = self.session_factory()
        try:
            yield session
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


def _split_safe(url: str) -> tuple[SplitResult, str]:
    """urlsplit plus a normalised host[:port]. Single source for URL display shaping.

    Both sanitizers below rebuild host:port from the parsed parts; that logic lived
    in each of them separately and had already drifted once.
    """
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.port:
        host += f":{parts.port}"
    return parts, host


def sanitized_db_identity(url: str) -> str:
    """Stable database identity without credentials. Safe for cache keys and logs."""
    try:
        parts, host = _split_safe(url)
        user = parts.username or ""
        return f"{parts.scheme}://{user}@{host}{parts.path or ''}"
    except Exception:
        return "unknown"


_CREDENTIAL_QUERY_KEYS = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "authtoken",
        "auth_token",
        "token",
        "secret",
        "sslpassword",
        "sslkey",
        "sslcert",
        "sslrootcert",
        "api_key",
        "apikey",
        "access_token",
        "private_key",
        "key",
    }
)


def _masked_query(query: str) -> str:
    from urllib.parse import parse_qsl, urlencode

    if not query:
        return query
    return urlencode(
        [(key, "*****" if key.lower() in _CREDENTIAL_QUERY_KEYS else value) for key, value in parse_qsl(query)],
        safe="*",
    )


def sanitized_db_url(url: str) -> str:
    """Full database URL with every credential masked. Single source for display.

    Every exit returns a masked URL. Returning `url` on any failure path put a plaintext
    password into `doctor` and the settings panel: once when there was no username (so the
    `_masked_query` call below was never reached), and once on any parse error. An
    unparseable URL is now replaced outright rather than echoed.
    """
    from urllib.parse import urlunsplit

    try:
        parts, hostport = _split_safe(url)
        if not parts.scheme:
            return "<unparseable database url>"
        if parts.username and parts.password:
            netloc = f"{parts.username}:*****@{hostport}"
        elif parts.username:
            netloc = f"*****@{hostport}"
        else:
            netloc = hostport
        if not netloc:
            # urlunsplit collapses the empty authority, turning sqlite:///trace.db into
            # sqlite:/trace.db. A hostless URL keeps its slashes.
            masked = _masked_query(parts.query)
            return f"{parts.scheme}://{parts.path}" + (f"?{masked}" if masked else "")
        return urlunsplit((parts.scheme, netloc, parts.path, _masked_query(parts.query), parts.fragment))
    except Exception:
        return "<unparseable database url>"


def sqlite_file_path(url: str) -> Path | None:
    """Filesystem path behind a file-backed SQLite URL; None otherwise.

    Parsed rather than string-split. Two copies of the split existed (the migration
    lock and restore_backup) and both were wrong for the `sqlite://host` two-slash
    form: the whole URL became the path, whose ':' is an illegal filename character on
    Windows, so the lock raised OSError before any migration ran and restore_backup
    raised a bare IndexError from a recovery path. The `+pysqlite` driver suffix, which
    the audit blamed here, was never actually a problem — it splits correctly.
    """
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ArgumentError

    if not url.startswith("sqlite"):
        return None
    try:
        database = make_url(url).database
    except ArgumentError:
        # Not a parseable SQLAlchemy URL, so not a file-backed SQLite database. A
        # recovery path must decide this, not raise ArgumentError at its caller.
        return None
    if not database or database == ":memory:":
        return None
    return Path(database)


def db_identity(manager: DatabaseSessionManager | None = None) -> str:
    """Short stable identity for cache keys. Never includes credentials.

    Binds the per-manager instance key alongside the URL so same-URL but
    distinct databases (per-test in-memory DBs) never share cache entries.
    """
    import hashlib

    try:
        identity = manager.identity if manager is not None else f"{sanitized_db_identity(settings.database_url)}|"
    except (AttributeError, TypeError):
        identity = "unknown"
    return hashlib.sha256(identity.encode()).hexdigest()[:16]


def get_db(ctx: Any | None) -> DatabaseSessionManager:  # type: ignore[no-untyped-def]
    """Single source for DB manager from shell context or global. Reusable.

    The fallback is read through the `service` module on every call rather than bound here.
    `service.db_manager` is the name everything rebinds - `conftest` and every test that
    points a CLI or shell surface at its own database - so reading this module's own copy
    returned the original instance and a shell handler given only a context talked to a
    second, empty database over the same `sqlite:///:memory:` URL. The REPL reported a
    tampered ledger as valid because it verified nothing.
    """
    try:
        mgr = getattr(getattr(ctx, "service", None), "session_manager", None)
        if mgr is not None:
            return mgr  # type: ignore[no-any-return]
    except AttributeError:
        pass
    from trace_core.core import service as core_service

    return core_service.db_manager


# Default global instance configured with application settings
db_manager = DatabaseSessionManager()
