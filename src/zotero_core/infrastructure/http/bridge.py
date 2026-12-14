from __future__ import annotations

import contextlib
import json
import urllib.error
import urllib.request

from zotero_core.domain.entities.gui import WindowState
from zotero_core.infrastructure.http.urls import validate_http_url

DEFAULT_BRIDGE_URL = "http://127.0.0.1:23119/zotero-bridge/window-state"
DEFAULT_PING_URL = "http://127.0.0.1:23119/zotero-bridge/ping"


class ZoteroBridgeError(RuntimeError):
    pass


class ZoteroBridgeClient:
    def __init__(self, url: str | None = None, timeout: float = 5.0):
        self.url = url or DEFAULT_BRIDGE_URL
        self.timeout = timeout

    def ping(self) -> dict:
        ping_url = (
            DEFAULT_PING_URL
            if self.url == DEFAULT_BRIDGE_URL
            else self.url.replace("/window-state", "/ping")
        )
        try:
            safe_url = validate_http_url(ping_url)
            with urllib.request.urlopen(safe_url, timeout=self.timeout) as response:  # noqa: S310
                return json.load(response)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise ZoteroBridgeError(f"Zotero bridge is not reachable at {ping_url}: {exc}") from exc
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise ZoteroBridgeError(f"Zotero bridge is not reachable at {ping_url}: {exc}") from exc

    def get_window_state_raw(self) -> dict:
        try:
            safe_url = validate_http_url(self.url)
            with urllib.request.urlopen(safe_url, timeout=self.timeout) as response:  # noqa: S310
                payload = json.load(response)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                with contextlib.suppress(OSError, ValueError, UnicodeDecodeError):
                    body = json.loads(exc.read().decode("utf-8", "replace"))
                    if isinstance(body, dict):
                        detail = body.get("error") or ""
            finally:
                exc.close()
            raise ZoteroBridgeError(
                f"Zotero bridge returned HTTP {exc.code}: {detail or exc.reason}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise ZoteroBridgeError(f"Zotero bridge is not reachable at {self.url}: {exc}") from exc
        if not isinstance(payload, dict):
            raise ZoteroBridgeError("Zotero bridge returned a non-object payload")
        return payload

    def get_window_state(self) -> WindowState:
        return WindowState.from_bridge(self.get_window_state_raw())
