"""v0.11 structure samples (engines/capture.py) and the diagnostics redaction around logins, offline.

Synthetic logged-in answers full of ids, tokens, ``xsec_token``, nicknames, URLs and cookie-like strings go
through ``capture.record``: none of those values may reach the disk, every key the parsers read
(``douyin_engine`` / ``xiaohongshu_parse.posted_page`` / ``me_answer`` / ``profile_from_otherinfo``) must be in
the recorded structure, id-like keys are masked, enum values (code / has_more / type / guest) are kept.  The
diagnostics bundle carries the samples and the 「需要人工验证」 holds, and replaces the account nicknames saved by
the login window (and every 「登录账号：…」) in all text files; ``scrub_text`` does the same for 「复制日志（已脱敏）」.
Every test runs on its own %APPDATA%.
"""
from __future__ import annotations

import json
import zipfile

import pytest

from cozone.core import cookies as CK
from cozone.core import diagnostics as D
from cozone.core import login_guard as LG
from cozone.engines import capture
from cozone.engines import xiaohongshu_parse as X

NOTE_ID = "6ae715930000000025019d76"
USER_ID = "5f3c1a2b0000000001001234"
XSEC = "ABcHkW2L1pXyZsecretToken0="
NICK = "我的秘密小号"
OWNER = "主页作者昵称"
AWEME_ID = "7391234567890123456"
SEC_UID = "MS4wLjABAAAAsecretSecUid"
UID = "98765432101234"
CDN = "https://v26-web.douyinvod.com/secret/path/video.mp4?token=abc"
COOKIE_LIKE = "sessionid=deadbeefcafe0123456789"
SECRETS = [NOTE_ID, USER_ID, XSEC, NICK, OWNER, AWEME_ID, SEC_UID, UID, CDN, "douyinvod", "deadbeefcafe",
           "secretToken", "这是一段作品描述", "笔记标题秘密", "9861276720"]


def dy_page() -> dict:
    aw = {"aweme_id": AWEME_ID, "create_time": 1793529236, "desc": "这是一段作品描述", "is_top": 1, "aweme_type": 0,
          "author": {"nickname": OWNER, "sec_uid": SEC_UID, "uid": UID},
          "statistics": {"digg_count": 12345},
          "text_extra": [{"hashtag_name": "秘密话题"}],
          "mix_info": {"mix_name": "合集名字", "statis": {"updated_to_episode": 12}},
          "video": {"play_addr": {"url_list": [CDN], "width": 1080, "height": 1920, "data_size": 1234567},
                    "bit_rate": [{"format": "mp4", "is_h265": 0, "bit_rate": 2000000,
                                  "play_addr": {"url_list": [CDN], "width": 1080, "height": 1920}}]},
          "images": None, "share_info": {"share_url": f"https://www.iesdouyin.com/share/video/{AWEME_ID}/"}}
    return {"status_code": 0, "status_msg": "", "has_more": 1, "max_cursor": 1793529236000,
            "aweme_list": [aw, dict(aw, aweme_id="7391234567890000000")], "log_pb": {"impr_id": COOKIE_LIKE}}


def xhs_posted() -> dict:
    return {"code": 0, "success": True, "msg": "成功", "data": {
        "cursor": NOTE_ID, "has_more": True,
        "notes": [{"note_id": NOTE_ID, "xsec_token": XSEC, "type": "video", "display_title": "笔记标题秘密",
                   "interact_info": {"sticky": True, "liked_count": "12"},
                   "user": {"user_id": USER_ID, "nickname": OWNER, "avatar": "https://sns-avatar-qc.xhscdn.com/a"}},
                  {"note_id": "6ae715930000000025019d77", "xsec_token": XSEC, "type": "normal",
                   "display_title": "", "interact_info": {"sticky": False}}]}}


def xhs_me() -> dict:
    return {"code": 0, "success": True, "msg": "成功",
            "data": {"guest": False, "user_id": USER_ID, "nickname": NICK, "red_id": "9861276720",
                     "images": "https://sns-avatar-qc.xhscdn.com/me"}}


def xhs_otherinfo() -> dict:
    return {"code": 0, "success": True, "data": {"basic_info": {"nickname": OWNER, "red_id": "9861276720"},
                                                  "posted": 302, "interactions": [{"type": "fans", "count": "1万"}]}}


def paths(shape, prefix: str = "") -> set[str]:
    """Every key path of a recorded shape: ``data.notes[].note_id`` …"""
    out = set()
    if isinstance(shape, dict) and "{}" in shape:
        for k, v in shape["{}"].items():
            p = f"{prefix}.{k}" if prefix else k
            out.add(p)
            out |= paths(v, p)
    elif isinstance(shape, dict) and "[]" in shape:
        out |= paths(shape.get("item"), prefix + "[]")
    return out


@pytest.fixture
def capdir(fresh_appdata, monkeypatch):
    monkeypatch.delenv("OG_CAPTURE", raising=False)
    capture.reset()
    yield fresh_appdata / "captures"
    capture.reset()


def _read(folder) -> tuple[str, list[dict]]:
    files = sorted(folder.rglob("*.json"))
    return "".join(f.read_text("utf-8") for f in files), [json.loads(f.read_text("utf-8")) for f in files]


def test_no_value_reaches_the_disk_and_every_parsed_key_is_kept(capdir):
    assert capture.record("douyin", "aweme_post", 200, dy_page()) is not None
    assert capture.record("xiaohongshu", "user_posted", 200, xhs_posted()) is not None
    assert capture.record("xiaohongshu", "user_me", 200, xhs_me()) is not None
    assert capture.record("xiaohongshu", "user_otherinfo", 200, xhs_otherinfo()) is not None
    raw, docs = _read(capdir)
    for s in SECRETS:
        assert s not in raw, s
    by = {(d["platform"], d["endpoint"]): d for d in docs}
    assert set(by) == {("douyin", "aweme_post"), ("xiaohongshu", "user_posted"), ("xiaohongshu", "user_me"),
                       ("xiaohongshu", "user_otherinfo")}
    assert all(d["status"] == 200 and d["at"] for d in docs)
    # what the parsers read is all there
    dy = paths(by[("douyin", "aweme_post")]["shape"])
    for p in ("has_more", "max_cursor", "status_code", "status_msg", "aweme_list[].aweme_id",
              "aweme_list[].create_time", "aweme_list[].desc", "aweme_list[].is_top", "aweme_list[].author.nickname",
              "aweme_list[].author.sec_uid", "aweme_list[].statistics.digg_count",
              "aweme_list[].text_extra[].hashtag_name", "aweme_list[].mix_info.mix_name",
              "aweme_list[].mix_info.statis.updated_to_episode", "aweme_list[].video.play_addr.url_list",
              "aweme_list[].video.bit_rate[].play_addr.width", "aweme_list[].video.bit_rate[].format",
              "aweme_list[].images"):
        assert p in dy, p
    posted = paths(by[("xiaohongshu", "user_posted")]["shape"])
    for p in ("code", "success", "msg", "data.has_more", "data.cursor", "data.notes[].note_id",
              "data.notes[].xsec_token", "data.notes[].type", "data.notes[].display_title",
              "data.notes[].interact_info.sticky"):
        assert p in posted, p
    me = paths(by[("xiaohongshu", "user_me")]["shape"])
    assert {"code", "success", "data.guest", "data.nickname"} <= me
    other = paths(by[("xiaohongshu", "user_otherinfo")]["shape"])
    assert {"data.basic_info.nickname", "data.basic_info.red_id", "data.posted"} <= other
    # values: types only, enums kept
    sh = by[("xiaohongshu", "user_posted")]["shape"]["{}"]
    note = sh["data"]["{}"]["notes"]["item"]["{}"]
    assert sh["code"] == {"=": 0} and sh["success"] == {"=": True} and sh["msg"] == "str"
    assert sh["data"]["{}"]["has_more"] == {"=": True} and sh["data"]["{}"]["notes"]["[]"] == 2
    assert note["note_id"] == "str" and note["xsec_token"] == "str"
    assert note["type"] in ({"=": "video"}, "mixed") and note["display_title"] in ("str", "str|str:empty")
    assert note["interact_info"]["{}"]["sticky"] in ({"=": True}, "mixed")
    assert by[("xiaohongshu", "user_me")]["shape"]["{}"]["data"]["{}"]["guest"] == {"=": False}
    assert by[("douyin", "aweme_post")]["shape"]["{}"]["has_more"] == {"=": 1}


def test_shape_rules():
    # id-like / non-identifier keys are masked (noteDetailMap is keyed by note id)
    sh = capture.shape({"noteDetailMap": {NOTE_ID: {"note": {"title": "t"}}, "123456789012": 1, "小号": 2}})
    keys = set(sh["{}"]["noteDetailMap"]["{}"])
    assert keys == {"<key>"} and NOTE_ID not in json.dumps(sh, ensure_ascii=False)
    # enum keys keep only safe values; free text, URLs, long numbers become types
    sh = capture.shape({"type": "https://x.com/a", "code": 99999999999, "status": "ok", "msg": "登录已过期",
                        "has_more": 0, "result": "6ae715930000000025019d76"})["{}"]
    assert sh["type"] == "str" and sh["code"] == "int" and sh["status"] == {"=": "ok"} and sh["msg"] == "str"
    assert sh["has_more"] == {"=": 0} and sh["result"] == "str"
    # lists: length + merged item shape; depth is bounded
    sh = capture.shape([{"a": 1}, {"b": "x"}, {"a": "y"}, {"c": 1}])
    assert sh["[]"] == 4 and set(sh["item"]["{}"]) == {"a", "b"} and sh["item"]["{}"]["a"] == "int|str"
    deep: dict = {}
    cur = deep
    for _ in range(40):
        cur["k"] = {}
        cur = cur["k"]
    assert "…" in json.dumps(capture.shape(deep), ensure_ascii=False)


def test_one_file_per_new_shape_bounded_and_switchable(capdir, monkeypatch):
    for _ in range(3):
        capture.record("douyin", "aweme_post", 200, dy_page())
    assert len(list(capdir.rglob("*.json"))) == 1, "the same shape is written once"
    page = dy_page()
    page["aweme_list"] = page["aweme_list"][:1]
    capture.record("douyin", "aweme_post", 200, page)               # another list length = another sample
    assert len(list(capdir.rglob("*.json"))) == 2
    monkeypatch.setattr(capture, "KEEP", 3)
    for i in range(6):
        capture.record("douyin", "aweme_post", 200, {"status_code": 0, f"k{i}": i})
    assert len(list((capdir / "douyin").glob("*.json"))) == 3
    capture.reset()
    monkeypatch.setenv("OG_CAPTURE", "0")
    assert capture.record("xiaohongshu", "user_me", 200, xhs_me()) is None
    assert not (capdir / "xiaohongshu").exists()
    # odd names can never point outside the folder; a broken answer never raises
    monkeypatch.delenv("OG_CAPTURE")
    p = capture.record("../../evil", "a/b\\c", None, object())
    assert p is not None and p.parent == capdir / "evil" and p.name.endswith("_a_b_c.json")


def test_the_parsers_still_read_their_answers():
    """The synthetic answers above are the shapes the parsers expect (so the key checks mean something)."""
    pg = X.posted_page(200, xhs_posted())
    assert pg.issue is None and [c.note_id for c in pg.cards][0] == NOTE_ID and pg.cards[0].sticky
    assert X.me_answer(200, xhs_me()) == {"guest": False, "nickname": NICK}
    assert X.profile_from_otherinfo(200, xhs_otherinfo()).posted == 302


# ====================================================================== diagnostics
def test_bundle_carries_samples_and_holds_and_hides_nicknames(fresh_appdata, og_tmp, capdir, monkeypatch):
    CK.write_login_meta("xiaohongshu", nickname=NICK, confirmed=True, saved_at=1.0, ua="UA")
    CK.write_login_meta("douyin", nickname="抖", confirmed=True, saved_at=1.0)        # one character
    LG.hold("xiaohongshu", f"验证码 461（{NICK}）", f"https://www.xiaohongshu.com/user/profile/{USER_ID}"
            f"?xsec_token={XSEC}")
    capture.record("xiaohongshu", "user_me", 200, xhs_me())
    day = fresh_appdata / "logs" / "2026-11-03"
    day.mkdir(parents=True)
    (day / "120000_xiaohongshu_x_t1.log").write_text(
        f"链接: https://www.xiaohongshu.com/user/profile/{USER_ID}?xsec_token={XSEC}\n"
        f"12:00:00 [info] 小红书用户：{OWNER}（共 3 篇笔记）；登录账号：{NICK}\n"
        "12:00:01 [info] 登录账号：抖\n"
        f"12:00:02 [warn] 当前登录 {NICK} 被拒绝\n", "utf-8")
    zp = D.build_bundle(og_tmp / "out", app_dir=fresh_appdata, settings_dict={}, now=1793664000.0)
    with zipfile.ZipFile(zp) as z:
        names = z.namelist()
        text = "".join(z.read(n).decode("utf-8") for n in names)
        log = z.read("logs/2026-11-03/120000_xiaohongshu_x_t1.log").decode("utf-8")
        guard = json.loads(z.read("login_guard.json"))
    assert any(n.startswith("captures/xiaohongshu/") and n.endswith("_user_me.json") for n in names)
    assert NICK not in text and XSEC not in text
    assert "登录账号：<昵称>" in log and log.count(D.NICK_TOKEN) == 3 and "登录账号：抖" not in log
    assert f"当前登录 {D.NICK_TOKEN} 被拒绝" in log
    assert OWNER in log, "the downloaded profile's own name is no secret"
    assert list(guard) == ["xiaohongshu"] and guard["xiaohongshu"]["url"].endswith(USER_ID)
    assert "<昵称>" in guard["xiaohongshu"]["reason"]


def test_scrub_text_for_the_copied_log(fresh_appdata):
    CK.write_login_meta("douyin", nickname="抖音小号", confirmed=True, saved_at=1.0)
    raw = ("链接：https://www.douyin.com/user/MS4wLjABAAAA?from=share&u=1\n"
           "12:00 [info] 登录账号：抖音小号\n"
           f"12:01 [info] → https://www.xiaohongshu.com/discovery/item/{NOTE_ID}?xsec_token={XSEC}&appuid=abc\n"
           "12:02 [warn] 抖音小号 的登录已过期\n")
    out = D.scrub_text(raw, settings_dict={})
    assert "抖音小号" not in out and XSEC not in out and "appuid=abc" not in out and "from=share" not in out
    assert "登录账号：<昵称>" in out and "<昵称> 的登录已过期" in out
    assert D.scrub_text("", settings_dict={}) == ""
    assert CK.known_nicknames() == ["抖音小号"]


def test_account_names_with_spaces_lines_and_json(fresh_appdata):
    """Review fix: the saved names go first (a name with a space goes whole), the 「登录账号：」 rule takes the rest
    of its line but never the next line, and never a JSON quote."""
    CK.write_login_meta("douyin", nickname="Tom Lee", confirmed=True, saved_at=1.0)
    out = D.scrub_text("12:00 [info] 登录账号：Tom Lee\n12:01 [info] Tom Lee 的作品\n", settings_dict={})
    assert "Tom" not in out and "Lee" not in out and out.count(D.NICK_TOKEN) == 2
    # a name that was never saved (a cookies.txt login) goes whole too
    out = D.scrub_text("12:00 [info] 登录账号：Ann Smith, 备用\n下一行\n", settings_dict={}, nicknames=[])
    assert out == "12:00 [info] 登录账号：<昵称>\n下一行\n"
    assert D.scrub_text("登录账号：\n下一行", settings_dict={}, nicknames=[]) == "登录账号：\n下一行"
    js = json.dumps({"message": "登录账号：小号 A", "n": 1}, ensure_ascii=False)
    assert json.loads(D.scrub_text(js, settings_dict={}, nicknames=[])) == {"message": "登录账号：<昵称>", "n": 1}
