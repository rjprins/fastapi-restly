from collections.abc import AsyncIterator, Callable, Iterator
from contextvars import ContextVar, Token
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession as SA_AsyncSession
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Session as SA_Session
from sqlalchemy.orm import sessionmaker


class RestlyContext:
    """Private container for Restly runtime state used by tests and internals."""

    __slots__ = (
        "async_database_url",
        "async_make_session",
        "database_configuration_locked",
        "registered_session_dependencies",
        "test_async_make_session",
        "test_make_session",
        "database_url",
        "make_session",
        "async_session_generator",
        "session_generator",
        "session_depends",
        "warn_on_misuse",
        "warn_on_uncommitted",
    )

    async_database_url: str | None
    async_make_session: async_sessionmaker[Any] | None
    database_configuration_locked: bool
    registered_session_dependencies: set[str]
    #: Set by the test fixtures for the duration of a test. The app's dependency
    #: overrides and open_session() use these factories before application sources.
    test_make_session: sessionmaker[Any] | None
    test_async_make_session: async_sessionmaker[Any] | None
    database_url: str | None
    make_session: sessionmaker[Any] | None
    async_session_generator: Callable[..., AsyncIterator[SA_AsyncSession]] | None
    session_generator: Callable[..., Iterator[SA_Session]] | None
    #: The ``Depends(...)`` that ``fr.configure()`` got for a generator, by the
    #: name of the setting. A generator passed as a plain function has no entry.
    session_depends: dict[str, Any]
    warn_on_misuse: bool
    warn_on_uncommitted: bool

    def __init__(self) -> None:
        self.async_database_url = None
        self.async_make_session = None
        self.database_configuration_locked = False
        self.registered_session_dependencies = set()
        self.test_make_session = None
        self.test_async_make_session = None
        self.database_url = None
        self.make_session = None
        self.async_session_generator = None
        self.session_generator = None
        self.session_depends = {}
        self.warn_on_misuse = False
        self.warn_on_uncommitted = True

    def __enter__(self) -> "RestlyContext":
        token = _restly_context_ctx.set(self)
        _restly_context_token_stack.set(_restly_context_token_stack.get() + (token,))
        return self

    def __exit__(self, *exc_info: object) -> None:
        token_stack = _restly_context_token_stack.get()
        if not token_stack:
            raise RuntimeError("RestlyContext was exited without being entered.")
        token = token_stack[-1]
        _restly_context_token_stack.set(token_stack[:-1])
        _restly_context_ctx.reset(token)


_default_context = RestlyContext()
_restly_context_ctx: ContextVar[RestlyContext | None] = ContextVar(
    "fastapi_restly_context", default=None
)
_restly_context_token_stack: ContextVar[tuple[Token[RestlyContext | None], ...]] = (
    ContextVar("fastapi_restly_context_token_stack", default=())
)


def _get_restly_context() -> RestlyContext:
    return _restly_context_ctx.get() or _default_context


class _FRConfigProxy:
    def __getattr__(self, name: str):
        return getattr(_get_restly_context(), name)

    def __setattr__(self, name: str, value):
        setattr(_get_restly_context(), name, value)


_fr_config = _FRConfigProxy()
