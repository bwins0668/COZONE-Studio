"""Version-bound library previews, independent of queries, widgets and metadata.

The query worker may capture versions with capture_preview_versions.  Without
that snapshot a refresh invalidates the current paths and revalidates lazily on
the image worker.  No method used by paint performs filesystem I/O.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, replace

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication, QPixmap

from ..core.library import kind_of
from .thumbs import PreviewResult, SourceVersion, capture_source_version

FAILED_CACHE = 400


def preview_source(row: dict) -> str:
    """Only visual files enter the image/video preview worker, never audio or documents."""
    declared = {kind.strip() for kind in str(row.get("kinds") or "").split(",") if kind.strip()}
    allowed = declared & {"image", "video"} if declared else {"image", "video"}
    for field in ("first_image", "first_video", "first_file"):
        path = row.get(field) or ""
        if path and kind_of(path) in allowed:
            return path
    return ""


def capture_preview_versions(rows) -> dict[str, SourceVersion]:
    """Call on the query worker; preserve exact indexed source strings."""
    return {path: capture_source_version(path) for path in dict.fromkeys(preview_source(row) for row in rows)
            if path}


@dataclass(frozen=True)
class _Request:
    key: str
    path: str
    version: SourceVersion | None
    generation: int
    size: int
    force: bool = False
    attempt: int = 0


class LibraryPreviewMixin:
    """Grid-model mixin.  The model still owns rows and the path-to-row index.

    Call _preview_init once; _preview_refresh on set_rows/update_rows (even when
    metadata is equal); _preview_append on append_rows.  Existing public model
    preview methods and the _pix/_failed/_asked counters remain available.
    """

    def _preview_init(self, loader, *, tile=160, pixmap_limit=400, role_state):
        self.loader = loader
        self._preview_tile = int(tile)
        self._preview_limit = max(1, int(pixmap_limit))
        self._preview_role = int(role_state)
        self._preview_generation = 0
        self._preview_counter = 0
        self._preview_versions: dict[str, SourceVersion | None] = {}
        self._preview_pix_versions: dict[str, SourceVersion | None] = {}
        self._preview_requests: dict[str, _Request] = {}
        self._preview_tokens: dict[str, str] = {}
        self._preview_failures: OrderedDict[str, tuple[SourceVersion | None, str]] = OrderedDict()
        self._pix: OrderedDict[str, QPixmap] = OrderedDict()
        self._failed: set[str] = set()
        self._asked: set[str] = set()
        self.requested = 0
        if hasattr(loader, "result"):
            loader.result.connect(self._preview_result_ready)
        else:
            # The original two-argument signal remains supported by lightweight
            # legacy loaders (including the existing physical-pixel tests).
            loader.ready.connect(self._thumb_ready)

    def _preview_refresh(self, rows, versions=None):
        self._preview_generation += 1
        versions = versions or {}
        paths = dict.fromkeys(preview_source(row) for row in rows)
        old_requests = self._preview_requests
        self._preview_requests = {}
        self._preview_tokens = {}
        self._preview_versions = {path: versions.get(path) for path in paths if path}
        self.loader.cancel_all()
        for path, version in self._preview_versions.items():
            if version is None or self._preview_pix_versions.get(path) != version:
                self._preview_drop(path)
            failure = self._preview_failures.get(path)
            if failure is not None and (version is None or failure[0] != version):
                self._preview_forget_failure(path)
        # A known unchanged in-flight source keeps its opaque key, hence the
        # legacy worker's current-key reuse guarantee; changed/unknown sources
        # receive new identities and cannot consume the previous QImage.
        for old in old_requests.values():
            if old.path in self._preview_versions and old.version is not None:
                if self._preview_versions[old.path] == old.version:
                    current = replace(old, generation=self._preview_generation)
                    self._preview_requests[current.key] = current
                    self._preview_tokens[current.path] = current.key
                    self._preview_send(current)

    def _preview_append(self, rows, versions=None):
        versions = versions or {}
        for row in rows:
            path = preview_source(row)
            if path and path not in self._preview_versions:
                version = versions.get(path)
                self._preview_versions[path] = version
                if version is None or self._preview_pix_versions.get(path) != version:
                    self._preview_drop(path)
                    self._preview_forget_failure(path)

    def _preview_drop(self, path):
        self._pix.pop(path, None)
        self._preview_pix_versions.pop(path, None)

    def _preview_forget_failure(self, path):
        self._failed.discard(path)
        self._preview_failures.pop(path, None)

    def _preview_fail(self, path, version, state):
        self._preview_drop(path)
        self._failed.add(path)
        self._preview_failures[path] = (version, state)
        self._preview_failures.move_to_end(path)
        while len(self._preview_failures) > FAILED_CACHE:
            removed, _ = self._preview_failures.popitem(last=False)
            self._failed.discard(removed)

    def state_of(self, row):
        path = preview_source(row)
        if not path:
            return "none"
        if path in self._pix:
            return "ok"
        return "failed" if path in self._failed else "pending"

    def preview_status(self, row):
        """Detailed failure category without changing the old three-state paint contract."""
        failure = self._preview_failures.get(preview_source(row))
        return failure[1] if failure else self.state_of(row)

    def pixmap_for(self, row, request=True):
        path = preview_source(row)
        if not path:
            return None
        pix = self._pix.get(path)
        if pix is not None:
            self._pix.move_to_end(path)
            return pix
        if request and path not in self._failed:
            if path not in self._asked:
                self._asked.add(path)
                self.requested += 1
            if path not in self._preview_tokens:
                self._preview_request(path)
        return None

    def _preview_request(self, path, *, force=False, attempt=0):
        self._preview_counter += 1
        key = f"preview:{id(self):x}:{self._preview_counter}"
        req = _Request(key, path, self._preview_versions.get(path), self._preview_generation,
                       int(getattr(self.loader, "long_side", 192)), force, attempt)
        self._preview_requests[key] = req
        self._preview_tokens[path] = key
        self._preview_send(req)

    def _preview_send(self, req):
        if hasattr(self.loader, "request_preview"):
            self.loader.request_preview(req.key, req.path, force=req.force)
        else:
            self.loader.request(req.key, req.path)

    def _preview_result_ready(self, result):
        if not isinstance(result, PreviewResult):
            return
        req = self._preview_requests.pop(result.key, None)
        if req is None or req.generation != self._preview_generation or req.path != result.path:
            return
        if self._preview_tokens.get(req.path) != req.key:
            return
        self._preview_tokens.pop(req.path, None)
        if result.state == "changed" or result.long_side != req.size or (
                req.version is not None and req.version != result.version):
            self._preview_versions[req.path] = result.version
            if req.attempt < 2:
                self._preview_request(req.path, force=True, attempt=req.attempt + 1)
            else:
                self._preview_fail(req.path, result.version, "changed")
                self._preview_changed(req.path)
            return
        self._preview_versions[req.path] = result.version
        if result.state == "ok" and result.image is not None:
            self._preview_store(req.path, result.image, result.version)
        else:
            self._preview_fail(req.path, result.version, result.state)
        self._preview_changed(req.path)

    def _preview_store(self, path, image, version=None):
        self._preview_forget_failure(path)
        screen = QGuiApplication.primaryScreen()
        dpr = max(1.0, float(screen.devicePixelRatio())) if screen is not None else 1.0
        target = int(self._preview_tile * dpr)
        if max(image.width(), image.height()) > target:
            image = image.scaled(target, target, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        pix = QPixmap.fromImage(image)
        pix.setDevicePixelRatio(dpr)
        self._pix[path] = pix
        self._preview_pix_versions[path] = version
        self._pix.move_to_end(path)
        while len(self._pix) > self._preview_limit:
            removed, _ = self._pix.popitem(last=False)
            self._preview_pix_versions.pop(removed, None)

    def _thumb_ready(self, key, image):
        """Adapter for two-argument legacy loaders; native results use bound DTOs."""
        if hasattr(self.loader, "result"):
            return
        req = self._preview_requests.pop(key, None)
        path = req.path if req is not None else key
        if req is not None:
            if req.generation != self._preview_generation:
                return
            self._preview_tokens.pop(path, None)
        if image is None:
            self._preview_fail(path, None, "decode_failed")
        else:
            self._preview_store(path, image)
        self._preview_changed(path)

    def _preview_changed(self, path):
        for row in self._by_path.get(path, ()):
            idx = self.index(row, 0)
            self.dataChanged.emit(idx, idx, [Qt.DecorationRole, self._preview_role])

    def retry_sources(self, paths):
        """Explicit, bounded-by-current-scope retry bypasses disk and failure caches."""
        retried = 0
        for path in dict.fromkeys(paths):
            if path not in self._by_path:
                continue
            old = self._preview_tokens.pop(path, None)
            if old is not None:
                self._preview_requests.pop(old, None)
            self._preview_drop(path)
            self._preview_forget_failure(path)
            self._preview_versions[path] = None
            self._preview_request(path, force=True)
            self._preview_changed(path)
            retried += 1
        return retried

    def cancel_previews(self):
        self._preview_generation += 1
        self._preview_requests.clear()
        self._preview_tokens.clear()
        self.loader.cancel_all()
