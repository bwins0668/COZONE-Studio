"""v0.44 来源存储迁移缺口：退役适配器墓碑、.bak 备份、占用重试与显式修复。"""
from __future__ import annotations

import json

import pytest

from cozone.core import aggregation_sources as S


def _shuge_row():
    return dict(id="shuge", name="书格（公开古籍PDF）", kind="ebooks", provider="shuge",
                enabled=False, deleted=True, builtin=True, status="ready", source_url="",
                homepage="https://shuge.org/", description="旧版内置。", config={}, issue="")


def _write_store(root, rows):
    (root / S.STORE_FILENAME).write_text(
        json.dumps(dict(schema=S.SCHEMA, sources=rows), ensure_ascii=False), encoding="utf-8")


def test_retired_builtin_row_loads_as_inert_tombstone(tmp_path):
    _write_store(tmp_path, [_shuge_row()])
    store = S.SourceStore(tmp_path)
    rows = store.load()
    shuge = next(row for row in rows if row["id"] == "shuge")
    assert shuge["enabled"] is False and shuge["status"] == "needs_config"
    assert "旧版来源适配器已移除" in shuge["issue"]
    assert shuge["config"] == {}


def test_strict_validation_still_rejects_unknown_provider(tmp_path):
    with pytest.raises(S.SourceConfigError):
        S.validate_source(_shuge_row(), kind="ebooks")


def test_save_keeps_previous_good_version_as_bak(tmp_path):
    _write_store(tmp_path, [_shuge_row()])
    store = S.SourceStore(tmp_path)
    rows = store.load()
    store.save(rows)
    bak = tmp_path / (S.STORE_FILENAME + ".bak")
    assert bak.is_file()
    data = json.loads(bak.read_text(encoding="utf-8"))
    assert data["schema"] == S.SCHEMA


def test_repair_sets_aside_damaged_file_and_rebuilds(tmp_path):
    _write_store(tmp_path, [_shuge_row()])
    store = S.SourceStore(tmp_path)
    store.save(store.load())  # create a good .bak
    (tmp_path / S.STORE_FILENAME).write_bytes(b"{damaged")
    with pytest.raises(S.SourceConfigError):
        store.load()
    assert store.repair() is True
    bad = [p.name for p in tmp_path.iterdir() if ".bad" in p.name]
    assert bad, "damaged original must be set aside, never deleted"
    rows = store.load()
    assert any(row["id"] == "shuge" for row in rows)
    assert store.repair() is False  # readable now: nothing to repair


def test_repair_without_backup_rebuilds_builtins(tmp_path):
    (tmp_path / S.STORE_FILENAME).write_bytes(b"\x00\x01")
    store = S.SourceStore(tmp_path)
    assert store.repair() is True
    rows = store.load()
    assert any(row["id"] == "zlibrary" for row in rows)


def test_damaged_file_is_never_overwritten_by_save(tmp_path):
    (tmp_path / S.STORE_FILENAME).write_bytes(b"{damaged")
    store = S.SourceStore(tmp_path)
    with pytest.raises(S.SourceConfigError):
        store.save([])
    assert (tmp_path / S.STORE_FILENAME).read_bytes() == b"{damaged"
