"""Owned resource fetch child. Source: -m this module; frozen: --resource-fetch.

The frozen entry point must dispatch worker_main() BEFORE GUI/settings/bootstrap imports.
One bounded stdin JSON request, one JSON reply; no user configuration or cookie access.
"""
from __future__ import annotations

import base64
import json
import sys
import time

from .resource_transport import (
    ResourceFetchError, ResourceRateLimited, TOTAL_TIMEOUT, _fetch_in_process,
)

MAX_REQUEST = 32768


def worker_main() -> int:
    try:
        raw = sys.stdin.buffer.read(MAX_REQUEST + 1)
        if len(raw) > MAX_REQUEST:
            raise ResourceFetchError("后台请求超过上限")
        value = json.loads(raw)
        if not isinstance(value, dict) or set(value) != {"url", "timeout", "proxy_url", "allowed_origins", "allow_loopback"}:
            raise ResourceFetchError("后台请求格式无效")
        timeout = value["timeout"]
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= TOTAL_TIMEOUT:
            raise ResourceFetchError("后台请求时限无效")
        if type(value["allow_loopback"]) is not bool:
            raise ResourceFetchError("loopback选项无效")
        response = _fetch_in_process(value["url"], deadline=time.monotonic() + timeout,
                                     proxy_url=value["proxy_url"], allowed_origins=value["allowed_origins"],
                                     allow_loopback=value["allow_loopback"])
        result = {"ok": True, "url": response.url, "status": response.status,
                  "body": base64.b64encode(response.body).decode("ascii"), "headers": response.headers}
    except ResourceFetchError as exc:
        result = {"ok": False, "kind": type(exc).__name__, "error": str(exc)[:300]}
        if isinstance(exc, ResourceRateLimited):
            result["retry_after"] = exc.retry_after
    except Exception:
        # No raw exception/URL/proxy credentials are exposed to logs or the GUI.
        result = {"ok": False, "kind": "ResourceFetchError", "error": "资源库后台请求失败"}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=True).encode("ascii"))
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(worker_main())
