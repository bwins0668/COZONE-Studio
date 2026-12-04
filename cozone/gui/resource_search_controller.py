"""Bounded background resource search; no settings/bootstrap/download-queue imports.

Snapshots: state/generation/keyword/hits/total_loaded/truncated/sources plus
filter_error/filtering for explicit non-network refilter progress/errors. sources maps
id -> {state, page, count, error, has_more}. States are idle/searching/resolving/paused/finished/
cancelled/fault/closed. Dependencies are lazy, so the GUI can import before rule/parser delivery.
A logical cancellation invalidates generation, but never frees a physical call slot.
"""
from __future__ import annotations

from collections import deque
from dataclasses import replace
import time

from PySide6.QtCore import QObject, QTimer, Signal, Slot

from ..core.resource_models import (
    FetchResponse, MAX_DOWNLOAD_MAGNET, MAX_PER_SOURCE, MAX_RESULTS, MAX_SOURCES, ResourceHit, ResourceSource, SearchOptions, SearchPage,
)
from ..core.resource_transport import ResourceCancelled, ResourceFetchError, fetch, origin_allowed, origin_of, TOTAL_TIMEOUT
from .qthreads import FnWorker, disconnect_all, release

# v0.44 speed-up: up to four physical fetch+parse slots run in parallel (the transport and the
# owned parser each hold four permits). Each generation launches its first page alone and fans
# the remaining sources out only after that probe result was applied: a containment fault still
# stops before a second fetch, pause() keeps its "no subsequent source" contract, and multi-source
# raw order stays deterministic. A logical restart still waits for the old generation's physical
# calls to drain, detail replacements stay serialized, and a page result whose raw snapshot went
# stale is repaired by the coalesced background filter - concurrency never blocks the GUI, loses
# a page or frees a physical slot.
MAX_CONCURRENT = 4
MAX_DETAIL_BATCH = 64
# A containment failure is process-wide and terminal: reopening a dialog cannot
# prove an unknown owned process exited, or release the proxy lease it may use.
_CONTAINMENT_FAILURES = []


def _cleanup_uncertain(error):
    return (type(error).__name__ == "_CleanupError" and type(error).__module__ in
            {"cozone.core.resource_browser", "cozone.core.resource_parse"})


def _retain_cleanup_fault(ownership, error):
    if _cleanup_uncertain(error):
        message = "资源后台进程清理未确认；已停止全部资源请求，请重启应用后重试"
        ownership["containment_fault"] = (message, getattr(error, "_retained_resource_lease", None))


# Exact dependency contracts. Kept lazy and module-local for explicit fake injection.
def build_search_url(source, keyword, page):
    from ..core.resource_rules import build_search_url as implementation
    return implementation(source, keyword, page)


def parse_page(source, text, page=1, url="", *, stop=None, deadline=None):
    from ..core.resource_parse import parse_page as implementation
    return implementation(source, text, page, url, stop=stop, deadline=deadline)


def parse_detail(source, text, url="", *, stop=None, deadline=None):
    from ..core.resource_parse import parse_detail as implementation
    return implementation(source, text, url=url, stop=stop, deadline=deadline)


def _check_parse_budget(stop, deadline):
    if stop():
        raise ResourceCancelled("资源解析已取消")
    if time.monotonic() >= deadline:
        raise ResourceFetchError("资源请求及解析超过总时限")


def merge_hits(hits):
    from ..core.resource_results import merge_hits as implementation
    return implementation(hits)


def filter_hits(hits, keyword, options, *, stop=None, deadline=None):
    from ..core.resource_results import filter_hits as implementation
    return implementation(hits, keyword, options, stop=stop, deadline=deadline)


def fetch_browser(source, url, **kwargs):
    """Lazy full-build capability; backend errors remain explicit, never HTTP fallback."""
    try:
        from ..core.resource_browser import fetch_browser as implementation
    except ImportError:
        raise ResourceFetchError("缺少浏览器组件。请用 full 版搜索动态资源。") from None
    return implementation(source, url, **kwargs)


def _request_source(source, url, fetcher, provider, stop, deadline):
    # This allowlist comes only from the selected configured source, never from HTML.
    allowed = (origin_of(source.search_url),)
    req_origin = origin_of(url)
    if not origin_allowed(req_origin, allowed):
        raise ResourceFetchError("详情或搜索URL不在该资源库origin白名单内")
    if stop():
        raise ResourceCancelled("搜索请求已取消")
    lease, proxy_url, cleanup_uncertain = None, None, False
    try:
        if source.needs_proxy:
            if provider is None:
                raise ResourceFetchError("此资源库需要搜索代理，启动后可重试。")
            try:
                lease = provider()
            except Exception:
                raise ResourceFetchError("此资源库需要代理；搜索代理未就绪") from None
            if not lease or not getattr(lease, "endpoint", None) or not callable(getattr(lease, "release", None)):
                raise ResourceFetchError("搜索代理未就绪或没有有效租约")
            proxy_url = lease.endpoint
        if stop():
            raise ResourceCancelled("搜索请求已取消")
        request_options = {"stop": stop, "deadline": deadline, "proxy_url": proxy_url, "allowed_origins": allowed}
        if fetcher is not None:
            # Explicit fixture adapter may invoke either backend with allow_loopback=True.
            # Production never derives that capability from OG_BT_LOOPBACK or other env.
            response = fetcher(url, **request_options)
        elif source.browser_required:
            response = fetch_browser(source, url, allow_loopback=False, **request_options)
        else:
            allow_lb = source.division == "__torznab__" and not source.needs_proxy
            response = fetch(url, allow_loopback=allow_lb, **request_options)
    except ResourceFetchError as exc:
        cleanup_uncertain = _cleanup_uncertain(exc)
        if cleanup_uncertain:
            exc._retained_resource_lease = lease
        raise
    finally:
        if not cleanup_uncertain and lease is not None and callable(getattr(lease, "release", None)):
            lease.release()  # actual fetch has returned, including owned child reap
    if stop():
        raise ResourceCancelled("搜索请求已取消")
    if not isinstance(response, FetchResponse):
        raise ResourceFetchError("资源库transport没有返回FetchResponse")
    resp_origin = origin_of(response.url)
    if (not origin_allowed(resp_origin, allowed)
            or (req_origin.startswith("https://") and not resp_origin.startswith("https://"))
            or not 200 <= response.status < 300):
        raise ResourceFetchError("资源库响应origin或HTTP状态无效")
    return response


def _filtered_snapshot(raw, keyword, options, stop):
    if stop():
        raise ResourceCancelled("筛选已取消")
    combined = merge_hits(raw) if options.deduplicate else raw
    calculated = tuple(filter_hits(combined, keyword, options, stop=stop,
                                   deadline=time.monotonic() + 2.0))[:options.max_results]
    if stop():
        raise ResourceCancelled("筛选已取消")
    return calculated


def _filter_failure(exc):
    if type(exc).__name__ in ("ResourceRegexError", "ResourceRegexCancelled", "ResourceRegexTimeout"):
        return ("正则筛选失败：" + str(exc))[:300]
    if isinstance(exc, ImportError):
        return "结果合并/筛选依赖未就绪"
    return "结果合并/筛选失败"


class ResourceSearchController(QObject):
    changed = Signal(object)
    page_ready = Signal(object)
    finished = Signal()

    def __init__(self, sources, parent=None, fetcher=None, proxy_provider=None):
        super().__init__(parent)
        self._sources = self._validate_sources(sources)
        self._fetcher = fetcher  # None selects static/browser backend lazily from the configured source
        self._proxy_provider = proxy_provider
        self._containment_fault = _CONTAINMENT_FAILURES[0][0] if _CONTAINMENT_FAILURES else ""
        self._state = "fault" if self._containment_fault else "idle"
        self._generation = 0
        self._keyword = ""
        self._options = SearchOptions()
        self._hits = ()
        self._raw = ()
        self._truncated = False
        self._pending = deque()
        self._pending_filter = None
        self._pending_details = deque()
        self._detail_results = {}
        self._detail_errors = {}
        self._filtering = False
        self._filter_error = self._containment_fault
        self._filter_return_state = "finished"
        self._workers = {}
        self._closing_workers = []
        self._statuses = self._new_statuses()
        self._finished_generation = -1
        self._probed_generation = -1

    @staticmethod
    def _validate_sources(sources):
        result = tuple(sources)
        if len(result) > MAX_SOURCES or any(not isinstance(s, ResourceSource) for s in result):
            raise ValueError("资源库规则数量或类型无效")
        if len({s.id for s in result}) != len(result):
            raise ValueError("资源库ID重复")
        return result

    def _new_statuses(self):
        return {s.id: {"state": "idle", "page": 0, "count": 0, "error": "", "has_more": False}
                for s in self._sources}

    @property
    def sources(self):
        return self._sources

    @property
    def hits(self):
        return self._hits

    @property
    def state(self):
        return self._state

    @property
    def containment_fault(self):
        return self._containment_fault

    @property
    def generation(self):
        return self._generation

    @property
    def detail_results(self):
        return dict(self._detail_results)

    @property
    def detail_errors(self):
        return dict(self._detail_errors)

    @property
    def details_pending(self):
        return bool(self._pending_details) or any(worker.kind == "detail" and worker.generation == self._generation
                                                 for worker in self._workers)

    def _publish(self):
        self.changed.emit({"state": self._state, "generation": self._generation, "keyword": self._keyword,
                           "hits": self._hits, "total_loaded": len(self._raw), "truncated": self._truncated,
                           "filter_error": self._filter_error, "filtering": self._filtering,
                           "sources": {key: dict(value) for key, value in self._statuses.items()}})

    def _latch_containment_fault(self, entry, source_id=None):
        if not any(entry is previous for previous in _CONTAINMENT_FAILURES):
            _CONTAINMENT_FAILURES.append(entry)  # retains any still-needed proxy lease
        if self._containment_fault:
            return
        self._containment_fault = entry[0]
        self._cancel_work()
        self._filter_error = entry[0]
        if source_id in self._statuses:
            self._statuses[source_id].update(state="error", error=entry[0], has_more=False)
        if self._state != "closed":
            self._state = "fault"
            self._publish()
            self.finished.emit()

    def _fault_blocks_work(self):
        if _CONTAINMENT_FAILURES and not self._containment_fault:
            self._latch_containment_fault(_CONTAINMENT_FAILURES[0])
        return bool(self._containment_fault)

    def set_sources(self, sources):
        if self._state == "closed" or self._fault_blocks_work():
            return
        updated = self._validate_sources(sources)
        self.cancel()
        if self._state == "closed":  # a direct finished receiver may close this owner
            return
        self._sources = updated
        self._hits = self._raw = ()
        self._statuses = self._new_statuses()
        self._state = "idle"
        self._publish()

    def start(self, keyword, options=None):
        if self._state == "closed" or self._fault_blocks_work():
            return
        if not isinstance(keyword, str) or not keyword.strip() or len(keyword) > 512 or "\x00" in keyword:
            raise ValueError("搜索词为空或过长")
        options = SearchOptions() if options is None else options
        if not isinstance(options, SearchOptions) or type(options.max_results) is not int or not 1 <= options.max_results <= MAX_RESULTS:
            raise ValueError("搜索选项或结果上限无效")
        self._generation += 1
        for worker in self._workers:
            worker.cancel()
        self._pending.clear()
        self._pending_filter = None
        self._pending_details.clear()
        self._detail_results.clear()
        self._detail_errors.clear()
        self._filtering = False
        self._filter_error = ""
        self._keyword, self._options = keyword.strip(), options
        self._hits = self._raw = ()
        self._truncated = False
        self._statuses = self._new_statuses()
        self._state = "searching"
        for source in self._sources:
            if source.enabled:
                self._pending.append((source, 1))
                self._statuses[source.id]["state"] = "queued"
            else:
                self._statuses[source.id]["state"] = "disabled"
        self._publish()
        self._pump()

    def refilter(self, options):
        """Recompute loaded raw metadata only; never build a URL/acquire a core/fetch.

        Coalesce to one latest pending snapshot while an old physical call retires.
        Changing/clearing a regex therefore does not re-search or discard loaded pages.
        Errors keep the last successful .hits and remain explicit in filter_error.
        """
        if self._state == "closed" or self._fault_blocks_work():
            return
        if not isinstance(options, SearchOptions) or type(options.max_results) is not int or not 1 <= options.max_results <= MAX_RESULTS:
            raise ValueError("搜索选项或结果上限无效")
        paused = self._state == "paused" or (self._filtering and self._filter_return_state == "paused")
        self._generation += 1
        for worker in self._workers:
            worker.cancel()
        self._pending.clear()
        self._pending_details.clear()
        self._detail_results.clear()
        self._detail_errors.clear()
        self._options = options
        self._filter_error = ""
        self._filtering = True
        self._filter_return_state = "paused" if paused else "finished"
        self._pending_filter = (self._generation, self._raw, self._keyword, options)
        self._finished_generation = -1
        for status in self._statuses.values():
            if status["state"] in ("queued", "searching", "resolving"):
                status["state"] = "finished" if status["page"] else "idle"
        self._state = "paused" if paused else "searching"
        self._publish()
        self._pump()

    def enrich_details(self, keys):
        """Explicitly supplement loaded magnets from their configured source's detail page.

        This never submits a download or replaces the original identity/metadata.
        """
        return self.resolve_details(keys, enrich=True)

    def resolve_source_links(self, keys):
        """Read selected source details for both hash-only and detail-only results.

        Known complete hash claims are retained; unknown identities may expand
        into several visible search results, without choosing or transferring any.
        """
        return self.resolve_details(keys, enrich=None)

    def resolve_details(self, keys, *, enrich=False):
        """Resolve only selected, currently loaded rows; return the new generation token.

        All candidates are kept in detail_results[requested_key], including candidates
        hidden by current filters. No download is submitted here, and multiple magnets
        never imply selecting the first candidate or submitting all of them.
        """
        if self._state == "closed" or self._fault_blocks_work():
            return self._generation
        if isinstance(keys, (str, bytes)):
            raise ValueError("详情选择必须是资源key序列")
        requested = []
        for index, key in enumerate(keys):
            if not isinstance(key, str) or len(key) > 256 or index >= MAX_DETAIL_BATCH:
                raise ValueError("详情选择无效或超过64条上限")
            if key not in requested:
                requested.append(key)
        if not requested:
            raise ValueError("选择已加载的资源")
        configured = {source.id: source for source in self._sources}
        jobs, ready = {}, {}
        for key in requested:
            selected = tuple(hit for hit in self._hits if hit.key == key or key in hit.origin_keys)
            if not selected:
                raise ValueError("只能解析当前已加载并选中的资源详情")
            reading_sources = enrich is None
            if reading_sources and any(not hit.detail_url for hit in selected):
                raise ValueError("补全来源磁链需要有来源详情的已加载结果")
            if enrich and any(not hit.downloadable or not hit.detail_url for hit in selected):
                raise ValueError("补全连接信息需要有有效磁力和详情URL的已加载资源")
            if enrich is False and all(hit.downloadable for hit in selected):
                ready[key] = selected
                continue
            for hit in selected:
                supplement = hit.downloadable and (bool(enrich) or reading_sources)
                if hit.downloadable and not supplement:
                    continue
                claims = None
                if supplement:
                    from ..core.torrent_meta import parse_magnet

                    selected_magnet = parse_magnet(hit.magnet)
                    claims = selected_magnet.btih, selected_magnet.btmh

                def matching_original(row, hit=hit, claims=claims, supplement=supplement):
                    if row.key != hit.key:
                        return False
                    if not supplement:
                        return True
                    if not row.detail_url:
                        return False
                    original = parse_magnet(row.magnet)
                    return (original.btih, original.btmh) == claims

                old = next((row for row in self._raw if matching_original(row)), None)
                if old is None or old.source_id not in configured:
                    raise ValueError("详情资源没有对应的已加载源规则")
                if old.key not in jobs:
                    jobs[old.key] = ([key], configured[old.source_id], old, supplement)
                elif key not in jobs[old.key][0]:
                    jobs[old.key][0].append(key)
        self._generation += 1
        for worker in self._workers:
            worker.cancel()
        self._pending.clear()
        self._pending_filter = None
        self._filtering = False
        self._filter_error = ""
        self._pending_details = deque((tuple(aliases), source, old, supplement)
                                      for aliases, source, old, supplement in jobs.values())
        self._detail_results = ready
        self._detail_errors = {}
        self._detail_deadline = time.monotonic() + TOTAL_TIMEOUT
        self._finished_generation = -1
        for status in self._statuses.values():
            if status["state"] in ("queued", "searching", "resolving"):
                status["state"] = "finished" if status["page"] else "idle"
        self._state = "resolving"
        self._publish()
        # Even an already-resolved selection completes after the caller binds its token.
        QTimer.singleShot(0, self, self._pump)
        return self._generation

    def pause(self):
        if self._state in ("searching", "resolving"):
            # Let the current physical page finish; do not launch any subsequent source/page.
            self._state = "paused"
            if self._filtering:
                self._filter_return_state = "paused"
            self._publish()

    def resume(self):
        if self._state == "paused":
            self._state = "resolving" if self.details_pending else "searching"
            if self._filtering:
                self._filter_return_state = "finished"
            self._publish()
            self._pump()

    def load_more(self):
        if self._state not in ("finished", "paused") or self._truncated or self._filtering or self.details_pending:
            return
        # One pending page per source; never a user-click-sized/unbounded queue.
        queued = {source.id for source, _ in self._pending}
        busy = {worker.source.id for worker in self._workers
                if worker.generation == self._generation and worker.source is not None}
        for source in self._sources:
            status = self._statuses[source.id]
            if source.enabled and status["has_more"] and source.id not in queued | busy and status["count"] < MAX_PER_SOURCE:
                self._pending.append((source, status["page"] + 1))
                status["state"] = "queued"
        if not self._pending:
            return
        self._finished_generation = -1
        if self._state != "paused":
            self._state = "searching"
        self._publish()
        self._pump()

    def _cancel_work(self):
        self._generation += 1
        self._pending.clear()
        self._pending_filter = None
        self._pending_details.clear()
        self._detail_results.clear()
        self._detail_errors.clear()
        self._filtering = False
        for worker in self._workers:
            worker.cancel()
        for status in self._statuses.values():
            if status["state"] in ("queued", "searching", "resolving"):
                status["state"] = "cancelled"

    def cancel(self):
        if self._state == "closed" or self._fault_blocks_work():
            return
        self._cancel_work()
        self._state = "cancelled"
        self._publish()
        self.finished.emit()

    def close(self):
        if self._state == "closed":
            return self._closed_calls_finished()
        # Make close terminal before notifying any direct GUI receiver. A finished
        # receiver may reenter close/start/set_sources while physical calls remain.
        self._state = "closed"
        self._cancel_work()
        # Ownership transfers to qthreads only on final close; never on a restart.
        for worker in tuple(self._workers):
            disconnect_all(worker.done, worker.finished)
            self._closing_workers.append(worker)
            release(worker)
        self._workers.clear()
        self._publish()
        self.finished.emit()
        return self._closed_calls_finished()

    def _closed_calls_finished(self):
        alive = []
        for worker in self._closing_workers:
            entry = getattr(worker, "ownership", {}).get("containment_fault")
            if entry:
                self._latch_containment_fault(entry, worker.source.id if worker.source else None)
            try:
                if not worker.wait(0):
                    alive.append(worker)
            except RuntimeError:  # qthreads already deleted this finished C++ object
                pass
        self._closing_workers = alive
        return not alive and not self._containment_fault

    def shutdown(self, timeout_ms=3000):
        """Stop scheduling and confirm real fetch/regex exit + proxy lease release.

        Unlike close(), this final application-exit hook may wait, within one shared
        budget. False means a physical call is STILL alive: never claim cleanup success.
        Only owned QThreads and their owned fetch Popen handles are touched.
        """
        self.close()
        end = time.monotonic() + max(0, min(int(timeout_ms), 8000)) / 1000.
        for worker in tuple(self._closing_workers):
            try:
                worker.cancel()
                worker.wait(max(0, int((end - time.monotonic()) * 1000)))
            except RuntimeError:
                pass
        return self._closed_calls_finished()

    def _start_detail_worker(self):
        requested_keys, source, old, enrich = self._pending_details.popleft()
        generation, raw = self._generation, self._raw
        keyword, options, previous_hits = self._keyword, self._options, self._hits
        fetcher, provider, deadline = self._fetcher, self._proxy_provider, self._detail_deadline
        ownership = {}

        def detail_work(stop):
            try:
                if not old.detail_url:
                    raise ResourceFetchError("该资源没有详情URL")
                if time.monotonic() >= deadline:
                    raise ResourceFetchError("详情请求超过总时限")
                response = _request_source(source, old.detail_url, fetcher, provider, stop, deadline)
                _check_parse_budget(stop, deadline)
                parsed = parse_detail(source, response.text, url=response.url, stop=stop, deadline=deadline)
                _check_parse_budget(stop, deadline)
                if not isinstance(parsed, (tuple, list)) or len(parsed) > MAX_PER_SOURCE:
                    raise ResourceFetchError("详情解析器返回无效结果或超过上限")
                if any(not isinstance(hit, ResourceHit) for hit in parsed):
                    raise ResourceFetchError("详情解析器没有返回ResourceHit")
                valid = tuple(hit for hit in parsed if hit.downloadable)
                if enrich:
                    from ..core.torrent_meta import merge_magnet_endpoints, parse_magnet

                    original = parse_magnet(old.magnet)
                    claims = original.btih, original.btmh
                    matching = []
                    for hit in valid:
                        _check_parse_budget(stop, deadline)
                        found = parse_magnet(hit.magnet)
                        if (found.btih, found.btmh) == claims:
                            matching.append(hit)
                    if not matching:
                        raise ResourceFetchError("详情未提供与原磁力完整哈希一致的连接信息；原磁力保留")
                    replacement = []
                    for row in raw:
                        _check_parse_budget(stop, deadline)
                        existing = parse_magnet(row.magnet) if row.downloadable else None
                        if existing is not None and (existing.btih, existing.btmh) == claims:
                            magnet = row.magnet
                            for hit in matching:
                                _check_parse_budget(stop, deadline)
                                magnet = merge_magnet_endpoints(magnet, hit.magnet, max_length=MAX_DOWNLOAD_MAGNET)
                            row = replace(row, magnet=magnet)
                        replacement.append(row)
                    replacement = tuple(replacement)
                    enriched = None
                    for row in replacement:
                        _check_parse_budget(stop, deadline)
                        if row.source_id == old.source_id and row.key == old.key and row.detail_url == old.detail_url:
                            found = parse_magnet(row.magnet)
                            if (found.btih, found.btmh) == claims:
                                enriched = row
                                break
                    if enriched is None:
                        raise ResourceFetchError("详情对应的原始磁力已过期；原磁力保留")
                    _check_parse_budget(stop, deadline)
                    calculated, filter_error = previous_hits, ""
                    try:
                        calculated = _filtered_snapshot(replacement, keyword, options, stop)
                    except Exception as exc:
                        filter_error = _filter_failure(exc)
                    return generation, requested_keys, source.id, replacement, (enriched,), calculated, "", filter_error
                # Parent/list metadata describes one selected row, not every distinct
                # torrent linked from a multi-magnet detail page. Only a unique BT
                # identity may inherit it; unknown per-candidate facts stay unknown.
                unique_identity = len({hit.key for hit in valid}) == 1
                candidates = []
                for hit in valid:
                    aliases = tuple(dict.fromkeys((*old.origin_keys, old.key, *hit.origin_keys)))
                    if len(aliases) > 256:
                        raise ResourceFetchError("详情选择别名超过上限")
                    candidates.append(replace(hit, source_id=source.id,
                        source_name=hit.source_name or old.source_name or source.name,
                        title=hit.title or old.title, detail_url=response.url,
                        size_bytes=hit.size_bytes if hit.size_bytes is not None else (old.size_bytes if unique_identity else None),
                        raw_size=hit.raw_size or (old.raw_size if unique_identity else ""),
                        date_text=hit.date_text or (old.date_text if unique_identity else ""),
                        origin_keys=aliases))
                if not candidates:
                    raise ResourceFetchError("详情未找到有效磁力；可能需要浏览器验证或规则已变化")
                if stop():
                    raise ResourceCancelled("详情解析已取消")
                if time.monotonic() >= deadline:
                    raise ResourceFetchError("详情请求超过总时限")
                replacement, inserted = [], False
                for row in raw:
                    if row.key == old.key:
                        if not inserted:
                            replacement.extend(candidates)
                            inserted = True
                    else:
                        replacement.append(row)
                if not inserted:
                    raise ResourceFetchError("详情对应的原始结果已过期")
                if len(replacement) > MAX_RESULTS or sum(row.source_id == source.id for row in replacement) > MAX_PER_SOURCE:
                    raise ResourceFetchError("详情包含的全部候选超过结果上限；未静默截取")
                replacement = tuple(replacement)
                calculated, filter_error = previous_hits, ""
                try:
                    calculated = _filtered_snapshot(replacement, keyword, options, stop)
                except Exception as exc:
                    filter_error = _filter_failure(exc)
                return generation, requested_keys, source.id, replacement, tuple(candidates), calculated, "", filter_error
            except ResourceFetchError as exc:
                _retain_cleanup_fault(ownership, exc)
                error = str(exc)[:300]
            except ImportError:
                error = "资源库详情解析依赖未就绪"
            except Exception:
                error = "资源库详情代理或解析失败（未直连回退）"
            return generation, requested_keys, source.id, None, (), previous_hits, error, ""

        worker = FnWorker(detail_work, abandon=False)
        worker.ownership = ownership
        worker.kind, worker.source, worker.generation = "detail", source, generation
        worker.detail_keys = requested_keys
        self._workers[worker] = 0
        self._statuses[source.id]["state"] = "resolving"
        worker.done.connect(self._on_result)
        worker.finished.connect(self._on_finished)
        worker.start()

    def _pump(self):
        if self._fault_blocks_work() or self._state not in ("searching", "paused", "resolving"):
            return
        if any(worker.generation != self._generation for worker in self._workers):
            # A logical restart/cancel never frees a physical slot: the old generation's calls
            # must actually retire before the latest generation may launch (capacity stays reserved).
            return
        if self._pending_filter is not None and len(self._workers) < MAX_CONCURRENT:
            generation, raw, keyword, options = self._pending_filter
            self._pending_filter = None

            def refilter_work(stop, generation=generation, raw=raw, keyword=keyword, options=options):
                try:
                    return generation, _filtered_snapshot(raw, keyword, options, stop), "", len(raw)
                except Exception as exc:
                    return generation, None, _filter_failure(exc), len(raw)

            worker = FnWorker(refilter_work, abandon=False)
            worker.kind, worker.source, worker.generation = "filter", None, generation
            self._workers[worker] = 0
            worker.done.connect(self._on_result)
            worker.finished.connect(self._on_finished)
            worker.start()
        if self._state == "paused":
            self._maybe_finished()
            self._publish()
            return
        # Detail results replace whole raw rows: one detail call at a time keeps every replacement
        # based on the latest raw. Page fetch+parse below still runs up to MAX_CONCURRENT in parallel.
        if (self._pending_details and len(self._workers) < MAX_CONCURRENT
                and not any(worker.kind == "detail" for worker in self._workers)):
            self._start_detail_worker()
        # Probe, then fan out: the first page of a generation runs alone; only after its result was
        # applied may the remaining sources launch in parallel. A fault on the probe therefore stops
        # before a second fetch, and pause() before the probe keeps its "no subsequent source" contract.
        launched = 0
        while self._pending and len(self._workers) < MAX_CONCURRENT and not self._truncated and not self._filtering:
            if launched and self._probed_generation != self._generation:
                break
            source, page = self._pending.popleft()
            generation, keyword = self._generation, self._keyword
            fetcher, provider = self._fetcher, self._proxy_provider
            raw_snapshot, options = self._raw, self._options
            previous_hits = self._hits
            source_count = self._statuses[source.id]["count"]
            ownership = {}

            def work(stop, source=source, page=page, generation=generation, keyword=keyword,
                     fetcher=fetcher, provider=provider, raw_snapshot=raw_snapshot, options=options,
                     previous_hits=previous_hits, source_count=source_count, ownership=ownership):
                accepted, calculated, truncated = (), previous_hits, False
                filter_error = ""
                try:
                    if stop():
                        raise ResourceCancelled("搜索请求已取消")
                    deadline = time.monotonic() + TOTAL_TIMEOUT
                    url = build_search_url(source, keyword, page)
                    response = _request_source(source, url, fetcher, provider, stop, deadline)
                    _check_parse_budget(stop, deadline)
                    result = parse_page(source, response.text, page=page, url=response.url, stop=stop, deadline=deadline)
                    _check_parse_budget(stop, deadline)
                    if not isinstance(result, SearchPage) or result.source_id != source.id or result.page != page:
                        raise ResourceFetchError("资源库解析器返回无效SearchPage")
                    # Parser contract is bounded, but defend the handoff as well.
                    result = replace(result, hits=tuple(result.hits[:MAX_PER_SOURCE]))
                    if not result.error:
                        remaining = min(MAX_PER_SOURCE - source_count, options.max_results - len(raw_snapshot))
                        accepted = result.hits[:max(0, remaining)]
                        truncated = len(accepted) < len(result.hits) or len(raw_snapshot) + len(accepted) >= options.max_results
                        combined = raw_snapshot + tuple(accepted)
                        try:
                            calculated = _filtered_snapshot(combined, keyword, options, stop)
                        except Exception as exc:
                            # A bad/slow regex must not throw away already fetched raw metadata.
                            # It can be fixed through refilter without another HTTP request.
                            filter_error = _filter_failure(exc)
                except ResourceFetchError as exc:
                    _retain_cleanup_fault(ownership, exc)
                    result = SearchPage(source.id, page=page, error=str(exc)[:300])
                except ImportError:
                    result = SearchPage(source.id, page=page, error="资源库规则/解析/结果依赖未就绪")
                except Exception as exc:
                    if type(exc).__name__ in ("ResourceRegexError", "ResourceRegexCancelled", "ResourceRegexTimeout"):
                        result = SearchPage(source.id, page=page, error=("正则筛选失败：" + str(exc))[:300])
                    else:
                        result = SearchPage(source.id, page=page, error="资源库代理、规则或解析失败（未直连回退）")
                if result.error:
                    accepted, calculated, truncated = (), previous_hits, False
                return (generation, source.id, result, tuple(accepted), calculated, truncated, filter_error,
                        len(raw_snapshot))

            worker = FnWorker(work, abandon=False)  # no daemon-call abandonment / early slot release
            worker.ownership = ownership
            worker.kind, worker.source, worker.generation = "page", source, generation
            self._workers[worker] = page
            self._statuses[source.id]["state"] = "searching"
            worker.done.connect(self._on_result)
            worker.finished.connect(self._on_finished)
            worker.start()
            launched += 1
        self._maybe_finished()
        self._publish()

    @Slot(object, object)
    def _on_result(self, envelope, error):
        worker = self.sender()
        if worker not in self._workers:
            return
        entry = getattr(worker, "ownership", {}).get("containment_fault")
        if entry:
            self._latch_containment_fault(entry, worker.source.id if worker.source else None)
            return
        if self._state in ("closed", "cancelled", "fault"):
            return
        if worker.kind == "detail":
            if error or envelope is None:
                envelope = (worker.generation, worker.detail_keys, worker.source.id, None, (), self._hits,
                            "资源库详情后台任务失败", "")
            generation, keys, source_id, raw, candidates, calculated, detail_error, filter_error = envelope
            if generation != self._generation:
                return
            status = self._statuses[source_id]
            if detail_error:
                for key in keys:
                    self._detail_errors[key] = detail_error
                status.update(state="error", error=detail_error)
            else:
                self._raw, self._hits = raw, calculated
                for key in keys:
                    self._detail_results[key] = candidates
                status.update(state="finished", count=sum(hit.source_id == source_id for hit in raw), error="")
                if filter_error:
                    self._filter_error = filter_error
            self._publish()
            return
        if worker.kind == "filter":
            if error or envelope is None:
                envelope = (worker.generation, None, "结果合并/筛选后台任务失败", len(self._raw))
            generation, calculated, filter_error, base_len = envelope
            if generation != self._generation:
                return
            if filter_error:
                self._filter_error = filter_error
            elif len(self._raw) != base_len:
                # More pages merged while this filter ran: recompute from the latest raw
                # (coalesced to one pending filter; the last good hits stay visible meanwhile).
                self._pending_filter = (self._generation, self._raw, self._keyword, self._options)
            else:
                self._hits = calculated
            self._publish()
            return
        if error or envelope is None:
            envelope = (worker.generation, worker.source.id,
                        SearchPage(worker.source.id, page=self._workers[worker], error="资源库后台任务失败"),
                        (), self._hits, False, "", len(self._raw))
        generation, source_id, page, accepted, calculated, truncated, filter_error, base_len = envelope
        if generation != self._generation:
            return
        self._probed_generation = generation  # this generation's first applied page unlocks the fan-out
        status = self._statuses[source_id]
        status.update(state="error" if page.error else "finished", page=page.page,
                      error=page.error, has_more=page.has_more and not page.error)
        # Concurrent pages may have merged since this worker's snapshot: re-trim against the
        # authoritative raw and judge truncation by the total, never by the stale snapshot alone.
        fresh = len(self._raw) == base_len
        room = max(0, self._options.max_results - len(self._raw))
        accepted = tuple(accepted[:room])
        truncated = bool(truncated) or len(self._raw) + len(accepted) >= self._options.max_results
        status["count"] += len(accepted)
        if truncated:
            self._truncated = True
            self._pending.clear()
        if status["count"] >= MAX_PER_SOURCE:
            status["has_more"] = False
        self._raw += accepted
        if fresh:
            self._hits = calculated
        elif accepted:
            # The worker's filtered view misses the concurrently merged pages: keep the last good
            # hits and repair through one coalesced background filter over the complete raw.
            self._pending_filter = (self._generation, self._raw, self._keyword, self._options)
        if filter_error:
            self._filter_error = filter_error
        self._publish()
        if generation == self._generation and self._state not in ("closed", "cancelled"):
            self.page_ready.emit(page)  # direct changed receivers may already have restarted/closed

    @Slot()
    def _on_finished(self):
        self._retire(self.sender())

    def _retire(self, worker):
        if worker not in self._workers:
            return
        if not worker.wait(0):
            QTimer.singleShot(10, self, lambda: self._retire(worker))
            return
        entry = getattr(worker, "ownership", {}).get("containment_fault")
        if entry:
            self._latch_containment_fault(entry, worker.source.id if worker.source else None)
            return  # capacity is reserved; a finished QThread is not proof of child cleanup
        self._workers.pop(worker)
        disconnect_all(worker.done, worker.finished)
        release(worker)
        self._pump()

    def _maybe_finished(self):
        if self._state not in ("searching", "paused", "resolving") or self._pending or self._pending_filter is not None or self._pending_details or self._workers:
            return
        if self._filtering:
            self._filtering = False
            self._state = "paused" if self._state == "paused" else self._filter_return_state
        elif self._state == "paused":
            return
        else:
            self._state = "finished"
        if self._finished_generation != self._generation:
            self._finished_generation = self._generation
            self.finished.emit()


__all__ = ["ResourceSearchController"]
