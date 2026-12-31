from collections.abc import AsyncIterator, Iterator

import pytest
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession as SAAsyncSession
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session as SASession
from sqlalchemy.orm import sessionmaker

from fastapi_restly.db import configure
from fastapi_restly.db._config import _fr_config
from fastapi_restly.db._session import _async_generate_session, _generate_session
from fastapi_restly.exc import RestlyConfigurationError


@pytest.fixture(autouse=True)
def restore_session_generators():
    original_async_generator = _fr_config.async_session_generator
    original_sync_generator = _fr_config.session_generator
    yield
    _fr_config.async_session_generator = original_async_generator
    _fr_config.session_generator = original_sync_generator


def test_configure_sets_async_database_url():
    configure(async_database_url="sqlite+aiosqlite:///from-configure.db")

    assert _fr_config.async_database_url == "sqlite+aiosqlite:///from-configure.db"


def test_configure_sets_sync_database_url():
    configure(database_url="sqlite+pysqlite:///from-configure.db")

    assert _fr_config.database_url == "sqlite+pysqlite:///from-configure.db"


_SYNC = {
    "database_url": "sqlite:///from-the-url.db",
    "engine": create_engine("sqlite:///from-the-engine.db"),
    "make_session": sessionmaker(create_engine("sqlite:///from-the-factory.db")),
}
_ASYNC = {
    "async_database_url": "sqlite+aiosqlite:///from-the-url.db",
    "async_engine": create_async_engine("sqlite+aiosqlite:///from-the-engine.db"),
    "async_make_session": async_sessionmaker(
        create_async_engine("sqlite+aiosqlite:///from-the-factory.db"),
        expire_on_commit=False,
    ),
}


@pytest.mark.parametrize("sources", [_SYNC, _ASYNC], ids=["sync", "async"])
@pytest.mark.parametrize("left_out", [None, 0, 1, 2])
def test_configure_refuses_two_sources_of_one_kind(sources, left_out):
    """Restly used one and recorded the other: with a URL and an engine, the
    tests migrated the database of the URL and the app used the engine."""
    names = [name for index, name in enumerate(sources) if index != left_out]
    before = (_fr_config.database_url, _fr_config.async_database_url)

    with pytest.raises(RestlyConfigurationError) as exc_info:
        configure(**{name: sources[name] for name in names})

    assert str(exc_info.value).startswith(
        f"fr.configure() got {' and '.join(names)}. Pass only one of them"
    )
    assert (_fr_config.database_url, _fr_config.async_database_url) == before


def test_configure_takes_a_sync_and_an_async_source():
    configure(
        database_url="sqlite:///both.db",
        async_engine=create_async_engine("sqlite+aiosqlite:///both.db"),
    )

    assert _fr_config.database_url == "sqlite:///both.db"
    assert _fr_config.async_database_url is None


@pytest.mark.asyncio
async def test_async_generate_session_uses_configured_session_generator():
    yielded = []

    class DummyAsyncSession:
        is_active = False

    async def my_generator() -> AsyncIterator[SAAsyncSession]:
        yielded.append("called")
        yield DummyAsyncSession()  # type: ignore[misc]

    configure(async_session_generator=my_generator)

    sessions = []
    async for session in _async_generate_session():
        sessions.append(session)

    assert yielded == ["called"]
    assert len(sessions) == 1


def test_generate_session_uses_configured_sync_session_generator():
    yielded = []

    class DummySyncSession:
        is_active = False

    def my_generator() -> Iterator[SASession]:
        yielded.append("called")
        yield DummySyncSession()  # type: ignore[misc]

    configure(session_generator=my_generator)

    sessions = list(_generate_session())

    assert yielded == ["called"]
    assert len(sessions) == 1
