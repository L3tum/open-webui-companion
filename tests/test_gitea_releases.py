"""Contract tests for the raw Forgejo release and release-asset proxy."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from app.config import settings
from app.main import app

GITEA_API = "https://gitea.test/api/v1"
COMPANION_RELEASES = "/gitea/releases/o/r"
RELEASES_TARGET = b"/api/v1/repos/o/r/releases"
LATEST_TARGET = RELEASES_TARGET + b"/latest"
TAG_TARGET = RELEASES_TARGET + b"/tags/v1"
RELEASE_TARGET = RELEASES_TARGET + b"/7"
ASSETS_TARGET = RELEASES_TARGET + b"/7/assets"
ASSET_TARGET = ASSETS_TARGET + b"/9"

UPSTREAM_BODY = b'{"source":"forgejo"}'
UPLOAD_BODY = b"\x00\xff\x10binary\r\nbytes"


@pytest.fixture
def captured_requests():
    return []


@pytest.fixture
def gitea_env(monkeypatch):
    """Point the companion at the Forgejo instance mocked by RESPX."""
    monkeypatch.setattr(settings, "GITEA_INSTANCE_URL", "https://gitea.test")
    monkeypatch.setattr(settings, "GITEA_TOKEN", "test-gitea-token")


def _raw_url(raw: bytes) -> httpx.URL:
    """Build a TestClient URL without letting HTTPX normalize its raw target.

    In particular, this retains malformed percent escapes and a literal '#'
    in the query. The private URI reference is used only to construct the ASGI
    input; upstream assertions use the request's exact target extension.
    """
    url = httpx.URL("http://testserver")
    path, separator, query = raw.partition(b"?")
    url._uri_reference = url._uri_reference._replace(
        path=path.decode("ascii"),
        query=query.decode("ascii") if separator else None,
    )
    return url


def _mock_upstream(
    rx,
    requests: list[httpx.Request],
    method: str,
    *,
    status: int = 200,
    content: bytes = UPSTREAM_BODY,
    headers=None,
):
    """Match by method so URL normalization cannot hide a forwarding bug."""
    route = rx.route(method=method)

    def capture(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, content=content, headers=headers)

    return route.mock(side_effect=capture)


def _only_request(requests: list[httpx.Request]) -> httpx.Request:
    assert len(requests) == 1
    return requests[0]


def _assert_target(request: httpx.Request, expected: bytes) -> None:
    # httpcore receives this extension verbatim. request.url.raw_path may still
    # reflect HTTPX's fragment and percent-encoding normalization.
    assert request.extensions.get("target") == expected


def _multipart(parts, boundary="release-boundary"):
    """Build multipart bytes without altering any field payload."""
    chunks = []
    for name, filename, value in parts:
        disposition = f'Content-Disposition: form-data; name="{name}"'
        if filename is not None:
            disposition += f'; filename="{filename}"'
        chunks.append(f"--{boundary}\r\n{disposition}\r\n\r\n".encode())
        chunks.append(value if isinstance(value, bytes) else value.encode())
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks)


EXPECTED_OPERATION_ROUTES = {
    ("/gitea/releases/{owner}/{repo}", "GET"): "GiteaListReleases",
    ("/gitea/releases/{owner}/{repo}", "POST"): "GiteaCreateRelease",
    ("/gitea/releases/{owner}/{repo}/latest", "GET"): "GiteaGetLatestRelease",
    ("/gitea/releases/{owner}/{repo}/tags/{tag:path}", "GET"): ("GiteaGetReleaseByTag"),
    ("/gitea/releases/{owner}/{repo}/tags/{tag:path}", "DELETE"): (
        "GiteaDeleteReleaseByTag"
    ),
    ("/gitea/releases/{owner}/{repo}/{release_id:int}", "GET"): "GiteaGetRelease",
    ("/gitea/releases/{owner}/{repo}/{release_id:int}", "PATCH"): (
        "GiteaUpdateRelease"
    ),
    ("/gitea/releases/{owner}/{repo}/{release_id:int}", "DELETE"): (
        "GiteaDeleteRelease"
    ),
    ("/gitea/releases/{owner}/{repo}/{release_id:int}/assets", "GET"): (
        "GiteaListReleaseAssets"
    ),
    ("/gitea/releases/{owner}/{repo}/{release_id:int}/assets/{asset_id:int}", "GET"): (
        "GiteaGetReleaseAsset"
    ),
    ("/gitea/releases/{owner}/{repo}/{release_id:int}/assets", "POST"): (
        "GiteaCreateReleaseAsset"
    ),
    (
        "/gitea/releases/{owner}/{repo}/{release_id:int}/assets/{asset_id:int}",
        "PATCH",
    ): "GiteaUpdateReleaseAsset",
    (
        "/gitea/releases/{owner}/{repo}/{release_id:int}/assets/{asset_id:int}",
        "DELETE",
    ): "GiteaDeleteReleaseAsset",
}


CREATE_PAYLOAD = {
    "tag_name": "v1.2.3",
    "target_commitish": "main",
    "name": "Version 1.2.3",
    "body": "Release notes",
    "draft": False,
    "prerelease": True,
    "hide_archive_links": True,
}
UPDATE_PAYLOAD = {
    "tag_name": "v2",
    "target_commitish": "main",
    "name": "",
    "body": "",
    "draft": False,
    "prerelease": True,
    "hide_archive_links": False,
}
ASSET_UPDATE_PAYLOAD = {
    "name": "renamed.bin",
    "browser_download_url": "https://example.com/renamed.bin",
}


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            {
                "operation": "GiteaListReleases",
                "method": "GET",
                "path": COMPANION_RELEASES,
                "target": RELEASES_TARGET,
                "request": {},
            },
            id="GiteaListReleases",
        ),
        pytest.param(
            {
                "operation": "GiteaCreateRelease",
                "method": "POST",
                "path": COMPANION_RELEASES,
                "target": RELEASES_TARGET,
                "status": 201,
                "request": {"json": CREATE_PAYLOAD},
                "expected_json": CREATE_PAYLOAD,
            },
            id="GiteaCreateRelease",
        ),
        pytest.param(
            {
                "operation": "GiteaGetLatestRelease",
                "method": "GET",
                "path": f"{COMPANION_RELEASES}/latest",
                "target": LATEST_TARGET,
                "request": {},
            },
            id="GiteaGetLatestRelease",
        ),
        pytest.param(
            {
                "operation": "GiteaGetReleaseByTag",
                "method": "GET",
                "path": f"{COMPANION_RELEASES}/tags/v1",
                "target": TAG_TARGET,
                "request": {},
            },
            id="GiteaGetReleaseByTag",
        ),
        pytest.param(
            {
                "operation": "GiteaDeleteReleaseByTag",
                "method": "DELETE",
                "path": f"{COMPANION_RELEASES}/tags/v1",
                "target": TAG_TARGET,
                "status": 204,
                "content": b"",
                "request": {},
            },
            id="GiteaDeleteReleaseByTag",
        ),
        pytest.param(
            {
                "operation": "GiteaGetRelease",
                "method": "GET",
                "path": f"{COMPANION_RELEASES}/7",
                "target": RELEASE_TARGET,
                "request": {},
            },
            id="GiteaGetRelease",
        ),
        pytest.param(
            {
                "operation": "GiteaUpdateRelease",
                "method": "PATCH",
                "path": f"{COMPANION_RELEASES}/7",
                "target": RELEASE_TARGET,
                "request": {"json": UPDATE_PAYLOAD},
                "expected_json": UPDATE_PAYLOAD,
            },
            id="GiteaUpdateRelease",
        ),
        pytest.param(
            {
                "operation": "GiteaDeleteRelease",
                "method": "DELETE",
                "path": f"{COMPANION_RELEASES}/7",
                "target": RELEASE_TARGET,
                "status": 204,
                "content": b"",
                "request": {},
            },
            id="GiteaDeleteRelease",
        ),
        pytest.param(
            {
                "operation": "GiteaListReleaseAssets",
                "method": "GET",
                "path": f"{COMPANION_RELEASES}/7/assets",
                "target": ASSETS_TARGET,
                "request": {},
            },
            id="GiteaListReleaseAssets",
        ),
        pytest.param(
            {
                "operation": "GiteaGetReleaseAsset",
                "method": "GET",
                "path": f"{COMPANION_RELEASES}/7/assets/9",
                "target": ASSET_TARGET,
                "request": {},
            },
            id="GiteaGetReleaseAsset",
        ),
        pytest.param(
            {
                "operation": "GiteaCreateReleaseAsset",
                "method": "POST",
                "path": f"{COMPANION_RELEASES}/7/assets",
                "target": ASSETS_TARGET,
                "status": 201,
                "request": {
                    "content": UPLOAD_BODY,
                    "headers": {"content-type": "application/octet-stream"},
                },
                "expected_content": UPLOAD_BODY,
            },
            id="GiteaCreateReleaseAsset",
        ),
        pytest.param(
            {
                "operation": "GiteaUpdateReleaseAsset",
                "method": "PATCH",
                "path": f"{COMPANION_RELEASES}/7/assets/9",
                "target": ASSET_TARGET,
                "status": 201,
                "request": {"json": ASSET_UPDATE_PAYLOAD},
                "expected_json": ASSET_UPDATE_PAYLOAD,
            },
            id="GiteaUpdateReleaseAsset",
        ),
        pytest.param(
            {
                "operation": "GiteaDeleteReleaseAsset",
                "method": "DELETE",
                "path": f"{COMPANION_RELEASES}/7/assets/9",
                "target": ASSET_TARGET,
                "status": 204,
                "content": b"",
                "request": {},
            },
            id="GiteaDeleteReleaseAsset",
        ),
    ],
)
def test_all_thirteen_release_operations_proxy_to_forgejo(
    client, gitea_env, captured_requests, case
):
    status = case.get("status", 200)
    content = case.get("content", UPSTREAM_BODY)
    with respx.mock(assert_all_called=True, assert_all_mocked=True) as rx:
        _mock_upstream(
            rx, captured_requests, case["method"], status=status, content=content
        )
        response = client.request(
            case["method"], case["path"], follow_redirects=False, **case["request"]
        )

    assert response.status_code == status
    assert response.content == content
    request = _only_request(captured_requests)
    assert request.method == case["method"]
    _assert_target(request, case["target"])
    assert request.headers["authorization"] == "token test-gitea-token"
    if "expected_json" in case:
        assert json.loads(request.content) == case["expected_json"]
    elif "expected_content" in case:
        assert request.content == case["expected_content"]
    else:
        assert request.content == b""


def test_release_operation_ids_and_route_patterns_are_stable():
    actual = {
        (route.path, method): route.operation_id
        for route in app.routes
        if getattr(route, "path", "").startswith("/gitea/releases/")
        for method in route.methods
    }
    assert actual == EXPECTED_OPERATION_ROUTES


def test_create_release_retains_model_defaults(client, gitea_env, captured_requests):
    with respx.mock(assert_all_called=True, assert_all_mocked=True) as rx:
        _mock_upstream(rx, captured_requests, "POST", status=201)
        response = client.post(COMPANION_RELEASES, json={"tag_name": "v1"})

    assert response.status_code == 201
    request = _only_request(captured_requests)
    _assert_target(request, RELEASES_TARGET)
    assert json.loads(request.content) == {
        "tag_name": "v1",
        "target_commitish": "",
        "name": "",
        "body": "",
        "draft": False,
        "prerelease": False,
        "hide_archive_links": False,
    }


def test_update_release_excludes_unset_and_none_fields(
    client, gitea_env, captured_requests
):
    with respx.mock(assert_all_called=True, assert_all_mocked=True) as rx:
        _mock_upstream(rx, captured_requests, "PATCH")
        response = client.patch(
            f"{COMPANION_RELEASES}/7",
            json={"name": "Renamed", "draft": False, "body": None},
        )

    assert response.status_code == 200
    request = _only_request(captured_requests)
    _assert_target(request, RELEASE_TARGET)
    assert json.loads(request.content) == {"name": "Renamed", "draft": False}


def test_update_asset_excludes_unset_and_none_fields(
    client, gitea_env, captured_requests
):
    with respx.mock(assert_all_called=True, assert_all_mocked=True) as rx:
        _mock_upstream(rx, captured_requests, "PATCH")
        response = client.patch(
            f"{COMPANION_RELEASES}/7/assets/9",
            json={"name": "renamed.bin", "browser_download_url": None},
        )

    assert response.status_code == 200
    request = _only_request(captured_requests)
    _assert_target(request, ASSET_TARGET)
    assert json.loads(request.content) == {"name": "renamed.bin"}


def test_list_releases_forwards_raw_query_bytes_without_normalization(
    client,
    gitea_env,
    captured_requests,
):
    query = b"page=0&limit=51&page=2&empty=&q=a+b&&bad=%&short=%2&badhex=%GG&hash=#z&"
    with respx.mock(assert_all_called=True, assert_all_mocked=True) as rx:
        _mock_upstream(rx, captured_requests, "GET")
        response = client.get(
            _raw_url(b"/gitea/releases/o/r?" + query), follow_redirects=False
        )

    assert response.status_code == 200
    request = _only_request(captured_requests)
    _assert_target(request, RELEASES_TARGET + b"?" + query)


@pytest.mark.parametrize(
    "query",
    [
        b"page=0",
        b"page=-1",
        b"page=not-a-number",
        b"limit=0",
        b"limit=51",
        b"limit=not-a-number",
    ],
)
def test_list_releases_delegates_invalid_pagination_to_forgejo(
    client, gitea_env, captured_requests, query
):
    with respx.mock(assert_all_called=True, assert_all_mocked=True) as rx:
        _mock_upstream(rx, captured_requests, "GET")
        response = client.get(
            _raw_url(b"/gitea/releases/o/r?" + query), follow_redirects=False
        )

    assert response.status_code == 200
    _assert_target(_only_request(captured_requests), RELEASES_TARGET + b"?" + query)


def test_list_releases_preserves_a_trailing_empty_query_delimiter(
    client,
    gitea_env,
    captured_requests,
):
    with respx.mock(assert_all_called=True, assert_all_mocked=True) as rx:
        _mock_upstream(rx, captured_requests, "GET")
        response = client.get(_raw_url(b"/gitea/releases/o/r?"), follow_redirects=False)

    assert response.status_code == 200
    _assert_target(_only_request(captured_requests), RELEASES_TARGET + b"?")


@pytest.mark.parametrize("method", ["GET", "DELETE"])
@pytest.mark.parametrize(
    ("escaped_tag", "expected_tag"),
    [
        (b"a%2Fb", b"a%2Fb"),
        (b"a%252Fb", b"a%252Fb"),
        (b"a%2fb", b"a%2fb"),
        (b"a%252fb", b"a%252fb"),
    ],
)
def test_by_tag_paths_preserve_escaped_slashes_and_escape_case(
    client, gitea_env, captured_requests, method, escaped_tag, expected_tag
):
    path = b"/gitea/releases/o/r/tags/" + escaped_tag
    with respx.mock(assert_all_called=True, assert_all_mocked=True) as rx:
        _mock_upstream(
            rx, captured_requests, method, status=204 if method == "DELETE" else 200
        )
        response = client.request(method, _raw_url(path), follow_redirects=False)

    assert response.status_code == (204 if method == "DELETE" else 200)
    request = _only_request(captured_requests)
    _assert_target(request, RELEASES_TARGET + b"/tags/" + expected_tag)


@pytest.mark.parametrize(
    "path",
    [
        "/gitea/releases/o/r/tags/v1/extra",
        "/gitea/releases/o/r/tags/a/b",
    ],
)
def test_literal_extra_tag_segments_are_rejected_without_upstream_call(
    client, gitea_env, captured_requests, path
):
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as rx:
        _mock_upstream(rx, captured_requests, "GET")
        response = client.get(path, follow_redirects=False)

    assert response.status_code == 404
    assert response.json()["detail"] == "Release tag not found"
    assert not captured_requests


@pytest.mark.parametrize(
    ("method", "raw_path", "expected_target"),
    [
        (
            "GET",
            b"/gitea/releases//o///r/7/assets/9///?name=a+b",
            ASSET_TARGET + b"?name=a+b",
        ),
        (
            "GET",
            b"/gitea//releases///o//r///?page=0",
            RELEASES_TARGET + b"?page=0",
        ),
        (
            "GET",
            b"/gitea/releases/o/r/tags/a%2Fb///",
            RELEASES_TARGET + b"/tags/a%2Fb",
        ),
    ],
)
def test_slash_cleanup_happens_before_release_routing(
    client, gitea_env, captured_requests, method, raw_path, expected_target
):
    with respx.mock(assert_all_called=True, assert_all_mocked=True) as rx:
        _mock_upstream(rx, captured_requests, method)
        response = client.request(method, _raw_url(raw_path), follow_redirects=False)

    assert response.status_code == 200
    _assert_target(_only_request(captured_requests), expected_target)


def test_raw_asset_upload_forwards_binary_and_query_without_name_validation(
    client,
    gitea_env,
    captured_requests,
):
    query = b"external_url=not-a-url&attachment=also-not-a-file&empty="
    with respx.mock(assert_all_called=True, assert_all_mocked=True) as rx:
        _mock_upstream(rx, captured_requests, "POST", status=201)
        response = client.post(
            _raw_url(b"/gitea/releases/o/r/7/assets?" + query),
            content=UPLOAD_BODY,
            headers={"content-type": "application/octet-stream"},
            follow_redirects=False,
        )

    assert response.status_code == 201
    request = _only_request(captured_requests)
    assert request.content == UPLOAD_BODY
    assert request.headers["content-type"] == "application/octet-stream"
    _assert_target(request, ASSETS_TARGET + b"?" + query)


def test_multipart_asset_upload_is_forwarded_byte_for_byte(
    client, gitea_env, captured_requests
):
    payload = _multipart(
        [
            ("name", None, "first.bin"),
            ("name", None, "second.bin"),
            ("external_url", None, ""),
            ("external_url", None, "https://example.com/ignored"),
            ("attachment", "/tmp/payload.bin", b"\x00\xffpayload\r\n"),
        ]
    )
    content_type = "multipart/form-data; boundary=release-boundary"
    query = b"name=query.bin&external_url=https://example.com/also-ignored"
    with respx.mock(assert_all_called=True, assert_all_mocked=True) as rx:
        _mock_upstream(rx, captured_requests, "POST", status=201)
        response = client.post(
            _raw_url(b"/gitea/releases/o/r/7/assets?" + query),
            content=payload,
            headers={"content-type": content_type},
            follow_redirects=False,
        )

    assert response.status_code == 201
    request = _only_request(captured_requests)
    assert request.content == payload
    assert request.headers["content-type"] == content_type
    _assert_target(request, ASSETS_TARGET + b"?" + query)


def test_asset_upload_preserves_explicitly_empty_content_type(
    client, gitea_env, captured_requests
):
    with respx.mock(assert_all_called=True, assert_all_mocked=True) as rx:
        _mock_upstream(rx, captured_requests, "POST", status=201)
        response = client.post(
            _raw_url(b"/gitea/releases/o/r/7/assets?"),
            content=b"\x00\xff",
            headers={"content-type": ""},
            follow_redirects=False,
        )

    assert response.status_code == 201
    request = _only_request(captured_requests)
    assert request.content == b"\x00\xff"
    assert "content-type" in request.headers
    assert request.headers["content-type"] == ""
    _assert_target(request, ASSETS_TARGET + b"?")


@pytest.mark.parametrize("accept", ["application/json", "", "text/plain"])
def test_accept_header_is_forwarded_including_explicitly_empty_values(
    client, gitea_env, captured_requests, accept
):
    with respx.mock(assert_all_called=True, assert_all_mocked=True) as rx:
        _mock_upstream(rx, captured_requests, "GET")
        response = client.get(COMPANION_RELEASES, headers={"accept": accept})

    assert response.status_code == 200
    request = _only_request(captured_requests)
    assert "accept" in request.headers
    assert request.headers["accept"] == accept
    assert request.headers["authorization"] == "token test-gitea-token"


def test_upstream_status_body_and_end_to_end_headers_are_preserved(
    client,
    gitea_env,
    captured_requests,
):
    body = b"\x00upstream\r\nbody\xff"
    upstream_headers = [
        ("Link", '<https://gitea.test/next>; rel="next"'),
        ("X-Total-Count", "42"),
        ("Access-Control-Expose-Headers", "Link, X-Total-Count"),
        ("Content-Type", "application/octet-stream"),
        ("X-End-To-End", "yes"),
        ("Connection", "X-Hop, keep-alive"),
        ("X-Hop", "drop"),
        ("Keep-Alive", "timeout=5"),
        ("Proxy-Authenticate", "test"),
        ("Proxy-Authorization", "test"),
        ("TE", "trailers"),
        ("Trailer", "X-Hop"),
        ("Transfer-Encoding", "chunked"),
        ("Upgrade", "test"),
        ("Content-Encoding", "identity"),
        ("Content-Length", "999"),
    ]
    with respx.mock(assert_all_called=True, assert_all_mocked=True) as rx:
        _mock_upstream(
            rx,
            captured_requests,
            "GET",
            status=206,
            content=body,
            headers=upstream_headers,
        )
        response = client.get(COMPANION_RELEASES)

    assert response.status_code == 206
    assert response.content == body
    assert response.headers["link"] == '<https://gitea.test/next>; rel="next"'
    assert response.headers["x-total-count"] == "42"
    assert response.headers["access-control-expose-headers"] == ("Link, X-Total-Count")
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["x-end-to-end"] == "yes"
    assert response.headers["content-length"] == str(len(body))
    removed = {
        "connection",
        "x-hop",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "content-encoding",
    }
    assert removed.isdisjoint(response.headers.keys())


def test_connection_failure_becomes_a_companion_502(
    client, gitea_env, captured_requests
):
    with respx.mock(assert_all_called=True, assert_all_mocked=True) as rx:
        rx.route(method="GET").mock(side_effect=httpx.ConnectError("unreachable"))
        response = client.get(COMPANION_RELEASES)

    assert response.status_code == 502
    assert response.json()["error"] is True
    assert "Failed to connect to Gitea" in response.json()["detail"]
