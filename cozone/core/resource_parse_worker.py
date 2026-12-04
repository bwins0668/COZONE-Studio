"""Pure resource parser worker, entered before GUI/settings bootstrap in a frozen app."""
from __future__ import annotations

import math
import sys
import time

from . import resource_parse as P
from .resource_transport import ResourceCancelled, ResourceFetchError, TOTAL_TIMEOUT


def worker_main():
    try:
        raw = sys.stdin.buffer.read(P.MAX_REQUEST + 1)
        if len(raw) > P.MAX_REQUEST:
            raise ResourceFetchError("资源解析请求超过上限")
        request = P._json_loads(raw)
        if not isinstance(request, dict) or set(request) != {"operation", "source", "text", "page", "url", "deadline", "_job_name"}:
            raise ResourceFetchError("资源解析请求字段无效")
        P._OwnedJob.verify_current(request["_job_name"])
        source = P._source(request["source"])
        operation, text, page, url, deadline = (request[key] for key in ("operation", "text", "page", "url", "deadline"))
        if operation not in ("page", "detail"):
            raise ResourceFetchError("资源解析操作无效")
        if (not isinstance(text, str) or len(text) > P.MAX_TEXT_BYTES or len(text.encode("utf-8")) > P.MAX_TEXT_BYTES
                or type(page) is not int or not 1 <= page <= 1000000
                or not isinstance(url, str) or len(url) > 16384 or "\x00" in url):
            raise ResourceFetchError("资源解析文本、URL 或页码无效")
        if (isinstance(deadline, bool) or not isinstance(deadline, (int, float))
                or not math.isfinite(deadline) or deadline > time.monotonic() + TOTAL_TIMEOUT):
            raise ResourceFetchError("资源解析时限无效")
        P._check(None, deadline)
        from . import resource_parsers
        if operation == "page":
            parsed = resource_parsers.parse_page(source, text, page, url, deadline=deadline)
            value = P._page_dict(parsed, source.id, page)
        else:
            if page != 1:
                raise ResourceFetchError("详情解析页码无效")
            parsed = resource_parsers.parse_detail(source, text, url, deadline=deadline)
            if not isinstance(parsed, (tuple, list)) or len(parsed) > P.MAX_PER_SOURCE:
                raise ResourceFetchError("详情解析结果条数超限")
            value = [P._hit_dict(hit, source.id) for hit in parsed]
        P._check(None, deadline)
        result = {"ok": True, "operation": operation, "value": value}
        output = P._json_bytes(result, P.MAX_REPLY)
    except ResourceFetchError as exc:
        result = {"ok": False, "kind": "ResourceCancelled" if isinstance(exc, ResourceCancelled) else "ResourceFetchError",
                  "error": str(exc)[:300].replace("\x00", "")}
        output = P._json_bytes(result, P.MAX_REPLY)
    except Exception:
        output = P._json_bytes({"ok": False, "kind": "ResourceFetchError", "error": "资源解析后台请求失败"}, P.MAX_REPLY)
    sys.stdout.buffer.write(output)
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(worker_main())
