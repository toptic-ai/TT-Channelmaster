"""Tests for TopticClient download helper.

download() returns raw bytes, so binary payloads (images, PDFs) don't hit
the JSON parser that get() uses.
"""

import os
import sys

# toptic_mcp treats its dir as a flat module root (see server.py:28).
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'toptic_mcp'))

from unittest.mock import MagicMock, patch

import pytest

from client import TopticAPIError, TopticClient  # type: ignore


def _make_client(monkeypatch):
    monkeypatch.setenv('TOPTIC_TOKEN', 'fake-token')
    monkeypatch.setenv('TOPTIC_API_URL', 'http://example/api/v1')
    return TopticClient()


def test_download_returns_bytes_for_binary_payload(monkeypatch):
    client = _make_client(monkeypatch)
    fake_response = MagicMock()
    fake_response.status_code = 200
    fake_response.content = b'\x89PNG\r\n\x1a\n-binary-'
    monkeypatch.setattr(client._client, 'get', lambda path, **kw: fake_response)

    result = client.download('/documents/42/download/')
    assert isinstance(result, bytes)
    assert result.startswith(b'\x89PNG')


def test_download_raises_on_error_status(monkeypatch):
    client = _make_client(monkeypatch)
    fake_response = MagicMock()
    fake_response.status_code = 404
    fake_response.json.return_value = {'detail': 'gone'}
    fake_response.text = '{"detail":"gone"}'
    monkeypatch.setattr(client._client, 'get', lambda path, **kw: fake_response)

    with pytest.raises(TopticAPIError) as excinfo:
        client.download('/documents/42/download/')
    assert excinfo.value.status_code == 404


def test_patch_accepts_files_for_multipart_upload(monkeypatch):
    # sync_documents push path uses patch(files=...) to replace binary docs.
    # The httpx client must be called with multipart (data + files), not json.
    client = _make_client(monkeypatch)
    fake_response = MagicMock()
    fake_response.status_code = 200
    fake_response.json.return_value = {'data': {'id': 1}}
    captured = {}

    def fake_patch(path, **kw):
        captured['path'] = path
        captured['kw'] = kw
        return fake_response

    monkeypatch.setattr(client._client, 'patch', fake_patch)
    client.patch('/documents/1/', data={'title': 'x'}, files={'file': ('x.png', b'abc', 'image/png')})

    assert captured['path'] == '/documents/1/'
    assert captured['kw'].get('data') == {'title': 'x'}
    assert 'files' in captured['kw']
    assert 'json' not in captured['kw']


def test_patch_falls_back_to_json_without_files(monkeypatch):
    client = _make_client(monkeypatch)
    fake_response = MagicMock()
    fake_response.status_code = 200
    fake_response.json.return_value = {'ok': True}
    captured = {}

    def fake_patch(path, **kw):
        captured['kw'] = kw
        return fake_response

    monkeypatch.setattr(client._client, 'patch', fake_patch)
    client.patch('/notifications/1/', data={'is_read': True})

    assert captured['kw'].get('json') == {'is_read': True}
    assert 'files' not in captured['kw']


def test_default_api_url_is_public_toptic(monkeypatch):
    """Without TOPTIC_API_URL the client talks to toptic.ai over HTTPS, not a dev host."""
    monkeypatch.setenv('TOPTIC_TOKEN', 'fake-token')
    monkeypatch.delenv('TOPTIC_API_URL', raising=False)
    assert TopticClient().base_url == 'https://toptic.ai/api/v1'


def test_download_start_stops_reading_at_max_bytes(monkeypatch):
    """Review C4: only the start of a large file crosses the wire."""
    import httpx
    client = _make_client(monkeypatch)
    sent = []

    def chunks():
        for _ in range(100):
            sent.append(1)
            yield b'x' * 1000

    client._client = httpx.Client(base_url='http://example/api/v1',
                                  transport=httpx.MockTransport(lambda request: httpx.Response(200, content=chunks())))

    assert client.download_start('/documents/42/download/', 2500) == b'x' * 2500
    assert len(sent) == 3


def test_download_start_raises_on_error_status(monkeypatch):
    import httpx
    client = _make_client(monkeypatch)
    client._client = httpx.Client(base_url='http://example/api/v1', transport=httpx.MockTransport(
        lambda request: httpx.Response(404, json={'detail': 'gone'})))

    with pytest.raises(TopticAPIError) as excinfo:
        client.download_start('/documents/42/download/', 10)
    assert (excinfo.value.status_code, excinfo.value.detail) == (404, 'gone')
