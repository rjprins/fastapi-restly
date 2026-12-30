"""A session dependency with ``scope="function"`` is shared with the views.

FastAPI keeps one result per function and scope. So ``Depends(get_db)`` and
``Depends(get_db, scope="function")`` are two sessions in one request.
"""

import asyncio
from inspect import signature
from types import SimpleNamespace
from typing import Annotated, Any

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

import fastapi_restly as fr
from fastapi_restly.db._config import RestlyContext

pytestmark = pytest.mark.skipif(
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


def test_the_default_scope_of_the_app_next_to_a_configured_function_scope(db):
    fr.configure(**{db.setting: Depends(db.get_db, scope="function")})
    app = _app(db, "view", _adds_a_row(db, Depends(db.get_db)))

    with (
        TestClient(app) as client,
        pytest.raises(fr.exc.RestlyConfigurationError) as error,
    ):
        client.get("/items")

    assert f"{db.setting}=get_db" in str(error.value)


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


def test_use_cache_false_asks_for_a_session_of_its_own(db):
    fr.configure(**{db.setting: db.get_db})
    own = Depends(db.get_db, scope="function", use_cache=False)
    app = _app(db, "view", _adds_a_row(db, own))

    with TestClient(app) as client:
        assert client.get("/items").status_code == 200

    assert len(db.opened) == 2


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


def test_another_scope_after_the_view_registered_raises(db):
    fr.configure(**{db.setting: db.get_db})
    fr.include_view(FastAPI(), _view(db))

    fr.configure(**{db.setting: db.get_db})
    with pytest.raises(fr.exc.RestlyConfigurationError, match="before.*register"):
        fr.configure(**{db.setting: Depends(db.get_db, scope="function")})


def test_depends_without_a_function_raises(db):
    with pytest.raises(TypeError, match="Depends"):
        fr.configure(**{db.setting: Depends()})


def test_depends_of_the_other_kind_raises():
    async def async_db():
        yield None

    with RestlyContext(), pytest.raises(TypeError, match="async_session_generator"):
        fr.configure(session_generator=Depends(async_db, scope="function"))
