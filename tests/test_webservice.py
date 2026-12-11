"""Testing the shared web service client."""

import subprocess
import sys
from collections.abc import Callable

import httpx2
import pytest

from pymetadata.webservices import webservice
from pymetadata.webservices.webservice import (
    BACKOFF_FACTOR,
    RETRIES,
    RETRY_AFTER_MAX,
    RETRY_STATUS_CODES,
    TIMEOUT,
    _RetryTransport,
    close_client,
    create_client,
    get_client,
)

#: the `serve` fixture, which lets the shared client answer with a handler
Serve = Callable[[Callable[[httpx2.Request], httpx2.Response]], None]


class Recorder:
    """Answer requests with a sequence of responses and record them."""

    def __init__(self, *answers: httpx2.Response | Exception) -> None:
        """Store the answers, the last one is repeated."""
        self.answers = list(answers)
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        """Answer the next request."""
        self.requests.append(request)
        answer = self.answers[min(len(self.requests), len(self.answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_client_is_shared() -> None:
    """Test that the client is created once."""
    assert get_client() is get_client()
    assert isinstance(get_client(), httpx2.Client)


def test_close_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that the closed client is replaced by a new one which answers queries."""
    created: list[httpx2.Client] = []

    def create() -> httpx2.Client:
        client = create_client(
            transport=httpx2.MockTransport(
                lambda request: httpx2.Response(200, json=len(created))
            )
        )
        created.append(client)
        return client

    monkeypatch.setattr(webservice, "create_client", create)
    monkeypatch.setattr(webservice, "_CLIENT", None)

    assert webservice.get_json("https://example.org/a") == 1
    client = get_client()
    close_client()
    assert client.is_closed

    assert webservice.get_json("https://example.org/a") == 2
    new_client = get_client()
    assert new_client is not client
    assert not new_client.is_closed
    assert created == [client, new_client]

    close_client()
    close_client()
    assert new_client.is_closed
    assert webservice._CLIENT is None


def test_close_client_without_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that closing before the first query does nothing."""
    monkeypatch.setattr(webservice, "_CLIENT", None)
    close_client()
    assert webservice._CLIENT is None


def test_close_client_at_exit() -> None:
    """Test that the shared client is closed when the interpreter exits."""
    # the exit hooks run in reverse order, i.e., the check after `close_client`
    code = (
        "import atexit\n"
        "clients = []\n"
        "atexit.register(lambda: print(clients[0].is_closed))\n"
        "from pymetadata.webservices import webservice\n"
        "clients.append(webservice.get_client())\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "True"


def test_client_configuration() -> None:
    """Test that the client times out, follows redirects and retries."""
    client = create_client()
    try:
        assert client.timeout == httpx2.Timeout(TIMEOUT)
        assert client.follow_redirects is True
        transport = client._transport
        assert isinstance(transport, _RetryTransport)
        assert transport.retries == RETRIES
        assert transport.backoff_factor == BACKOFF_FACTOR
    finally:
        client.close()


@pytest.mark.parametrize("status_code", RETRY_STATUS_CODES)
def test_transient_response_is_retried(
    status_code: int, serve: Serve, sleeps: list[float]
) -> None:
    """A transient response is retried with an exponential backoff."""
    recorder = Recorder(
        httpx2.Response(status_code),
        httpx2.Response(status_code),
        httpx2.Response(200, json={"a": 1}),
    )
    serve(recorder)

    assert webservice.get_json("https://example.org/a") == {"a": 1}
    assert len(recorder.requests) == 3
    assert sleeps == [BACKOFF_FACTOR, 2 * BACKOFF_FACTOR]


def test_retries_are_limited(serve: Serve, sleeps: list[float]) -> None:
    """After the retries the last transient response is the error."""
    recorder = Recorder(httpx2.Response(503))
    serve(recorder)

    with pytest.raises(webservice.WebserviceError, match="'503' response"):
        webservice.get_json("https://example.org/a")
    assert len(recorder.requests) == RETRIES + 1
    assert len(sleeps) == RETRIES


def test_other_error_response_is_not_retried(serve: Serve, sleeps: list[float]) -> None:
    """An error response which is not transient is answered at once."""
    recorder = Recorder(httpx2.Response(400))
    serve(recorder)

    with pytest.raises(webservice.WebserviceError, match="'400' response"):
        webservice.get_json("https://example.org/a")
    assert len(recorder.requests) == 1
    assert sleeps == []


def test_broken_connection_is_retried(serve: Serve, sleeps: list[float]) -> None:
    """A failed connection is retried."""
    recorder = Recorder(
        httpx2.ConnectError("refused"),
        httpx2.ReadTimeout("slow"),
        httpx2.Response(200, json=[1]),
    )
    serve(recorder)

    assert webservice.get_json("https://example.org/a") == [1]
    assert len(recorder.requests) == 3


def test_unreachable_service(serve: Serve, sleeps: list[float]) -> None:
    """A service which stays unreachable is the webservice error."""
    serve(Recorder(httpx2.ConnectError("refused")))

    with pytest.raises(webservice.WebserviceError, match="not reachable"):
        webservice.get_json("https://example.org/a")
    assert len(sleeps) == RETRIES


def test_invalid_url_is_not_retried(sleeps: list[float]) -> None:
    """A url without a supported scheme fails at once."""
    with pytest.raises(webservice.WebserviceError, match="not reachable"):
        webservice.get_json("ftp://example.org/a")
    assert sleeps == []


@pytest.mark.parametrize(
    "retry_after, wait",
    [("7", 7.0), ("100000", RETRY_AFTER_MAX), ("soon", BACKOFF_FACTOR)],
)
def test_retry_after_is_followed(
    retry_after: str,
    wait: float,
    serve: Serve,
    sleeps: list[float],
) -> None:
    """The wait which a response asks for is followed, up to a limit."""
    serve(
        Recorder(
            httpx2.Response(429, headers={"Retry-After": retry_after}),
            httpx2.Response(200, json={}),
        )
    )

    assert webservice.get_json("https://example.org/a") == {}
    assert sleeps == [wait]


def test_post_is_not_retried(sleeps: list[float]) -> None:
    """A request which may change the server is sent once."""
    recorder = Recorder(httpx2.Response(503))
    with create_client(transport=httpx2.MockTransport(recorder)) as client:
        assert client.post("https://example.org/a").status_code == 503
    assert len(recorder.requests) == 1


def test_redirect_is_followed(serve: Serve) -> None:
    """A redirect is followed to the answer."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/old":
            return httpx2.Response(301, headers={"Location": "/new"})
        return httpx2.Response(200, json={"path": request.url.path})

    serve(handler)
    assert webservice.get_json("https://example.org/old") == {"path": "/new"}


def test_query_parameters_are_sent(serve: Serve) -> None:
    """The parameters are encoded into the url."""
    recorder = Recorder(httpx2.Response(200, json={}))
    serve(recorder)

    webservice.get_json("https://example.org/a", params={"q": "a b"})
    assert recorder.requests[0].url.params["q"] == "a b"


def test_get_json_raises_not_found_for_404(serve: Serve) -> None:
    """A 404 is the dedicated not found error, a subclass of the webservice error."""
    serve(Recorder(httpx2.Response(404)))

    with pytest.raises(webservice.WebserviceNotFoundError):
        webservice.get_json("https://example.org/missing")
    assert issubclass(webservice.WebserviceNotFoundError, webservice.WebserviceError)


def test_get_json_rejects_html(serve: Serve) -> None:
    """A 200 response which is not JSON is the webservice error."""
    serve(Recorder(httpx2.Response(200, text="<html>down</html>")))

    with pytest.raises(webservice.WebserviceError, match="is not JSON"):
        webservice.get_json("https://example.org/a")


def test_get_bytes_returns_svg(serve: Serve) -> None:
    """The content of an svg response is returned."""
    serve(
        Recorder(
            httpx2.Response(
                200, headers={"Content-Type": "image/svg+xml"}, content=b"<svg/>"
            )
        )
    )
    assert webservice.get_bytes("https://example.org/a.svg") == b"<svg/>"


def test_get_bytes_rejects_other_content_type(
    serve: Serve,
) -> None:
    """A 200 response which is no svg image is an error."""
    serve(
        Recorder(
            httpx2.Response(
                200, headers={"Content-Type": "text/html"}, content=b"<html/>"
            )
        )
    )
    with pytest.raises(webservice.WebserviceError):
        webservice.get_bytes("https://example.org/a.svg")
