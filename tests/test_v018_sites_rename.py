from __future__ import annotations

from cozone.core import relocate
from cozone.core.library import Library


def test_renaming_a_sites_author_keeps_files_and_library_metadata(og_tmp):
    root = og_tmp / "dl"
    old = root / "sites" / "example.test" / "alice"
    old.mkdir(parents=True)
    media = old / "20240101_Post_1.jpg"
    media.write_bytes(b"fixture")
    lib = Library(og_tmp / "lib.db")
    try:
        lib.scan(root)
        row = lib.search(limit=10)[0]
        lib.set_favorite([row["id"]], True)
        lib.add_tags([row["id"]], "保留标签")
        new = old.with_name("我的作者")
        ok, msg = relocate.rename_folder(lib, old, new, running=lambda: [], root=root)
        assert ok, msg
        assert (new / media.name).exists() and not old.exists()
        after = lib.search(limit=10)[0]
        assert after["favorite"] and lib.tags_of(after["id"]) == ["保留标签"]
        assert lib.paths_under(str(new)) and not lib.paths_under(str(old))
    finally:
        lib.close()


def test_domain_and_platform_folders_stay_protected_and_busy_author_waits(og_tmp):
    root = og_tmp / "dl"
    author = root / "sites" / "example.test" / "alice"
    author.mkdir(parents=True)
    assert not relocate.rename_folder(None, author.parent, root / "sites" / "other.test", root=root)[0]
    assert not relocate.rename_folder(None, author, author.with_name("bob"), root=root,
                                     running=lambda: [("sites", str(author))])[0]
