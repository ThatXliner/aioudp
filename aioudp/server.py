"""Server-side UDP connection."""

from __future__ import annotations

import asyncio
import functools
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, NamedTuple

from aioudp import connection
from aioudp.connection import _Endpoint, _Inbox

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Coroutine

logger = logging.getLogger(__name__)


class _Session(NamedTuple):
    inbox: _Inbox
    task: asyncio.Task[None]


class _ServerProtocol(_Endpoint):
    def __init__(
        self,
        handler: Callable[[connection.Connection], Coroutine[Any, Any, None]],
        queue_size: int | None,
        max_connections: int | None,
    ) -> None:
        self.handler = handler
        self.queue_size = queue_size
        self.max_connections = max_connections
        self.sessions: dict[connection.AddrType, _Session] = {}
        self.tasks: set[asyncio.Task[None]] = set()
        self.lost: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    def datagram_received(self, data: bytes, addr: connection.AddrType) -> None:
        session = self.sessions.get(addr)
        if session is None:
            if (
                self.max_connections is not None
                and len(self.tasks) >= self.max_connections
            ):
                return
            session = self.start_session(addr, [])
        elif session.task.done():
            # Its done callback has not run yet.
            session = self.start_session(addr, self.take_unread(session))
        session.inbox.put(data)

    def start_session(
        self,
        addr: connection.AddrType,
        unread: list[bytes | Exception],
    ) -> _Session:
        inbox = _Inbox(self.queue_size)
        for item in unread:
            inbox.put(item)
        task = asyncio.create_task(
            self.handler(connection.Connection(self, inbox, addr)),
        )
        session = self.sessions[addr] = _Session(inbox, task)
        self.tasks.add(task)
        task.add_done_callback(functools.partial(self.handler_done, addr, session))
        return session

    @staticmethod
    def take_unread(session: _Session) -> list[bytes | Exception]:
        unread = session.inbox.close()
        # The message that started a handler belongs to it, read or not.
        # Handing it on would restart a handler that never reads, forever.
        return unread if session.inbox.read_any else unread[1:]

    def handler_done(
        self,
        addr: connection.AddrType,
        session: _Session,
        task: asyncio.Task[None],
    ) -> None:
        self.tasks.discard(task)
        if self.sessions.get(addr) is session:
            # A burst can queue more messages than the handler read before
            # it returned. They belong to the address's next connection.
            unread = self.take_unread(session)
            if unread and not self.transport.is_closing():
                self.start_session(addr, unread)
            else:
                del self.sessions[addr]
        if not task.cancelled() and task.exception() is not None:
            task.get_loop().call_exception_handler(
                {
                    "message": f"aioudp handler for {addr} raised",
                    "exception": task.exception(),
                    "task": task,
                },
            )

    def socket_error(self, exc: Exception) -> None:
        logger.warning("Socket error on the server", exc_info=exc)

    def connection_lost(self, _exc: Exception | None) -> None:
        for session in self.sessions.values():
            session.inbox.close()
        self.lost.set_result(None)


@asynccontextmanager
async def serve(
    host: str,
    port: int,
    handler: Callable[[connection.Connection], Coroutine[Any, Any, None]],
    queue_size: int | None = 1024,
    max_connections: int | None = None,
    **kwargs: Any,  # noqa: ANN401
) -> AsyncIterator[None]:
    """Run a UDP server.

    See the docs for an example UDP echo server

    The first message from a new address starts ``handler`` with a new
    :class:`~aioudp.Connection`. That connection closes when ``handler``
    returns, and the next message from the same address starts a new one.
    Messages that arrived after the first one and that ``handler`` did not
    read also start a new one.
    If ``handler`` raises, the event loop's exception handler reports it.
    When the server stops, it cancels the handlers that are still running
    and waits for them to finish.

    See Also:
        :func:`connect`

        :doc:`An example UDP echo server </index>`

    Args:
        host (str): The host name/address to run the server on
        port (int): The port number to run the server on
        handler (Callable[[connection.Connection], Awaitable[None]]):
            An asynchronous function to handle a request
            It should accept an instance of :class:`connection.Connection`
            and doesn't need to return anything.

        queue_size (int | None):
            The maximum size of the message queue used internally.
            Defaults to 1024. None means an unlimited size.
            When the queue is full, new messages are dropped.
            A socket error replaces the oldest message instead.
            Unless you know for sure what you're doing,
            there is no need to change this value.
        max_connections (int | None):
            The maximum number of handlers that run at the same time.
            Defaults to None, meaning no limit.
            While the limit is reached, the server drops messages
            from addresses that have no running handler.
            See :ref:`faq-connection-end`.
        **kwargs:
            Additional keyword arguments to pass to

            `loop.create_datagram_endpoint <https://docs.python.org/3/library/asyncio-eventloop.html#asyncio.loop.create_datagram_endpoint>`_.

    Raises:
        ValueError: ``max_connections`` is less than 1

    """
    if max_connections is not None and max_connections < 1:
        msg = "max_connections must be at least 1"
        raise ValueError(msg)
    loop = asyncio.get_running_loop()
    _, protocol = await loop.create_datagram_endpoint(
        lambda: _ServerProtocol(handler, queue_size, max_connections),
        local_addr=(host, port),
        **kwargs,
    )
    try:
        yield
    finally:
        protocol.close()
        for task in protocol.tasks:
            task.cancel()
        await asyncio.gather(*protocol.tasks, return_exceptions=True)
        await protocol.lost
