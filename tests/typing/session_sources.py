"""What ``fr.configure()`` accepts as the source of the sessions."""

from collections.abc import AsyncIterator, Iterator
from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

import fastapi_restly as fr


def get_db() -> Iterator[Session]:
    with Session() as session:
        yield session


async def get_async_db() -> AsyncIterator[AsyncSession]:
    async with AsyncSession() as session:
        yield session


SessionDep = Annotated[Session, Depends(get_db)]
AsyncSessionDep = Annotated[AsyncSession, Depends(get_async_db)]

fr.configure(session_generator=get_db)
fr.configure(session_generator=SessionDep)
fr.configure(session_generator=Depends(get_db, scope="function"))
fr.configure(async_session_generator=get_async_db)
fr.configure(async_session_generator=AsyncSessionDep)
fr.configure(async_session_generator=Depends(get_async_db, scope="function"))

# The other kind of session is an error. mypy's warn_unused_ignores fails here
# if the annotation starts to accept it.
fr.configure(async_session_generator=get_db)  # type: ignore[arg-type]
fr.configure(async_session_generator=SessionDep)  # type: ignore[arg-type]
