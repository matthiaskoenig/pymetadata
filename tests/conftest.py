"""Fixtures shared by the tests."""

from collections.abc import Callable, Iterator

import httpx2
import pytest

from pymetadata.webservices import webservice

#: answers a request in place of a web service
Handler = Callable[[httpx2.Request], httpx2.Response]


@pytest.fixture(scope="session", autouse=True)
def close_client() -> Iterator[None]:
    """Close the shared client of the web services after the tests.

    The `atexit` hook of `webservice` closes it as well, but a worker of
    pytest-xdist may exit without running the `atexit` hooks.
    """
    yield
    webservice.close_client()


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record the waits between the retries of the web services instead of waiting."""
    waits: list[float] = []
    monkeypatch.setattr(webservice.time, "sleep", waits.append)
    return waits


@pytest.fixture
def serve(
    monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
) -> Iterator[Callable[[Handler], None]]:
    """Let the shared client of the web services answer with a handler.

    The client is configured as the shared one, only its transport is the
    handler instead of the network, and its retries do not wait.
    """
    clients: list[httpx2.Client] = []

    def install(handler: Handler) -> None:
        client = webservice.create_client(transport=httpx2.MockTransport(handler))
        clients.append(client)
        monkeypatch.setattr(webservice, "_CLIENT", client)

    yield install
    for client in clients:
        client.close()
