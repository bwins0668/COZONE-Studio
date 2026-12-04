# v0.23 library query preparation

The author has not executed tests or Qt. Root's first real combined red run completed with
9 failures: these two query cases both failed on the old implementation. The revision case
displayed old rows without NEW while seen revision and actual revision were both 4; the
refresh burst constructed 12 query threads. Root recorded the run in event 0107 and committed
the red evidence at `bbb74ab`. The version remains unchanged during implementation.

## Existing source facts

`_QueryThread.run` calls the real `Library.search` before it reads `lib.revision` for the
result. A writer can therefore commit after the rows were read and before the result's
revision is obtained. `_apply_results` assigns that revision to `_seen_rev`, and the
production poll only refreshes when the current revision differs. The first regression
holds the real search immediately after it returns, performs a real `Library.add_file`,
then releases the query and exercises `_poll_changes`. It requires the new committed row
to become visible; it permits either immediate stale-result recovery or the normal poll.

Each current `refresh` constructs and starts another parentless `_QueryThread`. The second
regression blocks the real search entry, issues eleven synchronous refresh requests, then
releases all queries. It requires one actual/created thread while blocked, followed by
exactly the original query and the last requested `omega` query. It does not replace SQL
results, enlarge production deadlines, or infer scheduling from a fixed sleep.

Both tests use a real SQLite Library, real PNGs under their owned temporary directory, an
isolated application profile, the real dialog and real QThreads. Event barriers are bounded.
Fixture teardown first releases every barrier, shuts down the dialog, joins the original
QThreads, drains orphans and deferred deletion, and closes SQLite connections in their
owning threads. No account, remote request, external viewer or download worker is involved.

## Proposed implementation boundary

The dialog remains owned by Root. The independent `gui/library_queries.py` now owns
immutable query requests and the active/pending lifecycle. A request contains a copied query,
sequence/generation identity, limit, optional keyset cursor and the keep-place intent.
There is at most one started worker and one latest pending request. Pending requests do not
construct QThreads. The thread factory is invoked only at admission and resolves the dialog's
`_QueryThread` alias at runtime for compatibility. `_queries` remains the actual active-thread
view; `busy` also includes pending work.

Capture revision before every SQL read. A result must not label older rows with a newer
revision. If revision changes during the round trip, retain the earlier revision or mark the
result stale, and coordinate one latest quiet refresh. Only the current original worker
identity may clear active ownership or admit pending work. Closing revokes pending work,
disconnects/release-reaps the original thread and rejects late callbacks; reopening uses a
new generation. Query errors, start failure, append versus refresh, and selection/grid-place
behavior still need the actual integrated test run; static preparation is not a pass.

G3 preview source versions should be captured off the GUI thread and carried separately as
`res['preview_versions']`, keyed by the exact selected thumbnail source string. G2 treats
the immutable/hashable version value as opaque; G3 defines it and the capture callback.
Neither SQL row dictionaries nor GUI paint/cache-hit code should gain filesystem probes.
Root integrates query scope and preview ownership rather than the helper reading widgets.

## Initial nodes

- `tests/test_v023_library_query.py::test_real_write_after_search_cannot_label_old_rows_with_the_new_revision_or_suppress_poll`
- `tests/test_v023_library_query.py::test_refresh_burst_starts_one_real_query_and_only_the_latest_pending_search`

Root confirmed both initial failures before implementation. No green result or performance
improvement is claimed until Root runs the integrated implementation.

## Root integration contract

Import `QueryRequest`, `QueryCoordinator` and `QueryWorker as _QueryThread`. Keep the dialog's
`_QueryThread` name as the runtime factory hook. Construct one coordinator before the first
refresh, parented to the dialog, with `on_result=self._apply_results` and an `on_change` callback
that sets `self._queries = coordinator.threads`. The factory is a lambda resolving
`_QueryThread(self.lib, request.query, request.seq, limit=request.limit, after=request.after,
keep=request.keep, preview_capture=capture_preview_versions, authors_max=AUTHORS_MAX,
tags_max=TAGS_MAX)` only when the coordinator admits the request.

`refresh` keeps its sequence, limit and keep-place calculation, but submits a `QueryRequest`
instead of constructing a thread. `load_more` submits the page cursor the same way. The `busy`
property delegates to the coordinator so pending work also blocks page fetch. Do not retain a
second `done`/`finished` connection to the old `_apply_results`/`_query_finished` path: the
coordinator is the sole owner and applies a result only for the original active object,
latest request token and current generation.

Replace the query-specific shutdown loop with `coordinator.close()`. It clears pending work,
disconnects its own result callback and hands the original thread to `qthreads.release`.
The public closed view is `_queries=[]`/`busy=False`, preserving the old shutdown oracle.
Internally it retains a retiring physical slot until that exact thread's finished signal.
On show-after-close, call `reopen()` before refresh: new work waits for that retiring thread,
instead of overlapping two physical queries. A deleted parent QObject automatically revokes
the coordinator's Qt receiver connections, while the released thread remains owned until done.

`QueryWorker` captures `rev` before SQL. A changed trailing revision adds `stale=True` and
`observed_rev`, while retaining the conservative starting `rev`. Root may coordinate one
latest quiet refresh after applying that result; the existing poll also remains sound.
All worker paths close their own SQLite connection in finally. G3's
`library_previews.capture_preview_versions` supplies exact source-string keys and frozen
`thumbs.SourceVersion` values; the query helper neither stats from GUI callbacks nor mutates
SQL rows. Root must also guard deferred `_maybe_autofetch` against shutdown/deleted widgets.

The independent edge module covers factory reentry before start, failure before and after a
real QThread starts, a result callback that queues newer work then raises, close/reopen while
an old real search is blocked, and real thread-local SQLite close verified by a Windows file
rename. These new tests are prepared only and have not been executed by the author.

## Organization worker start-fault candidate

The first integrated component run was reported by Root as 69 passed, including the original
two query regressions and the six query edge nodes. This does not cover the separate organize
dialog's start-exception policy. Static review found that its exception branch immediately
clears `_worker`, disconnects callbacks and reports “未能开始”, without determining whether
the actual original QThread had already started or completed a real commit. Default Qt start
behavior causing such a fault was not observed; this is an explicit fault-injection boundary.

`test_v023_library_tools_edges.py` adds three prepared ordinary-oracle cases. Scope capture
must genuinely complete before `OpWorker.start` is wrapped. The wrapper either raises before
the original start, starts the original QThread and waits for its real operation-entry Event,
or waits for its real finished signal plus original-thread join before raising. It does not
pump GUI events while waiting, so an already-committed worker still has queued GUI callbacks.
The latter two cases require ownership/busy to survive until those actual callbacks are
consumed, reject a second apply, and report the real core commit receipt. A separate direct
observer retains the actual worker result; no result or receipt is fabricated. The no-start
control requires no SQL effect and immediate retry availability. Finally always releases the
operation barrier and joins all original workers before disposing the owned temporary dialog.

These three cases have only been written and AST checked by this author. Root owns the
dialog implementation and the real red run; no failure or fix is claimed in this preparation.
