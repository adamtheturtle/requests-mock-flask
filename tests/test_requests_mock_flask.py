"""Tests for the ``requests_mock_flask`` package.

Test with a bunch of route types as per:
https://flask.palletsprojects.com/en/1.1.x/quickstart/#variable-rules
"""

import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from functools import partial
from http import HTTPStatus
from io import BytesIO
from types import ModuleType
from typing import Final

import httpretty
import httpretty.http as httpretty_http
import httpx
import httpx2
import pytest
import requests
import requests_mock
import responses
import respx
import werkzeug
from flask import Flask, Response, jsonify, make_response, request
from requests_mock.exceptions import NoMockAddress
from respx.models import AllMockedAssertionError
from werkzeug.routing import BaseConverter, Map, Rule

from requests_mock_flask import add_flask_app_to_mock

# We use a high timeout to allow interactive debugging while requests are being
# made.
_TIMEOUT_SECONDS: Final[int] = 120

_MockObjType = (
    responses.RequestsMock
    | requests_mock.Mocker
    | ModuleType
    | respx.MockRouter
)
_MockCtxManagerYieldType = _MockObjType | None
_MockCtxType = Callable[[], AbstractContextManager[_MockCtxManagerYieldType]]
_ResponseType = requests.Response | httpx.Response | httpx2.Response


# ``pytest-httpx2`` registers the ``httpcore2`` mocker with ``respx``, which
# intercepts ``httpx2`` rather than ``httpx`` requests.
_HTTPX2_MOCKER = "httpcore2"

_MOCK_CTXS: list[_MockCtxType] = [
    partial(responses.RequestsMock, assert_all_requests_are_fired=False),
    requests_mock.Mocker,
    httpretty.httprettized,
    partial(respx.mock, assert_all_called=False),
    partial(respx.mock, assert_all_called=False, using=_HTTPX2_MOCKER),
]

_MOCK_IDS = ["responses", "requests_mock", "httpretty", "respx", "httpx2"]


def test_host_rule_does_not_match_hostless_base_url() -> None:
    """A host-constrained rule cannot match a URL without a host."""
    app = Flask(import_name=__name__, static_folder=None, host_matching=True)

    @app.route(rule="/", host="example.com")
    def _() -> str:
        """Return a simple message."""
        return "matched"

    response = app.test_client().get("/", base_url="http://example.com")
    assert response.status_code == HTTPStatus.OK
    assert response.text == "matched"

    add_flask_app_to_mock(
        mock_obj=responses.RequestsMock(),
        flask_app=app,
        base_url="hostless",
    )


def test_host_rule_on_map_without_host_matching() -> None:
    """Use the bound subdomain when the map does not match hosts."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/", host="example.com")
    def index() -> str:
        """Return a message with the default Flask routing mode."""
        return "matched"

    assert app.test_client().get("/").text == "matched"

    adapter = requests_mock.Adapter()
    add_flask_app_to_mock(
        mock_obj=adapter, flask_app=app, base_url="http://example.com"
    )
    with pytest.raises(expected_exception=NoMockAddress):
        _ = adapter.send(
            request=requests.Request(
                method="GET", url="http://example.com"
            ).prepare()
        )


_MOCK_CTX_MARKER = pytest.mark.parametrize(
    argnames="mock_ctx",
    argvalues=_MOCK_CTXS,
    ids=_MOCK_IDS,
)

# Some tests cannot use httpretty because httpretty has a bug with
# allow_net_connect=False when used with urllib3 2.3.0+.
# See: https://github.com/gabrielfalcao/HTTPretty/issues/484
_MOCK_CTXS_NO_HTTPRETTY: list[_MockCtxType] = [
    ctx
    for ctx, mock_id in zip(_MOCK_CTXS, _MOCK_IDS, strict=True)
    if mock_id != "httpretty"
]

_MOCK_IDS_NO_HTTPRETTY = [
    mock_id for mock_id in _MOCK_IDS if mock_id != "httpretty"
]

_MOCK_CTX_MARKER_NO_HTTPRETTY = pytest.mark.parametrize(
    argnames="mock_ctx",
    argvalues=_MOCK_CTXS_NO_HTTPRETTY,
    ids=_MOCK_IDS_NO_HTTPRETTY,
)


def _get_mock_obj(*, mock_obj: _MockCtxManagerYieldType) -> _MockObjType:
    """Get the mock object, handling the None yield from httpretty."""
    return httpretty if mock_obj is None else mock_obj


def _uses_httpx2(*, mock_obj: _MockObjType) -> bool:
    """Whether ``mock_obj`` is a ``respx`` router intercepting
    ``httpx2``.
    """
    return (
        isinstance(mock_obj, respx.MockRouter)
        and mock_obj.using == _HTTPX2_MOCKER
    )


def _do_get(
    *,
    mock_obj: _MockObjType,
    url: str,
    headers: dict[str, str] | None,
    allow_redirects: bool,
) -> _ResponseType:
    """Make a GET request via the appropriate HTTP client."""
    if _uses_httpx2(mock_obj=mock_obj):
        return httpx2.get(
            url=url,
            headers=headers,
            timeout=_TIMEOUT_SECONDS,
            follow_redirects=allow_redirects,
        )
    if isinstance(mock_obj, (respx.MockRouter, respx.Router)):
        return httpx.get(
            url=url,
            headers=headers,
            timeout=_TIMEOUT_SECONDS,
            follow_redirects=allow_redirects,
        )
    return requests.get(
        url=url,
        headers=headers,
        timeout=_TIMEOUT_SECONDS,
        allow_redirects=allow_redirects,
    )


def _do_post(
    *,
    mock_obj: _MockObjType,
    url: str,
    cookies: dict[str, str] | None,
) -> _ResponseType:
    """Make a POST request via the appropriate HTTP client."""
    if _uses_httpx2(mock_obj=mock_obj):
        # ``httpx2`` deprecates per-request cookies, so we set them on the
        # client.
        with httpx2.Client(cookies=cookies) as client:
            return client.post(url=url, timeout=_TIMEOUT_SECONDS)
    if isinstance(mock_obj, (respx.MockRouter, respx.Router)):
        return httpx.post(url=url, cookies=cookies, timeout=_TIMEOUT_SECONDS)
    return requests.post(
        url=url,
        cookies=cookies,
        timeout=_TIMEOUT_SECONDS,
    )


@_MOCK_CTX_MARKER
def test_simple_route(*, mock_ctx: _MockCtxType) -> None:
    """A simple GET route works."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/")
    def _() -> str:
        """Return a simple message."""
        return "Hello, World!"

    test_client = app.test_client()
    response = test_client.get("/")

    expected_status_code = HTTPStatus.OK
    expected_content_type = "text/html; charset=utf-8"
    expected_data = b"Hello, World!"

    assert response.status_code == expected_status_code
    assert response.headers["Content-Type"] == expected_content_type
    assert response.data == expected_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Content-Type"] == expected_content_type
    assert mock_response.text == expected_data.decode()


def test_rule_without_methods() -> None:
    """A rule without a method constraint accepts every known method."""
    app = Flask(import_name=__name__, static_folder=None)
    endpoint = "any_method"
    app.url_map.add(
        rulefactory=Rule(string="/", endpoint=endpoint, methods=None)
    )

    def any_method() -> str:
        """Return a match for any HTTP method."""
        return "matched"

    app.view_functions[endpoint] = any_method

    with responses.RequestsMock(
        assert_all_requests_are_fired=False
    ) as mock_obj:
        add_flask_app_to_mock(
            mock_obj=mock_obj,
            flask_app=app,
            base_url="http://www.example.com",
        )
        response = requests.patch(
            url="http://www.example.com",
            timeout=_TIMEOUT_SECONDS,
        )

    assert response.text == "matched"


@_MOCK_CTX_MARKER
@pytest.mark.parametrize(
    argnames="base_url",
    argvalues=[
        "http://www.example.com/service",
        "http://www.example.com/service/",
    ],
)
def test_base_url_path_prefix(
    *,
    mock_ctx: _MockCtxType,
    base_url: str,
) -> None:
    """A path in ``base_url`` prefixes the externally registered route."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/ping")
    def _() -> str:
        """Return a simple message."""
        return "pong"

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)
        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url=base_url,
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/service/ping",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == HTTPStatus.OK
    assert mock_response.text == "pong"


@_MOCK_CTX_MARKER_NO_HTTPRETTY
def test_base_url_path_prefix_does_not_register_route_at_origin(
    *,
    mock_ctx: _MockCtxType,
) -> None:
    """A prefixed route is not also registered at the URL origin."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/ping")
    def _() -> str:
        """Return a simple message."""
        return "pong"

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)
        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com/service",
        )

        expected_exceptions: tuple[type[Exception], ...] = (
            AllMockedAssertionError,
            requests.exceptions.ConnectionError,
            NoMockAddress,
        )
        with pytest.raises(expected_exception=expected_exceptions):
            _response = _do_get(
                mock_obj=mock_obj_to_add,
                url="http://www.example.com/ping",
                headers=None,
                allow_redirects=True,
            )

        valid_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/service/ping",
            headers=None,
            allow_redirects=True,
        )
        assert valid_response.status_code == HTTPStatus.OK
        assert valid_response.text == "pong"


def _do_request_with_content(
    *,
    mock_obj: _MockObjType,
    method: str,
    url: str,
    headers: dict[str, str] | None,
    content: bytes | Iterator[bytes],
) -> _ResponseType:
    """Make a request with a body via the appropriate HTTP client."""
    if _uses_httpx2(mock_obj=mock_obj):
        return httpx2.request(
            method=method,
            url=url,
            headers=headers,
            content=content,
            timeout=_TIMEOUT_SECONDS,
        )
    if isinstance(mock_obj, (respx.MockRouter, respx.Router)):
        return httpx.request(
            method=method,
            url=url,
            headers=headers,
            content=content,
            timeout=_TIMEOUT_SECONDS,
        )
    return requests.request(
        method=method,
        url=url,
        headers=headers,
        data=content,
        timeout=_TIMEOUT_SECONDS,
    )


def _do_post_with_content_length(
    *,
    mock_obj: _MockObjType,
    url: str,
    data: bytes,
    content_length: str,
) -> _ResponseType:
    """Make a POST request with an explicit ``Content-Length`` header.

    ``requests`` derives ``Content-Length`` from the body, so we set the
    header on an already-prepared request to keep the given value.
    """
    headers = {"Content-Length": content_length}
    if isinstance(mock_obj, (respx.MockRouter, respx.Router)):
        return _do_request_with_content(
            mock_obj=mock_obj,
            method="POST",
            url=url,
            headers=headers,
            content=data,
        )

    requests_request = requests.Request(
        method="POST",
        url=url,
        data=data,
    ).prepare()
    requests_request.headers["Content-Length"] = content_length
    session = requests.Session()
    return session.send(request=requests_request)


def _get_response_header_list(
    *,
    mock_obj: _MockObjType,
    response: _ResponseType,
    name: str,
) -> list[str]:
    """Get every value for a repeated response header across HTTP
    clients.
    """
    if _uses_httpx2(mock_obj=mock_obj):
        assert isinstance(response, httpx2.Response)
        return response.headers.get_list(key=name)
    if isinstance(mock_obj, (respx.MockRouter, respx.Router)):
        assert isinstance(response, httpx.Response)
        return response.headers.get_list(key=name)
    assert isinstance(response, requests.Response)
    header_values = response.raw.headers.getlist(key=name)
    assert all(isinstance(value, str) for value in header_values)
    return [value for value in header_values if isinstance(value, str)]


_REPEATED_HEADERS_MOCK_CTX_MARKER = pytest.mark.parametrize(
    argnames="mock_ctx",
    argvalues=[
        pytest.param(_MOCK_CTXS[0], id="responses"),
        pytest.param(
            _MOCK_CTXS[1],
            id="requests_mock",
            marks=pytest.mark.xfail(
                reason=(
                    "requests-mock exposes response headers as a plain dict "
                    "and cannot emit repeated header fields."
                ),
                strict=True,
            ),
        ),
        pytest.param(
            _MOCK_CTXS[2],
            id="httpretty",
            marks=pytest.mark.xfail(
                reason=(
                    "HTTPretty normalises response headers into a plain "
                    "dict and cannot emit repeated header fields."
                ),
                strict=True,
            ),
        ),
        pytest.param(_MOCK_CTXS[3], id="respx"),
        pytest.param(_MOCK_CTXS[4], id="httpx2"),
    ],
)


@_REPEATED_HEADERS_MOCK_CTX_MARKER
def test_repeated_response_headers(*, mock_ctx: _MockCtxType) -> None:
    """Repeated response headers are preserved, not collapsed to one value."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/")
    def _() -> Response:
        """Return a response with repeated ``Set-Cookie`` and
        ``Warning``.
        """
        response = make_response("Hello, World!")
        response.headers.add("Set-Cookie", "a=1; Path=/")
        response.headers.add("Set-Cookie", "b=2; Path=/")
        response.headers.add("Warning", "199 first")
        response.headers.add("Warning", "299 second")
        return response

    expected_set_cookie = ["a=1; Path=/", "b=2; Path=/"]
    expected_warning = ["199 first", "299 second"]

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com",
            headers=None,
            allow_redirects=True,
        )

    set_cookies = _get_response_header_list(
        mock_obj=mock_obj_to_add,
        response=mock_response,
        name="Set-Cookie",
    )
    warnings = _get_response_header_list(
        mock_obj=mock_obj_to_add,
        response=mock_response,
        name="Warning",
    )

    assert set_cookies == expected_set_cookie
    assert warnings == expected_warning


@pytest.fixture(name="nonstandard_httpretty_status")
def fixture_nonstandard_httpretty_status() -> Iterator[int]:
    """Provide a status code and restore HTTPretty's global table."""
    status_code = 299
    statuses = httpretty_http.STATUSES
    assert status_code not in statuses
    yield status_code
    _ = statuses.pop(status_code, None)


def test_httpretty_nonstandard_status_code(
    *,
    nonstandard_httpretty_status: int,
) -> None:
    """HTTPretty forwards a nonstandard Flask status without crashing."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/")
    def _() -> Response:
        """Return a response with a nonstandard status."""
        return Response(
            response="x",
            status=f"{nonstandard_httpretty_status} Custom Reason",
        )

    with httpretty.httprettized():
        add_flask_app_to_mock(
            mock_obj=httpretty,
            flask_app=app,
            base_url="http://www.example.com",
        )
        response = _do_get(
            mock_obj=httpretty,
            url="http://www.example.com",
            headers=None,
            allow_redirects=True,
        )

    assert response.status_code == nonstandard_httpretty_status
    assert response.text == "x"


@_MOCK_CTX_MARKER
def test_binary_response(*, mock_ctx: _MockCtxType) -> None:
    """A binary response body is preserved byte-for-byte."""
    app = Flask(import_name=__name__, static_folder=None)

    expected_data = b"\xff\x00\xfe"

    @app.route(rule="/")
    def _() -> Response:
        """Return a binary response body."""
        return Response(
            response=expected_data,
            content_type="application/octet-stream",
        )

    test_client = app.test_client()
    response = test_client.get("/")

    expected_status_code = HTTPStatus.OK
    expected_content_type = "application/octet-stream"

    assert response.status_code == expected_status_code
    assert response.headers["Content-Type"] == expected_content_type
    assert response.data == expected_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Content-Type"] == expected_content_type
    assert mock_response.content == expected_data


@pytest.mark.parametrize(
    argnames="base_url",
    argvalues=[
        "a-path-with-é",
        "http://[::1]/café",
        "http://example.com:invalid/café",
        "http://user:pass@münich.example:8080",
        "http://user@münich.example",
    ],
)
def test_idna_normalization_accepts_non_host_url_components(
    *,
    base_url: str,
) -> None:
    """IDNA normalization accepts credentials, ports, and URLs without
    hosts.
    """
    app = Flask(import_name=__name__, static_folder=None)
    add_flask_app_to_mock(
        mock_obj=responses.RequestsMock(),
        flask_app=app,
        base_url=base_url,
    )


@_MOCK_CTX_MARKER
def test_uppercase_base_url_host(*, mock_ctx: _MockCtxType) -> None:
    """A ``base_url`` with an uppercase host is matched case-insensitively."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/ping")
    def _() -> str:
        """Return a simple message."""
        return "pong"

    expected_status_code = HTTPStatus.OK
    expected_data = b"pong"

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://EXAMPLE.COM",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://example.com/ping",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.text == expected_data.decode()


@_MOCK_CTX_MARKER
def test_headers(*, mock_ctx: _MockCtxType) -> None:
    """Request headers are sent."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/")
    def _() -> str:
        """
        Check that the headers includes {"hello": "world"} and no
        Content-Type.
        """
        assert "Content-Type" not in request.headers
        assert request.headers["hello"] == "world"
        return "Hello, World!"

    test_client = app.test_client()
    response = test_client.get("/", headers={"hello": "world"})

    expected_status_code = HTTPStatus.OK
    expected_content_type = "text/html; charset=utf-8"
    expected_data = b"Hello, World!"

    assert response.status_code == expected_status_code
    assert response.headers["Content-Type"] == expected_content_type
    assert response.data == expected_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com",
            headers={"hello": "world"},
            allow_redirects=True,
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Content-Type"] == expected_content_type
    assert mock_response.text == expected_data.decode()


@_MOCK_CTX_MARKER
def test_route_with_json(*, mock_ctx: _MockCtxType) -> None:
    """A route that returns JSON data works."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/")
    def _() -> tuple[Response, int]:
        """Return a simple JSON message."""
        return jsonify({"hello": "world"}), HTTPStatus.CREATED

    test_client = app.test_client()
    response = test_client.get("/")

    expected_status_code = HTTPStatus.CREATED
    expected_content_type = "application/json"
    expected_json = {"hello": "world"}

    assert response.status_code == expected_status_code
    assert response.headers["Content-Type"] == expected_content_type
    assert response.json == expected_json

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Content-Type"] == expected_content_type
    assert mock_response.json() == expected_json


@_MOCK_CTX_MARKER
def test_custom_reason_phrase(*, mock_ctx: _MockCtxType) -> None:
    """A custom HTTP reason phrase is preserved where the back end allows
    it.

    Only ``requests_mock`` exposes an API to set the reason phrase:

    * ``responses`` derives the reason from a status-code map, so an unknown
      code has no reason.
    * ``respx`` reads the phrase via the ``httpx`` WSGI transport, which drops
      it, so the reason phrase is empty.
    * HTTPretty crashes on unknown status codes (tracked in #1844), so it is
      not exercised here.
    """
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/")
    def _() -> Response:
        """Return a response with a custom reason phrase."""
        return Response(response="Hello", status="299 Custom Reason")

    test_client = app.test_client()
    response = test_client.get("/")

    expected_status_code = 299

    assert response.status == "299 Custom Reason"
    assert response.status_code == expected_status_code

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        if mock_obj_to_add is httpretty:
            pytest.skip(
                reason="HTTPretty crashes on unknown status codes; see #1844."
            )

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == expected_status_code

    if _uses_httpx2(mock_obj=mock_obj_to_add):
        assert isinstance(mock_response, httpx2.Response)
        assert mock_response.reason_phrase == ""
    elif isinstance(mock_obj_to_add, (respx.MockRouter, respx.Router)):
        assert isinstance(mock_response, httpx.Response)
        assert mock_response.reason_phrase == ""
    elif isinstance(
        mock_obj_to_add, (requests_mock.Mocker, requests_mock.Adapter)
    ):
        assert isinstance(mock_response, requests.Response)
        assert mock_response.reason == "Custom Reason"
    else:
        assert isinstance(mock_response, requests.Response)
        assert mock_response.reason is None


@_MOCK_CTX_MARKER
def test_route_with_variable_no_type_given(*, mock_ctx: _MockCtxType) -> None:
    """A route with a variable works."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/<my_variable>")
    def _(
        *,
        my_variable: str,
    ) -> str:
        """Return a simple message which includes the route variable."""
        return "Hello: " + my_variable

    test_client = app.test_client()
    response = test_client.get("/Frasier")

    expected_status_code = HTTPStatus.OK
    expected_content_type = "text/html; charset=utf-8"
    expected_data = b"Hello: Frasier"

    assert response.status_code == expected_status_code
    assert response.headers["Content-Type"] == expected_content_type
    assert response.data == expected_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/Frasier",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Content-Type"] == expected_content_type
    assert mock_response.text == expected_data.decode()


@_MOCK_CTX_MARKER
def test_route_with_string_variable(*, mock_ctx: _MockCtxType) -> None:
    """A route with a string variable works."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/<string:my_variable>")
    def _(
        *,
        my_variable: str,
    ) -> str:
        """Return a simple message which includes the route variable."""
        return "Hello: " + my_variable

    test_client = app.test_client()
    response = test_client.get("/Frasier")

    expected_status_code = HTTPStatus.OK
    expected_content_type = "text/html; charset=utf-8"
    expected_data = b"Hello: Frasier"

    assert response.status_code == expected_status_code
    assert response.headers["Content-Type"] == expected_content_type
    assert response.data == expected_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/Frasier",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Content-Type"] == expected_content_type
    assert mock_response.text == expected_data.decode()


@_MOCK_CTX_MARKER
def test_route_with_int_variable(*, mock_ctx: _MockCtxType) -> None:
    """A route with an int variable works."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/<int:my_variable>")
    def _(
        *,
        my_variable: int,
    ) -> str:
        """Return a simple message which includes the route variable."""
        return f"Hello: {my_variable + 5}"

    test_client = app.test_client()
    response = test_client.get("/4")

    expected_status_code = HTTPStatus.OK
    expected_content_type = "text/html; charset=utf-8"
    expected_data = b"Hello: 9"

    assert response.status_code == expected_status_code
    assert response.headers["Content-Type"] == expected_content_type
    assert response.data == expected_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/4",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Content-Type"] == expected_content_type
    assert mock_response.text == expected_data.decode()


@_MOCK_CTX_MARKER
def test_route_with_float_variable(*, mock_ctx: _MockCtxType) -> None:
    """A route with a float variable works."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/<float:my_variable>")
    def _(
        *,
        my_variable: float,
    ) -> str:
        """Return a simple message which includes the route variable."""
        return f"Hello: {my_variable + 5}"

    test_client = app.test_client()
    response = test_client.get("/4.0")

    expected_status_code = HTTPStatus.OK
    expected_content_type = "text/html; charset=utf-8"
    expected_data = b"Hello: 9.0"

    assert response.status_code == expected_status_code
    assert response.headers["Content-Type"] == expected_content_type
    assert response.data == expected_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/4.0",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Content-Type"] == expected_content_type
    assert mock_response.text == expected_data.decode()


@_MOCK_CTX_MARKER
def test_route_with_path_variable_with_slash(
    *, mock_ctx: _MockCtxType
) -> None:
    """A route with a path variable works."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/<path:my_variable>")
    def _(
        *,
        my_variable: str,
    ) -> str:
        """Return a simple message which includes the route variable."""
        return "Hello: " + my_variable

    test_client = app.test_client()
    response = test_client.get("/foo/bar")

    expected_status_code = HTTPStatus.OK
    expected_content_type = "text/html; charset=utf-8"
    expected_data = b"Hello: foo/bar"

    assert response.status_code == expected_status_code
    assert response.headers["Content-Type"] == expected_content_type
    assert response.data == expected_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/foo/bar",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Content-Type"] == expected_content_type
    assert mock_response.text == expected_data.decode()


@_MOCK_CTX_MARKER
def test_route_with_custom_nonisolating_converter(
    *,
    mock_ctx: _MockCtxType,
) -> None:
    """A custom non-isolating converter can span path segments."""
    app = Flask(import_name=__name__, static_folder=None)

    class _EverythingConverter(BaseConverter):
        """Match values containing slashes."""

        regex = ".*?"
        part_isolating = False

    assert not _EverythingConverter.part_isolating
    app.url_map.converters["everything"] = _EverythingConverter

    @app.route(rule="/files/<everything:value>")
    def _(
        *,
        value: str,
    ) -> str:
        """Return the converted value."""
        return value

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)
        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )
        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/files/foo/bar",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == HTTPStatus.OK
    assert mock_response.text == "foo/bar"


@_MOCK_CTX_MARKER
def test_route_with_uuid_variable(*, mock_ctx: _MockCtxType) -> None:
    """A route with a uuid variable works."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/<uuid:my_variable>")
    def _(
        *,
        my_variable: uuid.UUID,
    ) -> str:
        """Return a simple message which includes the route variables."""
        return "Hello: " + my_variable.hex

    test_client = app.test_client()
    random_uuid = uuid.uuid4()
    response = test_client.get(f"/{random_uuid}")

    expected_status_code = HTTPStatus.OK
    expected_content_type = "text/html; charset=utf-8"
    expected_data = f"Hello: {random_uuid.hex}".encode()

    assert response.status_code == expected_status_code
    assert response.headers["Content-Type"] == expected_content_type
    assert response.data == expected_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url=f"http://www.example.com/{random_uuid}",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Content-Type"] == expected_content_type
    assert mock_response.text == expected_data.decode()


@_MOCK_CTX_MARKER
def test_nested_path(*, mock_ctx: _MockCtxType) -> None:
    """A route with a variable nested in a path works."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/users/<int:my_variable>/posts")
    def _(
        *,
        my_variable: int,
    ) -> str:
        """Return a simple message which includes the route variable."""
        return f"Posts for: {my_variable}"

    test_client = app.test_client()
    response = test_client.get("/users/4/posts")

    expected_status_code = HTTPStatus.OK
    expected_content_type = "text/html; charset=utf-8"
    expected_data = b"Posts for: 4"

    assert response.status_code == expected_status_code
    assert response.headers["Content-Type"] == expected_content_type
    assert response.data == expected_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/users/4/posts",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Content-Type"] == expected_content_type
    assert mock_response.text == expected_data.decode()


@_MOCK_CTX_MARKER
def test_route_with_multiple_variables(*, mock_ctx: _MockCtxType) -> None:
    """A route with multiple variables works."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/users/<string:my_org>/<string:my_user>/posts")
    def _(
        *,
        my_org: str,
        my_user: str,
    ) -> str:
        """Return a simple message which includes the route variables."""
        return "Posts for: " + my_org + "/" + my_user

    test_client = app.test_client()
    response = test_client.get("/users/cranes/frasier/posts")

    expected_status_code = HTTPStatus.OK
    expected_content_type = "text/html; charset=utf-8"
    expected_data = b"Posts for: cranes/frasier"

    assert response.status_code == expected_status_code
    assert response.headers["Content-Type"] == expected_content_type
    assert response.data == expected_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/users/cranes/frasier/posts",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Content-Type"] == expected_content_type
    assert mock_response.text == expected_data.decode()


@_MOCK_CTX_MARKER
def test_route_with_custom_converter_quoted_gt(
    *,
    mock_ctx: _MockCtxType,
) -> None:
    """A route with a custom converter argument containing a quoted ``>``
    works.

    The rule grammar allows a converter argument such as ``"[^>]+"`` to
    contain a ``>``.  The pattern generation must not truncate the placeholder
    at that quoted character.
    """
    app = Flask(import_name=__name__, static_folder=None)

    class _RegexConverter(BaseConverter):
        """A converter which matches a given regular expression."""

        def __init__(self, url_map: Map, pattern: str, /) -> None:
            """Store the given pattern as the converter's regex."""
            super().__init__(map=url_map)
            self.regex = pattern

    app.url_map.converters["regex"] = _RegexConverter

    @app.route(rule='/items/<regex("[^>]+"):my_variable>')
    def _(
        *,
        my_variable: str,
    ) -> str:
        """Return a simple message which includes the route variable."""
        return "Hello: " + my_variable

    test_client = app.test_client()
    response = test_client.get("/items/abc")

    expected_status_code = HTTPStatus.OK
    expected_content_type = "text/html; charset=utf-8"
    expected_data = b"Hello: abc"

    assert response.status_code == expected_status_code
    assert response.headers["Content-Type"] == expected_content_type
    assert response.data == expected_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/items/abc",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Content-Type"] == expected_content_type
    assert mock_response.text == expected_data.decode()


@_MOCK_CTX_MARKER
def test_post_verb(*, mock_ctx: _MockCtxType) -> None:
    """A route with the POST verb works."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/", methods=["POST"])
    def _() -> str:
        """Return a simple message."""
        return "Hello, World!"

    test_client = app.test_client()
    response = test_client.post("/")

    expected_status_code = HTTPStatus.OK
    expected_content_type = "text/html; charset=utf-8"
    expected_data = b"Hello, World!"

    assert response.status_code == expected_status_code
    assert response.headers["Content-Type"] == expected_content_type
    assert response.data == expected_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_post(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/",
            cookies=None,
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Content-Type"] == expected_content_type
    assert mock_response.text == expected_data.decode()


@pytest.mark.parametrize(
    argnames="custom_content_length",
    argvalues=["1", "100"],
)
@_MOCK_CTX_MARKER
def test_incorrect_content_length(
    *,
    custom_content_length: str,
    mock_ctx: _MockCtxType,
) -> None:
    """
    Custom content length headers are passed through to the Flask
    endpoint.
    """
    app = Flask(import_name=__name__, static_folder=None)
    data = b"12345"

    @app.route(rule="/", methods=["POST"])
    def _() -> str:
        """Check some features of the request."""
        request.environ["wsgi.input_terminated"] = True
        assert len(data) == len(request.data)
        assert request.headers["Content-Length"] == custom_content_length
        return ""

    test_client = app.test_client()
    environ_builder = werkzeug.test.EnvironBuilder(
        path="/",
        method="POST",
        data=b"12345",
        environ_overrides={"CONTENT_LENGTH": custom_content_length},
    )

    response = test_client.open(environ_builder.get_request())

    expected_status_code = HTTPStatus.OK

    assert response.status_code == expected_status_code

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_post_with_content_length(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/",
            data=data,
            content_length=custom_content_length,
        )

    assert mock_response.status_code == expected_status_code


@_MOCK_CTX_MARKER
def test_multiple_http_verbs(*, mock_ctx: _MockCtxType) -> None:
    """A route with multiple verbs works."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/", methods=["GET", "POST"])
    def _() -> str:
        """Return a simple message."""
        return "Hello, World!"

    test_client = app.test_client()
    get_response = test_client.get("/")
    post_response = test_client.post("/")

    expected_status_code = HTTPStatus.OK
    expected_content_type = "text/html; charset=utf-8"
    expected_data = b"Hello, World!"

    assert get_response.status_code == expected_status_code
    assert get_response.headers["Content-Type"] == expected_content_type
    assert get_response.data == expected_data

    assert post_response.status_code == expected_status_code
    assert post_response.headers["Content-Type"] == expected_content_type
    assert post_response.data == expected_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_get_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/",
            headers=None,
            allow_redirects=True,
        )
        mock_post_response = _do_post(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/",
            cookies=None,
        )

    assert mock_get_response.status_code == expected_status_code
    assert mock_get_response.headers["Content-Type"] == expected_content_type
    assert mock_get_response.text == expected_data.decode()

    assert mock_post_response.status_code == expected_status_code
    assert mock_post_response.headers["Content-Type"] == expected_content_type
    assert mock_post_response.text == expected_data.decode()


@_MOCK_CTX_MARKER_NO_HTTPRETTY
def test_wrong_type_given(*, mock_ctx: _MockCtxType) -> None:
    """A URL which violates a converter constraint is not intercepted.

    Flask routing does not match ``/a`` against ``/<int:my_variable>``, so the
    helper leaves the request unmatched instead of forwarding it and returning
    a 404 from Flask. A URL that satisfies the constraint is still intercepted.
    """
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/<int:my_variable>")
    def _(
        *,
        my_variable: int,
    ) -> str:
        """Return a simple message which includes the route variable."""
        return f"Hello: {my_variable}"

    test_client = app.test_client()
    response = test_client.get("/a")
    assert response.status_code == HTTPStatus.NOT_FOUND

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        expected_exceptions: tuple[type[Exception], ...] = (
            AllMockedAssertionError,
            requests.exceptions.ConnectionError,
            NoMockAddress,
        )
        with pytest.raises(expected_exception=expected_exceptions):
            _response = _do_get(
                mock_obj=mock_obj_to_add,
                url="http://www.example.com/a",
                headers=None,
                allow_redirects=True,
            )

        valid_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/123",
            headers=None,
            allow_redirects=True,
        )

    assert valid_response.status_code == HTTPStatus.OK
    assert valid_response.text == "Hello: 123"


@_MOCK_CTX_MARKER
def test_405_no_such_method(*, mock_ctx: _MockCtxType) -> None:
    """A route with the wrong method given works."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/")
    def _() -> str:
        """Return an empty string."""
        return ""

    test_client = app.test_client()
    valid_response = test_client.get("/")
    assert valid_response.status_code == HTTPStatus.OK
    assert valid_response.text == ""
    response = test_client.post("/")

    expected_status_code = HTTPStatus.METHOD_NOT_ALLOWED
    expected_content_type = "text/html; charset=utf-8"

    assert response.status_code == expected_status_code
    assert response.headers["Content-Type"] == expected_content_type
    assert b"not allowed for the requested URL." in response.data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_post(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/",
            cookies=None,
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Content-Type"] == expected_content_type
    assert mock_response.headers["Allow"] == response.headers["Allow"]
    assert "not allowed for the requested URL." in mock_response.text


@_MOCK_CTX_MARKER
def test_request_needs_content_type(*, mock_ctx: _MockCtxType) -> None:
    """Routes which require a content type are supported."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/")
    def _() -> str:
        """Check the MIME type and return a simple message."""
        assert request.mimetype == "application/json"
        return "Hello, World!"

    test_client = app.test_client()
    response = test_client.get("/", content_type="application/json")

    expected_status_code = HTTPStatus.OK
    expected_content_type = "text/html; charset=utf-8"
    expected_data = b"Hello, World!"

    assert response.status_code == expected_status_code
    assert response.headers["Content-Type"] == expected_content_type
    assert response.data == expected_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com",
            headers={"Content-Type": "application/json"},
            allow_redirects=True,
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Content-Type"] == expected_content_type
    assert mock_response.text == expected_data.decode()


@_MOCK_CTX_MARKER
def test_request_needs_data(*, mock_ctx: _MockCtxType) -> None:
    """Routes which require data are supported."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/")
    def _() -> str:
        """Check the MIME type and return some given data."""
        assert request.mimetype == "application/json"
        assert request.get_json() == {"hello": "world"}
        return "world"

    test_client = app.test_client()
    response = test_client.get(
        "/",
        content_type="application/json",
        data=json.dumps(obj={"hello": "world"}),
    )

    expected_status_code = HTTPStatus.OK
    expected_content_type = "text/html; charset=utf-8"
    expected_data = b"world"

    assert response.status_code == expected_status_code
    assert response.headers["Content-Type"] == expected_content_type
    assert response.data == expected_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_request_with_content(
            mock_obj=mock_obj_to_add,
            method="GET",
            url="http://www.example.com",
            headers={"Content-Type": "application/json"},
            content=json.dumps(obj={"hello": "world"}).encode(),
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Content-Type"] == expected_content_type
    assert mock_response.text == expected_data.decode()


@_MOCK_CTX_MARKER
def test_iterable_streaming_request_body(*, mock_ctx: _MockCtxType) -> None:
    """Iterable (chunked/streaming) request bodies do not crash the
    callback.

    With the ``responses`` and ``requests-mock`` backends the iterable is
    consumed into raw bytes and delivered to Flask. The other backends leave
    the body chunk-framed or unread, but must at least not error.
    """
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/", methods=["POST"])
    def _() -> str:
        """Echo the raw request body."""
        return request.get_data(as_text=True)

    expected_status_code = HTTPStatus.OK
    expected_data = b"abcdef"

    def chunks() -> Iterator[bytes]:
        """Yield the request body in chunks."""
        yield b"abc"
        yield b"def"

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        delivers_body = isinstance(
            mock_obj_to_add,
            (responses.RequestsMock, requests_mock.Mocker),
        )
        mock_response = _do_request_with_content(
            mock_obj=mock_obj_to_add,
            method="POST",
            url="http://www.example.com",
            headers=None,
            content=chunks(),
        )

    assert mock_response.status_code == expected_status_code
    if delivers_body:
        assert mock_response.text == expected_data.decode()


@pytest.mark.parametrize(
    argnames="body",
    argvalues=[
        pytest.param(BytesIO(initial_bytes=b"body"), id="file-like"),
        pytest.param(bytearray(b"body"), id="bytearray"),
        pytest.param(iter(("bo", "dy")), id="text-chunks"),
        pytest.param(
            BytesIO(initial_bytes=b"body").getbuffer(),
            id="memoryview",
        ),
    ],
)
def test_prepared_request_body(
    *,
    body: BytesIO | bytearray | memoryview | Iterator[str | bytes],
) -> None:
    """A file-like, buffer, or iterable body is delivered to Flask."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/", methods=["POST"])
    def _() -> bytes:
        """Echo the request body."""
        return request.get_data()

    prepared_request = requests.Request(
        method="POST",
        url="http://www.example.com",
        data=body,
    ).prepare()

    mock_obj = requests_mock.Mocker()
    with mock_obj:
        add_flask_app_to_mock(
            mock_obj=mock_obj,
            flask_app=app,
            base_url="http://www.example.com",
        )
        response = requests.Session().send(
            request=prepared_request,
            timeout=_TIMEOUT_SECONDS,
        )

    assert response.content == b"body"


@pytest.mark.parametrize(
    argnames=("data", "message"),
    argvalues=[
        pytest.param(object(), "iterable request body", id="non-iterable"),
        pytest.param(iter([1]), "body chunk", id="invalid-chunk"),
    ],
)
def test_requests_mock_rejects_invalid_body(
    *, data: object, message: str
) -> None:
    """Reject invalid bodies while forwarding a request to Flask."""
    app = Flask(import_name=__name__, static_folder=None)

    app.add_url_rule(rule="/", endpoint="root")

    adapter = requests_mock.Adapter()
    add_flask_app_to_mock(
        mock_obj=adapter, flask_app=app, base_url="http://www.example.com"
    )
    prepared = requests.Request(
        method="POST", url="http://www.example.com", data=data
    ).prepare()

    with pytest.raises(expected_exception=TypeError, match=message):
        _ = adapter.send(request=prepared)


def test_requests_mock_rejects_missing_headers() -> None:
    """Reject a prepared request without headers."""
    app = Flask(import_name=__name__, static_folder=None)

    app.add_url_rule(rule="/", endpoint="root")

    adapter = requests_mock.Adapter()
    add_flask_app_to_mock(
        mock_obj=adapter, flask_app=app, base_url="http://www.example.com"
    )
    prepared = requests.PreparedRequest()
    prepared.method = "GET"
    prepared.url = "http://www.example.com"

    with pytest.raises(
        expected_exception=TypeError, match="supply a prepared request"
    ):
        _ = adapter.send(request=prepared)


@_MOCK_CTX_MARKER
def test_multiple_functions_same_path_different_type(
    *,
    mock_ctx: _MockCtxType,
) -> None:
    """
    When multiple functions exist with the same path but have a
    different type,
    the mock matches them just the same.
    """
    app = Flask(import_name=__name__, static_folder=None)

    def show_type(*, variable: float | str) -> str:
        """Return a string which includes the type of the variable."""
        return f"{variable}, {type(variable)}"

    app.add_url_rule(rule="/<variable>", view_func=show_type)
    app.add_url_rule(rule="/<int:variable>", view_func=show_type)
    app.add_url_rule(rule="/<string:variable>", view_func=show_type)

    test_client = app.test_client()
    response = test_client.get("/4")

    expected_status_code = HTTPStatus.OK
    expected_content_type = "text/html; charset=utf-8"
    expected_data = b"4, <class 'int'>"

    assert response.status_code == expected_status_code
    assert response.headers["Content-Type"] == expected_content_type
    assert response.data == expected_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/4",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Content-Type"] == expected_content_type
    assert mock_response.text == expected_data.decode()


@_MOCK_CTX_MARKER
def test_query_string(*, mock_ctx: _MockCtxType) -> None:
    """Query strings work."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/")
    def _() -> str:
        """
        Return a simple message which includes a request query
        parameter.
        """
        result = request.args["frasier"]
        return f"Hello: {result}"

    test_client = app.test_client()
    response = test_client.get("/?frasier=crane")

    expected_status_code = HTTPStatus.OK
    expected_content_type = "text/html; charset=utf-8"
    expected_data = b"Hello: crane"

    assert response.status_code == expected_status_code
    assert response.headers["Content-Type"] == expected_content_type
    assert response.data == expected_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com?frasier=crane",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Content-Type"] == expected_content_type
    assert mock_response.text == expected_data.decode()


@_MOCK_CTX_MARKER
def test_cookies(*, mock_ctx: _MockCtxType) -> None:
    """Cookies work."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/", methods=["POST"])
    def _() -> Response:
        """Set cookies and return a simple message."""
        response = make_response()
        response.set_cookie(key="frasier_set", value="crane_set")
        assert len(request.cookies) > 0, request
        assert request.cookies["frasier"] == "crane"
        assert request.cookies["frasier2"] == "crane2"
        response.data = "Hello, World!"
        return response

    test_client = app.test_client()
    test_client.set_cookie(
        domain="localhost",
        key="frasier",
        value="crane",
    )
    test_client.set_cookie(
        domain="localhost",
        key="frasier2",
        value="crane2",
    )
    response = test_client.post("/")

    expected_status_code = HTTPStatus.OK
    expected_content_type = "text/html; charset=utf-8"
    expected_data = b"Hello, World!"

    assert response.status_code == expected_status_code, response.data
    assert response.headers["Content-Type"] == expected_content_type
    new_cookie = test_client.get_cookie(key="frasier_set")
    assert new_cookie is not None
    assert new_cookie.key == "frasier_set"
    assert new_cookie.value == "crane_set"
    assert response.data == expected_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_post(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com",
            cookies={
                "frasier": "crane",
                "frasier2": "crane2",
            },
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Content-Type"] == expected_content_type
    assert mock_response.text == expected_data.decode()
    assert mock_response.cookies["frasier_set"] == "crane_set"


@_MOCK_CTX_MARKER
def test_duplicate_cookies(*, mock_ctx: _MockCtxType) -> None:
    """Duplicate cookies with the same name are preserved."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/", methods=["GET"])
    def _() -> Response:
        """Return the duplicate cookie values and the raw ``Cookie``
        header.
        """
        assert request.cookies.getlist(key="id") == ["one", "two"]
        assert request.headers["Cookie"] == "id=one; id=two"
        return make_response()

    headers = {"Cookie": "id=one; id=two"}

    test_client = app.test_client(use_cookies=False)
    response = test_client.get("/", headers=headers)

    expected_status_code = HTTPStatus.OK

    assert response.status_code == expected_status_code, response.data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com",
            headers=headers,
            allow_redirects=True,
        )

    assert mock_response.status_code == expected_status_code


@_MOCK_CTX_MARKER
def test_cookie_name_rejected_by_simplecookie(
    *,
    mock_ctx: _MockCtxType,
) -> None:
    """A cookie name rejected by ``SimpleCookie`` is forwarded."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/", methods=["GET"])
    def _() -> Response:
        """Echo the received cookie pairs as JSON."""
        return jsonify(pairs=list(request.cookies.items(multi=True)))

    headers = {"Cookie": "good=1; bad@name=2; second=3"}
    expected_pairs = [["good", "1"], ["bad@name", "2"], ["second", "3"]]

    direct_response = app.test_client(use_cookies=False).get(
        "/",
        headers=headers,
    )
    assert direct_response.status_code == HTTPStatus.OK
    assert direct_response.json == {"pairs": expected_pairs}

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)
        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )
        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com",
            headers=headers,
            allow_redirects=True,
        )

    assert mock_response.status_code == HTTPStatus.OK
    assert mock_response.json() == {"pairs": expected_pairs}


@_MOCK_CTX_MARKER
def test_valueless_cookie_token(*, mock_ctx: _MockCtxType) -> None:
    """A valueless cookie token is forwarded without changing its
    header.
    """
    app = Flask(import_name=__name__, static_folder=None)
    cookie_header = "good=1; valueless; second=2"

    @app.route(rule="/")
    def _() -> Response:
        """Return the parsed cookies and raw request header."""
        return jsonify(
            {
                "pairs": list(request.cookies.items(multi=True)),
                "raw": request.headers.get(key="Cookie"),
            }
        )

    test_client = app.test_client(use_cookies=False)
    response = test_client.get("/", headers={"Cookie": cookie_header})
    expected_pairs = [["good", "1"], ["valueless", ""], ["second", "2"]]
    assert response.json == {"pairs": expected_pairs, "raw": cookie_header}

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)
        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )
        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com",
            headers={"Cookie": cookie_header},
            allow_redirects=True,
        )

    assert mock_response.json() == {
        "pairs": expected_pairs,
        "raw": cookie_header,
    }


@_MOCK_CTX_MARKER
def test_no_content_type(*, mock_ctx: _MockCtxType) -> None:
    """It is possible to get a response without a content type."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/", methods=["GET"])
    def _() -> Response:
        """Return a simple message with no Content-Type."""
        response = make_response()
        response.data = "Hello, World!"
        del response.headers["Content-Type"]
        return response

    test_client = app.test_client()
    response = test_client.get("/")

    expected_status_code = HTTPStatus.OK
    expected_data = b"Hello, World!"

    assert response.status_code == expected_status_code
    assert "Content-Type" not in response.headers
    assert response.data == expected_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == expected_status_code
    assert "Content-Type" not in mock_response.headers
    assert mock_response.text == expected_data.decode()


@_MOCK_CTX_MARKER
def test_overlapping_routes_multiple_requests(
    *, mock_ctx: _MockCtxType
) -> None:
    """
    A route with overlap to another route works across multiple
    requests.
    """
    app = Flask(import_name=__name__, static_folder=None)

    def base_route() -> str:
        """Return a simple message."""
        return "Hello: World"

    def with_variable(*, my_variable: str) -> str:
        """Return a simple message which includes the route variable."""
        return "Hello: " + my_variable

    app.add_url_rule(rule="/base", methods=["GET"], view_func=base_route)
    app.add_url_rule(
        rule="/base/<string:my_variable>",
        methods=["GET"],
        view_func=with_variable,
    )

    test_client = app.test_client()
    response = test_client.get("/base")

    expected_status_code = HTTPStatus.OK
    expected_content_type = "text/html; charset=utf-8"
    expected_base_data = b"Hello: World"

    assert response.status_code == expected_status_code
    assert response.data == expected_base_data

    test_client = app.test_client()
    response = test_client.get("/base/Frasier")

    expected_var_data = b"Hello: Frasier"

    assert response.status_code == expected_status_code
    assert response.data == expected_var_data

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response_base = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/base",
            headers=None,
            allow_redirects=True,
        )

        mock_response_var = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/base/Frasier",
            headers=None,
            allow_redirects=True,
        )

        mock_response_base_2 = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/base",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response_base.status_code == expected_status_code
    assert mock_response_base.headers["Content-Type"] == expected_content_type
    assert mock_response_base.text == expected_base_data.decode()

    assert mock_response_var.status_code == expected_status_code
    assert mock_response_var.headers["Content-Type"] == expected_content_type
    assert mock_response_var.text == expected_var_data.decode()

    assert mock_response_base_2.status_code == expected_status_code
    assert (
        mock_response_base_2.headers["Content-Type"] == expected_content_type
    )
    assert mock_response_base_2.text == expected_base_data.decode()


@_MOCK_CTX_MARKER
def test_multiple_variables_no_extra_segments(
    *, mock_ctx: _MockCtxType
) -> None:
    """
    A route with multiple variables should not match URLs with extra
    segments.
    """
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/users/<string:my_org>/<string:my_user>/posts")
    def _(
        *,
        my_org: str,
        my_user: str,
    ) -> str:
        """Return a simple message which includes the route variables."""
        return "Posts for: " + my_org + "/" + my_user

    # Verify the real Flask app rejects URLs with extra segments
    test_client = app.test_client()
    response = test_client.get("/users/cranes/frasier/extra/posts")
    assert response.status_code == HTTPStatus.NOT_FOUND

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        # Verify that the correct URL works
        valid_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/users/cranes/frasier/posts",
            headers=None,
            allow_redirects=True,
        )
        assert valid_response.status_code == HTTPStatus.OK
        assert valid_response.text == "Posts for: cranes/frasier"


@_MOCK_CTX_MARKER_NO_HTTPRETTY
def test_multiple_variables_rejects_extra_segments(
    *,
    mock_ctx: _MockCtxType,
) -> None:
    """
    URLs with extra path segments should not match routes with multiple
    variables.
    """
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/users/<string:my_org>/<string:my_user>/posts")
    def _(
        *,
        my_org: str,
        my_user: str,
    ) -> str:
        """Return a simple message which includes the route variables."""
        return "Posts for: " + my_org + "/" + my_user

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)
        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        expected_exceptions: tuple[type[Exception], ...] = (
            AllMockedAssertionError,
            requests.exceptions.ConnectionError,
            NoMockAddress,
        )
        with pytest.raises(expected_exception=expected_exceptions):
            _response = _do_get(
                mock_obj=mock_obj_to_add,
                url="http://www.example.com/users/cranes/frasier/extra/posts",
                headers=None,
                allow_redirects=True,
            )

        valid_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/users/cranes/frasier/posts",
            headers=None,
            allow_redirects=True,
        )
        assert valid_response.status_code == HTTPStatus.OK
        assert valid_response.text == "Posts for: cranes/frasier"


@_MOCK_CTX_MARKER
def test_route_matches_optional_query_string(
    *, mock_ctx: _MockCtxType
) -> None:
    """
    A route such as ``/api`` matches its exact path both with and
    without a
    query string.
    """
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/api")
    def _() -> str:
        """Return a simple message."""
        return "api"

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)
        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/api",
            headers=None,
            allow_redirects=True,
        )
        assert mock_response.status_code == HTTPStatus.OK
        assert mock_response.text == "api"

        query_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/api?x=1",
            headers=None,
            allow_redirects=True,
        )
        assert query_response.status_code == HTTPStatus.OK
        assert query_response.text == "api"


@_MOCK_CTX_MARKER_NO_HTTPRETTY
def test_route_does_not_match_path_prefix(*, mock_ctx: _MockCtxType) -> None:
    """
    A route such as ``/api`` does not intercept unrelated paths which
    share
    its prefix, such as ``/api-extra``.
    """
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/api")
    def _() -> str:
        """Return a simple message."""
        return "api"

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)
        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        expected_exceptions: tuple[type[Exception], ...] = (
            AllMockedAssertionError,
            requests.exceptions.ConnectionError,
            NoMockAddress,
        )
        with pytest.raises(expected_exception=expected_exceptions):
            _response = _do_get(
                mock_obj=mock_obj_to_add,
                url="http://www.example.com/api-extra",
                headers=None,
                allow_redirects=True,
            )

        valid_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/api",
            headers=None,
            allow_redirects=True,
        )
        assert valid_response.status_code == HTTPStatus.OK
        assert valid_response.text == "api"


@_MOCK_CTX_MARKER_NO_HTTPRETTY
def test_string_variable_rejects_extra_segments(
    *,
    mock_ctx: _MockCtxType,
) -> None:
    """
    A route with a single string variable does not match URLs with extra
    path segments.
    """
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/<string:my_variable>")
    def _(
        *,
        my_variable: str,
    ) -> str:
        """Return the matched path variable."""
        return my_variable

    # The real Flask app rejects URLs with extra segments.
    test_client = app.test_client()
    response = test_client.get("/foo/bar")
    assert response.status_code == HTTPStatus.NOT_FOUND

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)
        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )

        expected_exceptions: tuple[type[Exception], ...] = (
            AllMockedAssertionError,
            requests.exceptions.ConnectionError,
            NoMockAddress,
        )
        with pytest.raises(expected_exception=expected_exceptions):
            _response = _do_get(
                mock_obj=mock_obj_to_add,
                url="http://www.example.com/foo/bar",
                headers=None,
                allow_redirects=True,
            )

        valid_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/foo",
            headers=None,
            allow_redirects=True,
        )
        assert valid_response.status_code == HTTPStatus.OK
        assert valid_response.text == "foo"


@_MOCK_CTX_MARKER_NO_HTTPRETTY
def test_literal_url_components_are_escaped(
    *,
    mock_ctx: _MockCtxType,
) -> None:
    """Regex meta-characters in literal URL components stay literal."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/literal.json")
    def _() -> str:
        """Return a simple message."""
        return "matched"

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)
        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://api.example.com",
        )
        matched_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://api.example.com/literal.json",
            headers=None,
            allow_redirects=True,
        )
        assert matched_response.status_code == HTTPStatus.OK
        assert matched_response.text == "matched"

        expected_exceptions: tuple[type[Exception], ...] = (
            AllMockedAssertionError,
            requests.exceptions.ConnectionError,
            NoMockAddress,
        )
        with pytest.raises(expected_exception=expected_exceptions):
            _response = _do_get(
                mock_obj=mock_obj_to_add,
                url="http://apiXexampleYcom/literalXjson",
                headers=None,
                allow_redirects=True,
            )


def test_unknown_mock_module() -> None:
    """When an unknown mock module is passed in, an error is raised."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/")
    def _() -> str:
        """Return a simple message."""
        return ""

    response = app.test_client().get("/")
    assert response.status_code == HTTPStatus.OK
    assert response.text == ""

    expected_error = (
        "Expected a HTTPretty, ``requests_mock``, "
        "``respx``, or ``responses`` object, "
        "got module 'json'."
    )
    with pytest.raises(expected_exception=TypeError, match=expected_error):
        add_flask_app_to_mock(
            mock_obj=json,
            flask_app=app,
            base_url="http://www.example.com",
        )


def test_unknown_mock_object() -> None:
    """When an unknown mock object is passed in, an error is raised."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/")
    def _() -> str:
        """Return a simple message."""
        return ""

    unknown_mock_obj = object()
    response = app.test_client().get("/")
    assert response.status_code == HTTPStatus.OK
    assert response.text == ""

    expected_error = (
        "Expected a HTTPretty, ``requests_mock``, "
        "``respx``, or ``responses`` object, "
        "got module 'object'."
    )
    with pytest.raises(expected_exception=TypeError, match=expected_error):
        add_flask_app_to_mock(
            mock_obj=unknown_mock_obj,
            flask_app=app,
            base_url="http://www.example.com",
        )


@_MOCK_CTX_MARKER
def test_preserve_host_and_scheme(*, mock_ctx: _MockCtxType) -> None:
    """The intercepted request host and scheme reach the Flask app."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/")
    def _() -> dict[str, str | bool]:
        """Return details of the incoming request origin."""
        return {
            "url": request.url,
            "host": request.host,
            "scheme": request.scheme,
            "secure": request.is_secure,
        }

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)

        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="https://api.example.com",
        )

        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="https://api.example.com",
            headers=None,
            allow_redirects=True,
        )

    response_json: object = mock_response.json()

    assert response_json == {
        "url": "https://api.example.com/",
        "host": "api.example.com",
        "scheme": "https",
        "secure": True,
    }


@_MOCK_CTX_MARKER
def test_call_on_close_runs(*, mock_ctx: _MockCtxType) -> None:
    """Response close callbacks run after the forwarded response is
    consumed.
    """
    events: list[str] = []
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/")
    def _() -> Response:
        """Return a response with a close callback."""
        response = Response(response="ok")
        _ = response.call_on_close(func=lambda: events.append("closed"))
        return response

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)
        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )
        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com",
            headers=None,
            allow_redirects=True,
        )
        assert mock_response.text == "ok"

    assert events == ["closed"]


@_MOCK_CTX_MARKER
def test_missing_trailing_slash_redirect(*, mock_ctx: _MockCtxType) -> None:
    """A missing trailing slash is forwarded for Flask to redirect."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/folder/")
    def _() -> str:
        """Return a simple message."""
        return "Hello, World!"

    test_client = app.test_client()
    response = test_client.get("/folder", follow_redirects=False)
    expected_status_code = HTTPStatus.PERMANENT_REDIRECT
    expected_location_suffix = "/folder/"
    assert response.status_code == expected_status_code
    assert response.headers["Location"].endswith(expected_location_suffix)

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)
        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )
        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://www.example.com/folder",
            allow_redirects=False,
            headers=None,
        )

    assert mock_response.status_code == expected_status_code
    assert mock_response.headers["Location"].endswith(expected_location_suffix)

    direct_response = test_client.get("/folder/")
    assert direct_response.data == b"Hello, World!"


def _host_matching_app() -> Flask:
    """Create an app with one host-constrained route."""
    app = Flask(import_name=__name__, host_matching=True, static_folder=None)

    @app.route(rule="/", host="api.example.com")
    def _() -> str:
        """Return a simple message."""
        return "Hello, World!"

    return app


def test_host_matching_rule_treats_dots_as_literals() -> None:
    """Dots in a host rule do not match arbitrary characters."""
    mock_obj = responses.RequestsMock()

    add_flask_app_to_mock(
        mock_obj=mock_obj,
        flask_app=_host_matching_app(),
        base_url="http://apiXexampleYcom",
    )

    assert mock_obj.registered() == []


@pytest.mark.parametrize(
    argnames=("base_url", "should_register"),
    argvalues=[
        pytest.param("http://123.example.com", True, id="valid"),
        pytest.param("http://tenant.example.com", False, id="invalid"),
    ],
)
def test_host_matching_rule_respects_converter(
    *,
    base_url: str,
    should_register: bool,
) -> None:
    """Dynamic host rules use their routing converter constraints."""
    app = Flask(import_name=__name__, host_matching=True, static_folder=None)

    @app.route(rule="/", host="<int:tenant>.example.com")
    def _(
        *,
        tenant: int,
    ) -> str:
        """Return the converted tenant."""
        return f"{tenant}"

    direct_response = app.test_client().get(
        "/",
        base_url="http://123.example.com",
    )
    assert direct_response.text == "123"

    mock_obj = responses.RequestsMock()
    add_flask_app_to_mock(
        mock_obj=mock_obj,
        flask_app=app,
        base_url=base_url,
    )

    assert bool(mock_obj.registered()) is should_register


@_MOCK_CTX_MARKER
def test_host_matching_rule_not_registered_for_other_host(
    *,
    mock_ctx: _MockCtxType,
) -> None:
    """A host-constrained rule is skipped for a different base URL
    host.
    """
    app = _host_matching_app()

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)
        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://other.example.com",
        )
        expected_exceptions: tuple[type[Exception], ...] = (
            AllMockedAssertionError,
            requests.exceptions.ConnectionError,
            NoMockAddress,
            ValueError,
        )
        with pytest.raises(expected_exception=expected_exceptions):
            _response = _do_get(
                mock_obj=mock_obj_to_add,
                url="http://other.example.com/",
                headers=None,
                allow_redirects=True,
            )


@_MOCK_CTX_MARKER
def test_host_matching_rule_registered_for_matching_host(
    *,
    mock_ctx: _MockCtxType,
) -> None:
    """A host-constrained rule is registered for a matching base URL
    host.
    """
    app = _host_matching_app()

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)
        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://api.example.com",
        )
        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url="http://api.example.com/",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == HTTPStatus.OK
    assert mock_response.text == "Hello, World!"


@pytest.mark.parametrize(
    argnames="base_url",
    argvalues=[
        pytest.param("http://münich.example", id="unicode"),
        pytest.param("http://m%C3%BCnich.example", id="percent-encoded"),
    ],
)
@_MOCK_CTX_MARKER
def test_internationalized_base_url(
    *,
    mock_ctx: _MockCtxType,
    base_url: str,
) -> None:
    """A Unicode base URL host is registered in its ASCII IDNA form."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule="/")
    def _() -> str:
        """Return a simple message."""
        return "Hello, World!"

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)
        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url=base_url,
        )
        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url=base_url,
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == HTTPStatus.OK
    assert mock_response.text == "Hello, World!"


def test_internationalized_host_rule_is_registered() -> None:
    """A Unicode host rule applies to its IDNA-normalized base URL."""
    app = Flask(import_name=__name__, host_matching=True, static_folder=None)
    app.add_url_rule(
        rule="/",
        endpoint="internationalized",
        host="münich.example",
    )

    mock_obj = responses.RequestsMock()
    add_flask_app_to_mock(
        mock_obj=mock_obj,
        flask_app=app,
        base_url="http://münich.example",
    )

    assert len(mock_obj.registered()) > 0


@pytest.mark.parametrize(
    argnames=("route", "url_path"),
    argvalues=[
        ("/café", "/café"),
        ("/literal%2F", "/literal%252F"),
    ],
)
@_MOCK_CTX_MARKER
def test_percent_encoded_route(
    *,
    mock_ctx: _MockCtxType,
    route: str,
    url_path: str,
) -> None:
    """Static routes are matched in their percent-encoded form."""
    app = Flask(import_name=__name__, static_folder=None)

    @app.route(rule=route)
    def _() -> str:
        """Return a simple message."""
        return "Hello, World!"

    with mock_ctx() as mock_obj:
        mock_obj_to_add = _get_mock_obj(mock_obj=mock_obj)
        add_flask_app_to_mock(
            mock_obj=mock_obj_to_add,
            flask_app=app,
            base_url="http://www.example.com",
        )
        mock_response = _do_get(
            mock_obj=mock_obj_to_add,
            url=f"http://www.example.com{url_path}",
            headers=None,
            allow_redirects=True,
        )

    assert mock_response.status_code == HTTPStatus.OK
    assert mock_response.text == "Hello, World!"
