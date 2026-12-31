"""Shared write lifecycle: the commit bracket.

Every write runs the same steps: ``authorize``, the reference check of the
data, the snapshot, the change, the save, ``before_action_commit``, the
commit and ``after_action_commit``. The change is the business method of a
CRUD handler, or the block of a ``write_action``. It changes objects in the
session and writes nothing: it runs under ``session.no_autoflush``. The save
after it writes them.

The subject is the one row that the action is about: the ``obj`` of a
``write_action``, the row that ``handle_update`` or ``handle_delete`` loads,
or the object that ``create`` or ``update`` returns. Its SQLAlchemy state
decides the rest:

- a row in the database: ``authorize`` gets it, and ``old`` is its snapshot;
- a new object: ``authorize`` gets ``obj=None``, ``old`` is ``None``, and the
  bracket adds it to the session;
- ``None``: no single row.

The save flushes the session. Then it refreshes the subject and every other
row of the view's model that the action wrote, and loads the relationships
of the response on them. ``new`` is the subject after the save, or ``None``
when its row is gone (a hard delete) or when there is no subject.

The create and update handlers then read ``new`` back through their scope,
before ``before_action_commit``. A row that the scope hides ends the action
with 403; see :class:`_ReadBack`.

The outermost bracket on a session owns the commit and the after-hooks: a
bracket inside it joins it, as inside ``shared_write_action_commit``.

The outermost bracket also opens a savepoint, where its change begins: after
``authorize``, the reference check and the snapshot, which only read. An
outermost ``shared_write_action_commit`` block opens it at its start. An
exception that leaves the outermost bracket rolls back to the savepoint. This
undoes only the changes of the bracket and keeps the other loaded objects, so
the session stays usable, and a route can catch the error and write again.
When the commit fails, the whole transaction rolls back, as
``with session.begin():`` does. The commit releases the savepoint, then
commits. On SQLite with the default settings of the driver, the savepoint
begins the transaction, so its release commits, just before the commit. This is
the same with a plain ``begin_nested()``, as SQLAlchemy documents.

A view with ``atomic_write_actions = False`` takes two things away from its
outermost bracket: the savepoint and the refusal of a commit. So code in its
write actions may commit, and an error rolls back all that is not committed.
All else stays. The outermost bracket decides for the brackets inside it, and
they join it. The save leaves alone a row that the code took out of the
session; see :func:`_left_out_of_save`.
"""

import contextlib
import warnings
import weakref
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from dataclasses import dataclass, field
from functools import partial
from itertools import chain
from typing import Any, Protocol

from sqlalchemy import event
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import MANYTOONE, InstanceState, Session, SessionTransaction
from sqlalchemy.orm.collections import collection_adapter

from .._integrity import after_commit, translate_conflicts
from ..exc import RestlyExpireOnCommitWarning
from ..objects import _async_refresh_saved, _refresh_saved
from ..schemas._base import (
    _async_check_body_references,
    _check_body_references,
    _excluded_if,
    _hides_value,
    _remember_checked_references,
)
from ._schema_to_model import refuse_extra_keys_named_as_a_field


class AsyncWriteHost(Protocol):
    """Async host interface for the write lifecycle.

    ``model`` is the model whose written rows the save refreshes.
    ``_get_reload_statements`` are the SELECTs that load what the response
    needs on the saved subject and on the other saved rows of that model.
    """

    session: Any
    model: Any
    atomic_write_actions: bool

    def _get_reload_statements(self, subject: Any, others: list[Any]) -> list[Any]: ...
    def _get_read_back_statement(self, subject: Any, scope: Any) -> Any: ...
    def _outside_scope_error(self) -> Exception: ...
    async def authorize(
        self, action: str, obj: Any = None, data: Any = None
    ) -> None: ...
    def snapshot(self, obj: Any) -> dict[str, Any]: ...
    async def before_action_commit(
        self, action: str, new: Any, old: Any = None
    ) -> None: ...
    async def after_action_commit(
        self, action: str, new: Any, old: Any = None
    ) -> None: ...


class WriteHost(Protocol):
    """Sync host interface for the write lifecycle; see :class:`AsyncWriteHost`."""

    session: Any
    model: Any
    atomic_write_actions: bool

    def _get_reload_statements(self, subject: Any, others: list[Any]) -> list[Any]: ...
    def _get_read_back_statement(self, subject: Any, scope: Any) -> Any: ...
    def _outside_scope_error(self) -> Exception: ...
    def authorize(self, action: str, obj: Any = None, data: Any = None) -> None: ...
    def snapshot(self, obj: Any) -> dict[str, Any]: ...
    def before_action_commit(self, action: str, new: Any, old: Any = None) -> None: ...
    def after_action_commit(self, action: str, new: Any, old: Any = None) -> None: ...


class _Bracket:
    """One write action, inside the bracket.

    Private. A CRUD handler sets ``subject`` to the object that its business
    method returns, because ``create`` builds the object only after
    ``authorize`` has run. A ``write_action`` block gets nothing: its subject
    is the ``obj`` that it was given.
    """

    __slots__ = ("subject",)

    def __init__(self, subject: Any) -> None:
        self.subject = subject


def _check_subject(session: Any, action: str, obj: Any) -> None:
    """Raise ``TypeError`` when ``obj`` is neither ``None`` nor an object of a
    model that this session can write."""
    if obj is None:
        return
    state = _mapped_state(obj)
    if state is None:
        raise TypeError(
            f"write_action({action!r}, obj=...) takes the row that the action is "
            "about, a new object that it creates, or None. "
            f"{type(obj).__name__} is not an object of a SQLAlchemy model. "
            "For an action on several rows, pass obj=None."
        )
    sync_session: Session = getattr(session, "sync_session", session)
    if state.session_id is not None and state.session_id != sync_session.hash_key:
        raise TypeError(
            f"write_action({action!r}, obj=...): the {type(obj).__name__} belongs "
            "to another session, so this session cannot write it. Load the row "
            "in this session, for example with get_one."
        )
    if state.detached and state.key in sync_session.identity_map:
        raise TypeError(
            f"write_action({action!r}, obj=...): this session already has the "
            f"{type(obj).__name__} with this key, as another object. Pass that "
            "object, for example the one from get_one."
        )


def _require_result(host: Any, method: str, result: Any) -> Any:
    """``result`` of a business method, or ``TypeError`` when it is ``None``.

    The handler saves what the method returns. Without the check, a forgotten
    ``return`` would commit the change and give the hooks ``new=None``, the
    shape of a delete.
    """
    if result is None or _mapped_state(result) is None:
        shown = "None" if result is None else f"a {type(result).__name__}"
        raise TypeError(
            f"{type(host).__name__}.{method}() returned {shown}. Return the "
            f"object that the action writes, as super().{method}() does."
        )
    return result


def _mapped_state(obj: Any) -> InstanceState[Any] | None:
    """The SQLAlchemy state of ``obj``, or ``None`` for ``None`` and for a
    value that is not an object of a model (a list, a Pydantic model)."""
    if obj is None:
        return None
    state = sa_inspect(obj, raiseerr=False)
    return state if isinstance(state, InstanceState) else None


def _row_in_database(obj: Any) -> Any:
    """``obj`` when it is a row that the database has, else ``None``.

    A new object (transient or pending) has no identity yet. ``authorize``
    gets ``obj=None`` for it, as on ``POST /``, and it has no ``old``.
    """
    state = _mapped_state(obj)
    return obj if state is not None and state.has_identity else None


def _add_to_session(session: Any, subject: Any) -> None:
    """Add a new subject to the session, so the save inserts it, and a
    detached one, so the save writes its change."""
    state = _mapped_state(subject)
    if state is not None and (state.transient or state.detached):
        session.add(subject)


def _new(subject: Any) -> Any:
    """The subject after the save: ``None`` when the flush removed its row."""
    state = _mapped_state(subject)
    if state is None:
        return subject  # None, or a value that is not an ORM object
    return subject if state.persistent else None


def _left_out_of_save(session: Session, subject: Any) -> bool:
    """Whether the save of a non-atomic action leaves ``subject`` alone.

    True when the code of the action took a row of the database out of this
    session: it expunged the row, gave it to another session, or deleted it and
    committed. A plain route would not touch such a row either, and the code
    may still use it, for example in a task. A detached row with a change is
    not left out, because the save is there to write that change. If its row
    was deleted, ``session.add`` raises, so the change is not lost without an
    error. A new object has no row yet, so the save adds it.
    """
    state = _mapped_state(subject)
    if state is None or not state.has_identity:
        return False
    if state.detached:
        return not state.modified
    return state.session_id != session.hash_key


def _new_of_left_out(subject: Any) -> Any:
    """``new`` for a row that the save left alone: ``None`` when its row is gone."""
    return None if sa_inspect(subject).was_deleted else subject


_WRITTEN_ROWS_KEY = "_fr_written_rows"


class _WrittenRows:
    """The rows of the view's model that the flushes of one action write.

    The save refreshes them, so a route that changes several rows of its
    model in one action returns each of them as the database has it. Rows of
    other models are flushed, but not refreshed. Only their relationships
    whose foreign key changed are unloaded, so a response that nests them
    never shows the old related row.
    """

    def __init__(self, model: Any) -> None:
        self.model = model if isinstance(model, type) else None
        self.rows: dict[int, Any] = {}
        #: A flush ran while the action was open, so it wrote something.
        self.flushed = False
        #: A statement that is not a SELECT ran while the action was open,
        #: such as ``session.execute(update(...))``.
        self.executed = False
        #: What was pending in the session when the change began.
        self.before: _Pending | None = None
        #: The many-to-one relationships, by row, that a changed foreign key
        #: left holding the old related row.
        self.stale: dict[int, tuple[Any, set[str]]] = {}

    def others(self, subject: Any, session: Any) -> list[Any]:
        """The written rows, other than the subject, that are still rows of
        ``session``."""
        return [
            row
            for row in self.rows.values()
            if row is not subject and row in session and sa_inspect(row).persistent
        ]


@contextlib.contextmanager
def _record_written_rows(session: Session, model: Any) -> Iterator[_WrittenRows]:
    """Record the rows of ``model`` that the flushes write until the block
    ends. The session's ``after_flush`` listener fills the record."""
    written = _WrittenRows(model)
    recorders: list[_WrittenRows] = session.info.setdefault(_WRITTEN_ROWS_KEY, [])
    recorders.append(written)
    try:
        yield written
    finally:
        recorders.remove(written)
        if not recorders:
            session.info.pop(_WRITTEN_ROWS_KEY, None)


def _remember_written_rows(session: Session, flush_context: Any) -> None:
    """Give each running write action the rows of its model that a flush writes."""
    recorders: list[_WrittenRows] | None = session.info.get(_WRITTEN_ROWS_KEY)
    if not recorders:
        return
    # after_flush still lists the objects of the flush as new and dirty.
    # session.new builds a new set on each access, so read it once.
    for written in recorders:
        written.flushed = True
    new = session.new
    for obj in chain(new, session.dirty):
        if obj not in new and not session.is_modified(obj):
            continue
        stale = [] if obj in new else _stale_relationships(obj)
        for written in recorders:
            if written.model is not None and isinstance(obj, written.model):
                written.rows.setdefault(id(obj), obj)
            if stale:
                written.stale.setdefault(id(obj), (obj, set()))[1].update(stale)


def _stale_relationships(obj: Any) -> list[str]:
    """The many-to-one relationships of ``obj`` that still hold the old
    related row: the flush changes their foreign key, but the code set the
    column, not the relationship. Read in ``after_flush``, while the history
    of the flush is still there."""
    state = sa_inspect(obj)
    stale = []
    for rel in state.mapper.relationships:
        if rel.direction is not MANYTOONE or rel.key in state.unloaded:
            continue
        if state.attrs[rel.key].history.has_changes():
            continue
        columns = [
            attr.key
            for attr in state.mapper.column_attrs
            if set(attr.columns) & rel.local_columns
        ]
        if any(state.attrs[key].history.has_changes() for key in columns):
            stale.append(rel.key)
    return stale


def _expire_stale(session: Session, written: _WrittenRows, saved: list[Any]) -> None:
    """Unload the stale relationships of the written rows of other models.
    The rows in ``saved`` are refreshed already."""
    skip = {id(row) for row in saved}
    for key, (obj, names) in written.stale.items():
        if key not in skip and obj in session and sa_inspect(obj).persistent:
            session.expire(obj, list(names))


def _remember_written_statements(orm_execute_state: Any) -> None:
    """Tell each running write action that a statement may have written.

    A statement such as ``session.execute(update(...))`` writes at once,
    without a flush, so the refused-write rule must see it too.
    """
    if orm_execute_state.is_select:
        return
    recorders: list[_WrittenRows] | None = orm_execute_state.session.info.get(
        _WRITTEN_ROWS_KEY
    )
    for written in recorders or ():
        written.executed = True


@dataclass(frozen=True)
class _Pending:
    """The ids of the objects with a change that a flush would write."""

    new: frozenset[int]
    deleted: frozenset[int]
    modified: frozenset[int]

    @classmethod
    def of(cls, session: Session) -> "_Pending":
        return cls(
            frozenset(map(id, session.new)),
            frozenset(map(id, session.deleted)),
            frozenset(id(obj) for obj in session.dirty if session.is_modified(obj)),
        )

    def grew(self, now: "_Pending") -> bool:
        """True when ``now`` has a change that this did not have.

        A second change to an object that was already changed is not seen.
        """
        return not (
            now.new <= self.new
            and now.deleted <= self.deleted
            and now.modified <= self.modified
        )


async def _async_save(host: AsyncWriteHost, subject: Any, written: _WrittenRows) -> Any:
    """The save step: flush, then make the subject and the view's other
    written rows ready for the hooks and the response. Returns ``new``.

    The subject gets the refresh of ``fr.objects.save_object``. Then one
    reload, with the view's loader options, covers the subject and the other
    rows.
    """
    session = host.session
    _add_to_session(session, subject)
    await session.flush()
    state = _mapped_state(subject)
    if state is not None and state.persistent:
        await _async_refresh_saved(session, subject)
    others = written.others(subject, session)
    for row in others:
        _expire_relationships(row)
    _expire_stale(session.sync_session, written, [subject, *others])
    for stmt in host._get_reload_statements(subject, others):
        # unique(): the loader-options seam is public and may return a
        # joinedload against a collection, which fans the row set out.
        (await session.scalars(stmt)).unique().all()
    return _new(subject)


def _save(host: WriteHost, subject: Any, written: _WrittenRows) -> Any:
    """Sync variant of :func:`_async_save`."""
    session = host.session
    _add_to_session(session, subject)
    session.flush()
    state = _mapped_state(subject)
    if state is not None and state.persistent:
        _refresh_saved(session, subject)
    others = written.others(subject, session)
    for row in others:
        _expire_relationships(row)
    _expire_stale(session, written, [subject, *others])
    for stmt in host._get_reload_statements(subject, others):
        session.scalars(stmt).unique().all()
    return _new(subject)


@dataclass(frozen=True)
class _ReadBack:
    """A handler that reads the saved row back through ``scope``.

    The create and update handlers load a row through the scope before the
    change. After the save they read the row again through the same scope:
    ``None`` is the scope of the view, as in ``select``. A row that the write
    put outside the scope is a row that the caller cannot read, so the write
    is refused with 403, and the savepoint undoes it. A delete and a
    ``write_action`` have no such check.
    """

    scope: Any


async def _async_require_in_scope(
    host: AsyncWriteHost, new: Any, read_back: _ReadBack | None
) -> None:
    """Refuse the write when the scope of the handler hides the saved row."""
    if read_back is None or new is None:
        return
    stmt = host._get_read_back_statement(new, read_back.scope)
    if stmt is not None and (await host.session.execute(stmt)).first() is None:
        raise host._outside_scope_error()


def _require_in_scope(host: WriteHost, new: Any, read_back: _ReadBack | None) -> None:
    """Sync variant of :func:`_async_require_in_scope`."""
    if read_back is None or new is None:
        return
    stmt = host._get_read_back_statement(new, read_back.scope)
    if stmt is not None and host.session.execute(stmt).first() is None:
        raise host._outside_scope_error()


def _expire_relationships(row: Any) -> None:
    """Expire the relationships of a saved row, so the reload reads them
    again: a changed foreign key then never shows the old related row."""
    state = sa_inspect(row)
    keys = [rel.key for rel in state.mapper.relationships]
    # expire(row, []) would expire every attribute
    if keys:
        state.session.expire(row, keys)


@contextlib.contextmanager
def _change(session: Any, subject: Any) -> Iterator[None]:
    """The window of the change: a business method or a ``write_action`` block.

    Nothing is written until the save after it: the window runs under
    ``session.no_autoflush``, so a query in it does not flush a half-built
    object. A new subject is added to the session when the window opens, so a
    flush in the block inserts it.
    """
    with session.no_autoflush:
        _add_to_session(session, subject)
        yield


#: The view classes that warned about a session that expires on commit.
_EXPIRY_WARNED: "weakref.WeakSet[type]" = weakref.WeakSet()


def _warn_if_session_expires(host: Any) -> None:
    """Warn once for each view class, at a write through a session that
    expires on commit, from any source of sessions.

    The class is kept only after the warning, so a session that does not
    expire, such as that of another app, does not hide one that does. And
    when a filter turns the warning into an error, each such write raises.
    """
    view_cls = type(host)
    if view_cls in _EXPIRY_WARNED:
        return
    session = getattr(host.session, "sync_session", host.session)
    if getattr(session, "expire_on_commit", False) is not True:
        return
    warnings.warn(
        f"{view_cls.__name__} writes through a session with "
        "expire_on_commit=True. The commit expires the loaded attributes of "
        "the saved row. So snapshot(new) in after_action_commit is empty. The "
        "response also loads the row from the database again, and in async "
        "code that raises MissingGreenlet. Create the sessions with "
        "expire_on_commit=False, as Restly's own session factories do.",
        RestlyExpireOnCommitWarning,
        stacklevel=4,
    )
    _EXPIRY_WARNED.add(view_cls)


@contextlib.asynccontextmanager
async def _async_bracket(
    host: AsyncWriteHost,
    action: str,
    obj: Any,
    data: Any,
    read_back: _ReadBack | None = None,
) -> AsyncIterator[_Bracket]:
    """The async commit bracket around one write action.

    The outermost bracket on a session opens the shared commit, so it owns
    the commit and the after-hooks. A bracket inside it joins it. With
    ``read_back``, the save also checks the scope; see :class:`_ReadBack`.
    """
    _warn_if_session_expires(host)
    outermost = _shared_write_action_commit_owner(host.session) is None
    commit = (
        _async_shared_write_action_commit(
            host.session, savepoint_at_start=False, atomic=host.atomic_write_actions
        )
        if outermost
        else contextlib.nullcontext()
    )
    async with (
        commit,
        _async_joined_bracket(host, action, obj, data, read_back) as bracket,
    ):
        yield bracket


def _shown_fields(host: Any) -> frozenset[str]:
    """The fields of a row that the response of the view ``host`` shows.

    An update skips the check of a ``MustExist`` id that the row already has
    only in these fields. In another field, the skip would confirm an id that
    the client cannot read. A field with ``exclude=True`` is in the schema,
    but no response shows it.
    """
    return frozenset(
        name
        for name, field in type(host).response_schema.model_fields.items()
        if not _hides_value(field) and not _excluded_if(field)
    )


@contextlib.asynccontextmanager
async def _async_joined_bracket(
    host: AsyncWriteHost,
    action: str,
    obj: Any,
    data: Any,
    read_back: _ReadBack | None = None,
) -> AsyncIterator[_Bracket]:
    """One action inside a shared commit: everything up to the flush."""
    session = host.session
    owner = _require_shared_write_action_commit(session)
    owner.require_active(asynchronous=True)
    row = _row_in_database(obj)
    refuse_extra_keys_named_as_a_field(data)
    await host.authorize(action, obj=row, data=data)
    # only an update sends data for the row itself: the data of a
    # write_action can be for another row or another model
    stored = row if read_back is not None else None
    checked = await _async_check_body_references(
        session, data, stored, _shown_fields(host)
    )
    old = host.snapshot(row) if row is not None else None
    if not owner.change_began:
        await session.run_sync(owner.begin_savepoint)
    bracket = _Bracket(obj)
    with _record_written_rows(session.sync_session, host.model) as written:
        written.before = _Pending.of(session.sync_session)
        try:
            with _remember_checked_references(session, checked), _change(session, obj):
                yield bracket
            owner.require_active()
            if not owner.atomic and _left_out_of_save(
                session.sync_session, bracket.subject
            ):
                await _async_save(host, None, written)
                new = _new_of_left_out(bracket.subject)
            else:
                new = await _async_save(host, bracket.subject, written)
                await _async_require_in_scope(host, new, read_back)
            await host.before_action_commit(action, new=new, old=old)
            await session.flush()
        except BaseException:
            owner.refuse(session.sync_session, written)
            raise
    owner.enqueue(session.sync_session, host, action, new, old, asynchronous=True)


@contextlib.contextmanager
def _bracket(
    host: WriteHost,
    action: str,
    obj: Any,
    data: Any,
    read_back: _ReadBack | None = None,
) -> Iterator[_Bracket]:
    """Sync variant of :func:`_async_bracket`."""
    _warn_if_session_expires(host)
    outermost = _shared_write_action_commit_owner(host.session) is None
    commit = (
        _shared_write_action_commit(
            host.session, savepoint_at_start=False, atomic=host.atomic_write_actions
        )
        if outermost
        else contextlib.nullcontext()
    )
    with commit, _joined_bracket(host, action, obj, data, read_back) as bracket:
        yield bracket


@contextlib.contextmanager
def _joined_bracket(
    host: WriteHost,
    action: str,
    obj: Any,
    data: Any,
    read_back: _ReadBack | None = None,
) -> Iterator[_Bracket]:
    """Sync variant of :func:`_async_joined_bracket`."""
    session = host.session
    owner = _require_shared_write_action_commit(session)
    owner.require_active()
    row = _row_in_database(obj)
    refuse_extra_keys_named_as_a_field(data)
    host.authorize(action, obj=row, data=data)
    # only an update sends data for the row itself: the data of a
    # write_action can be for another row or another model
    stored = row if read_back is not None else None
    checked = _check_body_references(session, data, stored, _shown_fields(host))
    old = host.snapshot(row) if row is not None else None
    owner.begin_savepoint(session)
    bracket = _Bracket(obj)
    with _record_written_rows(session, host.model) as written:
        written.before = _Pending.of(session)
        try:
            with _remember_checked_references(session, checked), _change(session, obj):
                yield bracket
            owner.require_active()
            if not owner.atomic and _left_out_of_save(session, bracket.subject):
                _save(host, None, written)
                new = _new_of_left_out(bracket.subject)
            else:
                new = _save(host, bracket.subject, written)
                _require_in_scope(host, new, read_back)
            host.before_action_commit(action, new=new, old=old)
            session.flush()
        except BaseException:
            owner.refuse(session, written)
            raise
    owner.enqueue(session, host, action, new, old)


@contextlib.asynccontextmanager
async def async_write_action(
    host: AsyncWriteHost, action: str, *, obj: Any, data: Any = None
) -> AsyncIterator[None]:
    """The commit bracket of ``AsyncRestView.write_action``. The block gets
    nothing from ``as``."""
    _check_subject(host.session, action, obj)
    async with _async_bracket(host, action, obj, data):
        yield


@contextlib.contextmanager
def sync_write_action(
    host: WriteHost, action: str, *, obj: Any, data: Any = None
) -> Iterator[None]:
    """The commit bracket of ``RestView.write_action``."""
    _check_subject(host.session, action, obj)
    with _bracket(host, action, obj, data):
        yield


@contextlib.asynccontextmanager
async def _async_shared_write_action_commit(
    session: AsyncSession, *, savepoint_at_start: bool = True, atomic: bool = True
) -> AsyncIterator[None]:
    """Commit once after the outermost block, then await its surviving hooks.

    The outermost block opens the savepoint at its start, unless it is the
    block of a write action, which opens it where its change begins. An
    exception that leaves the outermost block rolls back to the savepoint. The
    outermost block also turns an ``IntegrityError`` or a ``StaleDataError``
    that escapes it, or that its commit raises, into
    :class:`~fastapi_restly.exc.Conflict`. With
    ``atomic=False``, from a view with ``atomic_write_actions = False``, the
    outermost block opens no savepoint and refuses no commit.
    """
    pending: tuple[_QueuedAfterHook, ...] = ()
    outermost = _shared_write_action_commit_owner(session.sync_session) is None
    with (
        translate_conflicts(outermost=outermost),
        _join_shared_write_action_commit(
            session.sync_session, asynchronous=True, atomic=atomic
        ) as owner,
    ):
        try:
            if outermost and savepoint_at_start:
                await session.run_sync(owner.begin_savepoint)
            yield
            if owner.depth == 1:
                owner.require_active()
                await _async_commit_shared_write_actions(session, owner)
                pending = tuple(owner.pending)
        except BaseException:
            if outermost:
                await session.run_sync(owner.undo)
            raise

    # Drop the owner before hooks run, so no hook can join a finished commit.
    with after_commit():
        for entry in pending:
            if entry.asynchronous:
                await entry.callback()
            else:
                # A sync action may have joined through AsyncSession.run_sync().
                # Its hook needs that same bridge for any SQLAlchemy reads.
                await session.run_sync(lambda _: entry.callback())


@contextlib.contextmanager
def _shared_write_action_commit(
    session: Session, *, savepoint_at_start: bool = True, atomic: bool = True
) -> Iterator[None]:
    """Sync counterpart of :func:`_async_shared_write_action_commit`."""
    pending: tuple[_QueuedAfterHook, ...] = ()
    outermost = _shared_write_action_commit_owner(session) is None
    with (
        translate_conflicts(outermost=outermost),
        _join_shared_write_action_commit(session, atomic=atomic) as owner,
    ):
        try:
            if outermost and savepoint_at_start:
                owner.begin_savepoint(session)
            yield
            if owner.depth == 1:
                owner.require_active()
                _commit_shared_write_actions(session, owner)
                pending = tuple(owner.pending)
        except BaseException:
            if outermost:
                owner.undo(session)
            raise

    with after_commit():
        for entry in pending:
            entry.callback()


_SHARED_WRITE_ACTION_COMMIT_KEY = "_fr_shared_write_action_commit"


@dataclass
class _QueuedAfterHook:
    callback: Callable[[], Any]
    transaction: SessionTransaction | None
    asynchronous: bool


#: The loaded attributes of objects, by the id of the object.
_LoadedObjects = dict[int, tuple[Any, set[str]]]


@dataclass
class _SharedWriteActionCommit:
    asynchronous: bool = False
    #: False for a view with ``atomic_write_actions = False``: no savepoint,
    #: and a commit in the block is allowed.
    atomic: bool = True
    depth: int = 0
    aborted: bool = False
    committing: bool = False
    pending: list[_QueuedAfterHook] = field(default_factory=list)
    #: The transaction of each action that raised and left a change behind.
    refused: list[SessionTransaction | None] = field(default_factory=list)
    #: The objects that the actions reached, with their loaded attributes, for
    #: each transaction. The rollback of a savepoint drops the record of its
    #: transaction. One record for each object and transaction: actions that
    #: reach the same objects, as through a loaded reverse collection, add
    #: nothing new.
    loaded: dict[SessionTransaction | None, _LoadedObjects] = field(
        default_factory=dict
    )
    #: The savepoint of the outermost block, which an error rolls back to.
    savepoint: SessionTransaction | None = None
    #: Whether the commit began. Its first step releases the savepoint.
    commit_began: bool = False
    #: Whether the change of the outermost block began, after the steps that
    #: only read. Before it, an error has nothing to undo.
    change_began: bool = False

    def begin_savepoint(self, session: Session) -> None:
        """Open the savepoint of the outermost block, once, when it is atomic.

        ``begin_nested()`` first flushes what is pending, so the changes from
        before the block stay outside the savepoint.
        """
        self.change_began = True
        if self.atomic and self.savepoint is None:
            self.savepoint = session.begin_nested()

    def undo(self, session: Session) -> None:
        """Undo the changes of the outermost block after an exception.

        The rollback of the savepoint undoes only these changes, and it
        expires only the objects that they changed. When the commit began, it
        released the savepoint, or its release failed and left the savepoint
        unusable. Then roll back the whole transaction. Do the same when no
        savepoint was opened, but the transaction cannot go on, such as after
        the flush of ``begin_nested()`` failed. A block that is not atomic has no
        savepoint, so once its change began, it rolls back all that is not
        committed.
        """
        savepoint = self.savepoint
        if (
            savepoint is not None
            and not self.commit_began
            and _is_open(session, savepoint)
        ):
            savepoint.rollback()
        elif (
            savepoint is not None
            or not session.is_active
            or (not self.atomic and self.change_began)
        ):
            session.rollback()

    def require_active(self, *, asynchronous: bool = False) -> None:
        if self.aborted:
            raise RuntimeError(
                "The write was aborted: a flush failed or a rollback ended the "
                "transaction of the write_action() or "
                "shared_write_action_commit() block, or a session.commit() "
                "was refused in it. The outermost block commits nothing. Inside "
                "a block, run each write that may raise in "
                "session.begin_nested(): the rollback of the savepoint then "
                "undoes its change, and the block goes on."
            )
        if asynchronous and not self.asynchronous:
            raise RuntimeError(
                "An async write action cannot join the commit of a sync "
                "write_action() or shared_write_action_commit() block."
            )

    def abort(self) -> None:
        self.aborted = True
        self.pending.clear()
        self.loaded.clear()

    def refuse(self, session: Session, written: _WrittenRows) -> None:
        """Remember an action that raised after its change began.

        The error may be caught inside the shared commit, as a bulk route
        catches the error of one row. The change of the action may then be
        half done, so the commit refuses to run, unless the rollback of a
        savepoint around the action undid it. An action that raised before
        it changed anything is not remembered. The changes that were pending
        before it, such as those of an outer block, do not count.
        """
        transaction = session.get_nested_transaction() or session.get_transaction()
        if transaction is not None and not transaction.is_active:
            return  # a failed flush already rolled the change back
        changed = written.before is not None and written.before.grew(
            _Pending.of(session)
        )
        if written.flushed or written.executed or changed:
            self.refused.append(transaction)

    def require_unrefused(self) -> None:
        if self.refused:
            self.abort()
            raise RuntimeError(
                "The write was not committed: a write action raised after it "
                "changed objects, and the error was caught inside the "
                "write_action() or shared_write_action_commit() block, so the "
                "change may be half done. Run each write that may raise in "
                "session.begin_nested(): the rollback of the savepoint then "
                "undoes its change."
            )

    def enqueue(
        self,
        session: Session,
        host: AsyncWriteHost | WriteHost,
        action: str,
        new: Any,
        old: Any,
        *,
        asynchronous: bool = False,
    ) -> None:
        self.require_active(asynchronous=asynchronous)
        transaction = session.get_nested_transaction() or session.get_transaction()
        self.pending.append(
            _QueuedAfterHook(
                callback=partial(host.after_action_commit, action, new=new, old=old),
                transaction=transaction,
                asynchronous=asynchronous,
            )
        )
        self._record_loaded(transaction, new)

    def _record_loaded(self, transaction: SessionTransaction | None, obj: Any) -> None:
        """Add the loaded graph of ``obj`` to the record of ``transaction``.

        A savepoint that was released is part of its parent now, so its record
        moves to its nearest open ancestor first. This keeps one record for
        each open transaction, also when each action runs in a savepoint of
        its own. The record of an open savepoint stays, so its rollback can
        drop it.
        """
        for recorded in list(self.loaded):
            target = recorded
            while (
                target is not None
                and not target.is_active
                and target.parent is not None
            ):
                target = target.parent
            if target is not recorded:
                records = self.loaded.pop(recorded)
                _add_loaded(self.loaded.setdefault(target, {}), records.values())
        _add_loaded(self.loaded.setdefault(transaction, {}), _loaded_orm_graph(obj))


async def _async_commit_shared_write_actions(
    session: AsyncSession, owner: _SharedWriteActionCommit
) -> None:
    owner.require_unrefused()
    for obj, attributes in _objects_to_refresh(owner, session.sync_session):
        await session.refresh(obj, attribute_names=attributes)
    owner.committing = owner.commit_began = True
    try:
        await session.commit()
    finally:
        owner.committing = False


def _commit_shared_write_actions(
    session: Session, owner: _SharedWriteActionCommit
) -> None:
    owner.require_unrefused()
    for obj, attributes in _objects_to_refresh(owner, session):
        session.refresh(obj, attribute_names=attributes)
    owner.committing = owner.commit_began = True
    try:
        session.commit()
    finally:
        owner.committing = False


def _objects_to_refresh(
    owner: _SharedWriteActionCommit, session: Session
) -> Iterator[tuple[Any, set[str]]]:
    """The recorded objects of ``session`` that lost loaded attributes. A row
    that the code gave to another session is not refreshed here."""
    loaded: _LoadedObjects = {}
    for records in owner.loaded.values():
        _add_loaded(loaded, records.values())
    for obj, attributes in loaded.values():
        state = sa_inspect(obj)
        if state.persistent and state.session_id == session.hash_key:
            # A column refresh can clear expired_attributes while leaving
            # relationships unloaded. Recover those recorded relationships too.
            missing = attributes.intersection(state.unloaded)
            if missing:
                yield obj, missing


def _add_loaded(
    records: _LoadedObjects, objects: Iterable[tuple[Any, Iterable[str]]]
) -> None:
    """Add ``objects`` and their loaded attributes to ``records``."""
    for obj, attributes in objects:
        records.setdefault(id(obj), (obj, set()))[1].update(attributes)


def _loaded_orm_graph(obj: Any) -> list[tuple[Any, frozenset[str]]]:
    """Record loaded attributes without invoking relationship loaders.

    Keep related objects alive: rollback can remove their last relationship
    reference. The shared commit keeps the record for each transaction, so
    the rollback of a savepoint drops what its actions recorded.
    """
    loaded = []
    pending = [obj]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        state = sa_inspect(current, raiseerr=False)
        if state is None:
            continue
        attributes = set(state.dict).intersection(state.mapper.attrs.keys())
        for relation in state.mapper.relationships:
            if relation.key not in attributes:
                continue
            if relation.lazy in ("dynamic", "write_only"):
                attributes.remove(relation.key)
                continue
            value = state.dict[relation.key]
            if relation.uselist:
                pending.extend(collection_adapter(value))
            elif value is not None:
                pending.append(value)
        loaded.append((current, frozenset(attributes)))
    return loaded


def _shared_write_action_commit_owner(
    session: AsyncSession | Session,
) -> _SharedWriteActionCommit | None:
    return session.info.get(_SHARED_WRITE_ACTION_COMMIT_KEY)


def _require_shared_write_action_commit(
    session: AsyncSession | Session,
) -> _SharedWriteActionCommit:
    owner = _shared_write_action_commit_owner(session)
    if owner is None:
        raise RuntimeError("a write action runs only inside a shared commit")
    return owner


@contextlib.contextmanager
def _join_shared_write_action_commit(
    session: Session, *, asynchronous: bool = False, atomic: bool = True
) -> Iterator[_SharedWriteActionCommit]:
    """Join the open block of ``session``, or open one. Only the outermost
    block uses ``atomic``: the blocks inside it join it as it is."""
    owner = _shared_write_action_commit_owner(session)
    if owner is None:
        owner = _SharedWriteActionCommit(asynchronous=asynchronous, atomic=atomic)
        _listen_once(session)
        session.info[_SHARED_WRITE_ACTION_COMMIT_KEY] = owner
    owner.depth += 1
    try:
        owner.require_active(asynchronous=asynchronous)
        yield owner
    except BaseException:
        owner.abort()
        raise
    finally:
        owner.depth -= 1
        if owner.depth == 0:
            session.info.pop(_SHARED_WRITE_ACTION_COMMIT_KEY, None)
            owner.pending.clear()
            owner.refused.clear()
            owner.loaded.clear()


def _listen_once(session: Session) -> None:
    # every write opens a shared commit, so the listeners stay on the
    # session; they do nothing while no block is open
    if event.contains(session, "before_commit", _reject_direct_commit):
        return
    event.listen(session, "after_soft_rollback", _discard_rolled_back_hooks)
    event.listen(session, "after_transaction_end", _abort_ended_transaction)
    event.listen(session, "before_commit", _reject_direct_commit)
    event.listen(session, "after_flush", _remember_written_rows)
    event.listen(session, "do_orm_execute", _remember_written_statements)


def _reject_direct_commit(session: Session) -> None:
    """Refuse a commit inside a block, before it flushes.

    ``session.commit()`` first releases each open savepoint, and SQLAlchemy
    calls ``before_commit`` for each. So refuse it at the savepoint of the
    outermost block already, before the release writes anything. The release
    of a savepoint that the caller opened inside the block is not a commit,
    so it goes on.
    """
    owner = _shared_write_action_commit_owner(session)
    if owner is None or owner.committing or not owner.atomic:
        return
    savepoint = session.get_nested_transaction()
    if savepoint is not None and savepoint is not owner.savepoint:
        return
    owner.abort()
    raise RuntimeError(
        "session.commit() cannot be called inside a write_action() or "
        "shared_write_action_commit() block. The outermost block owns the commit, "
        "so remove this commit. If it must stay, for example because other code "
        "that calls this function needs it, set atomic_write_actions = False on "
        "the view of the outermost write action. Its write actions may then "
        "commit, but each is no longer one transaction. An outermost "
        "shared_write_action_commit() block always refuses a commit."
    )


def _abort_ended_transaction(session: Session, transaction: SessionTransaction) -> None:
    """End the block with its transaction. A block that is not atomic goes on:
    its code may commit."""
    owner = _shared_write_action_commit_owner(session)
    if (
        owner is not None
        and owner.atomic
        and not owner.committing
        and transaction.parent is None
    ):
        owner.abort()


def _discard_rolled_back_hooks(
    session: Session, transaction: SessionTransaction
) -> None:
    """Observe caller-owned rollbacks, without running any hooks or SQL.

    SQLAlchemy reports both nested and root rollbacks through this event:
    https://docs.sqlalchemy.org/en/20/orm/events.html#sqlalchemy.orm.SessionEvents.after_soft_rollback
    """
    owner = _shared_write_action_commit_owner(session)
    if owner is None:
        return
    # A failed flush reports an internal marker under the actual rollback.
    while transaction.parent is not None and not transaction.nested:
        transaction = transaction.parent
    # The savepoint of the outermost block holds all its actions, as the
    # transaction does when there is no savepoint. A block that is not atomic
    # goes on, and only forgets the actions of the rolled back transaction.
    if owner.atomic and (transaction.parent is None or transaction is owner.savepoint):
        owner.abort()
        return
    owner.pending[:] = [
        entry
        for entry in owner.pending
        if not _belongs_to_transaction(entry.transaction, transaction)
    ]
    owner.refused[:] = [
        refused
        for refused in owner.refused
        if not _belongs_to_transaction(refused, transaction)
    ]
    for recorded in list(owner.loaded):
        if _belongs_to_transaction(recorded, transaction):
            del owner.loaded[recorded]


def _belongs_to_transaction(
    transaction: SessionTransaction | None, ancestor: SessionTransaction
) -> bool:
    while transaction is not None:
        if transaction is ancestor:
            return True
        transaction = transaction.parent
    return False


def _is_open(session: Session, savepoint: SessionTransaction) -> bool:
    """Whether ``savepoint`` is still open in ``session``: a commit or a
    rollback closes it. A failed flush leaves it open, waiting for its
    rollback."""
    return _belongs_to_transaction(session.get_nested_transaction(), savepoint)
