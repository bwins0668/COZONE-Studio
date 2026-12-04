"""v0.50 前端整合：探测后的时长/分辨率/预览标记在候选表可见（纯展示函数，禁网）。"""
from __future__ import annotations

from dataclasses import replace

from cozone.core.media_discovery import make_candidate
from cozone.gui import media_capture_dialog as D


def _candidate(**fields):
    base = make_candidate("https://cdn.example.test/movie.mp4")
    return replace(base, **fields)


def test_duration_formatting():
    assert D._duration(None) == ""
    assert D._duration(0) == ""
    assert D._duration(65) == "1:05"
    assert D._duration(3661) == "1:01:01"
    assert D._duration(9.5) == "0:09"


def test_format_surfaces_height_and_duration():
    assert "1080p" in D._format(_candidate(height=1080))
    assert "1920×1080" in D._format(_candidate(width=1920, height=1080))
    text = D._format(_candidate(height=720, duration=65))
    assert "720p" in text and "1:05" in text


def test_status_marks_media_previews_only():
    assert D._status(_candidate(kind="video", duration=10)).startswith("预览片段")
    assert D._status(_candidate(kind="video", duration=600)).startswith("可提交保存")
    assert D._status(_candidate(kind="audio", size_bytes=1000)).startswith("预览片段")
    # a small image is not a preview片段
    assert D._status(_candidate(kind="image", size_bytes=1000)).startswith("可提交保存")
    assert D._status(_candidate(kind="video", drm=True)) == "受保护，不支持保存"