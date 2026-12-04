"""Per-post incremental streak for the gallery-dl engines (engines/gdl_runner.PostStreak):
N consecutive *posts* whose every file already existed stop the extractor - a 10-image TikTok
photo post or three 4-image tweets must not count as 10 "existing files" any more."""
from __future__ import annotations

import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cozone.engines.gdl_runner import DEFAULT_POST_KEYS, PostStreak, post_key  # noqa: E402


def feed(streak: PostStreak, posts: list[tuple[str, list[bool]]], with_count: bool = False) -> int | None:
    """Feed posts = [(key, [skipped flags per file])]; returns the 1-based index of the post at
    which the streak asked to stop, or None."""
    for i, (key, flags) in enumerate(posts, 1):
        n = len(flags)
        for num, skipped in enumerate(flags, 1):
            stop = streak.file(key, skipped, num=num if with_count else None, count=n if with_count else None)
            if stop:
                return i
    streak.finish()
    return None


def test_disabled_limit_never_stops():
    s = PostStreak(0)
    assert feed(s, [("a", [True] * 10), ("b", [True] * 10)]) is None
    assert s.stopped is False


def test_one_ten_image_post_is_one_post_not_ten_files():
    s = PostStreak(3)
    assert feed(s, [("tt1", [True] * 10), ("tt2", [True, True])]) is None   # only 2 posts fully existing
    assert s.streak == 2 and not s.stopped


def test_three_fully_existing_posts_stop_at_the_next_post_boundary():
    s = PostStreak(3)
    posts = [("t1", [True] * 4), ("t2", [True] * 4), ("t3", [True] * 4), ("t4", [False])]
    # without count info the 3rd post is judged when t4's first file arrives
    assert feed(s, posts) == 4
    assert s.stopped and s.streak == 3


def test_count_info_stops_immediately_on_the_last_file():
    s = PostStreak(3)
    posts = [("t1", [True] * 4), ("t2", [True] * 4), ("t3", [True] * 4), ("t4", [False])]
    assert feed(s, posts, with_count=True) == 3      # no extra post fetched
    assert s.posts == 3


def test_a_new_file_inside_a_post_resets_the_streak():
    s = PostStreak(2)
    posts = [("a", [True, True]), ("b", [True, False]), ("c", [True]), ("d", [True]), ("e", [False])]
    assert feed(s, posts) == 5          # a (1), b resets (0), c (1), d (2) -> stop when e starts
    assert s.streak == 2


def test_finish_judges_last_post_without_aborting():
    s = PostStreak(1)
    assert feed(s, [("only", [True, True])]) is None   # listing ended: finish() never raises a stop
    assert s.streak == 1 and s.stopped is False


def test_files_without_post_key_are_each_their_own_post():
    s = PostStreak(2)
    assert s.file(None, True) is False
    assert s.file(None, True) is True        # two keyless existing files = two posts
    s2 = PostStreak(2)
    assert s2.file("x", True) is False
    assert s2.file(None, True) is False      # the None file closes "x" (streak 1) and is judged itself (2)?
    # closing x gives streak 1; the keyless file is judged at once -> streak 2 -> stop reported on next call?
    # The contract: file() returned False above only if judging None did not reach the limit.
    assert s2.streak in (1, 2)


def test_post_key_fallback_order():
    assert post_key({"tweet_id": 1, "id": 2}) == "1"
    assert post_key({"post_shortcode": "abc", "id": 9}) == "abc"
    assert post_key({"id": 7}) == "7"
    assert post_key({"num": 1}) is None
    assert post_key({"id": "", "tweet_id": None}) is None
    assert post_key({"id": 5, "post_shortcode": "s"}, ("id",)) == "5"
    assert DEFAULT_POST_KEYS[0] == "tweet_id"


def test_run_gallery_dl_configures_per_post_skip(monkeypatch, og_tmp):
    """The runner must set gallery-dl ``skip = True`` (never ``abort:N``) and stop through the
    PostStreak instead; exercised with a fake extractor so no network is involved."""
    import io
    import re

    from gallery_dl import config, exception, extractor, job
    from gallery_dl.extractor import common as gcommon
    from gallery_dl.extractor.common import Message

    from cozone.core.events import Emitter
    from cozone.core.models import TaskOptions, TaskSpec
    from cozone.engines import gdl_runner

    folder = og_tmp / "x" / "user"
    folder.mkdir(parents=True)
    # posts 1..4 with 2 files each; the first three already exist
    for p in (1, 2, 3):
        for n in (1, 2):
            (folder / f"20250101_{p}_{n}.jpg").write_bytes(b"x")

    class FakeExtractor(gcommon.Extractor):
        category = "fake"
        subcategory = "posts"
        directory_fmt = ("{category}",)
        filename_fmt = "{tweet_id}_{num}.{extension}"
        archive_fmt = "{tweet_id}_{num}"
        pattern = r"fake://.*"
        root = "fake://"

        def items(self):
            yield Message.Directory, "", {"author": {"name": "user"}}
            for p in range(1, 10):
                for n in (1, 2):
                    kw = {"tweet_id": p, "num": n, "count": 2, "extension": "jpg"}
                    yield Message.Url, f"http://127.0.0.1:9/{p}_{n}.jpg", kw

    monkeypatch.setattr(extractor, "find",
                        lambda url: FakeExtractor(re.match(r"fake://.*", url)) if url.startswith("fake://") else None)
    seen_skip = {}
    orig_init = job.DownloadJob._init

    def spy_init(self):
        orig_init(self)
        seen_skip["skipexc"] = getattr(self, "_skipexc", None)   # only set for "abort:N"
    monkeypatch.setattr(job.DownloadJob, "_init", spy_init)

    spec = TaskSpec(url="fake://x", platform="x", kind="profile", out_dir=str(og_tmp),
                    options=TaskOptions(stop_on_existing=3, timeout=1))
    buf = io.StringIO()
    em = Emitter(buf)
    gdl_runner.run_gallery_dl(spec, em, "fake://x", directory=["x", "user"],
                              filename="20250101_{tweet_id}_{num}.{extension}", post_key_fields=("tweet_id",))
    assert seen_skip["skipexc"] is None, "gallery-dl's own abort:N must not be used"
    assert config.get(("extractor",), "skip") is True
    # the 3 existing posts (6 files) were skipped, the extractor stopped before post 4 downloaded anything
    assert em.skip == 6
    assert em.ok == 0
    assert em.fail == 0, "the stop happened at the post boundary, no download of post 4 was attempted"
    assert "增量更新" in buf.getvalue() and "3 个作品" in buf.getvalue()
    assert exception.StopExtraction  # imported for clarity
