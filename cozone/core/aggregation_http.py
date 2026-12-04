"""Anonymous, bounded metadata HTTP for explicitly requested aggregation work.

The media transport pins every connection and rejects HTTPS downgrades before
connecting to a redirect. This wrapper exposes no extra headers or credentials.
Constructing a provider or importing this module performs no network request.
"""
from __future__ import annotations

from .. import __version__
from .media_transport import fetch_metadata


def fetch_document(url, *, referer="", cancel=None, timeout=25, max_bytes=4194304, proxy=None, user_agent="",
                   io_timeout=20.0, binary_prefix=False):
    """Allow a slow catalogue read inside the unchanged total request deadline."""
    kwargs = dict(
        referer=referer,
        cancel=cancel,
        timeout=timeout,
        max_bytes=max_bytes,
        proxy=proxy,
        user_agent=user_agent if user_agent != "" else f"COZONE/{__version__}",
        io_timeout=io_timeout,
    )
    if binary_prefix:
        kwargs["binary_prefix"] = True
    return fetch_metadata(url, **kwargs)
