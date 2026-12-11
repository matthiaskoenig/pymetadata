"""HTTP access to the web services.

The queried services (identifiers.org, OLS, ChEBI, UniChem) answer with a
transient error every now and then, e.g., a HTML error page with status 500
instead of the expected JSON. `get_client` provides a shared `httpx2.Client`
which retries these responses with an exponential backoff, follows redirects
and applies a default timeout, so that a single hiccup of a service does not
fail the query. The shared client keeps its connections open between the
queries; `close_client` closes them, which happens at the latest when the
interpreter exits.

```python
from pymetadata.webservices.webservice import get_json

data = get_json("https://www.ebi.ac.uk/unichem/rest/inchikey/...")
```

`get_json` raises a `WebserviceError` for everything which keeps a query from
answering, i.e., an unreachable service, an error response and a response which
is not JSON. A service which is down for longer than the retries answers with an
HTML error page, so the status code has to be checked before the response is
parsed; `get_json` does that and the callers fall back to their cache, see
`pymetadata.cache`.
"""

import atexit
import email.utils
import logging
import threading
import time
from typing import Any

import httpx2

logger = logging.getLogger(__name__)

#: transient responses, retried with a backoff
RETRY_STATUS_CODES = (429, 500, 502, 503, 504)
#: number of retries after the initial request
RETRIES = 3
#: `backoff_factor` seconds before the first retry, doubled for every further retry
BACKOFF_FACTOR = 0.5
#: longest wait in seconds a `Retry-After` header of a response is followed for
RETRY_AFTER_MAX = 60.0
#: seconds to wait for a response
TIMEOUT = 30

#: methods which are retried: they do not change anything on the server
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD"})
#: failures of the connection which are retried: a request which never reached
#: the server or whose response broke off, never a url which is not valid
_RETRIED_ERRORS = (
    httpx2.TimeoutException,
    httpx2.NetworkError,
    httpx2.RemoteProtocolError,
)

_CLIENT: httpx2.Client | None = None
#: guards `_CLIENT`, so that threads querying at once share a single client
_CLIENT_LOCK = threading.Lock()


def _retry_after(response: httpx2.Response) -> float:
    """Get the seconds a response asks to wait before the next request.

    Args:
        response: response with an optional `Retry-After` header, given either
            in seconds or as an HTTP date

    Returns:
        The seconds to wait, 0 without a valid header, at most `RETRY_AFTER_MAX`.
    """
    value = response.headers.get("Retry-After")
    if not value:
        return 0.0
    try:
        seconds = float(value)
    except ValueError:
        try:
            date = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return 0.0
        seconds = date.timestamp() - time.time()
    return min(max(seconds, 0.0), RETRY_AFTER_MAX)


class _RetryTransport(httpx2.BaseTransport):
    """Transport which retries the transient failures of idempotent requests.

    A request is retried after a failure of its connection and after a response
    with a status in `RETRY_STATUS_CODES`. The last response is returned as it is,
    the status is checked by the caller.
    """

    def __init__(
        self,
        transport: httpx2.BaseTransport,
        retries: int = RETRIES,
        backoff_factor: float = BACKOFF_FACTOR,
    ) -> None:
        """Wrap a transport.

        Args:
            transport: transport which sends the requests
            retries: number of retries after the initial request
            backoff_factor: seconds before the first retry, doubled for every
                further retry
        """
        self.transport = transport
        self.retries = retries
        self.backoff_factor = backoff_factor

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        """Send a request, retrying its transient failures.

        Args:
            request: request to send

        Returns:
            The response of the last attempt.

        Raises:
            httpx2.TransportError: if the last attempt fails to connect or to
                read the response
        """
        if request.method not in _IDEMPOTENT_METHODS:
            return self.transport.handle_request(request)

        attempt = 0
        while True:
            delay = self.backoff_factor * 2**attempt
            try:
                response = self.transport.handle_request(request)
            except _RETRIED_ERRORS as err:
                if attempt == self.retries:
                    raise
                logger.debug("Retry %s after %s: %s", request.url, delay, err)
            else:
                if (
                    attempt == self.retries
                    or response.status_code not in RETRY_STATUS_CODES
                ):
                    return response
                delay = max(delay, _retry_after(response))
                response.close()
                logger.debug(
                    "Retry %s after %s: status %s",
                    request.url,
                    delay,
                    response.status_code,
                )
            time.sleep(delay)
            attempt += 1

    def close(self) -> None:
        """Close the wrapped transport."""
        self.transport.close()


def create_client(transport: httpx2.BaseTransport | None = None) -> httpx2.Client:
    """Create a client configured for the web service queries.

    The client retries the transient failures (`RETRY_STATUS_CODES`, a broken
    connection), follows redirects and times out after `TIMEOUT` seconds.

    Args:
        transport: transport which sends the requests, the default sends them
            over the network; a `httpx2.MockTransport` answers them in tests

    Returns:
        A new client, to be closed by the caller.
    """
    return httpx2.Client(
        transport=_RetryTransport(transport or httpx2.HTTPTransport()),
        timeout=TIMEOUT,
        follow_redirects=True,
    )


def get_client() -> httpx2.Client:
    """Get the shared client for the web service queries.

    Returns:
        The shared client, created with `create_client` on first use and
        after `close_client`.
    """
    global _CLIENT
    with _CLIENT_LOCK:
        if _CLIENT is None:
            _CLIENT = create_client()
        return _CLIENT


def close_client() -> None:
    """Close the shared client for the web service queries.

    Closes the open connections of the shared client; the next `get_client`
    creates a new one. Closing again, or before the first query, does nothing.
    It is registered with `atexit`, so that the connections are closed before
    the interpreter shuts down instead of being reported as unclosed sockets.
    """
    global _CLIENT
    with _CLIENT_LOCK:
        client, _CLIENT = _CLIENT, None
    if client is not None:
        client.close()


atexit.register(close_client)


class WebserviceError(OSError):
    """Raised when a web service query cannot be answered.

    Covers the unreachable service, the error response and the response which
    is not JSON, i.e., everything a caller handles the same way: fall back to
    the cached content, see `pymetadata.cache.read_json_cache_fallback`.
    """


class WebserviceNotFoundError(WebserviceError):
    """Raised when a web service answers that the queried entry does not exist (404).

    A caller tells a missing entry apart from a service which cannot answer:
    the entry is reported as unknown, and no cached content is used.
    """


def _get(url: str, params: dict[str, str] | None) -> httpx2.Response:
    """Query a url and check that the response is 200.

    Args:
        url: url to query
        params: query parameters, encoded and appended to the url

    Returns:
        The response with status 200.

    Raises:
        WebserviceNotFoundError: if the service answers 404
        WebserviceError: if the service cannot be reached or answers with a
            status other than 200
    """
    logger.debug("Query: %s %s", url, params or "")
    try:
        response = get_client().get(url, params=params)
    except (httpx2.HTTPError, httpx2.InvalidURL) as err:
        # no network, DNS failure, timeout, too many retries, invalid url, ...
        raise WebserviceError(f"Service is not reachable for '{url}': {err}") from err

    if response.status_code == 404:
        raise WebserviceNotFoundError(f"'404' response for: '{url}'")
    if response.status_code != 200:
        raise WebserviceError(f"'{response.status_code}' response for: '{url}'")
    return response


def get_json(url: str, params: dict[str, str] | None = None) -> Any:
    """Query a url and return the parsed JSON response.

    Args:
        url: url to query
        params: query parameters, encoded and appended to the url

    Returns:
        The parsed JSON response.

    Raises:
        WebserviceNotFoundError: if the service answers 404
        WebserviceError: if the service cannot be reached, answers with a
            status other than 200, or does not answer with JSON
    """
    response = _get(url, params)
    try:
        return response.json()
    except ValueError as err:
        # a service which is down answers with an HTML error page
        raise WebserviceError(f"Response for '{url}' is not JSON: {err}") from err


def get_bytes(url: str, params: dict[str, str] | None = None) -> bytes:
    """Query a url for an svg image and return its content.

    Args:
        url: url to query
        params: query parameters, encoded and appended to the url

    Returns:
        The content of the response.

    Raises:
        WebserviceNotFoundError: if the service answers 404
        WebserviceError: if the service cannot be reached, answers with another
            status than 200, or does not answer with an svg image
    """
    response = _get(url, params)
    content_type = response.headers.get("Content-Type", "").lower()
    if not content_type.startswith("image/svg+xml"):
        raise WebserviceError(f"Response for '{url}' is no svg image: '{content_type}'")
    return response.content
