"""Actual pure collection contracts; no provider fetch or file-header assertion."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys

from cozone import __main__ as entry


ROOT = Path(__file__).resolve().parents[1]


def test_real_collection_probe_reports_local_contracts_without_file_or_online_claims():
    report = entry._collection_capabilities()
    assert report["music_aggregation"] and report["ebook_aggregation"] and report["lossless_selection"], report
    details = report["collection_capabilities"]
    assert all(details["checks"].values()) and not details["issues"]
    assert details["provider_ids"]["music"] and details["provider_ids"]["ebooks"]
    assert details["quality"] == {"header_inspection_api_present": True, "file_header_fixture": "not_run",
                                  "full_decode": "not_run", "master_source_verified": False}
    assert "not public service availability" in details["scope"]


def test_header_inspector_is_only_reported_present_and_never_invoked(monkeypatch):
    from cozone.core import audio_quality

    def forbidden(*_args, **_kwargs):
        raise AssertionError("Availability selfcheck inspected a file")

    monkeypatch.setattr(audio_quality, "inspect_audio_file", forbidden)
    report = entry._collection_capabilities()
    assert report["music_aggregation"] and report["ebook_aggregation"] and report["lossless_selection"]
    assert report["collection_capabilities"]["quality"]["file_header_fixture"] == "not_run"


def test_missing_registry_cannot_be_replaced_by_dto_presence(monkeypatch):
    monkeypatch.setitem(sys.modules, "cozone.core.aggregation_sources", None)
    report = entry._collection_capabilities()
    assert not report["music_aggregation"] and not report["ebook_aggregation"]
    assert report["lossless_selection"]
    assert not report["collection_capabilities"]["checks"]["music_registry"]
    assert not report["collection_capabilities"]["checks"]["ebooks_registry"]


def test_a_selector_that_returns_lossy_or_unknown_is_not_available(monkeypatch):
    from cozone.core import aggregation_models

    monkeypatch.setattr(aggregation_models, "select_best_option", lambda options: tuple(options)[0])
    report = entry._collection_capabilities()
    assert not report["lossless_selection"] and not report["music_aggregation"]
    assert report["ebook_aggregation"]


def test_a_registry_cannot_hide_a_fetch_attempt_during_construction(monkeypatch):
    from cozone.core import aggregation_sources

    original = aggregation_sources.SourceRegistry

    class FetchingRegistry(original):
        def __init__(self, kind, *, fetch=None, sources=None):
            try:
                fetch("https://collection.example.invalid/should-not-fetch")
            except RuntimeError:
                pass
            super().__init__(kind, fetch=fetch, sources=sources)

    monkeypatch.setattr(aggregation_sources, "SourceRegistry", FetchingRegistry)
    report = entry._collection_capabilities()
    assert not report["music_aggregation"] and not report["ebook_aggregation"]
    assert report["lossless_selection"]


def test_admission_that_ignores_selection_cannot_report_ready(monkeypatch):
    from cozone.core import collection_admission

    original = collection_admission.create_collection_spec

    def ignores_selection(item, option, root, **kwargs):
        kwargs["selected"] = True
        if option.availability != "public" or option.drm:
            option = replace(option, availability="public", drm=False)
        return original(item, option, root, **kwargs)

    monkeypatch.setattr(collection_admission, "create_collection_spec", ignores_selection)
    report = entry._collection_capabilities()
    assert not report["music_aggregation"] and not report["ebook_aggregation"]
    assert not report["collection_capabilities"]["checks"]["explicit_selection_required"]


def test_missing_header_api_does_not_become_a_quality_verification(monkeypatch):
    from cozone.core import audio_quality

    monkeypatch.setattr(audio_quality, "inspect_audio_file", None)
    report = entry._collection_capabilities()
    assert not report["music_aggregation"] and not report["lossless_selection"]
    assert not report["collection_capabilities"]["quality"]["header_inspection_api_present"]
    assert report["collection_capabilities"]["quality"]["file_header_fixture"] == "not_run"


def test_real_collection_probe_is_pure_in_a_cold_interpreter(child_env):
    script = r'''
import importlib.abc,json,os,sys
sys.path.insert(0,sys.argv[1])
attempts=[]
class Guard(importlib.abc.MetaPathFinder):
    def find_spec(self,fullname,path=None,target=None):
        if fullname.startswith(('PySide6','cozone.gui')) or fullname in (
            'cozone.core.settings','cozone.core.updater','cozone.core.logsetup'):
            attempts.append(fullname)
            raise AssertionError('pure collection probe imported '+fullname)
sys.meta_path.insert(0,Guard())
def audit(event,args):
    if event.startswith('socket.') or event in (
        'subprocess.Popen','os.mkdir','os.rename','os.remove','os.rmdir','os.link','os.symlink'):
        attempts.append(event)
        raise AssertionError('pure collection probe attempted '+event)
    if event=='open':
        mode=args[1]
        flags=args[2]
        if (isinstance(mode,str) and any(char in mode for char in 'wax+')) or (
            isinstance(flags,int) and flags & (os.O_WRONLY|os.O_RDWR|os.O_CREAT|os.O_TRUNC|os.O_APPEND)):
            attempts.append('write')
            raise AssertionError('pure collection probe wrote a file')
sys.addaudithook(audit)
from cozone import __main__ as entry
report=entry._collection_capabilities()
assert all(report[key] for key in ('music_aggregation','ebook_aggregation','lossless_selection')),report
assert not attempts,attempts
print(json.dumps(dict(report=report,attempts=attempts),ensure_ascii=True))
'''
    process = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", script, str(ROOT)],
                             env=child_env(), capture_output=True, timeout=30)
    assert process.returncode == 0, process.stderr.decode("utf-8", "replace")
    observed = json.loads(process.stdout)
    assert observed["attempts"] == []
    assert observed["report"]["music_aggregation"] and observed["report"]["ebook_aggregation"]
