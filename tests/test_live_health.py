from __future__ import annotations

import json
import time

import pytest

from cozone.core import live_health as health_module
from cozone.core.live_health import (
    MAX_HEALTH_RECORDS,
    LiveHealth,
    LiveHealthStatus,
    LiveHealthStore,
    classify_live_failure,
    default_health_path,
)

NOW = 1_800_000_000.0


def test_status_values_and_record_round_trip():
    assert {item.value for item in LiveHealthStatus} == {
        "unknown", "checking", "reachable", "verified", "unstable", "failed", "restricted", "auth_required",
    }
    for status in LiveHealthStatus:
        record = LiveHealth(
            "channel", status, NOW, NOW + 60, 42, 3, "简短错误", "1280x720", "avc1", 2_000_000, NOW - 5,
        )
        restored = LiveHealth.from_dict({**record.to_dict(), "future": "ignored"})
        assert restored == record
        assert restored.to_dict()["status"] == status.value


def test_invalid_record_data_uses_safe_defaults():
    record = LiveHealth.from_dict({
        "key": "a", "status": "not-a-status", "checked_at": "nan", "expires_at": "bad",
        "latency_ms": -4, "fail_count": -2, "bitrate": -1, "last_error": "失败 https://example.com/private?token=secret",
    })
    assert record.status == LiveHealthStatus.UNKNOWN
    assert record.checked_at == record.expires_at == 0
    assert record.latency_ms == record.fail_count == record.bitrate == 0
    assert "https://" not in record.last_error


def test_candidate_and_verification_expiry_boundaries():
    verified = LiveHealth("v", LiveHealthStatus.VERIFIED, NOW, NOW + 10, verified_at=NOW)
    assert verified.is_verified(NOW + 9)
    assert verified.is_candidate(NOW + 9)
    assert not verified.is_verified(NOW + 10)
    assert not verified.is_candidate(NOW + 10)
    reachable = LiveHealth("r", LiveHealthStatus.REACHABLE, NOW, NOW + 10)
    assert reachable.is_candidate(NOW)
    assert not reachable.is_verified(NOW)
    assert not LiveHealth("u").is_candidate(NOW)
    assert LiveHealth("x", LiveHealthStatus.FAILED, NOW, time.time() + 100).is_expired(NOW)


def test_default_path_uses_local_appdata(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert default_health_path() == tmp_path / "COZONE" / "live-health.json"


def test_store_round_trip_remove_prune_and_atomic_cleanup(tmp_path):
    path = tmp_path / "nested" / "health.json"
    store = LiveHealthStore(path)
    assert store.get("missing") == LiveHealth("missing")
    store.update(LiveHealth("good", LiveHealthStatus.REACHABLE, NOW, NOW + 10))
    store.update(LiveHealth("old", LiveHealthStatus.FAILED, NOW - 20, NOW - 10))
    restored = LiveHealthStore(path)
    assert restored.all() == store.all()
    restored.prune(NOW)
    assert set(restored.all()) == {"good"}
    restored.remove("good")
    assert LiveHealthStore(path).all() == {}
    assert list(path.parent.glob("*.tmp")) == []
    data = json.loads(path.read_text("utf-8"))
    assert data["version"] == 1 and "favorites" in data


@pytest.mark.parametrize("content", ["{broken", "[]", "null", '{"records": [], "favorites": {}}'])
def test_corrupt_store_falls_back_without_raising(tmp_path, content):
    path = tmp_path / "health.json"
    path.write_text(content, "utf-8")
    store = LiveHealthStore(path)
    assert store.all() == {}
    assert store.favorites() == set()
    store.update(LiveHealth("new", LiveHealthStatus.REACHABLE, NOW, NOW + 10))
    assert set(LiveHealthStore(path).all()) == {"new"}


def test_favorites_and_health_persist_in_same_file_without_urls(tmp_path):
    path = tmp_path / "health.json"
    store = LiveHealthStore(path)
    assert store.toggle_favorite("one") is True
    assert store.is_favorite("one")
    assert store.toggle_favorite("one") is False
    assert store.toggle_favorite("two") is True
    store.update(LiveHealth(
        "safe-key", LiveHealthStatus.FAILED, NOW, NOW + 1,
        last_error="失败 https://stream.example/private.m3u8?token=secret Cookie=secret",
    ))
    restored = LiveHealthStore(path)
    assert restored.favorites() == {"two"}
    assert not restored.is_favorite("one")
    assert restored.get("safe-key").fail_count == 0
    text = path.read_text("utf-8")
    assert "stream.example" not in text
    assert "token=secret" not in text
    assert "Cookie=secret" not in text


def test_record_limit_keeps_newest_records(tmp_path, monkeypatch):
    monkeypatch.setattr(health_module, "MAX_HEALTH_RECORDS", 2)
    store = LiveHealthStore(tmp_path / "health.json")
    for index in range(4):
        store.update(LiveHealth(str(index), LiveHealthStatus.REACHABLE, NOW + index, NOW + 100))
    assert set(store.all()) == {"2", "3"}
    assert set(LiveHealthStore(store.path).all()) == {"2", "3"}
    assert MAX_HEALTH_RECORDS == 10_000


@pytest.mark.parametrize(
    ("status", "expected", "fragment"),
    [
        (401, LiveHealthStatus.AUTH_REQUIRED, "登录"),
        (403, LiveHealthStatus.RESTRICTED, "限制"),
        (451, LiveHealthStatus.RESTRICTED, "限制"),
        (404, LiveHealthStatus.FAILED, "不存在"),
        (410, LiveHealthStatus.FAILED, "下线"),
        (503, LiveHealthStatus.FAILED, "失败"),
    ],
)
def test_http_failure_classification(status, expected, fragment):
    classified, message = classify_live_failure(status, "https://secret.example/private")
    assert classified == expected
    assert fragment in message
    assert "http" not in message.lower()


def test_timeout_and_generic_failure_classification_do_not_leak_errors():
    assert classify_live_failure(error=TimeoutError("https://secret.example"))[0] == LiveHealthStatus.FAILED
    assert "超时" in classify_live_failure(error=OSError("timed out"))[1]
    status, message = classify_live_failure(error=OSError("https://secret.example private"))
    assert status == LiveHealthStatus.FAILED
    assert "secret.example" not in message
    assert classify_live_failure(error=RuntimeError("媒体返回HTTP 403"))[0] == LiveHealthStatus.RESTRICTED
