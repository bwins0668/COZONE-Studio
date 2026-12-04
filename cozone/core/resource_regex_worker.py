"""Isolated regex execution protocol. Never execute user patterns in the GUI.

The parent owns the execution deadline and terminates this worker on timeout.
"""
from __future__ import annotations

import json
import re
import sys

MAX_REQUEST = 32 * 1024 * 1024
MAX_TITLES = 5000
MAX_PATTERN = 8192


def worker_main() -> int:
    try:
        stdin = getattr(sys.stdin, 'buffer', sys.stdin)
        raw = stdin.read(MAX_REQUEST + 1)
        if len(raw) > MAX_REQUEST:
            raise ValueError('正则请求过大')
        request = json.loads(raw.decode('utf-8'))
        if not isinstance(request, dict):
            raise ValueError('正则请求无效')
        pattern, titles = request.get('pattern'), request.get('titles')
        if not isinstance(pattern, str) or len(pattern) > MAX_PATTERN:
            raise ValueError('正则表达式过长或无效')
        if not isinstance(titles, list) or len(titles) > MAX_TITLES or any(not isinstance(s, str) or len(s) > 16384 for s in titles):
            raise ValueError('正则输入无效')
        compiled = re.compile(pattern, re.IGNORECASE)
        response = {'indices': [i for i, title in enumerate(titles) if compiled.search(title)]}
    except (ValueError, TypeError, re.error, RecursionError, OverflowError) as exc:
        response = {'error': str(exc)[:500]}
    try:
        stdout = getattr(sys.stdout, 'buffer', sys.stdout)
        stdout.write(json.dumps(response, ensure_ascii=True).encode('ascii'))
        stdout.flush()
        return 0
    except (OSError, BrokenPipeError):
        return 1


if __name__ == '__main__':
    raise SystemExit(worker_main())
