"""The views share the session of the app's own dependencies, or say why not.

FastAPI keeps one result per function, ``scope`` and scopes of ``Security``. So
``Depends(get_db)`` and ``Depends(get_db, scope="function")`` are two sessions
in one request.
"""

import asyncio
from inspect import signature
from types import SimpleNamespace
from typing import Annotated, Any

import fastapi
import pytest
from fastapi import APIRouter, Depends, FastAPI, Request, Security, WebSocket
from fastapi.security import OAuth2PasswordBearer, SecurityScopes
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from typing_extensions import TypeAliasType

import fastapi_restly as fr
from fastapi_restly.db._config import RestlyContext

needs_scope = pytest.mark.skipif(
    "scope" not in signature(Depends).parameters,
    reason="Depends(scope=...) needs FastAPI 0.121",
)


class Base(DeclarativeBase):
    pass


class Item(Base):
    __tablename__ = "session_scope_item"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]


@pytest.fixture(params=[False, True], ids=["sync", "async"])
def db(request, tmp_path):
    asynchronous = request.param
    opened: list[Any] = []
    # A file and no shared connection: a second session is a second transaction.
    sync_engine = create_engine(f"sqlite:///{tmp_path}/scope.db")
    Base.metadata.create_all(sync_engine)
    async_engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/scope.db")
    with RestlyContext():
        if asynchronous:
            factory = async_sessionmaker(async_engine, expire_on_commit=False)

            async def get_db():
                async with factory() as session:
                    opened.append(session)
                    yield session

        else:
            sync_factory = sessionmaker(sync_engine, expire_on_commit=False)

            def get_db():
                with sync_factory() as session:
                    opened.append(session)
                    yield session

        def names():
            with Session(sync_engine) as session:
                return sorted(session.scalars(select(Item.name)))

        yield SimpleNamespace(
            get_db=get_db,
            opened=opened,
            names=names,
            setting="async_session_generator" if asynchronous else "session_generator",
            session_type=AsyncSession if asynchronous else Session,
            restly_dep=fr.AsyncSessionDep if asynchronous else fr.SessionDep,
            view_base=fr.AsyncRestView if asynchronous else fr.RestView,
        )
    asyncio.run(async_engine.dispose())
    sync_engine.dispose()


def _adds_a_row(db, depends):
    """A dependency of the app that writes, and leaves the commit to the view."""

    def add_row(session: Annotated[db.session_type, depends]):
        session.add(Item(name="dependency"))

    return add_row


def _view(db, **settings):
    return type(
        "ItemView",
        (db.view_base,),
        {
            "__module__": __name__,
            "prefix": "/items",
            "model": Item,
            "schema": fr.schemas.ALL_COLUMNS,
            **settings,
        },
    )


def _app(db, place, add_row):
    """An app with one view, and ``add_row`` in one of the places for it."""
    dependencies = [Depends(add_row)]
    app = FastAPI(dependencies=dependencies if place == "app" else None)
    if place == "view":
        fr.include_view(app, _view(db, dependencies=dependencies))
    elif place in ("app", "attribute"):
        settings = {}
        if place == "attribute":
            settings["__annotations__"] = {"added": Annotated[None, dependencies[0]]}
        fr.include_view(app, _view(db, **settings))
    else:
        router = APIRouter(dependencies=dependencies if place == "router" else None)
        fr.include_view(router, _view(db))
        app.include_router(
            router, dependencies=dependencies if place == "include_router" else None
        )
    return app


PLACES = ["view", "attribute", "router", "include_router", "app"]


@needs_scope
@pytest.mark.parametrize("place", PLACES)
def test_a_dependency_with_the_configured_scope_shares_the_session(db, place):
    depends = Depends(db.get_db, scope="function")
    fr.configure(**{db.setting: depends})
    app = _app(db, place, _adds_a_row(db, depends))

    with TestClient(app) as client:
        response = client.post("/items", json={"name": "view"})

    assert response.status_code == 201, response.text
    assert len(db.opened) == 1
    assert db.names() == ["dependency", "view"]


@needs_scope
@pytest.mark.parametrize("place", PLACES)
def test_another_scope_than_the_configured_one_raises(db, place):
    fr.configure(**{db.setting: db.get_db})
    add_row = _adds_a_row(db, Depends(db.get_db, scope="function"))
    app = _app(db, place, add_row)

    with (
        TestClient(app) as client,
        pytest.raises(fr.exc.RestlyConfigurationError) as error,
    ):
        client.post("/items", json={"name": "view"})

    assert f'{db.setting}=Depends(get_db, scope="function")' in str(error.value)
    assert db.names() == []


@needs_scope
def test_the_default_scope_of_the_app_next_to_a_configured_function_scope(db):
    fr.configure(**{db.setting: Depends(db.get_db, scope="function")})
    app = _app(db, "view", _adds_a_row(db, Depends(db.get_db)))

    with (
        TestClient(app) as client,
        pytest.raises(fr.exc.RestlyConfigurationError) as error,
    ):
        client.get("/items")

    message = str(error.value)
    assert 'Restly uses Depends(get_db, scope="function")' in message
    assert "add_row uses Depends(get_db)." in message
    # The app already passes the right one, so the dependency has to change.
    assert "change add_row, or change what you pass" in message


@needs_scope
def test_a_plain_route_with_the_alias_of_restly_is_checked_too(db):
    fr.configure(**{db.setting: db.get_db})
    app = FastAPI()
    native = Annotated[db.session_type, Depends(db.get_db, scope="function")]

    @app.get("/both")
    def both(restly: db.restly_dep, own: native):
        return restly is own

    with (
        TestClient(app) as client,
        pytest.raises(fr.exc.RestlyConfigurationError, match="two sessions"),
    ):
        client.get("/both")


@needs_scope
def test_an_override_in_a_test_does_not_hide_the_mismatch(db):
    """A test that gives every dependency one session hides the lost write."""
    fr.configure(**{db.setting: db.get_db})
    add_row = _adds_a_row(db, Depends(db.get_db, scope="function"))
    app = _app(db, "view", add_row)
    app.dependency_overrides[db.get_db] = lambda: SimpleNamespace(add=lambda row: None)

    with (
        TestClient(app) as client,
        pytest.raises(fr.exc.RestlyConfigurationError, match="two sessions"),
    ):
        client.get("/items")


@needs_scope
def test_use_cache_false_asks_for_a_session_of_its_own(db):
    fr.configure(**{db.setting: db.get_db})
    own = Depends(db.get_db, scope="function", use_cache=False)
    app = _app(db, "view", _adds_a_row(db, own))

    with TestClient(app) as client:
        assert client.get("/items").status_code == 200

    assert len(db.opened) == 2


@needs_scope
def test_a_view_with_the_session_of_the_app_needs_no_scope(db):
    fr.configure(**{db.setting: db.get_db})
    depends = Depends(db.get_db, scope="function")
    session = Annotated[db.session_type, depends]
    view = _view(
        db,
        dependencies=[Depends(_adds_a_row(db, depends))],
        __annotations__={"session": session},
    )
    app = FastAPI()
    fr.include_view(app, view)

    with TestClient(app) as client:
        assert client.post("/items", json={"name": "view"}).status_code == 201

    assert db.names() == ["dependency", "view"]


@needs_scope
def test_another_scope_after_the_view_registered_raises(db):
    fr.configure(**{db.setting: db.get_db})
    fr.include_view(FastAPI(), _view(db))

    fr.configure(**{db.setting: db.get_db})
    with pytest.raises(fr.exc.RestlyConfigurationError, match="before.*register"):
        fr.configure(**{db.setting: Depends(db.get_db, scope="function")})


@needs_scope
def test_depends_of_the_other_kind_raises():
    async def async_db():
        yield None

    with RestlyContext(), pytest.raises(TypeError, match="async_session_generator"):
        fr.configure(session_generator=Depends(async_db, scope="function"))


ALIASES = {
    "annotated": lambda kind, depends: Annotated[kind, depends],
    "type": lambda kind, depends: TypeAliasType("SessionDep", Annotated[kind, depends]),
}


@pytest.mark.parametrize("alias", ALIASES)
@pytest.mark.parametrize(
    "options", [{}, pytest.param({"scope": "function"}, marks=needs_scope)]
)
def test_the_alias_of_the_app_shares_its_session(db, alias, options):
    depends = Depends(db.get_db, **options)
    fr.configure(**{db.setting: ALIASES[alias](db.session_type, depends)})
    app = _app(db, "view", _adds_a_row(db, depends))

    with TestClient(app) as client:
        response = client.post("/items", json={"name": "view"})

    assert response.status_code == 201, response.text
    assert len(db.opened) == 1
    assert db.names() == ["dependency", "view"]


@pytest.mark.parametrize("given", ["Annotated without Depends", "Annotated", "Depends"])
def test_a_source_without_a_generator_raises(db, given):
    sources = {
        "Annotated without Depends": Annotated[db.session_type, "a comment"],
        "Annotated": Annotated[db.session_type, Depends()],
        "Depends": Depends(),
    }
    with pytest.raises(TypeError, match=r"has no Depends\(\.\.\.\) with your session"):
        fr.configure(**{db.setting: sources[given]})


def test_an_alias_with_use_cache_false_raises(db):
    """The view would have a session of its own, next to every dependency."""
    own = Annotated[db.session_type, Depends(db.get_db, use_cache=False)]
    with pytest.raises(TypeError, match="without use_cache=False"):
        fr.configure(**{db.setting: own})


def test_the_alias_of_restly_raises(db):
    """``SessionDep`` is also a name of Restly, and that one asks Restly."""
    with pytest.raises(TypeError, match="your own application"):
        fr.configure(**{db.setting: db.restly_dep})


class Database:
    """A generator that is a method: each ``database.session`` is a new object."""

    def __init__(self, get_db):
        self.get_db = get_db

    def session(self):
        yield from self.get_db()

    async def async_session(self):
        async for session in self.get_db():
            yield session


def _method(db, database):
    return (
        database.async_session if db.session_type is AsyncSession else database.session
    )


@needs_scope
def test_a_method_with_another_scope_raises(db):
    database = Database(db.get_db)
    fr.configure(**{db.setting: _method(db, database)})
    own = Depends(_method(db, database), scope="function")
    app = _app(db, "view", _adds_a_row(db, own))

    with (
        TestClient(app) as client,
        pytest.raises(fr.exc.RestlyConfigurationError, match=r"Depends\(Database\."),
    ):
        client.post("/items", json={"name": "view"})


def test_the_same_method_can_be_configured_again_after_a_view(db):
    database = Database(db.get_db)
    fr.configure(**{db.setting: _method(db, database)})
    fr.include_view(FastAPI(), _view(db))

    fr.configure(**{db.setting: _method(db, database)})


@needs_scope
def test_the_error_for_a_generator_without_a_name(db):
    class Provider:
        if db.session_type is AsyncSession:

            async def __call__(self):
                async for session in db.get_db():
                    yield session

        else:

            def __call__(self):
                yield from db.get_db()

    provider = Provider()
    fr.configure(**{db.setting: provider})
    app = _app(db, "view", _adds_a_row(db, Depends(provider, scope="function")))

    with (
        TestClient(app) as client,
        pytest.raises(fr.exc.RestlyConfigurationError) as error,
    ):
        client.get("/items")

    assert 'Depends(..., scope="function")' in str(error.value)
    assert "0x" not in str(error.value)


def _tenant_db(db):
    """A generator that reads a security scheme, so FastAPI runs it once for
    each set of ``Security`` scopes."""
    scheme = OAuth2PasswordBearer("token", auto_error=False)
    if db.session_type is AsyncSession:

        async def tenant_db(token: Annotated[str | None, Depends(scheme)]):
            async for session in db.get_db():
                yield session

    else:

        def tenant_db(token: Annotated[str | None, Depends(scheme)]):
            yield from db.get_db()

    return tenant_db


@pytest.mark.parametrize("reads_scheme", [False, True])
@pytest.mark.parametrize("wrap", [Depends, Security])
def test_security_scopes_raise_when_fastapi_opens_two_sessions(db, reads_scheme, wrap):
    """Which of these share a session depends on the FastAPI version. So this
    compares the check with what FastAPI did, and not with a fixed answer."""
    generator = _tenant_db(db) if reads_scheme else db.get_db
    fr.configure(**{db.setting: generator})

    def add_row(
        session: Annotated[db.session_type, Depends(generator)], scopes: SecurityScopes
    ):
        session.add(Item(name="dependency"))

    options = {"scopes": ["items"]} if wrap is Security else {}
    app = FastAPI()
    fr.include_view(app, _view(db, dependencies=[wrap(add_row, **options)]))

    message = None
    with TestClient(app) as client:
        try:
            client.post("/items", json={"name": "view"})
        except fr.exc.RestlyConfigurationError as error:
            message = str(error)

    if len(db.opened) == 1:
        assert message is None
        assert db.names() == ["dependency", "view"]
    else:
        assert message is not None and "Security(" in message
        assert db.names() == []


@needs_scope
@pytest.mark.parametrize("place", ["app", "included router", "mounted app"])
@pytest.mark.parametrize("kind", ["http", "websocket"])
def test_a_plain_route_is_checked_wherever_it_is(db, place, kind):
    fr.configure(**{db.setting: db.get_db})
    own = Depends(_adds_a_row(db, Depends(db.get_db, scope="function")))
    app = FastAPI()
    router = APIRouter()
    target = {"app": app, "included router": router, "mounted app": FastAPI()}[place]

    @target.get("/x", dependencies=[own])
    def get(session: db.restly_dep):
        return None

    @target.websocket("/x", dependencies=[own])
    async def websocket(websocket: WebSocket, session: db.restly_dep):
        await websocket.accept()
        await websocket.close()

    if place == "mounted app":
        app.mount("/mounted", target)
    app.include_router(router)
    path = "/mounted/x" if place == "mounted app" else "/x"

    with (
        TestClient(app) as client,
        pytest.raises(fr.exc.RestlyConfigurationError, match="two sessions"),
    ):
        if kind == "http":
            client.get(path)
        else:
            with client.websocket_connect(path):
                pass


@pytest.mark.skipif(
    tuple(map(int, fastapi.__version__.split(".")[:2])) < (0, 123),
    reason="FastAPI before 0.123 opens a session for each set of scopes",
)
def test_a_generator_that_reads_the_token_from_the_request_shares(db):
    """The advice of the error for ``Security``, on a view where each route has
    other scopes."""
    if db.session_type is AsyncSession:

        async def tenant_db(request: Request):
            async for session in db.get_db():
                yield session

    else:

        def tenant_db(request: Request):
            yield from db.get_db()

    fr.configure(**{db.setting: tenant_db})
    scheme = OAuth2PasswordBearer("token", auto_error=False)

    def user(
        session: Annotated[db.session_type, Depends(tenant_db)],
        token: Annotated[str | None, Depends(scheme)],
        scopes: SecurityScopes,
    ):
        session.add(Item(name=scopes.scope_str))

    def with_scope(scope):
        return fr.modify_route(dependencies=[Security(user, scopes=[scope])])

    view = _view(
        db, create_endpoint=with_scope("write"), update_endpoint=with_scope("edit")
    )
    app = FastAPI()
    fr.include_view(app, view)

    with TestClient(app) as client:
        created = client.post("/items", json={"name": "view"})
        assert created.status_code == 201, created.text
        path = f"/items/{created.json()['id']}"
        assert client.patch(path, json={"name": "new"}).status_code == 200

    assert db.names() == ["edit", "new", "write"]


def test_a_dependency_can_open_a_session_of_its_own(db):
    """The advice in the docs, in place of ``use_cache=False``."""
    fr.configure(**{db.setting: db.get_db})
    if db.session_type is AsyncSession:

        async def log():
            async with fr.open_async_session() as session:
                session.add(Item(name="log"))
                await session.commit()

    else:

        def log():
            with fr.open_session() as session:
                session.add(Item(name="log"))
                session.commit()

    app = _app(db, "view", log)
    with TestClient(app) as client:
        assert client.post("/items", json={"name": None}).status_code == 422
        assert client.post("/items", json={"name": "view"}).status_code == 201

    # The first request saved nothing but its log entry.
    assert db.names() == ["log", "log", "view"]


@pytest.mark.parametrize("alias_of_restly", [False, True])
def test_the_error_names_the_dependency_with_the_other_session(db, alias_of_restly):
    """``shares`` has the session of the view, so the error is not about it."""
    generator = _tenant_db(db)
    fr.configure(**{db.setting: generator})
    own = Annotated[db.session_type, Depends(generator)]

    def shares(session: own):
        pass

    def other(session: db.restly_dep if alias_of_restly else own):
        pass

    app = FastAPI()
    dependencies = [Depends(shares), Security(other, scopes=["items"])]
    fr.include_view(app, _view(db, dependencies=dependencies))

    message = None
    with TestClient(app) as client:
        try:
            client.get("/items")
        except fr.exc.RestlyConfigurationError as error:
            message = str(error)

    if len(db.opened) == 1:
        assert message is None
        pytest.skip("this version of FastAPI shares the session here")
    assert message is not None
    name = "a dependency of your own" if alias_of_restly else "other"
    assert f"and one for {name}." in message
    assert "The cause is a Security(" in message
