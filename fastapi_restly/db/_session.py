import warnings
import weakref
from collections.abc import AsyncIterator, Callable, Iterator
from functools import partial
from inspect import (
    Parameter,
    Signature,
    isasyncgenfunction,
    isgeneratorfunction,
    signature,
    unwrap,
)
from typing import TYPE_CHECKING, Annotated, Any, cast, get_args, get_origin

import typing_extensions
from fastapi import Depends, FastAPI
from fastapi.params import Depends as DependsParam
from sqlalchemy import Connection, Engine, MetaData, create_engine, event
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.ext.asyncio import AsyncSession as SA_AsyncSession
from sqlalchemy.orm import DeclarativeBase, SessionTransaction, sessionmaker
from sqlalchemy.orm import Session as SA_Session
from starlette.requests import HTTPConnection

from .._routes import dependants, iter_routes, matched_route, sharing_key
from ..exc import (
    RestlyConfigurationError,
    RestlyExpireOnCommitWarning,
    RestlyUncommittedChangesWarning,
)
from ._config import _fr_config
from ._engine_defaults import apply_connect_hooks, engine_options

if TYPE_CHECKING:
    from typing_extensions import TypeForm
else:
    # The type of an Annotated alias. typing_extensions has it since 4.13.
    TypeForm = getattr(typing_extensions, "TypeForm", type)


def _setup_async_database_connection(
    async_database_url: str | None = None,
    *,
    async_engine: AsyncEngine | None = None,
    async_make_session: async_sessionmaker[Any] | None = None,
) -> async_sessionmaker[Any]:
    if not async_make_session:
        if not async_engine:
            async_engine = create_async_engine(
                async_database_url,  # type: ignore[arg-type]
                **engine_options(async_database_url),  # type: ignore[arg-type]
            )
            apply_connect_hooks(async_engine)
        async_make_session = async_sessionmaker(
            bind=async_engine, expire_on_commit=False
        )

    factory_kw = getattr(async_make_session, "kw", None)
    if factory_kw is not None and factory_kw.get("expire_on_commit", True):
        warnings.warn(
            "The async session factory passed to fr.configure() has "
            "expire_on_commit=True. Restly's write handlers commit inside the "
            "request, so the commit expires every loaded attribute on the "
            "object the response is built from. Reading one back then happens in "
            "plain async context, where SQLAlchemy raises MissingGreenlet: always "
            "in the response serializer, and earlier too if an after_action_commit hook "
            "reads the committed object. Pass expire_on_commit=False to your "
            "async_sessionmaker.",
            RestlyExpireOnCommitWarning,
            stacklevel=3,
        )

    _fr_config.async_database_url = async_database_url
    _fr_config.async_make_session = async_make_session
    return async_make_session


def _setup_database_connection(
    database_url: str | None = None,
    *,
    engine: Engine | None = None,
    make_session: sessionmaker[Any] | None = None,
) -> sessionmaker[Any]:
    if make_session is None:
        if engine is None:
            # create_engine is overloaded, so the options splat costs pyright
            # the return type; the cast restores it.
            engine = cast(
                Engine,
                create_engine(
                    database_url,  # type: ignore[arg-type]
                    **engine_options(database_url),  # type: ignore[arg-type]
                ),
            )
            apply_connect_hooks(engine)
        make_session = sessionmaker(bind=engine, expire_on_commit=False)

    _fr_config.database_url = database_url
    _fr_config.make_session = make_session
    return make_session


async def _health() -> dict[str, str]:
    """Liveness response for the route ``fr.configure(health=...)`` mounts."""
    return {"status": "ok"}


def _register_health_route(app: FastAPI, path: str) -> None:
    """Mount the liveness endpoint at ``path``.

    Skips if ``app`` already has a route at that path, whatever its method: a
    repeated :func:`configure` call does not mount a second one, and an
    application's own endpoint there is left in place.
    """
    if any(getattr(route, "path", None) == path for route in iter_routes(app.routes)):
        return
    # name= keeps the private handler out of the generated operationId.
    app.add_api_route(path, _health, methods=["GET"], name="health")


def _is_generator(call: Any, check: Callable[[Any], bool]) -> bool:
    """Whether ``check``, such as ``isasyncgenfunction``, is true for
    ``call``, as FastAPI tells the kind of a dependency: also through
    ``functools.partial``, a decorator that uses ``functools.wraps``, or the
    ``__call__`` method of an object."""
    if call is None:
        return False
    for candidate in (call, getattr(call, "__call__", None)):
        while isinstance(candidate, partial):
            candidate = candidate.func
        if candidate is not None and (check(candidate) or check(unwrap(candidate))):
            return True
    return False


def _session_source(name: str, given: Any) -> tuple[Any, Any]:
    """The generator in ``given``, and the ``Depends(...)`` around it or ``None``.

    ``given`` is what ``fr.configure()`` got: a generator, a ``Depends(...)``,
    or an ``Annotated`` alias with a ``Depends(...)``. The ``Depends(...)`` is
    kept as it is, so Restly depends on the session as the application does.
    """
    depends = getattr(given, "__value__", given)  # type SessionDep = Annotated[...]
    if get_origin(depends) is Annotated:
        found = [item for item in get_args(depends) if isinstance(item, DependsParam)]
        depends = found[-1] if found else DependsParam()  # the last, as in FastAPI
    if not isinstance(depends, DependsParam):
        return given, None
    if depends.dependency is None:
        raise TypeError(
            f"fr.configure({name}=...) got {given!r}, which has no Depends(...) "
            "with your session generator in it."
        )
    if isinstance(depends.dependency, _SyncSessionDependency | _AsyncSessionDependency):
        raise TypeError(
            f"fr.configure({name}=...) got the session dependency of Restly, "
            "fr.SessionDep or fr.AsyncSessionDep. Pass the one of your own "
            "application: it tells Restly where the sessions come from."
        )
    if not depends.use_cache:
        raise TypeError(
            f"fr.configure({name}=...) got a Depends(..., use_cache=False), so a "
            "view could not share its session with your dependencies. Pass one "
            "without use_cache=False."
        )
    return depends.dependency, depends


def _reject_two_sources(**sources: Any) -> None:
    """Raise when more than one of ``sources`` is set. Restly would use one, and
    the tests could migrate the database of another."""
    given = [name for name, source in sources.items() if source is not None]
    if len(given) > 1:
        raise RestlyConfigurationError(
            f"fr.configure() got {' and '.join(given)}. Pass only one of them, "
            "because each one names a database."
        )


def configure(
    app: FastAPI | None = None,
    *,
    async_database_url: str | None = None,
    async_engine: AsyncEngine | None = None,
    async_make_session: async_sessionmaker[Any] | None = None,
    database_url: str | None = None,
    engine: Engine | None = None,
    make_session: sessionmaker[Any] | None = None,
    async_session_generator: Callable[..., AsyncIterator[SA_AsyncSession]]
    | TypeForm[SA_AsyncSession]
    | None = None,
    session_generator: Callable[..., Iterator[SA_Session]]
    | TypeForm[SA_Session]
    | None = None,
    warn_on_misuse: bool | None = None,
    warn_on_uncommitted: bool | None = None,
    health: str | None = None,
) -> None:
    """Configure FastAPI-Restly. Call it at startup. A second call replaces
    only the sources that it names, for every app in the process.

    Async support comes from ``async_database_url``, ``async_engine``,
    ``async_make_session`` or ``async_session_generator``; sync support from
    ``database_url``, ``engine``, ``make_session`` or
    ``session_generator``. Pass one async and one sync source if the
    application uses both. A URL, an engine and a sessionmaker each name the
    database, so pass only one of these three for each kind.

    A URL is the one form Restly builds an engine from, and that engine gets
    defaults suited to a web application: ``StaticPool`` for in-memory SQLite,
    ``PRAGMA foreign_keys=ON`` on every SQLite connection, and on PostgreSQL
    ``pool_pre_ping``, ``pool_recycle`` and each session in UTC. Pool sizing is
    left alone, and so is anything written into the database itself, which is
    why ``journal_mode=WAL`` is not among them. Every other form is used as
    given, so passing ``engine=`` declines all of this.

    Restly owns the commit: the CRUD handlers and ``write_action`` run
    ``before_action_commit`` -> commit -> ``after_action_commit`` around your domain logic. A
    custom session generator constructs, yields, and cleans up, and must not
    commit. A custom write route brackets its mutation with ``write_action(...)``
    or commits the session itself.

    Configure custom generators before registering routes that use ``SessionDep``
    or ``AsyncSessionDep``. FastAPI resolves the generator as a sub-dependency,
    sharing its cached session with the application's own dependencies. For
    FastAPI, ``Depends(get_db)`` and ``Depends(get_db, scope="function")`` are
    two sessions. So pass what the application uses: its ``Annotated`` alias,
    such as ``SessionDep``, or the same ``Depends(...)``. A route that uses the
    session of Restly raises
    :class:`~fastapi_restly.exc.RestlyConfigurationError` at a request that
    gets two sessions from the generator.
    Explicit view dependencies remain as declared. Generators used outside a
    request through ``open_session()`` or ``open_async_session()`` must be callable
    without arguments.

    :func:`fastapi_restly.testing.configure_tests` freezes the database sources
    for the rest of that pytest process, so configure the application before
    enabling managed testing; changing them afterwards raises.

    :param app: Application to install the health route on. Restly also
        checks its OpenAPI spec for two classes with the same name (see
        :class:`~fastapi_restly.exc.RestlyDuplicateSchemaNameWarning`).
    :param async_database_url: Async URL to build an
        :class:`~sqlalchemy.ext.asyncio.AsyncEngine` from.
    :param async_engine: Async engine to use as given.
    :param async_make_session: ``async_sessionmaker`` to use as given.
    :param database_url: Sync URL to build an
        :class:`~sqlalchemy.engine.Engine` from.
    :param engine: Sync engine to use as given.
    :param make_session: ``sessionmaker`` to use as given.
    :param async_session_generator: Callable yielding the
        :class:`~sqlalchemy.ext.asyncio.AsyncSession` for each request, a
        ``Depends(...)`` of it, or an ``Annotated`` alias with that
        ``Depends(...)``.
    :param session_generator: Callable yielding the
        :class:`~sqlalchemy.orm.Session` for each request, a
        ``Depends(...)`` of it, or an ``Annotated`` alias with that
        ``Depends(...)``.
    :param warn_on_misuse: Emit
        :class:`~fastapi_restly.exc.RestlyMisuseWarning` when ``include_view``
        registers a view with an endpoint method override that calls neither
        its ``handle_<verb>`` handler nor the endpoint method of its base, a
        direct ``session.commit()`` in a CRUD view, a scalar foreign key typed as an
        ``IDRef`` / ``IDSchema`` reference instead of ``fr.MustExist``, or a
        writable field on a column that the model sets (``init=False`` with a
        default). It also warns when a view is registered twice on the same
        parent. Off by default; set it before registering views.
    :param warn_on_uncommitted: Emit
        :class:`~fastapi_restly.exc.RestlyUncommittedChangesWarning` when a
        request finishes with uncommitted changes. On by default. Suppress one
        deliberate case with ``session.info["_fr_suppress_uncommitted"] = True``
        rather than turning the check off.
    :param health: Path to mount a liveness endpoint on, such as ``"/health"``.
        It answers ``200`` with ``{"status": "ok"}``, appears in the OpenAPI
        schema, and makes no database round-trip. Off unless set, and requires
        ``app``. A route already mounted at that path is left in place.
        Readiness is a separate endpoint of your own, not a mode of this one.
    :raises TypeError: No setup argument was given, or a generator was passed
        to the parameter of the other kind: async to ``session_generator`` or
        sync to ``async_session_generator``. Or an alias or a ``Depends(...)``
        has no generator in it, is the one of Restly, or has
        ``use_cache=False``.
    :raises RestlyConfigurationError: Two of the URL, the engine and the
        sessionmaker of one kind were given, ``health`` is not an absolute path
        or was passed without ``app``, a generator changed after route registration, or
        the database configuration changed after ``configure_tests()`` recorded it.
    """
    configures_database = any(
        (
            async_database_url is not None,
            async_engine is not None,
            async_make_session is not None,
            database_url is not None,
            engine is not None,
            make_session is not None,
            async_session_generator is not None,
            session_generator is not None,
        )
    )
    if configures_database and _fr_config.database_configuration_locked:
        raise RestlyConfigurationError(
            "Restly's database configuration cannot be changed after "
            "fr.testing.configure_tests() recorded it. This is often a "
            "per-test factory fixture (e.g. a @pytest.fixture that calls "
            "create_app(...) again for every test) calling fr.configure() "
            "after collection. Build the application once in conftest.py "
            "before calling configure_tests(), and do not reconfigure its "
            "database later during collection or application lifespan "
            "startup."
        )

    if not any(
        (
            configures_database,
            warn_on_misuse is not None,
            warn_on_uncommitted is not None,
            health is not None,
            app is not None,
        )
    ):
        raise TypeError("fr.configure() requires at least one setup argument.")

    _reject_two_sources(
        async_database_url=async_database_url,
        async_engine=async_engine,
        async_make_session=async_make_session,
    )
    _reject_two_sources(
        database_url=database_url, engine=engine, make_session=make_session
    )

    async_session_generator, async_depends = _session_source(
        "async_session_generator", async_session_generator
    )
    session_generator, sync_depends = _session_source(
        "session_generator", session_generator
    )

    # Before 0.13, session_generator was the async parameter. An async
    # generator passed to it now would otherwise fail only at the first request.
    if _is_generator(session_generator, isasyncgenfunction):
        raise TypeError(
            "fr.configure(session_generator=...) got an async generator. "
            "session_generator takes a sync generator that yields a Session. "
            "Pass an async generator as async_session_generator. Before 0.13, "
            "session_generator was the async parameter."
        )
    if _is_generator(async_session_generator, isgeneratorfunction):
        raise TypeError(
            "fr.configure(async_session_generator=...) got a sync generator. "
            "async_session_generator takes an async generator that yields an "
            "AsyncSession. Pass a sync generator as session_generator."
        )

    session_sources = {
        "async_session_generator": (async_session_generator, async_depends),
        "session_generator": (session_generator, sync_depends),
    }
    for name, (generator, depends) in session_sources.items():
        if (
            generator is not None
            and name in _fr_config.registered_session_dependencies
            and (
                generator != getattr(_fr_config, name)
                or _scope_of(depends) != _scope_of(_fr_config.session_depends.get(name))
            )
        ):
            raise RestlyConfigurationError(
                f"Configure {name} before registering routes that use Restly's "
                "session dependency. FastAPI has already built their dependency "
                "graphs. Move fr.configure() before route registration. For "
                "tests, use app.dependency_overrides instead."
            )

    # Validate before applying anything, so a bad health path cannot leave a
    # half-configured process behind.
    if health is not None:
        if not health.startswith("/"):
            raise RestlyConfigurationError(
                f"fr.configure(health={health!r}) needs a path starting with "
                "'/', such as '/health'."
            )
        if app is None:
            raise RestlyConfigurationError(
                f"fr.configure(health={health!r}) also needs the app to mount "
                "the route on: fr.configure(app, health=...)."
            )

    if warn_on_misuse is not None:
        _fr_config.warn_on_misuse = warn_on_misuse
    if warn_on_uncommitted is not None:
        _fr_config.warn_on_uncommitted = warn_on_uncommitted
    if (
        async_database_url is not None
        or async_engine is not None
        or async_make_session is not None
    ):
        _setup_async_database_connection(
            async_database_url=async_database_url,
            async_engine=async_engine,
            async_make_session=async_make_session,
        )
    if database_url is not None or engine is not None or make_session is not None:
        _setup_database_connection(
            database_url=database_url, engine=engine, make_session=make_session
        )
    for name, (generator, depends) in session_sources.items():
        if generator is not None:
            setattr(_fr_config, name, generator)
            _fr_config.session_depends[name] = depends
    if app is not None:
        from ..views._openapi_names import _ensure_patched

        # The check for two classes with the same name in OpenAPI.
        _ensure_patched(app)
        if health is not None:
            _register_health_route(app, health)


def _active_make_session():
    """The sync factory in force: a test's, if one installed it."""
    return _fr_config.test_make_session or _fr_config.make_session


def _active_async_make_session():
    """The async factory in force: a test's, if one installed it."""
    return _fr_config.test_async_make_session or _fr_config.async_make_session


def get_async_engine() -> AsyncEngine:
    """Return the async engine registered via configure()."""
    if _fr_config.async_make_session is None:
        raise RestlyConfigurationError(
            "Call fr.configure() before using get_async_engine()."
        )
    # This is a read-only lookup of application configuration. Test overrides may
    # be bound to a pinned connection or deliberately refuse session creation;
    # neither changes the engine that configure() registered.
    bind = _fr_config.async_make_session.kw["bind"]
    if isinstance(bind, AsyncConnection):
        return bind.engine
    return bind


def get_engine() -> Engine:
    """Return the sync engine registered via configure()."""
    if _fr_config.make_session is None:
        raise RestlyConfigurationError("Call fr.configure() before using get_engine().")
    bind = _active_make_session().kw["bind"]
    # Under restly_session the factory is bound to a pinned Connection; resolve
    # its engine so this keeps returning the real Engine.
    if isinstance(bind, Connection):
        return bind.engine
    return bind


def _resolve_metadata(base_or_metadata: type[DeclarativeBase] | MetaData) -> MetaData:
    if isinstance(base_or_metadata, MetaData):
        return base_or_metadata
    metadata = getattr(base_or_metadata, "metadata", None)
    if isinstance(metadata, MetaData):
        return metadata
    raise TypeError(
        "create_all() expects a DeclarativeBase subclass or a MetaData; got "
        f"{base_or_metadata!r}"
    )


def create_all(base_or_metadata: type[DeclarativeBase] | MetaData) -> None:
    """Create all tables for ``base_or_metadata`` on the configured sync engine.

    A dev/demo convenience over ``metadata.create_all(engine)`` so a quickstart
    can create its schema without reaching for the raw engine::

        fr.db.create_all(Base)  # or fr.db.create_all(Base.metadata)

    Accepts a ``DeclarativeBase`` subclass (its ``.metadata`` is used) or a
    ``MetaData``. Requires :func:`configure` first. Use Alembic migrations in
    production.
    """
    metadata = _resolve_metadata(base_or_metadata)
    if _fr_config.make_session is None:
        raise RestlyConfigurationError("Call fr.configure() before using create_all().")
    # Create against the configured bind: the engine in production, or the pinned
    # Connection under restly_session so the schema is visible to the test's
    # isolated sessions instead of silently landing on a throwaway connection.
    metadata.create_all(_active_make_session().kw["bind"])


async def async_create_all(base_or_metadata: type[DeclarativeBase] | MetaData) -> None:
    """Async equivalent of :func:`create_all`, on the configured async engine.

    Usage::

        await fr.db.async_create_all(Base)
    """
    metadata = _resolve_metadata(base_or_metadata)
    if _fr_config.async_make_session is None:
        raise RestlyConfigurationError(
            "Call fr.configure() before using async_create_all()."
        )
    bind = _active_async_make_session().kw["bind"]
    if isinstance(bind, AsyncConnection):
        # Under restly_async_session: create on the pinned connection, inside the
        # outer transaction, so the tables are visible to the test's sessions.
        await bind.run_sync(metadata.create_all)
    else:
        async with bind.begin() as conn:
            await conn.run_sync(metadata.create_all)


def _should_warn_uncommitted() -> bool:
    """The uncommitted-changes check applies whenever ``warn_on_uncommitted`` is
    on. Restly owns the commit, so changes still pending when a request ends are
    the tell of a custom write route that never committed.
    """
    return _fr_config.warn_on_uncommitted


#: The flag of a session that flushed changes and did not commit them yet.
_UNCOMMITTED = "_fr_uncommitted"
#: The value of the flag when each open savepoint began.
_UNCOMMITTED_AT_SAVEPOINT = "_fr_uncommitted_at_savepoint"


def _mark_uncommitted(session: SA_Session, flush_context: Any = None) -> None:
    session.info[_UNCOMMITTED] = True


def _remember_uncommitted(session: SA_Session, transaction: SessionTransaction) -> None:
    """Keep the flag when a savepoint begins, for its rollback.

    ``begin_nested()`` flushes what is pending before SQLAlchemy calls this,
    so the flag includes that flush.
    """
    if transaction.nested:
        saved = session.info.setdefault(
            _UNCOMMITTED_AT_SAVEPOINT, weakref.WeakKeyDictionary()
        )
        saved[transaction] = session.info.get(_UNCOMMITTED, False)


def _clear_committed(session: SA_Session) -> None:
    """The commit leaves nothing uncommitted. The release of a savepoint is
    not a commit: its changes are still uncommitted."""
    if not session.in_nested_transaction():
        session.info.pop(_UNCOMMITTED, None)


def _restore_rolled_back(session: SA_Session, transaction: SessionTransaction) -> None:
    """The rollback of the transaction leaves nothing uncommitted. The
    rollback of a savepoint undoes only what was flushed in it, so the flag
    gets its value from when the savepoint began."""
    # A failed flush reports its own transaction, inside the one that it
    # rolled back.
    while transaction.parent is not None and not transaction.nested:
        transaction = transaction.parent
    saved = session.info.get(_UNCOMMITTED_AT_SAVEPOINT, {})
    if transaction.nested and saved.get(transaction):
        session.info[_UNCOMMITTED] = True
    else:
        session.info.pop(_UNCOMMITTED, None)


def _arm_uncommitted_warning(session: SA_AsyncSession | SA_Session) -> None:
    """Register flush/commit/rollback listeners so an uncommitted flush at the
    end of a request can be detected. Async sessions delegate to a sync
    ``Session``; that is where ORM events fire (and whose ``info`` is shared).
    """
    if not _should_warn_uncommitted():
        return
    target = getattr(session, "sync_session", session)
    try:
        event.listen(target, "after_flush", _mark_uncommitted)
        event.listen(target, "after_transaction_create", _remember_uncommitted)
        event.listen(target, "after_commit", _clear_committed)
        event.listen(target, "after_soft_rollback", _restore_rolled_back)
    except Exception:
        # Best-effort dev aid: unusual sessions (test stubs, or session types
        # without ORM flush events) opt out. Never break a request.
        pass


def _warn_if_uncommitted(session: SA_AsyncSession | SA_Session) -> None:
    """Warn if the request is ending with changes that were flushed but never
    committed (the ``_fr_uncommitted`` flag), or added but never flushed
    (``new``/``dirty``/``deleted``) -- all about to be rolled back. Called only
    on the success path; an endpoint that raised never reaches this point.
    """
    if not _should_warn_uncommitted():
        return
    target = getattr(session, "sync_session", session)
    try:
        if target.info.get("_fr_suppress_uncommitted"):
            return
        uncommitted = bool(
            target.info.get(_UNCOMMITTED)
            or target.new
            or target.dirty
            or target.deleted
        )
    except Exception:
        return  # unusual session -> opt out silently
    if uncommitted:
        warnings.warn(
            "Request finished with uncommitted changes in the database session; "
            "they will be rolled back when the session closes. A custom write "
            "route must commit its changes -- bracket the mutation with "
            "write_action(...) (the framework then commits), or reuse "
            "handle_<verb>(). Only if the rollback is intentional (e.g. a "
            "validate-then-rollback dry run), suppress the warning for that "
            'route with session.info["_fr_suppress_uncommitted"] = True.',
            RestlyUncommittedChangesWarning,
            stacklevel=2,
        )


async def _async_generate_session() -> AsyncIterator[SA_AsyncSession]:
    """FastAPI dependency for async database session."""
    if _fr_config.test_async_make_session is not None:
        async with _fr_config.test_async_make_session() as session:
            yield session
        return
    if _fr_config.async_session_generator is not None:
        async for session in _fr_config.async_session_generator():
            yield session
        return
    if _fr_config.async_make_session is None:
        raise RestlyConfigurationError(
            "Call fr.configure() before using AsyncSessionDep."
        )

    # FastAPI does not support contextmanagers as dependency directly,
    # but it does support generators. Restly owns the commit (the handle
    # design runs it inside ``handle_<verb>`` / ``write_action``), so this
    # dependency only manages the session lifecycle: the context manager rolls
    # back and closes on the way out, and any change a custom route flushed but
    # never committed is discarded (and warned about).
    async with _fr_config.async_make_session() as session:
        yield session


def _session_dependency(dependency: Callable[..., Any]) -> Any:
    depends = cast(Callable[..., Any], Depends)
    if "scope" in signature(Depends).parameters:
        return depends(dependency, scope="function")
    return depends(dependency)


def _generate_session() -> Iterator[SA_Session]:
    """FastAPI dependency for sync database session."""
    # A test's session source wins over everything, including a generator and
    # anything reconfigured after the test started.
    if _fr_config.test_make_session is not None:
        with _fr_config.test_make_session() as session:
            yield session
        return
    if _fr_config.session_generator is not None:
        for session in _fr_config.session_generator():
            yield session
        return
    if _fr_config.make_session is None:
        raise RestlyConfigurationError("Call fr.configure() before using SessionDep.")

    with _fr_config.make_session() as session:
        yield session


def _scope_of(depends: Any) -> str:
    """The FastAPI scope of a ``Depends(...)``, or of FastAPI's record of one.
    ``None``, for a plain generator, has FastAPI's default."""
    return getattr(depends, "scope", None) or "request"


def _require_one_session(connection: HTTPConnection, generator_name: str) -> None:
    """Refuse a request that gets two sessions from the configured generator.

    The dependencies of the application then have one session and the view
    another, and the view commits without the changes of the dependencies.

    It runs at the request, because only then the route has the dependencies
    of the app and of every router. ``Depends(..., use_cache=False)`` asks for
    a session of its own, so it does not count.
    """
    source = getattr(_fr_config, generator_name)
    route = matched_route(connection.scope)
    dependant = getattr(route, "dependant", None)
    if source is None or dependant is None:
        return
    # For each session: the dependencies that use it.
    sessions: dict[Any, list[tuple[Any, Any]]] = {}
    for user in dependants(dependant):
        for use in user.dependencies:
            if use.call == source and use.use_cache:
                sessions.setdefault(sharing_key(use), []).append((use, user.call))
    if len(sessions) > 1:
        raise RestlyConfigurationError(
            _two_sessions_message(generator_name, route, list(sessions.values()))
        )


def _two_sessions_message(
    generator_name: str, route: Any, sessions: list[list[tuple[Any, Any]]]
) -> str:
    def name_of(function: Any) -> str:
        # The name inside a function is create_app.<locals>.get_db.
        return getattr(function, "__qualname__", "").rpartition("<locals>.")[2]

    def written(scope: str) -> str:
        return f"Depends({generator or '...'}" + (
            ")" if scope == "request" else f', scope="{scope}")'
        )

    generator = name_of(getattr(_fr_config, generator_name))
    given = _fr_config.session_depends.get(generator_name)
    restly_scope = _scope_of(given)
    # The sessions without Restly. There is none when the application uses
    # fr.SessionDep below a Security(...).
    restly = (_SyncSessionDependency, _AsyncSessionDependency)
    others = [
        users[0]
        for users in sessions
        if not any(isinstance(user, restly) for _, user in users)
    ]
    # Another scope first: the Security scopes only matter within one scope.
    others.sort(key=lambda other: _scope_of(other[0]) == restly_scope)
    use, user = others[0] if others else (given, None)
    scope, owner = _scope_of(use), name_of(user) or "a dependency of your own"
    start = (
        f"The route {getattr(route, 'path', '')} gets two sessions from "
        f"{generator or 'your session generator'}: one for Restly, and one for "
        f"{owner}. A commit on one does not save what the other changed."
    )
    if scope == restly_scope:
        return (
            f"{start} The cause is a Security(..., scopes=[...]): FastAPI can open "
            "one session for each set of scopes. With FastAPI before 0.123, upgrade "
            f"FastAPI. Get the session with {written(scope)}, not with Security(...). "
            "Your session generator must also not depend on a security scheme, such "
            "as OAuth2PasswordBearer, or on SecurityScopes, not even through another "
            "dependency. It can read the token from the request and check it there."
        )
    start = (
        f"{start} Restly uses {written(restly_scope)}, and {owner} uses "
        f"{written(scope)}. FastAPI shares a session only between dependencies "
        "with the same scope."
    )
    if given is not None:
        return (
            f"{start} Use the same one in both places: change {owner}, or change "
            f"what you pass to fr.configure({generator_name}=...)."
        )
    return (
        f"{start} Pass to fr.configure() what your own code uses: the Annotated "
        f"alias of your session, as in {generator_name}=SessionDep, or "
        f"{generator_name}={written(scope)}. If your code uses both scopes, use one "
        "of them everywhere."
    )


class _SyncSessionDependency:
    @property
    def __signature__(self) -> Signature:
        return _session_signature("session_generator", _generate_session, SA_Session)

    def __call__(
        self, session: SA_Session, connection: HTTPConnection
    ) -> Iterator[SA_Session]:
        _require_one_session(connection, "session_generator")
        _arm_uncommitted_warning(session)
        yield session
        _warn_if_uncommitted(session)


class _AsyncSessionDependency:
    @property
    def __signature__(self) -> Signature:
        return _session_signature(
            "async_session_generator", _async_generate_session, SA_AsyncSession
        )

    async def __call__(
        self, session: SA_AsyncSession, connection: HTTPConnection
    ) -> AsyncIterator[SA_AsyncSession]:
        _require_one_session(connection, "async_session_generator")
        _arm_uncommitted_warning(session)
        yield session
        _warn_if_uncommitted(session)


def _session_signature(
    generator_name: str, default: Callable[..., Any], session_type: type
) -> Signature:
    """Bind the source when FastAPI builds a route's dependency graph.

    The public alias keeps one callable identity. Its source is a sub-dependency,
    so FastAPI shares its cached session with the application. Reading the active
    context here also keeps app factories from mutating a global function
    signature when they configure different generators.
    """
    _fr_config.registered_session_dependencies.add(generator_name)
    source = getattr(_fr_config, generator_name)
    if source is None:
        dependency = _session_dependency(default)
    else:
        dependency = _fr_config.session_depends.get(generator_name) or Depends(source)
    return Signature(
        [
            Parameter(
                "session",
                Parameter.KEYWORD_ONLY,
                default=dependency,
                annotation=session_type,
            ),
            Parameter("connection", Parameter.KEYWORD_ONLY, annotation=HTTPConnection),
        ]
    )


SessionDep = Annotated[SA_Session, _session_dependency(_SyncSessionDependency())]
AsyncSessionDep = Annotated[
    SA_AsyncSession, _session_dependency(_AsyncSessionDependency())
]
