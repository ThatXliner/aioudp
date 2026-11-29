import asyncio
import functools
import logging
import socket
import sys

import pytest

import aioudp
from aioudp import exceptions

HOST = "127.0.0.1"

pytestmark = pytest.mark.asyncio


def bounded(test):
    @functools.wraps(test)
    async def wrapper(*args, **kwargs):
        await asyncio.wait_for(test(*args, **kwargs), timeout=5)

    return wrapper


def loop_errors():
    errors = []
    asyncio.get_running_loop().set_exception_handler(
        lambda _loop, context: errors.append(context),
    )
    return errors


async def forever():
    await asyncio.get_running_loop().create_future()


def error_freed_only_by_gc():
    return RuntimeError(asyncio.current_task())


async def triple_echo(connection):
    async for message in connection:
        for _ in range(3):
            await connection.send(message)


@bounded
async def test_server_remote_address_is_the_peer():
    remote = asyncio.get_running_loop().create_future()

    async def handler(connection):
        remote.set_result(connection.remote_address)

    async with aioudp.serve(HOST, 9200, handler):
        async with aioudp.connect(HOST, 9200) as connection:
            await connection.send(b"hi")
            assert await remote == connection.local_address


@bounded
async def test_client_recv_after_close_always_raises():
    async with aioudp.serve(HOST, 9201, triple_echo):
        async with aioudp.connect(HOST, 9201) as connection:
            await connection.send(b"x")
            assert await connection.recv() == b"x"
            await asyncio.sleep(0.1)
        for _ in range(3):
            with pytest.raises(exceptions.ConnectionClosedError):
                await connection.recv()
        assert [message async for message in connection] == []


@bounded
async def test_close_wakes_every_pending_recv():
    async with aioudp.connect(HOST, 9202) as connection:
        waiters = [asyncio.ensure_future(connection.recv()) for _ in range(3)]
        await asyncio.sleep(0)
    results = await asyncio.gather(*waiters, return_exceptions=True)
    assert all(isinstance(r, exceptions.ConnectionClosedError) for r in results)


@bounded
async def test_server_recv_after_close_always_raises():
    accepted = asyncio.get_running_loop().create_future()

    async def handler(connection):
        accepted.set_result(connection)
        await forever()

    async with aioudp.serve(HOST, 9203, handler):
        async with aioudp.connect(HOST, 9203) as connection:
            await connection.send(b"queued")
            server_side = await accepted
    for _ in range(3):
        with pytest.raises(exceptions.ConnectionClosedError):
            await server_side.recv()


@bounded
async def test_full_client_queue_drops_datagrams_and_closes():
    errors = loop_errors()

    async def flood(connection):
        async for message in connection:
            for _ in range(5):
                await connection.send(message)

    async with aioudp.serve(HOST, 9204, flood):
        async with aioudp.connect(HOST, 9204, queue_size=1) as connection:
            await connection.send(b"x")
            await asyncio.sleep(0.1)
            assert await connection.recv() == b"x"
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(connection.recv(), timeout=0.1)
            await connection.send(b"y")
            await asyncio.sleep(0.1)
    assert errors == []


@bounded
async def test_full_server_queue_drops_datagrams_and_closes():
    errors = loop_errors()
    received = asyncio.get_running_loop().create_future()

    async def slow(connection):
        await asyncio.sleep(0.2)
        messages = []
        while True:
            try:
                messages.append(await asyncio.wait_for(connection.recv(), 0.1))
            except asyncio.TimeoutError:
                break
        received.set_result(len(messages))
        await forever()

    async with aioudp.serve(HOST, 9205, slow, queue_size=2):
        async with aioudp.connect(HOST, 9205) as connection:
            for _ in range(5):
                await connection.send(b"x")
            assert await received == 2
            for _ in range(5):
                await connection.send(b"x")
            await asyncio.sleep(0.1)
    assert errors == []


@bounded
async def test_client_recv_raises_asynchronous_socket_errors():
    errors = loop_errors()
    async with aioudp.connect(HOST, 9206) as connection:
        pending = asyncio.ensure_future(connection.recv())
        await asyncio.sleep(0)
        await connection.send(b"nobody is listening")
        with pytest.raises(OSError):
            await pending
    assert errors == []


async def oversize_send_error(connection):
    try:
        await connection.send(b"x" * 70000)
        await asyncio.wait_for(connection.recv(), timeout=1)
    except OSError as error:
        return error
    return None


@bounded
async def test_oversize_send_raises_oserror():
    errors = loop_errors()
    async with aioudp.serve(HOST, 9230, triple_echo):
        async with aioudp.connect(HOST, 9230) as connection:
            assert isinstance(await oversize_send_error(connection), OSError)
    assert errors == []


@pytest.mark.xfail(
    sys.platform == "win32" and sys.version_info < (3, 11),
    reason="CPython's proactor transport loses later datagrams after a failed send",
)
@bounded
async def test_connection_survives_oversize_send(caplog):
    errors = loop_errors()
    server_done = asyncio.get_running_loop().create_future()

    async def handler(connection):
        await connection.recv()
        server_done.set_result(await oversize_send_error(connection))
        await connection.send(b"still serving")

    async with aioudp.serve(HOST, 9207, handler):
        async with aioudp.connect(HOST, 9207) as connection:
            assert isinstance(await oversize_send_error(connection), OSError)
            await connection.send(b"hi")
            assert await connection.recv() == b"still serving"
            server_error = await server_done
    server_logged = any(r.name == "aioudp.server" for r in caplog.records)
    assert isinstance(server_error, OSError) or server_logged
    assert errors == []


@bounded
async def test_server_logs_socket_errors_and_keeps_serving(monkeypatch, caplog):
    errors = loop_errors()
    loop = asyncio.get_running_loop()
    protocols = []
    create_endpoint = loop.create_datagram_endpoint

    async def spy(*args, **kwargs):
        transport, protocol = await create_endpoint(*args, **kwargs)
        protocols.append(protocol)
        return transport, protocol

    monkeypatch.setattr(loop, "create_datagram_endpoint", spy)

    async def echo(connection):
        async for message in connection:
            await connection.send(message)

    reset = ConnectionResetError(10054, "remote host closed the connection")
    with caplog.at_level(logging.WARNING, logger="aioudp"):
        async with aioudp.serve(HOST, 9208, echo):
            protocols[0].error_received(reset)
            async with aioudp.connect(HOST, 9208) as connection:
                await connection.send(b"still serving")
                assert await connection.recv() == b"still serving"
    assert errors == []
    assert any(
        record.name.startswith("aioudp") and record.exc_info[1] is reset
        for record in caplog.records
        if record.exc_info
    )


@bounded
async def test_serve_exit_cancels_and_awaits_handlers():
    accepted = asyncio.get_running_loop().create_future()
    outcome = []

    async def handler(_connection):
        accepted.set_result(None)
        try:
            await forever()
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)
            outcome.append("cleaned up")
            raise

    async with aioudp.serve(HOST, 9209, handler):
        async with aioudp.connect(HOST, 9209) as connection:
            await connection.send(b"hi")
            await accepted
    assert outcome == ["cleaned up"]


@bounded
async def test_handler_exception_is_reported_once_and_isolated():
    errors = loop_errors()

    async def handler(connection):
        message = await connection.recv()
        if message == b"boom":
            raise error_freed_only_by_gc()
        await connection.send(message)

    async with aioudp.serve(HOST, 9210, handler):
        async with aioudp.connect(HOST, 9210) as bad:
            async with aioudp.connect(HOST, 9210) as good:
                await bad.send(b"boom")
                await good.send(b"hi")
                assert await good.recv() == b"hi"
                while not errors:
                    await asyncio.sleep(0.01)
    assert len(errors) == 1
    assert isinstance(errors[0]["exception"], RuntimeError)


@bounded
async def test_client_receives_after_icmp_error():
    errors = loop_errors()
    async with aioudp.connect(HOST, 9231) as connection:
        await connection.send(b"nobody yet")
        with pytest.raises((OSError, asyncio.TimeoutError)):
            await asyncio.wait_for(connection.recv(), timeout=0.5)
        async with aioudp.serve(HOST, 9231, triple_echo):
            await connection.send(b"late server")
            assert await asyncio.wait_for(connection.recv(), 1) == b"late server"
    assert errors == []


@pytest.mark.xfail(
    sys.platform == "win32" and sys.version_info < (3, 10),
    reason="CPython's proactor recvfrom fails on ICMP port-unreachable before 3.10",
)
@bounded
async def test_server_receives_after_peer_vanishes():
    async def delayed_echo(connection):
        async for message in connection:
            await asyncio.sleep(0.1)
            await connection.send(message)

    async with aioudp.serve(HOST, 9232, delayed_echo):
        async with aioudp.connect(HOST, 9232) as gone:
            await gone.send(b"x")
        await asyncio.sleep(0.2)
        async with aioudp.connect(HOST, 9232) as connection:
            await connection.send(b"still there?")
            assert await asyncio.wait_for(connection.recv(), 1) == b"still there?"


@bounded
async def test_messages_a_handler_did_not_read_start_new_handlers():
    received = []

    async def one_shot(connection):
        received.append(await connection.recv())

    async with aioudp.serve(HOST, 9233, one_shot):
        async with aioudp.connect(HOST, 9233) as connection:
            for index in range(20):
                await connection.send(b"%d" % index)
            while len(received) < 20:
                await asyncio.sleep(0.01)
    assert received == [b"%d" % index for index in range(20)]


@bounded
async def test_unread_queued_messages_start_new_handlers_in_order():
    gate = asyncio.Event()
    received = []

    async def one_shot(connection):
        await gate.wait()
        received.append(await connection.recv())

    async with aioudp.serve(HOST, 9238, one_shot):
        async with aioudp.connect(HOST, 9238) as connection:
            for message in (b"a", b"b", b"c"):
                await connection.send(message)
            await asyncio.sleep(0.1)
            gate.set()
            while len(received) < 3:
                await asyncio.sleep(0.01)
    assert received == [b"a", b"b", b"c"]


@bounded
async def test_handler_that_reads_nothing_runs_once_per_message():
    errors = loop_errors()
    runs = []

    async def greet(connection):
        runs.append(None)
        await connection.send(b"hello")

    async def explode(_connection):
        runs.append(None)
        raise error_freed_only_by_gc()

    for port, handler in ((9239, greet), (9240, explode)):
        runs.clear()
        async with aioudp.serve(HOST, port, handler):
            async with aioudp.connect(HOST, port) as connection:
                await connection.send(b"a")
                await asyncio.sleep(0.2)
                await connection.send(b"b")
                await asyncio.sleep(0.2)
        assert len(runs) == 2, (handler.__name__, len(runs))
    assert len(errors) == 2


@bounded
async def test_serve_exit_starts_no_handler_for_queued_messages():
    returning = asyncio.Event()
    runs = []

    async def handler(_connection):
        runs.append(None)
        await asyncio.sleep(0.1)
        returning.set()

    before = asyncio.all_tasks()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        async with aioudp.serve(HOST, 9241, handler):
            for message in (b"a", b"b", b"c"):
                sock.sendto(message, (HOST, 9241))
            await returning.wait()
        pending = asyncio.all_tasks() - before
        await asyncio.sleep(0.1)
    assert (len(runs), pending) == (1, set())


@bounded
async def test_max_connections_drops_new_addresses_until_a_slot_frees():
    release = asyncio.get_running_loop().create_future()
    served = []

    async def handler(connection):
        message = await connection.recv()
        served.append(message)
        if message == b"first":
            await release
        await connection.send(message)

    async with aioudp.serve(HOST, 9234, handler, max_connections=1):
        async with aioudp.connect(HOST, 9234) as first:
            async with aioudp.connect(HOST, 9234) as second:
                await first.send(b"first")
                while not served:
                    await asyncio.sleep(0.01)
                await second.send(b"dropped")
                await asyncio.sleep(0.1)
                assert served == [b"first"]
                release.set_result(None)
                assert await first.recv() == b"first"
                await second.send(b"second")
                assert await second.recv() == b"second"
    assert served == [b"first", b"second"]


async def test_max_connections_below_one_is_rejected():
    with pytest.raises(ValueError, match="max_connections"):
        async with aioudp.serve(HOST, 9235, triple_echo, max_connections=0):
            pass


@bounded
async def test_socket_error_is_not_dropped_when_the_queue_is_full():
    async with aioudp.connect(HOST, 9236, queue_size=1) as connection:
        async with aioudp.serve(HOST, 9236, triple_echo):
            await connection.send(b"fills the queue")
            await asyncio.sleep(0.1)
        await connection.send(b"nobody is listening")
        await asyncio.sleep(0.2)
        with pytest.raises(OSError):
            await connection.recv()


@bounded
async def test_port_is_free_as_soon_as_serve_exits():
    async with aioudp.serve(HOST, 9237, triple_echo):
        pass
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((HOST, 9237))


def ipv6_loopback_available():
    if not socket.has_ipv6:
        return False
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as sock:
            sock.bind(("::1", 0))
    except OSError:
        return False
    return True


@pytest.mark.skipif(not ipv6_loopback_available(), reason="no IPv6 loopback")
@bounded
async def test_ipv6_addresses_carry_flow_info_and_scope_id():
    remote = asyncio.get_running_loop().create_future()

    async def handler(connection):
        remote.set_result(connection.remote_address)
        await connection.send(b"ok")

    async with aioudp.serve("::1", 9242, handler):
        async with aioudp.connect("::1", 9242) as connection:
            await connection.send(b"hi")
            assert await connection.recv() == b"ok"
            assert len(connection.local_address) == 4
            assert len(connection.remote_address) == 4
            assert connection.remote_address[:2] == ("::1", 9242)
            assert await remote == connection.local_address
