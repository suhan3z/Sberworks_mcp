from __future__ import annotations

from typing import Any

import requests


class AtlassianHTTPError(RuntimeError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class AtlassianClient:
    def __init__(self, base_url: str, session: requests.Session, timeout_seconds: int) -> None:
        self.base_url = base_url.rstrip("/")
        self.session = session
        self.timeout_seconds = timeout_seconds

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._response(method, path, **kwargs)
        if response.status_code == 204 or not response.content:
            return {"ok": True}
        content_type = (response.headers.get("Content-Type") or "").lower()
        if "application/json" in content_type:
            return response.json()
        return response.text

    def request_text(self, path: str, **kwargs: Any) -> str:
        response = self._response("GET", path, **kwargs)
        if "charset=" not in (response.headers.get("Content-Type") or "").lower():
            try:
                return response.content.decode("utf-8")
            except UnicodeDecodeError:
                pass
        return response.text

    def _response(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        url = path if path.startswith(("http://", "https://")) else f"{self.base_url}{path}"
        kwargs.setdefault("timeout", self.timeout_seconds)
        response = self.session.request(method, url, **kwargs)
        if not response.ok:
            body = response.text.replace("\r", "\\r").replace("\n", "\\n")[:1000]
            raise AtlassianHTTPError(response.status_code, f"{method} {url} failed: HTTP {response.status_code}; body={body}")
        return response
