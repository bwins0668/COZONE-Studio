# v0.26.2 test collection and replacement coverage

The user removed built-in BT downloading and native torrent metadata actions.
The 18 exact modules in `retired-bt-manifest.json` test that removed feature or
its dedicated native swarm, storage, queue and UI fixtures. `collect_ignore`
excludes these files before import. They are deliberately retired, not skipped
at setup and not counted as passing. Their source, baseline hashes and test
names remain in Git and in the manifest. The 132 count is static definitions;
it is not a parameterized runtime case count.

There is no `-k not bt`, wildcard module exclusion, or environment switch that
re-enables BT for old tests. A `magnet:` string, pure hash parser or old history
DTO does not itself make a test obsolete. Pure router, parser, endpoint merge,
resource store, copy/export, HTTP details, generic web and media budget tests
remain relevant.

| Removed success contract | Replacement contract |
| --- | --- |
| Native transfer, metadata-only export, resume and task admission | `test_v0262_bt_retired.py`: explicit unsupported admission/restore/retry/worker/direct entrypoints before native imports, storage or spawn; ordinary web remains functional. |
| BT probe and packaged native wheel | `test_v0262_no_bt_packaging.py` and migrated selfcheck/native/frozen tests: no native BT payload modules, deliberate false BT capability, normal JS/video/browser support. |
| Search-result download, rate chooser and queue receipt | `test_v0262_search_only_workflow.py`: actual loopback search, same-origin source details, explicit selection, clipboard, redacted export, persistent favorites and reopen; no scheduler/native BT/task worker. |
| BT metadata conversion action | Search widget/control inventory asserts no conversion/native metadata/download signals or controls. Pure QR link sharing is retained. |
| Old workflow's pure parser process witness | `test_v026_owned_parse_guard.py` now reads the actual `observed_popen` guard from the new search-only workflow; all prior argv/environment/suspended-stdio assertions remain. |

`test_v026_resource_ui.py` is mixed and is **not** ignored. Its four original
theme/scale cases, 60-second child budget, automatic-GC regression,
DeferredDelete pumping, earliest faulthandler/PID/phase evidence, and non-BT
catalog, regex, selection, browser capability, owner and cancellation coverage
remain active. Deleted download/metadata behavior is migrated to explicit
search/no-admission assertions. The detailed assertion replacement map is
maintained with that migration; the four new real-HTTP workflow cases do not
claim to replace all of the older UI module's assertions.

`test_v0261_resource_enrichment.py` remains a pure HTTP/full-hash-identity test;
only its widget action/pending-state names are migrated. Catalog tests preserve
the exact original 28 DTOs and provenance separately from independently sourced
additional catalogs. Legacy custom, disabled and confirmed-deleted/tombstoned
rules are not lost on reopen.

The old v0.26 collector's no-removal node/phase contract and original 67 setup
skip identities are historical. v0.26.2 collection must record the exact retired
manifest and its actual remaining node/skip inventory. The remaining native
dependency locks are 16; an already installed shared libtorrent wheel is not
uninstalled and must not be imported by the new search/refusal paths.

The new workflow uses isolated synthetic profiles and fake resource HTML only.
Its source GUI parent installs import tripwires before Qt/application imports;
subprocess argv is limited to the real owned pure parser/fetch helpers. The
scope is source resource-widget/controller/transport acceptance, not a frozen
whole-application UI or public-site availability claim.

Two general contracts are explicitly migrated out of the retired modules:

- `test_gui_v014_exit.py::test_no_torrent_no_wait` ->
  `test_v0262_retired_generic_contracts.py::test_ordinary_web_exit_has_no_bt_wait_and_shuts_down`.
- `test_v026_resource_admission.py::test_shared_admission_preserves_explicit_capture_editor_identity` ->
  `test_v0262_retired_generic_contracts.py::test_ordinary_capture_admission_preserves_explicit_editor_identity`.

The new capture case deliberately uses an ordinary X/web task. Its old identity
assertions are retained without restoring resource-result queue admission.

`test_v026_ui_edges.py` also remains in collection. Its three catalog/store
test functions retain their original assertions. Nine resource-download-only
definitions and their old admission fixture import were removed; the exact
partial retirement and replacement map is in `retired-bt-ui-edges.json`.
This adds no whole-module exclusion and avoids importing a retired module
indirectly during default collection.
