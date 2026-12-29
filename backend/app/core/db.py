"""Database engine and session wiring.

Every engine setting comes from app.core.config, so pool size or SQL echo can be tuned
per environment without a code change.
"""

import logging
from collections.abc import AsyncGenerator
from typing import Annotated

from fastapi import Depends, status
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.errors import DomainError

logger = logging.getLogger(__name__)

# One engine per process. It holds the connection pool, so creating it per request
# would defeat pooling entirely.
engine = create_async_engine(
    settings.database_url,
    echo=settings.db_echo,
    pool_size=settings.db_pool_size,
    max_overflow=settings.db_max_overflow,
    pool_timeout=settings.db_pool_timeout_seconds,
    pool_recycle=settings.db_pool_recycle_seconds,
    pool_pre_ping=True,  # check a pooled connection is alive before handing it out
)

SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


def violated_constraint(exc: IntegrityError) -> str | None:
    """The name of the constraint an IntegrityError broke, as Postgres reported it.

    A service that turns a violation into a domain error ("that email is taken") must
    check it is the constraint it means: a CHECK or a foreign key failing in the same
    statement is a different problem, and should not be reported as that one. asyncpg's
    own exception, which carries the name, is the driver error's cause.
    """
    return getattr(getattr(exc.orig, "__cause__", None), "constraint_name", None)


class DatabaseUnavailableError(DomainError):
    """Postgres is down, restarting, or too busy to answer.

    503, not 500: nothing is wrong with the request or this code, and trying again later
    will work. The message does not say "nothing was saved": a connection lost during a
    commit leaves that unknown.
    """

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "database_unavailable"

    def __init__(self) -> None:
        super().__init__("The database is not answering right now. Try again shortly.")


# Postgres gives every error a five-character code; the first two are its class. These
# are the classes that pass with time. Any other means the statement itself is wrong.
_TEMPORARY_SQLSTATE_CLASSES = {
    "08",  # connection lost
    "40",  # deadlock: Postgres cancelled this transaction to let another finish
    "53",  # out of connections, memory or disk
    "57",  # shutting down, starting up, or the statement ran out of time
}


def is_database_unavailable(exc: BaseException) -> bool:
    """Whether this error means "Postgres cannot answer now", rather than a bug.

    Catching OperationalError, the usual advice, would catch nothing here: with asyncpg,
    SQLAlchemy reports these as a plain DBAPIError, or as the bare OSError when it could
    not connect at all.
    """
    if isinstance(exc, OSError | PoolTimeoutError):  # no connection made, or none free
        return True
    if not isinstance(exc, DBAPIError):
        return False
    sqlstate = getattr(exc.orig, "sqlstate", None) or ""
    return exc.connection_invalidated or sqlstate[:2] in _TEMPORARY_SQLSTATE_CLASSES


async def get_session() -> AsyncGenerator[AsyncSession]:
    """FastAPI dependency yielding a session, closed automatically after the request.

    An exception in the route, or in anything it calls, is raised again at the `yield`.
    So this one try/except covers every query of every request, and services need none
    of their own for an outage. Closing the session rolls back what was not committed.
    """
    async with SessionLocal() as session:
        try:
            yield session
        except Exception as exc:
            if not is_database_unavailable(exc):
                raise
            # The type only: the full text can hold the query's values, which are
            # people's names and emails.
            cause = getattr(exc, "orig", None) or exc
            logger.error(
                "database_unavailable error=%s sqlstate=%s",
                type(cause).__name__,
                getattr(cause, "sqlstate", None),
            )
            raise DatabaseUnavailableError() from exc


# Annotated alias so routes read `session: SessionDep` instead of repeating
# `Depends(get_session)` in every signature. This is the pattern FastAPI recommends,
# and it keeps the dependency out of a mutable default argument.
SessionDep = Annotated[AsyncSession, Depends(get_session)]
