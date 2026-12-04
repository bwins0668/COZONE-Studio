"""The resource table presents searchable links, without task admission state."""
from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import QPersistentModelIndex, Qt

from cozone.core.resource_models import ResourceHit, SearchOptions
from cozone.gui import resource_search_model as M


def hit(digit, title, *, size=None, source="first", aliases=()):
    return ResourceHit(source, title, "magnet:?xt=urn:btih:" + digit * 40,
                       size_bytes=size, source_name=source, origin_keys=aliases)


def test_table_has_only_search_columns_and_no_admission_api():
    model = M.ResourceSearchModel()
    model.set_hits((hit("a", "Owned resource", size=1024),))
    assert model.columnCount() == 5
    assert tuple(model.headerData(i, Qt.Horizontal) for i in range(5)) == (
        "标题", "大小", "日期", "来源", "磁链信息")
    assert model.data(model.index(0, 4)) == "已识别磁链"
    tooltip = model.data(model.index(0, 4), Qt.ToolTipRole)
    assert "哈希不代表资源在线可用" in tooltip
    assert all(word not in tooltip for word in ("回执", "入队", "限速"))
    assert not any(hasattr(model, name) for name in ("mark_requested", "set_admissions"))
    assert not hasattr(M, "ADMISSION_LABELS")


def test_same_identity_keeps_sources_and_logical_selection_aliases():
    first = hit("a", "Owned resource", source="First source", aliases=("logical:first",))
    second = replace(first, source_id="second", source_name="Second source",
                     magnet=first.magnet + "&tr=https%3A%2F%2Ftracker.example%2Fa",
                     origin_keys=("logical:second",))
    model = M.ResourceSearchModel()
    model.set_hits((first, second))
    assert model.rowCount() == 1
    assert model.data(model.index(0, 3)) == "First source、Second source"
    assert "&tr=" in model.hit_at(0).magnet
    assert model.row_for_key(first.key) == 0
    assert model.row_for_key("logical:first") == model.row_for_key("logical:second") == 0


def test_sort_preserves_canonical_persistent_selection():
    alpha = hit("a", "Alpha", size=30)
    beta = hit("b", "Beta", size=10)
    model = M.ResourceSearchModel()
    model.set_hits((alpha, beta))
    selected = QPersistentModelIndex(model.index(0, 0))
    model.set_filter(options=SearchOptions(sort_by="size"))
    assert [row.title for row in model.hits] == ["Beta", "Alpha"]
    assert selected.isValid() and selected.row() == 1
    assert selected.data(M.KEY_ROLE) == alpha.key
    assert model.row_for_key(alpha.key) == 1


def test_link_filter_favorites_and_unknown_sizes_remain_search_only():
    linked = hit("a", "Matching linked", size=20)
    detail = ResourceHit("detail", "Matching detail", detail_url="https://source.example/item/1")
    unknown = hit("b", "Other item", size=None)
    model = M.ResourceSearchModel()
    model.set_hits((linked, detail, unknown))
    model.set_filter("Matching")
    assert tuple(row.key for row in model.hits) == (linked.key, detail.key)
    assert model.data(model.index(1, 4)) == "可读取来源详情"
    model.set_filter(valid_only=True)
    assert tuple(row.key for row in model.hits) == (linked.key, unknown.key)
    model.set_favorites((unknown.key,))
    model.set_filter(favorite_only=True)
    assert tuple(row.key for row in model.hits) == (unknown.key,)
    assert model.data(model.index(0, 1)) == "未知"
    assert tuple(row.key for row in model.loaded_hits) == (linked.key, detail.key, unknown.key)


def test_ambiguous_detail_alias_never_selects_an_arbitrary_resource():
    model = M.ResourceSearchModel()
    model.set_hits((hit("a", "First", aliases=("detail:old",)),
                    hit("b", "Second", aliases=("detail:old",))))
    assert model.rows_for_key("detail:old") == (0, 1)
    assert model.row_for_key("detail:old") == -1
