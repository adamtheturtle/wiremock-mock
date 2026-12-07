"""Serve WireMock stubs through Python HTTP mocking libraries."""

import base64
import json
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import (
    Protocol,
    TypedDict,
    TypeGuard,
    override,
    runtime_checkable,
)

import httpx
import httpx2
import responses
import respx
from beartype import beartype
from respx.patterns import Content, Match
from urllib3 import HTTPHeaderDict


class _RequestSpec(TypedDict, total=False):
    """A WireMock request specification."""

    method: object
    urlPath: object
    urlPathPattern: object
    queryParameters: object
    bodyPatterns: object


class _ResponseSpec(TypedDict, total=False):
    """A WireMock response specification."""

    status: object
    statusMessage: object
    headers: object
    jsonBody: object
    body: object
    base64Body: object


@runtime_checkable
class _RequestWithBody(Protocol):
    """The part of a prepared HTTP request used by body matchers."""

    body: object


@dataclass(frozen=True, kw_only=True)
class _BodyMatcher:
    """A backend-neutral request-body matcher."""

    identity: str
    predicate: Callable[[bytes | None], bool]


@dataclass(frozen=True, kw_only=True)
class _ParsedResponse:
    """A backend-neutral WireMock response."""

    status: int
    headers: HTTPHeaderDict
    body: bytes
    status_message: str | None


@dataclass(frozen=True, kw_only=True)
class _ParsedMapping:
    """A backend-neutral WireMock mapping."""

    method: str
    url_pattern: re.Pattern[str]
    body_matchers: list[_BodyMatcher]
    response: _ParsedResponse


@beartype
def _is_object_list(value: object, /) -> TypeGuard[list[object]]:
    """Return whether a value is a list with arbitrary contents."""
    return isinstance(value, list)


@beartype
def _is_object_dict(value: object, /) -> TypeGuard[dict[object, object]]:
    """Return whether a value is a dictionary with arbitrary contents."""
    return isinstance(value, dict)


@beartype
def _is_string_object_dict(value: object, /) -> TypeGuard[dict[str, object]]:
    """Return whether a value is a dictionary with string keys."""
    if not _is_object_dict(value):
        return False
    return all(isinstance(key, str) for key in value)


@beartype
def _is_request_spec(value: object, /) -> TypeGuard[_RequestSpec]:
    """Return whether a value has the shape accepted for a request
    spec.
    """
    return _is_string_object_dict(value)


@beartype
def _is_response_spec(value: object, /) -> TypeGuard[_ResponseSpec]:
    """Return whether a value has the shape accepted for a response
    spec.
    """
    return _is_string_object_dict(value)


@beartype
def _coerce_json(*, value: object) -> object:
    """
    Coerce a WireMock ``equalToJson`` value to a comparable JSON value.

    The value may be given either as a JSON value directly or as a string
    containing JSON. Strings that are not valid JSON are returned unchanged.
    """
    if isinstance(value, str):
        loaded: object = value
        with suppress(json.JSONDecodeError):
            parsed: object = json.loads(s=value)
            loaded = parsed
        return loaded
    return value


@beartype
def _json_values_match(
    *,
    expected: object,
    actual: object,
    ignore_array_order: bool,
    ignore_extra_elements: bool,
) -> bool:
    """Return whether ``actual`` matches ``expected`` JSON, per the
    flags.
    """
    if _is_object_dict(expected):
        return _json_objects_match(
            expected=expected,
            actual=actual,
            ignore_array_order=ignore_array_order,
            ignore_extra_elements=ignore_extra_elements,
        )
    if _is_object_list(expected):
        return _is_object_list(actual) and _json_arrays_match(
            expected=expected,
            actual=actual,
            ignore_array_order=ignore_array_order,
            ignore_extra_elements=ignore_extra_elements,
        )
    return expected == actual


@beartype
def _json_objects_match(
    *,
    expected: dict[object, object],
    actual: object,
    ignore_array_order: bool,
    ignore_extra_elements: bool,
) -> bool:
    """Return whether ``actual`` matches the ``expected`` JSON object."""
    if not _is_object_dict(actual):
        return False
    if not ignore_extra_elements and expected.keys() != actual.keys():
        return False
    for key, expected_value in expected.items():
        if key not in actual:
            return False
        if not _json_values_match(
            expected=expected_value,
            actual=actual[key],
            ignore_array_order=ignore_array_order,
            ignore_extra_elements=ignore_extra_elements,
        ):
            return False
    return True


@beartype
def _json_arrays_match(
    *,
    expected: list[object],
    actual: list[object],
    ignore_array_order: bool,
    ignore_extra_elements: bool,
) -> bool:
    """Return whether ``actual`` matches the ``expected`` JSON array."""
    if ignore_array_order:
        return _json_arrays_match_unordered(
            expected=expected,
            actual=actual,
            ignore_extra_elements=ignore_extra_elements,
        )
    return _json_arrays_match_ordered(
        expected=expected,
        actual=actual,
        ignore_extra_elements=ignore_extra_elements,
    )


@beartype
def _json_arrays_match_unordered(
    *,
    expected: list[object],
    actual: list[object],
    ignore_extra_elements: bool,
) -> bool:
    """Match arrays as multisets, ignoring element order."""
    used = [False] * len(actual)
    for expected_item in expected:
        for index, actual_item in enumerate(iterable=actual):
            if not used[index] and _json_values_match(
                expected=expected_item,
                actual=actual_item,
                ignore_array_order=True,
                ignore_extra_elements=ignore_extra_elements,
            ):
                used[index] = True
                break
        else:
            return False
    return ignore_extra_elements or all(used)


@beartype
def _json_arrays_match_ordered(
    *,
    expected: list[object],
    actual: list[object],
    ignore_extra_elements: bool,
) -> bool:
    """Match arrays positionally, preserving element order."""
    if not ignore_extra_elements and len(expected) != len(actual):
        return False
    actual_iter = iter(actual)
    for expected_item in expected:
        for actual_item in actual_iter:
            if _json_values_match(
                expected=expected_item,
                actual=actual_item,
                ignore_array_order=False,
                ignore_extra_elements=ignore_extra_elements,
            ):
                break
        else:
            return False
    return True


@beartype
def _request_text(*, content: bytes | None) -> str | None:
    """Return request content as text, or ``None`` if it is not text."""
    if content is None:
        return None
    try:
        return content.decode()
    except UnicodeDecodeError:
        return None


@beartype
def _equal_to_predicate(
    *,
    expected: str,
) -> Callable[[bytes | None], bool]:
    """Build a predicate matching the raw request body exactly."""

    def predicate(content: bytes | None, /) -> bool:
        """Return whether the request body equals ``expected``."""
        return _request_text(content=content) == expected

    return predicate


@beartype
def _contains_predicate(
    *,
    substring: str,
) -> Callable[[bytes | None], bool]:
    """Build a predicate matching a substring of the raw request body."""

    def predicate(content: bytes | None, /) -> bool:
        """Return whether the request body contains ``substring``."""
        text = _request_text(content=content)
        return text is not None and substring in text

    return predicate


@beartype
def _equal_to_json_predicate(
    *,
    expected: object,
    ignore_array_order: bool,
    ignore_extra_elements: bool,
) -> Callable[[bytes | None], bool]:
    """Build a predicate matching the request body as JSON."""

    def predicate(content: bytes | None, /) -> bool:
        """Return whether the request body matches ``expected`` as
        JSON.
        """
        text = _request_text(content=content)
        if text is None:
            return False
        try:
            actual: object = json.loads(s=text)
        except json.JSONDecodeError:
            return False
        return _json_values_match(
            expected=expected,
            actual=actual,
            ignore_array_order=ignore_array_order,
            ignore_extra_elements=ignore_extra_elements,
        )

    return predicate


@beartype
class _BodyPattern(Content):
    """A WireMock request-body matcher expressed as a respx pattern."""

    key = "wiremock_body"

    def __init__(
        self,
        *,
        identity: str,
        predicate: Callable[[bytes | None], bool],
    ) -> None:
        """Initialize the request-body matcher.

        Args:
            identity: A stable string identifying this matcher, used so
                that distinct body matchers produce distinct respx routes.
            predicate: Returns whether a request body matches.
        """
        super().__init__(value=identity)
        self._predicate = predicate

    @override
    def _eq(self, value: bytes) -> Match:
        """Return whether the request body matches this body pattern."""
        return Match(matches=self._predicate(value))


@beartype
def _build_body_matcher(*, matcher: dict[str, object]) -> _BodyMatcher | None:
    """Build a backend-neutral WireMock request-body matcher."""
    identity = json.dumps(obj=matcher, sort_keys=True, default=str)
    ignore_array_order = matcher.get("ignoreArrayOrder") is True
    ignore_extra_elements = matcher.get("ignoreExtraElements") is True

    match matcher:
        case {"equalToJson": equal_to_json}:
            predicate = _equal_to_json_predicate(
                expected=_coerce_json(value=equal_to_json),
                ignore_array_order=ignore_array_order,
                ignore_extra_elements=ignore_extra_elements,
            )
        case {"equalTo": str() as equal_to}:
            predicate = _equal_to_predicate(expected=equal_to)
        case {"contains": str() as contains}:
            predicate = _contains_predicate(substring=contains)
        case _:
            return None

    return _BodyMatcher(identity=identity, predicate=predicate)


@beartype
def _build_body_matchers(*, body_patterns: object) -> list[_BodyMatcher]:
    """Build matchers from a WireMock ``bodyPatterns`` list."""
    if not _is_object_list(body_patterns):
        return []
    patterns: list[_BodyMatcher] = []
    for matcher in body_patterns:
        if not _is_string_object_dict(matcher):
            continue
        pattern = _build_body_matcher(matcher=matcher)
        if pattern is not None:
            patterns.append(pattern)
    return patterns


@beartype
def _build_path_pattern(
    *,
    base_url: str,
    path: str,
    path_pattern: str | None,
    query_params: dict[str, object] | None,
) -> re.Pattern[str]:
    """Build a URL pattern for matching requests."""
    base = base_url.rstrip("/")
    path_part = path if path.startswith("/") else f"/{path}"

    if path_pattern is not None:
        path_re = path_pattern
    else:
        path_re = re.escape(pattern=path_part)

    full_pattern = f"^{re.escape(pattern=base)}{path_re}"

    if query_params is not None and len(query_params) > 0:
        lookaheads: list[str] = []
        for param_name, param_matcher in query_params.items():
            if not _is_string_object_dict(param_matcher):
                continue
            match param_matcher:
                case {"equalTo": eq_val} if eq_val is not None:
                    value = re.escape(pattern=str(object=eq_val))
                    lookaheads.append(
                        f"(?=.*{re.escape(pattern=param_name)}={value})"
                    )
                case _:
                    pass
        if len(lookaheads) > 0:
            full_pattern += r"\?" + "".join(lookaheads) + r".*"

    full_pattern += r"(\?.*)?$"
    return re.compile(pattern=full_pattern)


@beartype
def _build_response_headers(*, headers_raw: object) -> HTTPHeaderDict:
    """Build HTTPX headers from a WireMock response header mapping."""
    headers = HTTPHeaderDict()
    if not _is_object_dict(headers_raw):
        return headers
    for name, value in headers_raw.items():
        if not isinstance(name, str):
            continue
        if isinstance(value, str):
            headers.add(key=name, val=value)
        elif _is_object_list(value):
            for header_value in value:
                if isinstance(header_value, str):
                    headers.add(key=name, val=header_value)
    return headers


@beartype
def _build_response_extensions(
    *, status_message: str | None
) -> dict[str, bytes]:
    """Build HTTPX extensions for WireMock response metadata."""
    if status_message is not None:
        return {"reason_phrase": status_message.encode()}
    return {}


@beartype
def _build_response(*, parsed: _ParsedResponse) -> httpx.Response:
    """Build an httpx response from a parsed WireMock response."""
    extensions = _build_response_extensions(
        status_message=parsed.status_message
    )
    return httpx.Response(
        status_code=parsed.status,
        headers=list(parsed.headers.items()),
        content=parsed.body,
        extensions=extensions,
    )


@beartype
def _build_httpx2_response(
    *, parsed: _ParsedResponse, request: httpx2.Request
) -> httpx2.Response:
    """Build a native HTTPX2 response from a parsed WireMock response."""
    extensions = _build_response_extensions(
        status_message=parsed.status_message
    )
    return httpx2.Response(
        status_code=parsed.status,
        headers=list(parsed.headers.items()),
        content=parsed.body,
        extensions=extensions,
        request=request,
    )


@beartype
def _parse_response(*, response_spec: _ResponseSpec) -> _ParsedResponse:
    """Parse a backend-neutral response from a WireMock response dict."""
    match response_spec.get("status"):
        case int() as status:
            pass
        case _:
            status = 200

    headers = _build_response_headers(headers_raw=response_spec.get("headers"))
    status_message_raw = response_spec.get("statusMessage")
    status_message = (
        status_message_raw if isinstance(status_message_raw, str) else None
    )

    json_body = response_spec.get("jsonBody")
    if json_body is not None:
        body = json.dumps(
            obj=json_body,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
        if "Content-Type" not in headers:
            headers.add(key="Content-Type", val="application/json")
        return _ParsedResponse(
            status=status,
            headers=headers,
            body=body,
            status_message=status_message,
        )

    match response_spec.get("base64Body"):
        case str() as base64_body:
            return _ParsedResponse(
                status=status,
                headers=headers,
                body=base64.b64decode(s=base64_body, validate=True),
                status_message=status_message,
            )
        case _:
            pass

    match response_spec.get("body"):
        case bytes() as b:
            body = b
        case str() as s:
            body = s.encode()
        case None:
            body = b""
        case other:
            body = str(object=other).encode()
    return _ParsedResponse(
        status=status,
        headers=headers,
        body=body,
        status_message=status_message,
    )


@beartype
def _parse_mappings(
    *, stubs: Mapping[str, object], base_url: str
) -> list[_ParsedMapping]:
    """Parse valid mappings into a representation shared by backends."""
    raw = stubs.get("mappings")
    if raw is None:
        raw = list[object]()
    if not _is_object_list(raw):
        return []
    parsed_mappings: list[_ParsedMapping] = []

    for item in raw:
        if not _is_string_object_dict(item):
            continue
        request_value = item.get("request")
        response_value = item.get("response")
        if not _is_request_spec(request_value) or not _is_response_spec(
            response_value
        ):
            continue
        request_spec = request_value
        response_spec = response_value

        method_raw = request_spec.get("method")
        if method_raw is None:
            method_raw = "GET"
        if not isinstance(method_raw, str):
            continue
        method = method_raw.upper()

        url_path = request_spec.get("urlPath")
        url_path_pattern = request_spec.get("urlPathPattern")
        query_params_raw = request_spec.get("queryParameters")
        query_params = (
            query_params_raw
            if _is_string_object_dict(query_params_raw)
            else None
        )

        if url_path is None and url_path_pattern is None:
            continue

        path = str(object=url_path) if url_path is not None else ""
        path_pattern = (
            str(object=url_path_pattern)
            if url_path_pattern is not None
            else None
        )
        parsed_mappings.append(
            _ParsedMapping(
                method=method,
                url_pattern=_build_path_pattern(
                    base_url=base_url,
                    path=path,
                    path_pattern=path_pattern,
                    query_params=query_params,
                ),
                body_matchers=_build_body_matchers(
                    body_patterns=request_spec.get("bodyPatterns"),
                ),
                response=_parse_response(response_spec=response_spec),
            )
        )
    return parsed_mappings


@beartype
def _responses_request_content(*, body: object) -> bytes | None:
    """Convert a requests body into content accepted by our matchers."""
    match body:
        case bytes() as content:
            return content
        case str() as content:
            return content.encode()
        case None:
            return b""
        case _:
            return None


@dataclass(frozen=True, kw_only=True)
class _MatchResult:
    """Match status and the explanation for a mismatch."""

    matches: bool
    reason: str

    def __iter__(self) -> Iterator[bool | str]:
        """Provide the fields in responses matcher order."""
        yield self.matches
        yield self.reason


@dataclass(frozen=True, kw_only=True)
class _ResponsesBodyMatcher:
    """Evaluate a WireMock body predicate against a responses request."""

    body_matcher: _BodyMatcher

    # Vulture reports this method as unused when self is positional-only.
    # https://github.com/jendrikseipp/vulture/pull/444
    def __call__(self, request: _RequestWithBody, /) -> _MatchResult:  # noqa: V103
        """Check the body using the backend-neutral predicate."""
        matches = self.body_matcher.predicate(
            _responses_request_content(body=request.body)
        )
        return _MatchResult(
            matches=matches,
            reason=(
                "WireMock body pattern did not match: "
                f"{self.body_matcher.identity}"
            ),
        )


@beartype
def _httpx2_request_matches(
    *, request: httpx2.Request, mapping: _ParsedMapping
) -> bool:
    """Return whether an HTTPX2 request matches a parsed mapping."""
    return (
        request.method == mapping.method
        and mapping.url_pattern.fullmatch(string=str(object=request.url))
        is not None
        and all(
            matcher.predicate(request.content)
            for matcher in mapping.body_matchers
        )
    )


@beartype
def _build_httpx2_handler(
    *, mappings: list[_ParsedMapping]
) -> Callable[[httpx2.Request], httpx2.Response]:
    """Build an HTTPX2 mock-transport handler for parsed mappings."""

    def handler(request: httpx2.Request, /) -> httpx2.Response:
        """Return the response for the first matching WireMock mapping."""
        for mapping in mappings:
            if _httpx2_request_matches(request=request, mapping=mapping):
                return _build_httpx2_response(
                    parsed=mapping.response, request=request
                )
        message = f"No WireMock mapping matched {request.method} {request.url}"
        raise httpx2.ConnectError(message=message, request=request)

    return handler


@beartype
def create_httpx2_transport(
    *, stubs: Mapping[str, object], base_url: str
) -> httpx2.MockTransport:
    """Create a native HTTPX2 transport loaded with WireMock stubs.

    Supports the same request matching and response fields as
    :func:`add_wiremock_to_respx`. Requests that do not match a mapping raise
    :class:`httpx2.ConnectError` rather than reaching the network.

    Args:
        stubs: WireMock stubs dict with ``mappings`` array (e.g. from
            ``json.loads(path.read_text())``).
        base_url: Base URL for all routes.

    Returns:
        A mock transport for ``httpx2.Client`` or
            ``httpx2.AsyncClient``.
    """
    mappings = _parse_mappings(stubs=stubs, base_url=base_url)
    return httpx2.MockTransport(
        handler=_build_httpx2_handler(mappings=mappings)
    )


@beartype
def add_wiremock_to_respx(
    *,
    mock_obj: respx.MockRouter | respx.Router,
    stubs: Mapping[str, object],
    base_url: str,
) -> None:
    """Add mock routes from WireMock stubs to a respx mock/router.

    Supports request matching by:
    - method
    - ``urlPath`` (exact) or ``urlPathPattern`` (regex)
    - ``queryParameters`` with ``equalTo``
    - ``bodyPatterns`` (``equalToJson``, ``contains``, ``equalTo``)

    ``equalToJson`` supports the ``ignoreArrayOrder`` and
    ``ignoreExtraElements`` options. Multiple ``bodyPatterns`` on a single
    stub must all match, letting two requests to the same method and URL
    return different responses based on their bodies.

    Response supports ``status``, ``statusMessage``, ``headers``,
    ``jsonBody``, ``body`` and ``base64Body`` from each stub.

    Args:
        mock_obj: The respx MockRouter or Router to add routes to.
        stubs: WireMock stubs dict with ``mappings`` array (e.g. from
            ``json.loads(path.read_text())``).
        base_url: Base URL for all routes. Must match ``respx.mock()``.
    """
    for mapping in _parse_mappings(stubs=stubs, base_url=base_url):
        body_patterns = [
            _BodyPattern(
                identity=matcher.identity,
                predicate=matcher.predicate,
            )
            for matcher in mapping.body_matchers
        ]
        route = mock_obj.route(
            *body_patterns,
            method=mapping.method,
            url=mapping.url_pattern,
        )
        _ = route.mock(return_value=_build_response(parsed=mapping.response))


@beartype
def add_wiremock_to_responses(
    *,
    mock_obj: responses.RequestsMock,
    stubs: Mapping[str, object],
    base_url: str,
) -> None:
    """Add mock routes from WireMock stubs to a responses mock.

    Request matching and response fields are the same as for
    :func:`add_wiremock_to_respx`, except that custom ``statusMessage`` values
    are not supported by responses.

    Args:
        mock_obj: The responses RequestsMock to add routes to.
        stubs: WireMock stubs dict with ``mappings`` array (e.g. from
            ``json.loads(path.read_text())``).
        base_url: Base URL for all routes.
    """
    for mapping in _parse_mappings(stubs=stubs, base_url=base_url):
        matchers = tuple(
            _ResponsesBodyMatcher(body_matcher=body_matcher)
            for body_matcher in mapping.body_matchers
        )
        response = responses.Response(
            method=mapping.method,
            url=mapping.url_pattern,
            status=mapping.response.status,
            headers=mapping.response.headers,
            body=mapping.response.body,
            content_type=None,
            match=matchers,
        )
        _ = mock_obj.add(response)


__all__ = [
    "add_wiremock_to_responses",
    "add_wiremock_to_respx",
    "create_httpx2_transport",
]
