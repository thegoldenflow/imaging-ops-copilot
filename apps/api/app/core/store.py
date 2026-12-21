"""The data store: one unit of work against PostgreSQL.

Each request (and each background-worker step) gets its own Store with its own
transaction; it commits when the request succeeds and rolls back on a server
error. Modules read and write through the collections on this object
(`store.appointments`, `store.modules["reports"]`, ...) exactly as they did with
the in-memory store; app/core/db/repo.py explains how changes are tracked.

A Store created without a connection source is detached: it lives in memory
only. The seed generator builds the demo data set that way, and a reset then
writes it into the database in one go.
"""

from __future__ import annotations

import contextlib
import re
import threading
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from datetime import datetime
from typing import Any

import psycopg
from psycopg import pq, sql
from sqlalchemy import Connection, Dialect, Engine, Table, create_engine, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.audit import AuditLog
from app.core.db import schema
from app.core.db.repo import EntityTable, ImageTable, ListTable, ModuleSpace, clear_process_cache
from app.core.models import (
    Allergy,
    Appointment,
    Exam,
    ImagingStudy,
    LabResult,
    LlmCall,
    MessageOutbox,
    Patient,
    Referrer,
    Requisition,
    Scanner,
    Site,
    StaffUser,
    WaitlistEntry,
)
from app.ehr.fhirstore import FhirStore, fhir_resources

# ---------- Connections ----------

_engine: Engine | None = None
_engine_lock = threading.Lock()  # the worker's activity threads ask for it at the same moment


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                from app.core.config import settings

                _engine = create_engine(settings.database_url, pool_pre_ping=True, pool_size=10, max_overflow=10)
    return _engine


def _busy(conn: Connection) -> bool:
    """A query is still running on this connection: an exception raised inside the thread interrupted psycopg while
    it waited for the result (Temporal cancels a timed-out activity that way). Such a connection refuses every
    command, ROLLBACK included, until that result has been read."""
    if conn.closed or conn.invalidated:
        return False
    dbapi = conn.connection.dbapi_connection
    return dbapi is not None and dbapi.info.transaction_status == pq.TransactionStatus.ACTIVE


def _release(conn: Connection) -> None:
    """Give a connection back to the pool. A busy one is dropped instead, after its query is cancelled on the server:
    it may be waiting for a lock (the demo-reset lock, typically), and closing the socket alone would leave it
    waiting there until it got the lock."""
    if _busy(conn):
        with contextlib.suppress(Exception):
            conn.connection.dbapi_connection.cancel_safe(timeout=5)
        conn.invalidate()
    conn.close()


class _Tx:
    def __init__(self, conn: Connection, commit: Callable[[], None], rollback: Callable[[], None]) -> None:
        self.conn, self.commit, self.rollback = conn, commit, rollback


class EngineSource:
    """Production: a pooled connection and a real transaction per unit of work."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def begin(self) -> _Tx:
        conn = self.engine.connect()
        trans = conn.begin()

        def commit() -> None:
            try:
                trans.commit()
            finally:
                _release(conn)

        def rollback() -> None:
            try:
                if not _busy(conn):
                    trans.rollback()
            finally:
                _release(conn)

        return _Tx(conn, commit, rollback)

    @contextlib.contextmanager
    def autonomous(self) -> Iterator[Connection]:
        tx = self.begin()
        try:
            yield tx.conn
        except BaseException:
            tx.rollback()
            raise
        tx.commit()


class ConnectionSource:
    """Tests: everything runs inside one outer transaction that the test rolls back."""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def begin(self) -> _Tx:
        savepoint = self.conn.begin_nested()
        return _Tx(self.conn, savepoint.commit, savepoint.rollback)

    @contextlib.contextmanager
    def autonomous(self) -> Iterator[Connection]:
        with self.conn.begin_nested():
            yield self.conn


# ---------- Store ----------


class Store:
    sites: EntityTable[Site]
    scanners: EntityTable[Scanner]
    exams: EntityTable[Exam]
    patients: EntityTable[Patient]
    referrers: EntityTable[Referrer]
    appointments: EntityTable[Appointment]
    waitlist: EntityTable[WaitlistEntry]
    studies: EntityTable[ImagingStudy]
    requisitions: EntityTable[Requisition]
    labs: EntityTable[LabResult]
    allergies: EntityTable[Allergy]
    staff: EntityTable[StaffUser]
    outbox: EntityTable[MessageOutbox]
    llm_calls: ListTable[LlmCall]

    def __init__(self, source: EngineSource | ConnectionSource | None = None) -> None:
        self._source = source
        self.detached = source is None
        self._tx: _Tx | None = None
        self._touched = False
        self.rewritten = False  # persist() ran in this transaction (tables exclusively locked)
        self._counters: dict[str, int] = {}  # detached only; the database uses sequences
        self._local_version = 0
        self._sessions: dict[str, str] = {}  # detached only
        self._after_commit: list = []  # callables run once this unit of work's changes are committed
        for name, spec in schema.STORE_ENTITIES.items():
            setattr(self, name, (ListTable if spec.kind == "list" else EntityTable)(self, name))
        self.images = ImageTable(self)
        self.modules = ModuleSpace(self)
        self.fhir = FhirStore(self)  # hospital EHR resources (app/ehr)
        self.audit = AuditLog(self)

    def __repr__(self) -> str:
        return f"<Store {'detached' if self.detached else 'db'}>"

    # ----- connection and transaction -----

    def conn(self) -> Connection:
        if self.detached:
            raise RuntimeError("A detached store has no database connection")
        if self._tx is None:
            self._tx = self._source.begin()
        return self._tx.conn

    def autonomous(self):
        """A separate short transaction that commits on its own (audit events)."""
        return self._source.autonomous()

    def _collections(self) -> list:
        return [*(getattr(self, name) for name in schema.STORE_ENTITIES), self.images, self.modules, self.fhir]

    def flush(self) -> int:
        return sum(c.flush() for c in self._collections())

    def expunge(self) -> None:
        """Drop loaded objects and pending changes; the next read goes to the database."""
        for c in self._collections():
            c.expunge()

    def save(self) -> None:
        """Write pending changes and advance the change counter if anything changed (no commit)."""
        if self._tx is None and not self._touched:
            return
        if self.flush() or self._touched:
            self._bump_version()
        self._touched = False

    def after_commit(self, fn) -> None:
        """Run `fn` once this unit of work's changes are visible to other transactions (e.g. queue work another
        transaction will pick up); dropped on rollback. A detached store has no transaction: now."""
        if self.detached:
            fn()
        else:
            self._after_commit.append(fn)

    def fire_after_commit(self, *, discard: bool = False) -> None:
        """The hooks of a committed unit of work (and of a test's shared store once a request is saved); `discard`:
        the request failed, drop them."""
        hooks, self._after_commit = self._after_commit, []
        for fn in [] if discard else hooks:
            fn()

    def commit(self) -> None:
        if self.detached:
            raise RuntimeError("A detached store cannot be committed; use persist()")
        self.save()
        if self._tx is not None:
            tx, self._tx, self.rewritten = self._tx, None, False
            tx.commit()
        self.fire_after_commit()

    def rollback(self) -> None:
        tx, self._tx, self._touched, self.rewritten = self._tx, None, False, False
        self._after_commit = []
        self.expunge()
        if tx is not None:
            tx.rollback()

    def close(self) -> None:
        if self._tx is not None:
            self.rollback()

    def release(self) -> None:
        """Let go of everything this store holds, once it is done: its unit of work has committed or rolled back, or
        a reset has written its generated data to the database.

        Every collection points back at its store, so a store and all the rows it loaded form a reference cycle,
        which reference counting never frees: only the cyclic GC does. With the thresholds main.py sets, a store that
        is still in use when a generation-1 collection runs moves to the oldest generation, and that one is collected
        so rarely that the API grew until its memory cap killed it (every ~4 hours from the health checks, ~400 MiB
        per demo reset: casebook 7.11). Dropping the contents here frees them by reference counting at once; only
        the empty shell is left to the GC. A later read goes to the database again; a detached store is empty."""
        self._after_commit = []
        self.expunge()
        self.modules.release()
        self.fhir.release()
        self.audit.release()

    # ----- ids and change counter -----

    def next_id(self, prefix: str) -> str:
        if self.detached:
            n = self._counters.get(prefix, 0) + 1
            self._counters[prefix] = n
        else:
            n = self.conn().execute(text(f"SELECT nextval('{_ensure_sequence(prefix)}')")).scalar_one()
        return f"{prefix}-{n:05d}"

    def try_lock(self, key: int) -> bool:
        """Take a transaction-scoped advisory lock; False when another process holds it."""
        if self.detached:
            return True
        return bool(self.conn().execute(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": key}).scalar())

    def touch(self) -> None:
        self._touched = True
        self._local_version += 1

    @property
    def version(self) -> int:
        if self.detached:
            return self._local_version
        value = self.conn().execute(select(schema.app_meta.c.value).where(schema.app_meta.c.key == "version")).scalar()
        return int(value or 0)

    def _bump_version(self) -> None:
        self.conn().execute(text(
            "INSERT INTO app_meta (key, value) VALUES ('version', '1') "
            "ON CONFLICT (key) DO UPDATE SET value = (app_meta.value::bigint + 1)::text"))

    # ----- login sessions -----

    def add_session(self, token: str, user_id: str) -> None:
        if self.detached:
            self._sessions[token] = user_id
            return
        self.conn().execute(schema.auth_sessions.insert().values(token=token, user_id=user_id))

    def session_user(self, token: str) -> str | None:
        if not token:
            return None
        if self.detached:
            return self._sessions.get(token)
        table = schema.auth_sessions
        return self.conn().execute(select(table.c.user_id).where(table.c.token == token)).scalar()

    # ----- module state -----

    def module(self, name: str, factory: Callable[[], Any]) -> Any:
        return self.modules.module(name, factory)


_SEQUENCES_READY: set[str] = set()


def _sequence_name(prefix: str) -> str:
    return "idseq_" + re.sub(r"[^a-z0-9]+", "_", prefix.lower())


def _ensure_sequence(prefix: str) -> str:
    """Create the id sequence for a prefix (in its own committed transaction)."""
    name = _sequence_name(prefix)
    if name not in _SEQUENCES_READY:
        with get_engine().begin() as conn:
            conn.execute(text(f"CREATE SEQUENCE IF NOT EXISTS {name}"))
        _SEQUENCES_READY.add(name)
    return name


# ---------- Current unit of work ----------

_current: ContextVar[Store | None] = ContextVar("store", default=None)
_ambient: Store | None = None  # tests: one store shared by the test body and every request


def get_store() -> Store:
    store = _current.get() or _ambient
    if store is None:
        raise RuntimeError("No unit of work is active: wrap the code in `with unit_of_work():`")
    return store


def set_ambient_store(store: Store | None) -> None:
    global _ambient
    _ambient = store


def ambient_store() -> Store | None:
    return _ambient


@contextlib.contextmanager
def use_store(store: Store) -> Iterator[Store]:
    """Make `store` the current one for get_store() inside the block."""
    token = _current.set(store)
    try:
        yield store
    finally:
        _current.reset(token)


@contextlib.contextmanager
def unit_of_work() -> Iterator[Store]:
    """A Store that commits when the block succeeds and rolls back when it raises."""
    if _ambient is not None:
        with use_store(_ambient):
            yield _ambient
        _ambient.save()
        _ambient.fire_after_commit()
        return
    store = Store(EngineSource(get_engine()))
    try:
        with use_store(store):
            try:
                yield store
            except BaseException:
                store.rollback()
                raise
            store.commit()
    finally:
        store.release()  # free what it loaded now, not at the GC's next full collection (Store.release)


# ---------- Seeding and reset ----------


def encode_rows(src: Store) -> list[tuple[Table, list[dict]]]:
    """Every row of a detached store as persist() writes it (PHI encrypted, JSON encoded), table by table. CPU work
    only, so reset_store() does it before it takes the lock."""
    if not src.detached:
        raise ValueError("encode_rows() reads a detached store")
    rows = [(schema.mapping(name).table, getattr(src, name).encoded_rows()) for name in schema.STORE_ENTITIES]
    rows += [(schema.mapping(table.name).table, table.encoded_rows()) for table in src.modules.tables()]
    return rows + [(schema.module_state, src.modules.encoded_rows()), (schema.images, src.images.encoded_rows()),
                   (schema.audit_events, src.audit.encoded_rows()), (fhir_resources, src.fhir.encoded_rows())]


def _copy_rows(cursor: psycopg.Cursor, dialect: Dialect, table: Table, rows: list[dict]) -> None:
    """COPY rows into a table, with the values an INSERT of the same rows would send: each column's bind processor
    runs first (JSONB's wraps the value, so None becomes JSON null, as with INSERT). The columns are the first
    row's keys; columns left out get their defaults (identity `seq`, `updated_at`)."""
    columns = [table.c[key] for key in rows[0]]
    procs = [(c.key, c.type.dialect_impl(dialect).bind_processor(dialect)) for c in columns]
    stmt = sql.SQL("COPY {} ({}) FROM STDIN").format(
        sql.Identifier(table.name), sql.SQL(", ").join(sql.Identifier(c.name) for c in columns))
    with cursor.copy(stmt) as copy:
        for row in rows:
            copy.write_row([row[key] if proc is None else proc(row[key]) for key, proc in procs])


def persist(src: Store, into: Store, rows: list[tuple[Table, list[dict]]] | None = None) -> None:
    """Replace everything in the database with the contents of a detached store (`rows`: its encode_rows(), when the
    caller has them already). The rows are written with COPY, in the same transaction: a reset runs this under its
    lock, and COPY takes about half as long as INSERT (docs/engineering-notes.md, note 8)."""
    if not src.detached or into.detached:
        raise ValueError("persist() copies a detached store into a database store")
    rows = encode_rows(src) if rows is None else rows
    conn = into.conn()
    into.expunge()
    tables = ", ".join(f'"{t}"' for t in schema.data_tables())
    conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY"))
    into.rewritten = True
    with conn.connection.dbapi_connection.cursor() as cursor:
        for table, encoded in rows:
            if encoded:
                _copy_rows(cursor, conn.dialect, table, encoded)
    for prefix, n in src._counters.items():
        name = _ensure_sequence(prefix)
        conn.execute(text("SELECT setval(:seq, :n)"), {"seq": name, "n": n})
    stmt = pg_insert(schema.app_meta).values(key="seeded_at", value=datetime.now().isoformat(timespec="seconds"))
    conn.execute(stmt.on_conflict_do_update(index_elements=[schema.app_meta.c.key], set_={"value": stmt.excluded.value}))
    into.touch()


def build_store(seed: int | None = None, *, hospital: bool = True, now: datetime | None = None) -> Store:
    """The demo data set, generated in memory (detached); `hospital=False`: the imaging data only; `now`: the time
    it is generated for (default: now)."""
    from app.seed import populate

    store = Store()
    with use_store(store):
        populate(store, seed, hospital=hospital, now=now)
    return store


# Held (exclusively) while the demo data is rewritten; background steps take it shared and skip while a reset runs,
# so the TRUNCATE of every table never deadlocks with a step writing into them.
REWRITE_LOCK = 0x5EED_DA7A


def reset_store(seed: int | None = None) -> Store:
    """Regenerate the demo data and write it over the current database contents.

    The data set is generated and encoded first, in memory (no database access), and only then is the lock taken:
    workflow activities and background steps keep running meanwhile and wait only while the tables are rewritten.
    The lock is transaction-scoped, so what the caller writes after the reset, and its commit, are covered too."""
    store = get_store()
    data = build_store(seed)
    rows = encode_rows(data)
    if not store.detached:
        store.conn().execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": REWRITE_LOCK})
    persist(data, store, rows)
    data.release()  # the whole generated data set; it is in the database now (Store.release)
    del data, rows
    # A reset is today's reset: the generated data carries no marker, and without one the scheduler's daily reset
    # (DEMO_DAILY_RESET_HOUR, checked every 2 s) regenerated the data again within seconds of a reset done after its
    # hour, wiping what the caller planted next (the storyline's preset: casebook 12.15).
    store.modules["daily_reset"] = datetime.now().date().isoformat()
    clear_process_cache()
    return store


def is_seeded(store: Store) -> bool:
    table = schema.app_meta
    return store.conn().execute(select(table.c.value).where(table.c.key == "seeded_at")).first() is not None
