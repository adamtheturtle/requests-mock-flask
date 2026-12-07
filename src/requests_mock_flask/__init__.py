"""Package for ``requests_mock_flask``."""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Buffer, Iterable, Mapping
from types import ModuleType
from typing import (
    TYPE_CHECKING,
    Protocol,
    TypeGuard,
    override,
    runtime_checkable,
)
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import httpretty
import httpretty.http as httpretty_http
import httpx
import requests_mock
import responses
import respx
import werkzeug
import werkzeug.routing
from urllib3 import HTTPHeaderDict
from werkzeug.routing.rules import parse_converter_args

if TYPE_CHECKING:
    from collections.abc import Callable
    from wsgiref.types import StartResponse

    import flask
    import requests
    from urllib3.response import HTTPResponse

    type _HTTPHeaders = Mapping[str, bool | int | str | None]


@runtime_checkable
class _BinaryReader(Protocol):
    """A multipart body which supplies bytes from a stream."""

    def read(self) -> bytes:
        """Read the remaining bytes."""
        ...


# Match through the closing converter parenthesis so quoted arguments may
# contain angle brackets.
_RULE_VARIABLE = re.compile(
    pattern=r"<(?:(?P<converter>[a-zA-Z_][a-zA-Z0-9_]*)"
    r"(?:\((?P<arguments>.*?)\))?:)?"
    r"(?P<variable>[a-zA-Z_][a-zA-Z0-9_]*)>"
)


def _rule_regex(
    *,
    rule: werkzeug.routing.Rule,
    pattern: str,
    escape_literal: Callable[[str], str],
    group_converter: bool,
) -> str:
    """Build a regular expression using the configured converters."""
    parts: list[str] = []
    end = 0
    for match in _RULE_VARIABLE.finditer(string=pattern):
        parts.append(escape_literal(pattern[end : match.start()]))
        args: tuple[object, ...]
        kwargs: Mapping[str, object]
        groups = match.groupdict(default="")
        args, kwargs = parse_converter_args(argstr=groups["arguments"])
        converter_name = groups["converter"]
        converter = rule.get_converter(
            variable_name=groups["variable"],
            converter_name="default"
            if converter_name == ""
            else converter_name,
            args=args,
            kwargs=kwargs,
        )
        regex = converter.regex
        parts.append(f"(?:{regex})" if group_converter else regex)
        end = match.end()
    parts.append(escape_literal(pattern[end:]))
    return "".join(parts)


def _rule_methods(*, rule: werkzeug.routing.Rule) -> set[str]:
    """Return the methods that must be registered for a Flask rule."""
    methods = set(_KNOWN_HTTP_METHODS)
    if rule.methods is not None:
        for rule_method in rule.methods:
            typed_method: str = rule_method
            methods.add(typed_method)
    return methods


def _without_transfer_encoding(
    *,
    headers: Iterable[tuple[str, str]],
) -> HTTPHeaderDict:
    """Return headers excluding ``Transfer-Encoding``."""
    result = HTTPHeaderDict()
    for key, value in headers:
        if key.lower() != "transfer-encoding":
            result.add(key=key, val=value)
    return result


def _is_iterable(value: object, /) -> TypeGuard[Iterable[object]]:
    """Check whether a value supports iteration."""
    return isinstance(value, Iterable)


def _has_headers(value: object, /) -> TypeGuard[Mapping[str, object]]:
    """Check for a header mapping with text names."""
    if not _is_iterable(value):
        return False
    keys = value
    return isinstance(value, Mapping) and all(
        isinstance(key, str) for key in keys
    )


def _normalize_body(
    *,
    body: object,
) -> str | bytes | None:
    """Convert streaming request bodies to bytes for the WSGI app."""
    if body is None or isinstance(body, str | bytes):
        return body
    if isinstance(body, Buffer):
        return bytes(body)
    if isinstance(body, _BinaryReader):
        return body.read()
    if not _is_iterable(body):
        msg = "Expected an iterable request body."
        raise TypeError(msg)
    chunks: list[bytes] = []
    for part in body:
        if isinstance(part, str):
            chunks.append(part.encode())
        elif isinstance(part, Buffer):
            chunks.append(bytes(part))
        else:
            msg = "Expected a request body chunk to be text or bytes-like."
            raise TypeError(msg)
    return b"".join(chunks)


def _path_or_root(*, path: str) -> str:
    """Return the root path when a stripped request path is empty."""
    return "/" if path == "" else path


# Known HTTP methods to register for every route URL. We register all of
# these (rather than only the methods a rule supports) so that requests using
# an unsupported method for a known path are still forwarded to Flask, which
# then returns its usual ``405 Method Not Allowed`` response (including the
# ``Allow`` header and any custom error handler).
_KNOWN_HTTP_METHODS = frozenset(
    {
        "GET",
        "HEAD",
        "OPTIONS",
        "POST",
        "PUT",
        "DELETE",
        "PATCH",
        "TRACE",
    },
)


def _host_rule_matches_base_url(
    *,
    rule: werkzeug.routing.Rule,
    base_url_host: str | None,
    domain: str | None,
) -> bool:
    """Return whether a Flask host rule applies to ``base_url_host``."""
    if base_url_host is None or domain is None:
        return False

    host_pattern = _rule_regex(
        rule=rule,
        pattern=domain,
        escape_literal=lambda value, /: re.escape(
            pattern=_host_to_idna(host=value)
        ),
        group_converter=True,
    )
    return re.fullmatch(pattern=host_pattern, string=base_url_host) is not None


@dataclasses.dataclass(frozen=True)
class _FlaskReply:
    """A response received from the Flask test client."""

    status: int
    headers: HTTPHeaderDict
    body: bytes


class _FlaskResponsesRoute(responses.Response):
    """Serve a fresh Flask response for each intercepted request."""

    def __init__(
        self,
        *,
        method: str,
        url: re.Pattern[str],
        handler: Callable[[requests.PreparedRequest], _FlaskReply],
    ) -> None:
        """Bind a URL pattern to the Flask request handler."""
        super().__init__(method=method, url=url)
        self._handler = handler

    @override
    def get_response(self, request: requests.PreparedRequest) -> HTTPResponse:
        """Convert the Flask reply with the standard responses adapter."""
        reply = self._handler(request)
        return responses.Response(
            method=self.method,
            url=self.url,
            status=reply.status,
            headers=reply.headers,
            body=reply.body,
            content_type="",
        ).get_response(request=request)


@runtime_checkable
class _HTTPrettyRegistry(Protocol):
    """The HTTPretty interface for registering a callable response
    body.
    """

    def register_uri(
        self,
        *,
        method: str,
        uri: re.Pattern[str],
        body: Callable[
            [httpretty.core.HTTPrettyRequest, str, _HTTPHeaders],
            list[int | HTTPHeaderDict | bytes],
        ],
        forcing_headers: Mapping[str, None],
    ) -> None:
        """Register a Flask-backed response for a method and URI."""
        ...


@dataclasses.dataclass(frozen=True)
class _MockCallbacks:
    """Callbacks for each supported mock back end."""

    responses: Callable[[requests.PreparedRequest], _FlaskReply]
    requests_mock: Callable[
        [requests_mock.Request, requests_mock.Context], bytes
    ]
    respx: Callable[[httpx.Request], httpx.Response]
    httpretty: Callable[
        [httpretty.core.HTTPrettyRequest, str, _HTTPHeaders],
        list[int | HTTPHeaderDict | bytes],
    ]


def _register_mock(
    *,
    mock_obj: object,
    method: str,
    url: re.Pattern[str],
    callbacks: _MockCallbacks,
) -> None:
    """Register a single method/URL pair with the given mock back end.

    To support a new mock back end, add a case branch.
    """
    match mock_obj:
        case responses.RequestsMock() | ModuleType() if (
            not isinstance(mock_obj, ModuleType)
            or mock_obj.__name__ == "responses"
        ):
            _ = mock_obj.add(
                _FlaskResponsesRoute(
                    method=method,
                    url=url,
                    handler=callbacks.responses,
                )
            )
        case requests_mock.Mocker() | requests_mock.Adapter():
            _ = mock_obj.register_uri(
                method=method,
                url=url,
                content=callbacks.requests_mock,
            )
        case respx.MockRouter() | respx.Router():
            _ = mock_obj.route(
                method=method,
                url__regex=url.pattern,
            ).mock(side_effect=callbacks.respx)
        case _HTTPrettyRegistry() if (
            isinstance(mock_obj, ModuleType)
            and mock_obj.__name__ == "httpretty"
        ):
            # Flask supplies the response content type.
            forcing_headers: dict[str, None] = {"Content-Type": None}
            mock_obj.register_uri(
                method=method,
                uri=url,
                body=callbacks.httpretty,
                forcing_headers=forcing_headers,
            )
        case _:
            if isinstance(mock_obj, ModuleType):
                name = mock_obj.__name__
            else:
                name = type(mock_obj).__name__
            msg = (
                "Expected a HTTPretty, ``requests_mock``, "
                "``respx``, or ``responses`` object, got "
                f"module '{name}'."
            )
            raise TypeError(msg)


def _normalize_base_url(*, base_url: str) -> str:
    """Lowercase the case-insensitive scheme and host of ``base_url``.

    HTTP clients normalize the scheme and host to lowercase before matching
    requests, so a ``base_url`` with uppercase scheme or host characters
    would otherwise register patterns that no client can reach. The user
    information, path and query components retain their original case.
    """
    parts = urlsplit(url=base_url)
    userinfo, separator, hostport = parts.netloc.rpartition("@")
    netloc = userinfo + separator + hostport.lower()
    return urlunsplit(
        components=(
            parts.scheme.lower(),
            netloc,
            parts.path,
            parts.query,
            parts.fragment,
        )
    )


def _host_to_idna(*, host: str) -> str:
    """Return an internationalized host in ASCII IDNA form."""
    if host.isascii() or ":" in host:
        return host
    return ".".join(
        label.encode(encoding="idna").decode(encoding="ascii")
        if label != ""
        else ""
        for label in host.split(sep=".")
    )


def _normalize_base_url_host_to_idna(*, base_url: str) -> str:
    """
    Return ``base_url`` with any internationalized host encoded using
    IDNA.

    HTTP clients convert Unicode host names to their ASCII IDNA form
    before sending a request, so the registered pattern must use the same
    ASCII form in order to intercept those requests.
    """
    split = urlsplit(url=base_url)
    host = split.hostname
    if host is None:
        return base_url
    idna_host = _host_to_idna(host=host)
    if idna_host == host:
        return base_url

    userinfo, separator, hostport = split.netloc.rpartition("@")
    _, port_separator, port = hostport.partition(":")
    normalized_hostport = idna_host + port_separator + port
    normalized_netloc = userinfo + separator + normalized_hostport
    prefix, _, suffix = base_url.partition(split.netloc)
    return prefix + normalized_netloc + suffix


def add_flask_app_to_mock(
    *,
    mock_obj: object,
    flask_app: flask.Flask,
    base_url: str,
) -> None:
    """
    Make it so that requests sent to the ``base_url`` are forwarded to
    the
    ``Flask`` app, when in the context of the ``mock_obj``.
    """
    base_url = _normalize_base_url(base_url=base_url)
    base_url = _normalize_base_url_host_to_idna(base_url=base_url)
    split_base_url = urlsplit(url=base_url)
    base_url_path = quote(
        string=split_base_url.path.rstrip("/"),
        safe="/%",
    )
    registration_base_url = urlunsplit(
        components=(
            split_base_url.scheme,
            split_base_url.netloc,
            base_url_path,
            "",
            "",
        )
    )

    def respx_wsgi_app(
        environ: dict[str, object],
        start_response: StartResponse,
        /,
    ) -> Iterable[bytes]:
        """Normalize HTTPX's Unicode path to the WSGI latin-1
        convention.
        """
        mount_path = unquote(string=base_url_path)
        path_info_value = str(object=environ["PATH_INFO"])
        path_info = _path_or_root(
            path=path_info_value.removeprefix(mount_path)
        )
        environ["SCRIPT_NAME"] = mount_path.encode().decode(
            encoding="latin-1",
        )
        environ["PATH_INFO"] = path_info.encode().decode(
            encoding="latin-1",
        )
        return flask_app.wsgi_app(
            environ=environ,
            start_response=start_response,
        )

    transport = httpx.WSGITransport(app=respx_wsgi_app)

    def respx_side_effect(
        request: httpx.Request,
        /,
    ) -> httpx.Response:
        """Side effect for respx."""
        return transport.handle_request(request=request)

    def responses_callback(
        request: requests.PreparedRequest,
        /,
    ) -> _FlaskReply:
        """Callback for responses."""
        return _responses_callback(
            request=request,
            flask_app=flask_app,
            base_url_path=base_url_path,
        )

    def requests_mock_callback(
        request: requests_mock.Request,
        context: requests_mock.Context,
        /,
    ) -> bytes:
        """Callback for requests_mock."""
        return _requests_mock_callback(
            request=request,
            context=context,
            flask_app=flask_app,
            base_url_path=base_url_path,
        )

    def httpretty_callback(
        request: httpretty.core.HTTPrettyRequest,
        uri: str,
        headers: _HTTPHeaders,
        /,
    ) -> list[int | HTTPHeaderDict | bytes]:
        """Build the list expected by HTTPretty's callable body API."""
        reply = _httpretty_callback(
            request=request,
            uri=uri,
            headers=headers,
            flask_app=flask_app,
            base_url_path=base_url_path,
        )
        return [reply.status, reply.headers, reply.body]

    callbacks = _MockCallbacks(
        responses=responses_callback,
        requests_mock=requests_mock_callback,
        respx=respx_side_effect,
        httpretty=httpretty_callback,
    )

    base_url_host = urlsplit(url=base_url).hostname
    for rule in flask_app.url_map.iter_rules():
        host = rule.host
        if host is not None and not _host_rule_matches_base_url(
            rule=rule,
            base_url_host=base_url_host,
            domain=host if flask_app.url_map.host_matching else rule.subdomain,
        ):
            continue
        path_to_match = _rule_to_path_regex(rule=rule)
        escaped_base_url = _escape_base_url(
            value=registration_base_url,
            mock_obj=mock_obj,
        )
        patterns = [escaped_base_url + path_to_match]
        has_slashless_redirect = (
            rule.strict_slashes is True
            and path_to_match.endswith("/")
            and path_to_match != "/"
        )
        if path_to_match == "/":
            patterns.append(patterns[0].rstrip("/"))
        elif has_slashless_redirect:
            patterns.append(escaped_base_url + path_to_match.rstrip("/"))
        urls = tuple(
            re.compile(pattern=pattern + r"(\?.*)?$") for pattern in patterns
        )

        for method in _rule_methods(rule=rule):
            for url in urls:
                _register_mock(
                    mock_obj=mock_obj,
                    method=method,
                    url=url,
                    callbacks=callbacks,
                )


def _escape_base_url(*, value: str, mock_obj: object) -> str:
    """Escape the base URL for the selected mock back end."""
    if isinstance(mock_obj, ModuleType) and mock_obj.__name__ == "httpretty":
        # HTTPretty parses the regex as a URL and rejects character
        # classes in its host, while Requests uses uppercase escapes.
        return re.escape(
            pattern=re.sub(
                pattern=r"%[0-9a-fA-F]{2}",
                repl=lambda match, /: match.group().upper(),
                string=value,
            )
        )
    return _escape_url_literal(value=value)


def _rule_to_path_regex(*, rule: werkzeug.routing.Rule) -> str:
    """Return a regex that matches the path part of a Flask routing
    rule.
    """
    path = (
        re.sub(pattern=r"/{2,}", repl="/", string=rule.rule)
        if rule.merge_slashes is True
        else rule.rule
    )
    return _rule_regex(
        rule=rule,
        pattern=path,
        escape_literal=lambda value, /: _escape_url_literal(
            value=quote(string=value, safe="/")
        ),
        group_converter=False,
    )


def _escape_url_literal(*, value: str) -> str:
    """Escape a URL literal while treating percent-escape hex case equally."""

    def _escape_percent(match: re.Match[str], /) -> str:
        """Match each hexadecimal digit in either case."""
        return "%" + "".join(
            f"[{digit.lower()}{digit.upper()}]" if digit.isalpha() else digit
            for digit in match.group()[1:]
        )

    return re.sub(
        pattern=r"%[0-9a-fA-F]{2}",
        repl=_escape_percent,
        string=re.escape(pattern=value),
    )


def _responses_callback(
    *,
    request: requests.PreparedRequest,
    flask_app: flask.Flask,
    base_url_path: str,
) -> _FlaskReply:
    """Replay the incoming request with Flask's in-memory test client.

    Args:
        request: The incoming request.
        flask_app: The Flask application handling the request.
        base_url_path: The URL path prefix under which the Flask app runs.

    Returns:
        _FlaskReply: The response details from the Flask app.
    """
    # We disable the test client's cookie jar so that the original ``Cookie``
    # header is forwarded to the Flask app untouched. This preserves duplicate
    # cookies with the same name and other multi-value header semantics.
    test_client = flask_app.test_client(use_cookies=False)
    # See parameters at
    # https://werkzeug.palletsprojects.com/en/0.15.x/test/#werkzeug.test.EnvironBuilder
    environ_overrides: dict[str, str] = {}
    if "Content-Length" in request.headers:
        environ_overrides["CONTENT_LENGTH"] = request.headers["Content-Length"]

    headers_dict = _without_transfer_encoding(
        headers=dict(request.headers).items(),
    )
    split_url = urlsplit(url=str(object=request.url))
    base_url = (
        f"{split_url.scheme}://{split_url.netloc}{base_url_path.rstrip('/')}/"
    )
    request_path: str = request.path_url
    environ_builder = werkzeug.test.EnvironBuilder(
        path=_path_or_root(path=request_path.removeprefix(base_url_path)),
        base_url=base_url,
        method=str(object=request.method),
        data=_normalize_body(body=request.body),
        headers=headers_dict.items(),
        environ_overrides=environ_overrides,
    )

    with test_client.open(environ_builder.get_request()) as response:
        return _FlaskReply(
            status=response.status_code,
            headers=HTTPHeaderDict(headers=response.headers),
            body=response.data,
        )


def _httpretty_callback(
    *,
    request: httpretty.core.HTTPrettyRequest,
    uri: str,
    headers: _HTTPHeaders,
    flask_app: flask.Flask,
    base_url_path: str,
) -> _FlaskReply:
    """Replay the incoming request with Flask's in-memory test client.

    Args:
        request: The incoming request.
        uri: The URI of the request.
        headers: The headers supplied by HTTPretty.
        flask_app: The Flask application handling the request.
        base_url_path: The URL path prefix under which the Flask app runs.

    Returns:
        _FlaskReply: The response details from the Flask app.
    """
    # We do this to satisfy linters.
    # The parameters are given to httpretty callbacks, but we do not use them.
    del headers

    # We disable the test client's cookie jar so that the original ``Cookie``
    # header is forwarded to the Flask app untouched. This preserves duplicate
    # cookies with the same name and other multi-value header semantics.
    test_client = flask_app.test_client(use_cookies=False)
    # See parameters at
    # https://werkzeug.palletsprojects.com/en/0.15.x/test/#werkzeug.test.EnvironBuilder
    environ_overrides: dict[str, str] = {}
    if "Content-Length" in request.headers:
        content_length = str(object=request.headers["Content-Length"])
        environ_overrides["CONTENT_LENGTH"] = content_length

    split_url = urlsplit(url=uri)
    base_url = (
        f"{split_url.scheme}://{split_url.netloc}{base_url_path.rstrip('/')}/"
    )
    environ_builder = werkzeug.test.EnvironBuilder(
        path=_path_or_root(
            path=str(object=request.path).removeprefix(base_url_path)
        ),
        base_url=base_url,
        method=request.method,
        headers=request.headers.items(),
        data=request.body,
        environ_overrides=environ_overrides,
    )
    with test_client.open(environ_builder.get_request()) as response:
        statuses = httpretty_http.STATUSES
        if response.status_code not in statuses:
            _, _, reason_phrase = response.status.partition(" ")
            statuses[response.status_code] = reason_phrase

        return _FlaskReply(
            status=response.status_code,
            headers=HTTPHeaderDict(headers=response.headers),
            body=response.data,
        )


def _requests_mock_callback(
    *,
    request: requests_mock.Request,
    context: requests_mock.Context,
    flask_app: flask.Flask,
    base_url_path: str,
) -> bytes:
    """Replay the incoming request with Flask's in-memory test client.

    Args:
        request: The incoming request.
        context: Response metadata to populate for requests-mock.
        flask_app: The Flask application handling the request.
        base_url_path: The URL path prefix under which the Flask app runs.

    Returns:
        bytes: The Flask response body.

    Raises:
        TypeError: If requests-mock supplies an invalid prepared request.
    """
    # We disable the test client's cookie jar so that the original ``Cookie``
    # header is forwarded to the Flask app untouched. This preserves duplicate
    # cookies with the same name and other multi-value header semantics.
    test_client = flask_app.test_client(use_cookies=False)
    # The callback stub leaves the forwarded attributes untyped. Match
    # the public request interface before building the Flask request.
    match request:
        case object(
            url=str() as url,
            method=str() as method,
            path_url=str() as path_url,
            headers=object() as headers,
            body=object() as body,
        ) if _has_headers(headers):
            pass
        case _:
            msg = "Expected requests-mock to supply a prepared request."
            raise TypeError(msg)
    # See parameters at
    # https://werkzeug.palletsprojects.com/en/0.15.x/test/#werkzeug.test.EnvironBuilder
    environ_overrides: dict[str, str] = {}
    if "Content-Length" in headers:
        environ_overrides["CONTENT_LENGTH"] = str(
            object=headers["Content-Length"]
        )
    split_url = urlsplit(url=url)
    base_url = (
        f"{split_url.scheme}://{split_url.netloc}{base_url_path.rstrip('/')}/"
    )
    request_path = path_url.removeprefix(base_url_path)
    request_headers: Iterable[tuple[str, str]] = (
        (str(object=name), str(object=value))
        for name, value in headers.items()
    )
    environ_builder = werkzeug.test.EnvironBuilder(
        path=_path_or_root(path=request_path),
        base_url=base_url,
        method=method,
        headers=_without_transfer_encoding(headers=request_headers).items(),
        data=_normalize_body(body=body),
        environ_overrides=environ_overrides,
    )
    with test_client.open(environ_builder.get_request()) as response:
        # requests-mock exposes headers as ``dict[str, str]``, so its callback
        # context cannot represent repeated fields.
        # ``response.status`` is the full WSGI status line, so preserve its
        # reason phrase through the requests-mock callback context.
        _, _, reason_phrase = response.status.partition(" ")
        context.headers = dict(response.headers)
        context.status_code = response.status_code
        context.reason = reason_phrase
        response_data: bytes = response.data
        return response_data
