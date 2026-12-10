"""REST API client for toptic.ai.

Thin wrapper around httpx that handles authentication, error formatting,
and the base URL. All methods return parsed JSON or raise descriptive errors.
"""

import json
import os

import httpx


# Only used when TOPTIC_API_URL is unset, e.g. server.py configured by hand.
# Channelmaster always sets it from the config's required tt.url.
DEFAULT_API_URL = "https://toptic.ai/api/v1"
DEFAULT_HTTP_TIMEOUT = 30.0
# Max length of non-JSON error bodies we echo back. Long enough to capture
# useful stack traces from upstream, short enough to keep MCP tool output
# readable.
ERROR_DETAIL_TRUNCATE = 500


class TopticAPIError(Exception):
    """Raised when the toptic API returns an error response."""

    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"HTTP {status_code}: {detail}")


def _raise_for_download(resp) -> None:
    """Raise TopticAPIError for a download's non-2xx response, with the server's detail."""
    if resp.status_code < 400:
        return
    try:
        body = resp.json()
        detail = body.get('detail', body.get('error', json.dumps(body)))
    except (json.JSONDecodeError, ValueError):
        detail = resp.text[:ERROR_DETAIL_TRUNCATE]
    raise TopticAPIError(resp.status_code, detail)


class TopticClient:
    """Synchronous REST client for toptic.ai API v1."""

    def __init__(self):
        self.base_url = os.environ.get("TOPTIC_API_URL", DEFAULT_API_URL).rstrip("/")
        self.token = self._load_token()
        self._client = httpx.Client(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=DEFAULT_HTTP_TIMEOUT,
        )

    def _load_token(self) -> str:
        # Channelmaster always sets TOPTIC_TOKEN on the MCP subprocess env
        # via the .mcp.json spec. A missing token is a deployment bug,
        # not a fallback case.
        token = os.environ.get("TOPTIC_TOKEN", "").strip()
        if not token:
            raise RuntimeError("TOPTIC_TOKEN env var is required")
        return token

    def _handle_response(self, resp: httpx.Response) -> dict:
        if resp.status_code >= 400:
            try:
                body = resp.json()
                detail = body.get("detail", body.get("error", json.dumps(body)))
            except (json.JSONDecodeError, ValueError):
                detail = resp.text[:ERROR_DETAIL_TRUNCATE]
            raise TopticAPIError(resp.status_code, detail)
        if resp.status_code == 204:
            return {"status": "ok"}
        return resp.json()

    def get(self, path: str, params: dict | None = None) -> dict:
        resp = self._client.get(path, params=params)
        return self._handle_response(resp)

    def post(self, path: str, data: dict | None = None, files: dict | None = None) -> dict:
        if files:
            resp = self._client.post(path, data=data or {}, files=files)
        else:
            resp = self._client.post(path, json=data)
        return self._handle_response(resp)

    def patch(self, path: str, data: dict | None = None, files: dict | None = None) -> dict:
        if files:
            resp = self._client.patch(path, data=data or {}, files=files)
        else:
            resp = self._client.patch(path, json=data)
        return self._handle_response(resp)

    def delete(self, path: str, params: dict | None = None) -> dict:
        resp = self._client.delete(path, params=params)
        return self._handle_response(resp)

    def download(self, path: str, params: dict | None = None) -> bytes:
        """Fetch a binary resource (no JSON parsing).

        Raises TopticAPIError on non-2xx. Used by sync_documents to pull
        PDFs, images, and other non-JSON documents that would otherwise
        crash the standard get() path.
        """
        resp = self._client.get(path, params=params)
        _raise_for_download(resp)
        return resp.content

    def download_start(self, path: str, max_bytes: int) -> bytes:
        """The first ``max_bytes`` of a resource, at most: the rest is never transferred, so a large file costs no
        more than its start. Raises TopticAPIError on non-2xx, as download() does."""
        with self._client.stream("GET", path) as resp:
            if resp.status_code >= 400:
                resp.read()
                _raise_for_download(resp)
            body = bytearray()
            for chunk in resp.iter_bytes():
                body += chunk[:max_bytes - len(body)]
                if len(body) >= max_bytes:
                    break
            return bytes(body)

    def close(self):
        self._client.close()
