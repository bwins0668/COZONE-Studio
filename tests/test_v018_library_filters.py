"""Real temporary indexes and Qt queries for the v0.18 library filters. No accounts or network."""
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QImage

from cozone.core.library import Library, author_label, site_domain
from cozone.gui import library_dialog as LD
from cozone.gui import thumbs
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def isolated_library_state(fresh_appdata):
    """Remembered author choices belong to this test's temporary application profile."""


@pytest.fixture
def indexed(og_tmp):
    root = og_tmp / 'downloads'
    for folder, work in [('sites/a.example/alice', 'A'), ('sites/a.example/alice', 'B'),
                         ('sites/b.example/alice', 'C'), ('sites/a.example/Malice', 'D'),
                         ('instagram/alice', 'E'), ('x/bob', 'F')]:
        p = root / folder / f'20260101_{work}_1.jpg'
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b'fixture image')
    lib = Library(og_tmp / 'library.db')
    lib.scan(root)
    yield lib, root
    lib.close()


def test_site_filter_reads_existing_paths_without_rewriting_metadata(indexed):
    lib, root = indexed
    before = {r['work_id']: r['id'] for r in lib.search()}
    lib.set_favorite(before['A'])
    lib.add_tags(before['A'], ['保留'])
    assert {r['work_id'] for r in lib.search(platform='sites:a.example')} == {'A', 'B', 'D'}
    assert lib.count(platform='sites:b.example') == 1
    assert lib.authors('sites:b.example') == ['alice']
    assert lib.has_author('alice', 'sites:b.example')
    assert not lib.has_author('Malice', 'sites:b.example')
    assert lib.item_ids('sites:b.example') == [before['C']]
    assert lib.usage('author', 'sites:b.example')[0]['posts'] == 1
    lib.scan(root)
    assert {r['work_id']: r['id'] for r in lib.search()} == before
    row = lib.search(platform='sites:a.example', favorite=True, tag='保留')[0]
    assert row['author'] == 'alice' and row['id'] == before['A']
    assert author_label(row) == 'alice（a.example）'
    assert site_domain(r'C:\downloads\sites\b.example\alice') == 'b.example'


def test_counted_platform_and_qualified_author_options(indexed):
    lib, _root = indexed
    assert lib.platform_options() == [('instagram', 1), ('x', 1), ('sites', 4),
                                      ('sites:a.example', 3), ('sites:b.example', 1)]
    opts = lib.author_options('sites')
    assert opts[0] == {'key': 'a.example\x1falice', 'label': 'alice（a.example）', 'count': 2}
    assert {r['work_id'] for r in lib.search(author='b.example\x1falice')} == {'C'}
    assert lib.count(author='b.example\x1falice') == 1
    assert lib.has_author('b.example\x1falice')
    assert {r['work_id'] for r in lib.search(author='ALI', author_contains=True)} == {'A', 'B', 'C', 'D', 'E'}
    assert lib.count(platform='sites:a.example', author='ALI', author_contains=True) == 3
    assert lib.count(author='%', author_contains=True) == 0  # literal substring, not a SQL wildcard


def test_gui_site_selection_and_typed_author_are_real_filters(indexed):
    lib, root = indexed
    dlg = LD.LibraryDialog(lib, lambda: str(root))
    try:
        assert dlg.wait_idle(10)
        assert [dlg.platform.itemData(i) for i in range(1, dlg.platform.count())] == [
            'instagram', 'x', 'sites', 'sites:a.example', 'sites:b.example']
        assert dlg.platform.itemText(4) == '  a.example（3）'
        dlg.platform.setCurrentIndex(dlg.platform.findData('sites:b.example'))
        dlg.refresh()
        assert dlg.wait_idle(10) and [r['work_id'] for r in dlg.rows] == ['C']
        assert dlg.table.model().index(0, LD.COL_AUTHOR).data() == 'alice（b.example）'
        assert dlg.grid.model().index(0).data() == 'alice（b.example）'
        dlg.platform.setCurrentIndex(0)
        dlg.author.setEditText('ALI')
        dlg.refresh()
        assert dlg.wait_idle(10) and len(dlg.rows) == 5
        assert dlg.query()['author_contains']
        assert dlg.author.completer().filterMode() == Qt.MatchContains
        dlg.author.setCurrentIndex(dlg.author.findData('a.example\x1falice'))
        dlg.refresh()
        assert dlg.wait_idle(10) and {r['work_id'] for r in dlg.rows} == {'A', 'B'}
    finally:
        dlg.shutdown()


@pytest.mark.parametrize('partial', [False, True])
def test_author_memory_roundtrip(indexed, fresh_appdata, partial):
    lib, root = indexed
    dlg = LD.LibraryDialog(lib, lambda: str(root))
    assert dlg.wait_idle(10)
    if partial:
        dlg.author.setEditText('ALI')
    else:
        dlg.author.setCurrentIndex(dlg.author.findData('b.example\x1falice'))
    dlg.shutdown()
    restored = LD.LibraryDialog(lib, lambda: str(root))
    try:
        assert restored.wait_idle(10)
        assert len(restored.rows) == (5 if partial else 1)
        assert restored.query()['author'] == ('ALI' if partial else 'b.example\x1falice')
        assert restored.query().get('author_contains', False) == partial
    finally:
        restored.shutdown()


def test_thumbnail_keeps_physical_pixels_at_150_percent(monkeypatch):
    class Loader(QObject):
        ready = Signal(str, object)

    monkeypatch.setattr(LD.QGuiApplication, 'primaryScreen', lambda: SimpleNamespace(devicePixelRatio=lambda: 1.5))
    loader = Loader()
    model = LD._GridModel(loader)
    img = QImage(900, 600, QImage.Format_RGB32)
    img.fill(Qt.red)
    loader.ready.emit('fixture', img)
    pix = model._pix['fixture']
    assert pix.devicePixelRatio() == 1.5
    assert pix.width() == int(LD.TILE * 1.5)
    assert pix.deviceIndependentSize().width() == LD.TILE


def test_old_thumbnail_cache_is_upgraded_once_for_hidpi(og_tmp):
    src = og_tmp / 'large.png'
    img = QImage(900, 600, QImage.Format_RGB32)
    img.fill(Qt.blue)
    assert img.save(str(src))
    old = thumbs.make_thumbnail(src)
    assert old.width() == 192
    upgraded = thumbs.get_thumbnail(src, long_side=240)
    assert upgraded.width() == 240
    cache = thumbs.cache_path(src)
    stamp = cache.stat().st_mtime_ns
    assert thumbs.get_thumbnail(src, long_side=240).width() == 240
    assert thumbs.get_thumbnail(src).width() == 240
    assert cache.stat().st_mtime_ns == stamp
    # Small source images still remember the requested resolution and never regenerate on every paint.
    small = og_tmp / 'small.png'
    assert img.scaled(60, 40).save(str(small))
    assert thumbs.get_thumbnail(small, long_side=240).width() == 60
    cache = thumbs.cache_path(small)
    stamp = cache.stat().st_mtime_ns
    assert thumbs.get_thumbnail(small, long_side=240).width() == 60
    assert cache.stat().st_mtime_ns == stamp


def test_library_requests_physical_thumbnail_size_at_150_percent(indexed, monkeypatch):
    lib, root = indexed
    monkeypatch.setattr(LD.QGuiApplication, 'primaryScreen', lambda: SimpleNamespace(devicePixelRatio=lambda: 1.5))
    dlg = LD.LibraryDialog(lib, lambda: str(root))
    try:
        assert dlg.wait_idle(10)
        assert dlg.loader.long_side == int(LD.TILE * 1.5) == 240
    finally:
        dlg.shutdown()
