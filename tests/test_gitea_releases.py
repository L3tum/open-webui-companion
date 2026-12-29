"""Release and release-asset endpoint tests for app.gitea."""

from __future__ import annotations

import httpx
import pytest
import respx

from app.config import settings

GITEA_API = "https://gitea.test/api/v1"
RELEASES_URL = f"{GITEA_API}/repos/o/r/releases"
COMPANION_RELEASES = "/gitea/releases/o/r"
ASSETS_URL = f"{RELEASES_URL}/7/assets"


@pytest.fixture
def gitea_env(monkeypatch):
    """Configure the companion to use the mocked Forgejo instance."""
    monkeypatch.setattr(settings, "GITEA_INSTANCE_URL", "https://gitea.test")
    monkeypatch.setattr(settings, "GITEA_TOKEN", "test-gitea-token")


def _multipart(parts, boundary="release-boundary"):
    """Build a multipart body without changing its binary field payloads."""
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


def test_list_releases_forwards_filters(client, gitea_env):
    with respx.mock(assert_all_called=False) as rx:
        upstream = rx.get(RELEASES_URL).mock(
            return_value=httpx.Response(200, json=[{"id": 7, "tag_name": "v1"}])
        )
        response = client.get(
            COMPANION_RELEASES,
            params={
                "draft": "false",
                "pre-release": "true",
                "q": "v1",
                "page": 2,
                "limit": 5,
            },
        )

    assert response.status_code == 200
    assert response.json() == [{"id": 7, "tag_name": "v1"}]
    params = upstream.calls[0].request.url.params
    assert params["draft"] == "false"
    assert params["pre-release"] == "true"
    assert params["q"] == "v1"
    assert params["page"] == "2"
    assert params["limit"] == "5"


@pytest.mark.parametrize("limit", [1, 30, 50])
def test_list_releases_pagination_boundaries(client, gitea_env, limit):
    with respx.mock(assert_all_called=False) as rx:
        upstream = rx.get(RELEASES_URL).mock(return_value=httpx.Response(200, json=[]))
        response = client.get(COMPANION_RELEASES, params={"limit": limit})

    assert response.status_code == 200
    params = upstream.calls[0].request.url.params
    assert params["page"] == "1"
    assert params["limit"] == str(limit)


@pytest.mark.parametrize("query", ["limit=0", "limit=51", "page=0"])
def test_list_releases_rejects_invalid_pagination(client, gitea_env, query):
    with respx.mock(assert_all_called=False) as rx:
        response = client.get(f"{COMPANION_RELEASES}?{query}")

    assert response.status_code == 422
    assert not rx.calls


def test_create_release_forwards_all_supported_fields(client, gitea_env):
    payload = {
        "tag_name": "v1.2.3",
        "target_commitish": "main",
        "name": "Version 1.2.3",
        "body": "Release notes",
        "draft": False,
        "prerelease": True,
        "hide_archive_links": True,
    }
    with respx.mock(assert_all_called=False) as rx:
        upstream = rx.post(RELEASES_URL).mock(
            return_value=httpx.Response(201, json={"id": 7, **payload})
        )
        response = client.post(COMPANION_RELEASES, json=payload)

    assert response.status_code == 201
    assert response.json()["id"] == 7
    assert upstream.calls[0].request.headers["authorization"] == (
        "token test-gitea-token"
    )
    assert upstream.calls[0].request.content
    assert __import__("json").loads(upstream.calls[0].request.content) == payload


def test_create_release_supplies_forgejo_defaults(client, gitea_env):
    with respx.mock(assert_all_called=False) as rx:
        upstream = rx.post(RELEASES_URL).mock(
            return_value=httpx.Response(201, json={"id": 7})
        )
        response = client.post(COMPANION_RELEASES, json={"tag_name": "v1"})

    assert response.status_code == 201
    assert __import__("json").loads(upstream.calls[0].request.content) == {
        "tag_name": "v1",
        "target_commitish": "",
        "name": "",
        "body": "",
        "draft": False,
        "prerelease": False,
        "hide_archive_links": False,
    }


def test_update_release_forwards_only_supplied_fields(client, gitea_env):
    with respx.mock(assert_all_called=False) as rx:
        upstream = rx.patch(f"{RELEASES_URL}/7").mock(
            return_value=httpx.Response(200, json={"id": 7, "name": "Renamed"})
        )
        response = client.patch(
            f"{COMPANION_RELEASES}/7",
            json={"name": "Renamed", "draft": False, "body": None},
        )

    assert response.status_code == 200
    assert __import__("json").loads(upstream.calls[0].request.content) == {
        "name": "Renamed",
        "draft": False,
    }


@pytest.mark.parametrize(
    ("suffix", "upstream_suffix"),
    [
        ("/7", "/7"),
        ("/latest", "/latest"),
        ("/tags/v1.2.3", "/tags/v1.2.3"),
    ],
)
def test_get_release_routes(client, gitea_env, suffix, upstream_suffix):
    with respx.mock(assert_all_called=False) as rx:
        rx.get(f"{RELEASES_URL}{upstream_suffix}").mock(
            return_value=httpx.Response(200, json={"id": 7})
        )
        response = client.get(f"{COMPANION_RELEASES}{suffix}")

    assert response.status_code == 200
    assert response.json() == {"id": 7}


@pytest.mark.parametrize("suffix", ["/7", "/tags/v1.2.3"])
def test_delete_release_routes_preserve_empty_204(client, gitea_env, suffix):
    upstream_suffix = suffix
    with respx.mock(assert_all_called=False) as rx:
        upstream = rx.delete(f"{RELEASES_URL}{upstream_suffix}").mock(
            return_value=httpx.Response(204)
        )
        response = client.delete(f"{COMPANION_RELEASES}{suffix}")

    assert response.status_code == 204
    assert response.content == b""
    assert upstream.called


def test_list_release_assets(client, gitea_env):
    with respx.mock(assert_all_called=False) as rx:
        rx.get(ASSETS_URL).mock(
            return_value=httpx.Response(200, json=[{"id": 9, "name": "a.bin"}])
        )
        response = client.get(f"{COMPANION_RELEASES}/7/assets")

    assert response.status_code == 200
    assert response.json() == [{"id": 9, "name": "a.bin"}]


def test_get_release_asset(client, gitea_env):
    with respx.mock(assert_all_called=False) as rx:
        rx.get(f"{ASSETS_URL}/9").mock(
            return_value=httpx.Response(200, json={"id": 9, "name": "a.bin"})
        )
        response = client.get(f"{COMPANION_RELEASES}/7/assets/9")

    assert response.status_code == 200
    assert response.json()["id"] == 9


def test_update_release_asset_preserves_201_response(client, gitea_env):
    with respx.mock(assert_all_called=False) as rx:
        upstream = rx.patch(f"{ASSETS_URL}/9").mock(
            return_value=httpx.Response(201, json={"id": 9, "name": "renamed.bin"})
        )
        response = client.patch(
            f"{COMPANION_RELEASES}/7/assets/9",
            json={"name": "renamed.bin"},
        )

    assert response.status_code == 201
    assert response.json()["name"] == "renamed.bin"
    assert __import__("json").loads(upstream.calls[0].request.content) == {
        "name": "renamed.bin"
    }


def test_delete_release_asset_preserves_empty_204(client, gitea_env):
    with respx.mock(assert_all_called=False) as rx:
        rx.delete(f"{ASSETS_URL}/9").mock(return_value=httpx.Response(204))
        response = client.delete(f"{COMPANION_RELEASES}/7/assets/9")

    assert response.status_code == 204
    assert response.content == b""


def test_raw_asset_upload_preserves_binary_body_and_query(client, gitea_env):
    payload = b"\x00\xff\x10binary\r\nbytes"
    with respx.mock(assert_all_called=False) as rx:
        upstream = rx.post(ASSETS_URL).mock(
            return_value=httpx.Response(201, json={"id": 9, "name": "payload.bin"})
        )
        response = client.post(
            f"{COMPANION_RELEASES}/7/assets?name=payload.bin",
            content=payload,
            headers={"content-type": "application/octet-stream"},
        )

    assert response.status_code == 201
    assert response.json()["id"] == 9
    request = upstream.calls[0].request
    assert request.content == payload
    assert request.headers["content-type"] == "application/octet-stream"
    assert request.url.params["name"] == "payload.bin"


def test_raw_asset_upload_requires_name(client, gitea_env):
    with respx.mock(assert_all_called=False) as rx:
        response = client.post(
            f"{COMPANION_RELEASES}/7/assets",
            content=b"binary",
            headers={"content-type": "application/octet-stream"},
        )

    assert response.status_code == 400
    assert response.json()["error"] is True
    assert not rx.calls


def test_raw_asset_upload_rejects_external_url(client, gitea_env):
    with respx.mock(assert_all_called=False) as rx:
        response = client.post(
            f"{COMPANION_RELEASES}/7/assets?name=payload.bin"
            "&external_url=https://example.com/payload.bin",
            content=b"binary",
            headers={"content-type": "application/octet-stream"},
        )

    assert response.status_code == 400
    assert not rx.calls


def test_multipart_upload_preserves_body_and_uses_filename_fallback(client, gitea_env):
    payload = _multipart([("attachment", "payload.bin", b"\x00\xffmultipart\r\nbytes")])
    with respx.mock(assert_all_called=False) as rx:
        upstream = rx.post(ASSETS_URL).mock(
            return_value=httpx.Response(201, json={"id": 9})
        )
        response = client.post(
            f"{COMPANION_RELEASES}/7/assets",
            content=payload,
            headers={
                "content-type": ("multipart/form-data; boundary=release-boundary")
            },
        )

    assert response.status_code == 201
    request = upstream.calls[0].request
    assert request.content == payload
    assert request.headers["content-type"] == (
        "multipart/form-data; boundary=release-boundary"
    )


@pytest.mark.parametrize("query_external_url", [False, True])
def test_multipart_upload_rejects_attachment_and_external_url(
    client, gitea_env, query_external_url
):
    payload = _multipart(
        [
            ("attachment", "payload.bin", b"binary"),
            (
                "external_url",
                None,
                "" if query_external_url else "https://example.com/a",
            ),
        ]
    )
    query = "?external_url=https://example.com/a" if query_external_url else ""
    with respx.mock(assert_all_called=False) as rx:
        response = client.post(
            f"{COMPANION_RELEASES}/7/assets{query}",
            content=payload,
            headers={"content-type": "multipart/form-data; boundary=release-boundary"},
        )

    assert response.status_code == 400
    assert not rx.calls


def test_multipart_external_url_upload_is_forwarded(client, gitea_env):
    payload = _multipart(
        [
            ("name", None, "download.zip"),
            ("external_url", None, "https://example.com/download.zip"),
        ]
    )
    with respx.mock(assert_all_called=False) as rx:
        upstream = rx.post(ASSETS_URL).mock(
            return_value=httpx.Response(201, json={"id": 9, "type": "external"})
        )
        response = client.post(
            f"{COMPANION_RELEASES}/7/assets",
            content=payload,
            headers={"content-type": "multipart/form-data; boundary=release-boundary"},
        )

    assert response.status_code == 201
    assert upstream.calls[0].request.content == payload


def test_urlencoded_external_url_is_a_raw_attachment(client, gitea_env):
    payload = b"name=download.zip&external_url=https%3A%2F%2Fexample.com%2Fa.zip"
    with respx.mock(assert_all_called=False) as rx:
        response = client.post(
            f"{COMPANION_RELEASES}/7/assets?name=query-name.zip",
            content=payload,
            headers={"content-type": "application/x-www-form-urlencoded"},
        )

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "'attachment' and 'external_url' are mutually exclusive"
    )
    assert not rx.calls


def test_empty_multipart_filename_is_not_an_attachment(client, gitea_env):
    payload = _multipart([("attachment", "", b"binary")])
    with respx.mock(assert_all_called=False) as rx:
        upstream = rx.post(ASSETS_URL).mock(
            return_value=httpx.Response(201, json={"id": 9, "name": "fallback.bin"})
        )
        response = client.post(
            f"{COMPANION_RELEASES}/7/assets?external_url=https://example.com/fallback.bin",
            content=payload,
            headers={"content-type": "multipart/form-data; boundary=release-boundary"},
        )

    assert response.status_code == 201
    request = upstream.calls[0].request
    assert request.content == payload
    assert request.headers["content-type"] == (
        "multipart/form-data; boundary=release-boundary"
    )


def test_multipart_repeated_values_use_first_value(client, gitea_env):
    payload = _multipart(
        [
            ("name", None, "first.bin"),
            ("name", None, "second.bin"),
            ("external_url", None, ""),
            ("external_url", None, "https://example.com/ignored"),
            ("attachment", "dir/payload.bin", b"payload"),
        ]
    )
    with respx.mock(assert_all_called=False) as rx:
        upstream = rx.post(ASSETS_URL).mock(
            return_value=httpx.Response(201, json={"id": 9})
        )
        response = client.post(
            f"{COMPANION_RELEASES}/7/assets?name=query.bin&name=ignored.bin",
            content=payload,
            headers={"content-type": "multipart/form-data; boundary=release-boundary"},
        )

    # The query's first value wins over all multipart values. The first empty
    # multipart external_url does not conflict with the attachment.
    assert response.status_code == 201
    assert upstream.calls[0].request.content == payload


def test_multipart_repeated_empty_name_uses_filename_fallback(client, gitea_env):
    payload = _multipart(
        [
            ("attachment", "/tmp/payload.bin", b"payload"),
            ("name", None, ""),
            ("name", None, "ignored.bin"),
        ]
    )
    with respx.mock(assert_all_called=False) as rx:
        upstream = rx.post(ASSETS_URL).mock(
            return_value=httpx.Response(201, json={"id": 9, "name": "payload.bin"})
        )
        response = client.post(
            f"{COMPANION_RELEASES}/7/assets",
            content=payload,
            headers={"content-type": "multipart/form-data; boundary=release-boundary"},
        )

    # The first empty name value triggers Forgejo's filename fallback; later
    # repeated values do not replace it.
    assert response.status_code == 201
    assert upstream.calls[0].request.content == payload


def test_query_attachment_does_not_hide_multipart_file(client, gitea_env):
    payload = _multipart([("attachment", "payload.bin", b"payload")])
    with respx.mock(assert_all_called=False) as rx:
        rx.post(ASSETS_URL).mock(return_value=httpx.Response(201, json={"id": 9}))
        response = client.post(
            f"{COMPANION_RELEASES}/7/assets?attachment=not-a-file&"
            "external_url=https://example.com/ignored",
            content=payload,
            headers={"content-type": "multipart/form-data; boundary=release-boundary"},
        )

    # A query value named attachment is only a form value; the actual file
    # part still makes the attachment and external URL mutually exclusive.
    assert response.status_code == 400
    assert not rx.calls


def test_empty_multipart_attachment_then_real_file(client, gitea_env):
    payload = _multipart(
        [
            ("attachment", "", b"form-value"),
            ("attachment", "payload.bin", b"payload"),
        ]
    )
    with respx.mock(assert_all_called=False) as rx:
        rx.post(ASSETS_URL).mock(return_value=httpx.Response(201, json={"id": 9}))
        response = client.post(
            f"{COMPANION_RELEASES}/7/assets?external_url=https://example.com/ignored",
            content=payload,
            headers={"content-type": "multipart/form-data; boundary=release-boundary"},
        )

    # FormFile finds the later real file even when an earlier empty-filename
    # part supplied a value named attachment.
    assert response.status_code == 400
    assert not rx.calls


def test_multipart_attachment_filename_path_is_stripped(client, gitea_env):
    from app.gitea import _multipart_asset_metadata

    payload = _multipart([("attachment", "/tmp/payload.bin", b"payload")])
    _, has_attachment, filename = _multipart_asset_metadata(
        payload, "multipart/form-data; boundary=release-boundary"
    )
    assert has_attachment
    assert filename == "payload.bin"

    payload = _multipart(
        [("attachment", "/tmp/payload.bin", b"payload"), ("external_url", None, "")]
    )
    with respx.mock(assert_all_called=False) as rx:
        upstream = rx.post(ASSETS_URL).mock(
            return_value=httpx.Response(201, json={"id": 9, "name": "payload.bin"})
        )
        response = client.post(
            f"{COMPANION_RELEASES}/7/assets",
            content=payload,
            headers={"content-type": "multipart/form-data; boundary=release-boundary"},
        )

    assert response.status_code == 201
    assert upstream.calls[0].request.content == payload


@pytest.mark.parametrize(
    ("query", "expected_detail"),
    [
        ("", "Missing 'name' parameter for raw asset upload"),
        (
            "?name=empty.bin&external_url=https%3A%2F%2Fexample.com%2Fempty.bin",
            "'attachment' and 'external_url' are mutually exclusive",
        ),
    ],
)
def test_empty_raw_body_is_still_an_attachment(
    client, gitea_env, query, expected_detail
):
    with respx.mock(assert_all_called=False) as rx:
        response = client.post(
            f"{COMPANION_RELEASES}/7/assets{query}",
            content=b"",
            headers={"content-type": "application/octet-stream"},
        )

    assert response.status_code == 400
    assert response.json()["detail"] == expected_detail
    assert not rx.calls


def test_raw_upload_without_content_type_is_forwarded_exactly(client, gitea_env):
    with respx.mock(assert_all_called=False) as rx:
        upstream = rx.post(ASSETS_URL).mock(
            return_value=httpx.Response(201, json={"id": 9, "name": "payload.bin"})
        )
        response = client.post(
            f"{COMPANION_RELEASES}/7/assets?name=payload.bin",
            content=b"\x00\xffpayload",
            headers={"content-type": ""},
        )

    assert response.status_code == 201
    request = upstream.calls[0].request
    assert request.content == b"\x00\xffpayload"
    assert "content-type" not in request.headers


def test_upstream_error_status_body_and_content_type_are_preserved(client, gitea_env):
    body = b'{"message":"release not found"}'
    with respx.mock(assert_all_called=False) as rx:
        rx.get(f"{RELEASES_URL}/404").mock(
            return_value=httpx.Response(
                404, content=body, headers={"content-type": "application/json"}
            )
        )
        response = client.get(f"{COMPANION_RELEASES}/404")

    assert response.status_code == 404
    assert response.content == body
    assert response.headers["content-type"] == "application/json"


def test_connection_failure_returns_companion_502(client, gitea_env):
    with respx.mock(assert_all_called=False) as rx:
        rx.get(RELEASES_URL).mock(side_effect=httpx.ConnectError("unreachable"))
        response = client.get(COMPANION_RELEASES)

    assert response.status_code == 502
    assert response.json()["error"] is True
    assert "Failed to connect to Gitea" in response.json()["detail"]
