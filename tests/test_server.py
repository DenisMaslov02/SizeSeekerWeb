import asyncio
import socket
import threading
import time
import urllib.request

from sizeseekerweb.__main__ import make_server


def test_the_server_is_configured_with_the_selector_loop():
    server = make_server(object(), 0)
    factory = server.config.get_loop_factory()
    assert factory is asyncio.SelectorEventLoop


def test_a_real_server_runs_on_a_selector_loop_and_stops_quickly():
    seen = []

    async def app(scope, receive, send):
        seen.append(type(asyncio.get_running_loop()))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = make_server(app, port)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.02)
    assert server.started
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
        assert r.read() == b"ok"
    start = time.time()
    server.should_exit = True
    thread.join(10)
    assert not thread.is_alive()
    assert time.time() - start < 3
    assert seen == [asyncio.SelectorEventLoop]
