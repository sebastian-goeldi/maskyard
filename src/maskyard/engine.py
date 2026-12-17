"""Database engine and schema setup."""

from collections import defaultdict
from collections.abc import Generator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from sqlite3 import Connection as SQLiteConnection
from threading import Event, Lock, get_ident
from warnings import warn

from sqlalchemy import MetaData, event, func, inspect, literal, select, union_all
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session as SASession
from sqlalchemy.orm import SessionTransaction, object_session
from sqlalchemy.pool import SingletonThreadPool, StaticPool
from sqlalchemy.sql.selectable import CTE
from sqlmodel import Session, SQLModel, col, create_engine

from . import models  # noqa: F401
from .config import settings
from .models.config import CURRENT_SCHEMA_VERSION


def _placement_edges() -> CTE:
    from .models.instance import Instance, VirtualInstance

    return union_all(
        select(
            col(Instance.parent_cell_id).label("parent_id"),
            literal(False).label("parent_virtual"),
            col(Instance.cell_id).label("target_id"),
            literal(False).label("target_virtual"),
        ),
        select(
            func.coalesce(
                VirtualInstance.parent_cell_id, VirtualInstance.parent_virtual_cell_id
            ),
            col(VirtualInstance.parent_virtual_cell_id).is_not(None),
            func.coalesce(VirtualInstance.cell_id, VirtualInstance.virtual_cell_id),
            col(VirtualInstance.virtual_cell_id).is_not(None),
        ),
    ).cte("placements")


def _committed_ancestors(
    connection: Connection,
    regular_ids: set[int],
    virtual_ids: set[int],
) -> list[tuple[int, bool]]:
    from .models.cell import Cell, VirtualCell

    edges = _placement_edges()
    roots = union_all(
        select(col(Cell.id).label("id"), literal(False).label("virtual")).where(
            col(Cell.id).in_(regular_ids)
        ),
        select(col(VirtualCell.id).label("id"), literal(True).label("virtual")).where(
            col(VirtualCell.id).in_(virtual_ids)
        ),
    ).subquery()
    ancestors = select(roots.c.id, roots.c.virtual).cte("ancestors", recursive=True)
    ancestors = ancestors.union(
        select(edges.c.parent_id, edges.c.parent_virtual)
        .join(
            ancestors,
            (edges.c.target_id == ancestors.c.id)
            & (edges.c.target_virtual == ancestors.c.virtual),
        )
        .where(edges.c.parent_id.is_not(None))
    )
    return [(key, virtual) for key, virtual in connection.execute(select(ancestors))]


def _shares_sqlite_connection(engine: Engine) -> bool:
    return engine.dialect.name == "sqlite" and isinstance(
        engine.pool, (SingletonThreadPool, StaticPool)
    )


@event.listens_for(SASession, "after_begin")
def _snapshot_shared_sqlite(
    session: SASession,
    transaction: SessionTransaction,
    connection: Connection,
) -> None:
    """Capture the committed graph before a shared SQLite connection starts writing."""
    if (
        transaction.parent is not None
        or not _shares_sqlite_connection(connection.engine)
        or not inspect(connection).has_table("virtualinstance")
    ):
        return
    edges = _placement_edges()
    parents: dict[tuple[int, bool], list[tuple[int, bool]]] = defaultdict(list)
    for parent, parent_virtual, target, target_virtual in connection.execute(
        select(edges)
    ):
        if parent is not None and target is not None:
            parents[target, target_virtual].append((parent, parent_virtual))
    session.info["committed_placement_parents"] = parents


def _snapshot_ancestors(
    session: SASession,
    regular_ids: set[int],
    virtual_ids: set[int],
) -> set[tuple[int, bool]]:
    parents = session.info["committed_placement_parents"]
    visited: set[tuple[int, bool]] = set()
    pending = [(key, False) for key in regular_ids] + [
        (key, True) for key in virtual_ids
    ]
    while pending:
        cell = pending.pop()
        if cell not in visited:
            visited.add(cell)
            pending.extend(parents.get(cell, ()))
    return visited


@event.listens_for(SASession, "before_flush", named=True)
def _validate_virtual_arrays(session: SASession, **_event: object) -> None:
    from .models.instance import VirtualInstance

    for obj in session.new | session.dirty:
        if isinstance(obj, VirtualInstance):
            obj.array_vectors()


@event.listens_for(SASession, "before_flush", named=True)
def _cascade_cell_deletes(session: SASession, **_event: object) -> None:
    """Invalidate parents reached through committed placement rows."""
    if not session.deleted:
        return

    from .models.cell import Cell, VirtualCell

    regular_ids = {
        obj.id
        for obj in session.deleted
        if isinstance(obj, Cell) and obj.id is not None
    }
    virtual_ids = {
        obj.id
        for obj in session.deleted
        if isinstance(obj, VirtualCell) and obj.id is not None
    }
    if not regular_ids and not virtual_ids:
        return

    connection = session.connection()
    if _shares_sqlite_connection(connection.engine):
        ancestors = _snapshot_ancestors(session, regular_ids, virtual_ids)
    else:
        # Reserve the SQLite writer before reading so another writer cannot commit a
        # placement between the committed lookup and the deletion.
        driver = connection.connection.driver_connection
        if isinstance(driver, SQLiteConnection) and not driver.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        with connection.engine.connect() as committed:
            ancestors = _committed_ancestors(committed, regular_ids, virtual_ids)
    session.info["expire_cascaded_placements"] = True
    for cell_id, virtual in ancestors:
        if cell_id not in (virtual_ids if virtual else regular_ids):
            ancestor = session.get(VirtualCell if virtual else Cell, cell_id)
            if ancestor is not None:
                session.delete(ancestor)


@event.listens_for(SASession, "after_flush_postexec")
def _expire_cascaded_placements(session: SASession, _context: object) -> None:
    """Refresh loaded objects affected by database cascades on their next access."""
    if not session.info.pop("expire_cascaded_placements", False):
        return

    from .models.cell import Cell, VirtualCell
    from .models.instance import Instance, VirtualInstance

    for obj in list(session.identity_map.values()):
        if isinstance(obj, Cell):
            session.expire(obj, ["instances", "virtual_instances"])
        elif isinstance(obj, VirtualCell):
            session.expire(obj, ["instances"])
        elif isinstance(obj, (Instance, VirtualInstance)):
            session.expire(obj)


engine = create_engine(settings.database_url)
DEFAULT_DBU = 0.001
_schema_lock = Lock()
_registration_lock = Lock()
_session_lock = Lock()
_initialized = Event()
_engine_generation = 0
_cached_sessions: dict[int, set[Session]] = {}
_config_table = SQLModel.metadata.tables["databaseconfig"]
_initial_dbu: ContextVar[float] = ContextVar("initial_dbu", default=DEFAULT_DBU)


def create_db_and_tables(*, dbu: float = DEFAULT_DBU) -> None:
    """Initialize the layout cache for the requested database unit.

    Rebuild the cache if its schema or DBU is incompatible.

    Args:
        dbu: Size of one database unit in micrometers.

    Raises:
        ValueError: If the requested DBU is nonpositive.
    """
    if _initialized.is_set() and settings.dbu == dbu:
        return
    with _schema_lock:
        _initialized.clear()
    token = _initial_dbu.set(dbu)
    try:
        with engine.connect():
            pass
    finally:
        _initial_dbu.reset(token)


def _enable_sqlite_foreign_keys(dbapi_connection: object, _record: object) -> None:
    if isinstance(dbapi_connection, SQLiteConnection):
        autocommit = dbapi_connection.autocommit
        dbapi_connection.autocommit = True
        try:
            dbapi_connection.execute(f"PRAGMA busy_timeout = {settings.sqlite_busy_timeout_ms}")
            if settings.sqlite_wal:
                dbapi_connection.execute("PRAGMA journal_mode = WAL")
            dbapi_connection.execute("PRAGMA foreign_keys = ON")
        finally:
            dbapi_connection.autocommit = autocommit


def _register_engine(cache_engine: Engine) -> None:
    """Register schema initialization and disposal hooks once per engine."""
    with _registration_lock:
        if not event.contains(cache_engine, "engine_connect", _on_engine_connect):
            if cache_engine.dialect.name == "sqlite":
                event.listen(cache_engine, "connect", _enable_sqlite_foreign_keys)
            event.listen(cache_engine, "engine_connect", _on_engine_connect)
            event.listen(cache_engine, "engine_disposed", _on_engine_disposed)


def _on_engine_connect(connection: Connection) -> None:
    """Initialize and commit the schema on the first connection."""
    with _schema_lock:
        if _initialized.is_set():
            return
        _initialize_schema(connection, dbu=_initial_dbu.get())
        connection.commit()
        with suppress(AttributeError):
            del settings.dbu
        _initialized.set()


def _on_engine_disposed(_engine: Engine) -> None:
    """Invalidate cached DBU and sessions when the engine is disposed."""
    global _engine_generation  # noqa: PLW0603
    with _schema_lock:
        with suppress(AttributeError):
            del settings.dbu
        _initialized.clear()
        _engine_generation += 1
    with _session_lock:
        sessions = [session for group in _cached_sessions.values() for session in group]
        _cached_sessions.clear()
    for session in sessions:
        session.close()


def _stored_schema_version(connection: Connection, tables: set[str]) -> int | None:
    """Read the schema version if the configuration table and column exist."""
    if _config_table.name not in tables:
        return None
    columns = {
        column["name"] for column in inspect(connection).get_columns(_config_table.name)
    }
    if "schema_version" not in columns:
        return None
    return connection.scalar(
        select(_config_table.c.schema_version).where(_config_table.c.id == 1)
    )


def _virtual_schema_matches(connection: Connection) -> bool:
    """Check the virtual materialization columns and placement cascades."""
    inspector = inspect(connection)
    for name in ("cell", "instance", "cellport", "virtualcellport"):
        stored_columns = {column["name"] for column in inspector.get_columns(name)}
        if stored_columns != set(SQLModel.metadata.tables[name].columns.keys()):
            return False
    for name in ("virtualinstance", "instanceinfo", "virtualinstanceinfo"):
        expected = SQLModel.metadata.tables[name].foreign_keys
        cascading = {
            column
            for fk in inspector.get_foreign_keys(name)
            if fk.get("options", {}).get("ondelete") == "CASCADE"
            for column in fk["constrained_columns"]
        }
        if cascading != {fk.parent.name for fk in expected if fk.ondelete == "CASCADE"}:
            return False
    return True


def _initialize_schema(connection: Connection, *, dbu: float) -> None:
    """Rebuild an incompatible cache to match the current schema and DBU."""
    if dbu <= 0:
        raise ValueError("DBU must be positive")
    tables = set(inspect(connection).get_table_names())
    expected_tables = set(SQLModel.metadata.tables)

    if tables:
        stored_version = _stored_schema_version(connection, tables)
        stored_dbu = (
            connection.scalar(
                select(_config_table.c.dbu).where(_config_table.c.id == 1)
            )
            if stored_version == CURRENT_SCHEMA_VERSION
            else None
        )
        if (
            stored_version != CURRENT_SCHEMA_VERSION
            or stored_dbu != dbu
            or not expected_tables <= tables
            or not _virtual_schema_matches(connection)
        ):
            warn(
                "Incompatible database cache configuration "
                f"(stored schema {stored_version}, DBU {stored_dbu}; "
                f"requested schema {CURRENT_SCHEMA_VERSION}, DBU {dbu}); "
                "purging the cache",
                RuntimeWarning,
                stacklevel=2,
            )
            old_schema = MetaData()
            old_schema.reflect(bind=connection)
            old_schema.drop_all(bind=connection)
        else:
            _protect_dbu(connection)
            return

    SQLModel.metadata.create_all(connection)
    connection.execute(
        _config_table.insert().values(
            id=1,
            dbu=dbu,
            schema_version=CURRENT_SCHEMA_VERSION,
        )
    )
    _protect_dbu(connection)


def _protect_dbu(connection: Connection) -> None:
    """Install SQLite triggers that guard the saved database configuration."""
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql(
            "CREATE TRIGGER IF NOT EXISTS databaseconfig_dbu_readonly "
            "BEFORE UPDATE OF dbu ON databaseconfig "
            "BEGIN SELECT RAISE(ABORT, 'database DBU is read-only'); END"
        )
        connection.exec_driver_sql(
            "CREATE TRIGGER IF NOT EXISTS databaseconfig_delete_readonly "
            "BEFORE DELETE ON databaseconfig "
            "BEGIN SELECT RAISE(ABORT, 'database configuration is read-only'); END"
        )


_current_session: ContextVar[tuple[int, Engine, int, Session] | None] = ContextVar(
    "current_session",
    default=None,
)


def get_session() -> Session:
    """Return the current session, opening one for this thread if needed."""
    current = _current_session.get()
    thread_id = get_ident()
    if current is not None and current[0] == thread_id:
        if current[1] is engine and current[2] == _engine_generation:
            return current[3]
        close_session()

    if not _initialized.is_set():
        create_db_and_tables()
    session = Session(engine, expire_on_commit=False)
    _current_session.set((thread_id, engine, _engine_generation, session))
    with _session_lock:
        _cached_sessions.setdefault(thread_id, set()).add(session)
    return session


def close_session() -> None:
    """Close the session cached in the current thread, if any."""
    current = _current_session.get()
    if current is None or current[0] != get_ident():
        return
    _current_session.set(None)
    with _session_lock:
        sessions = _cached_sessions.get(current[0])
        if sessions is not None:
            sessions.discard(current[3])
            if not sessions:
                del _cached_sessions[current[0]]
    current[3].close()


def _close_thread_sessions(thread_ids: set[int]) -> None:
    """Close cached sessions after their worker threads have stopped."""
    with _session_lock:
        sessions = [
            session
            for thread_id in thread_ids
            for session in _cached_sessions.pop(thread_id, ())
        ]
    for session in sessions:
        session.close()


def get_context_session(model: SQLModel) -> SASession:
    """Find the session that owns a model.

    Args:
        model: ORM object whose owning session is needed.

    Returns:
        The session to which the model is attached.

    Raises:
        RuntimeError: If the model is detached or has never been added to a session.
    """
    session = object_session(model)
    if session is None:
        raise RuntimeError(f"{model.__class__} is not attached to a session")

    return session


@contextmanager
def session_context(*, expire_on_commit: bool = True) -> Generator[Session]:
    """Temporarily make a new session current for this thread.

    Args:
        expire_on_commit: Whether to expire ORM objects after each commit.

    Yields:
        The new session, which closes when the context exits.
    """
    if not _initialized.is_set():
        create_db_and_tables()
    with Session(engine, expire_on_commit=expire_on_commit) as session:
        token = _current_session.set((get_ident(), engine, _engine_generation, session))
        try:
            yield session
        finally:
            _current_session.reset(token)


_register_engine(engine)
