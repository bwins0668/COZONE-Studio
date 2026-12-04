"""Actual ALAC encoding and the existing regular-local-file trust boundary."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from cozone.core import audio_quality as A
from cozone.core.events import StopRequested
from test_v028_audio_quality import _deterministic_pcm, _owned_ffmpeg, _wave_bytes


@pytest.fixture(scope="module")
def native_alac_files(tmp_path_factory, request):
    import imageio_ffmpeg

    root = tmp_path_factory.mktemp("v0281-owned-alac")
    evidence = request.config.getoption("og_evidence_dir", default=None)
    folder = Path(evidence).parent / "audio-alac-inspection" if evidence is not None else None
    if folder is not None:
        folder.mkdir(exist_ok=True)
        (folder / "test-source.py").write_bytes(Path(__file__).read_bytes())
    binary_root = Path(imageio_ffmpeg.__file__).resolve().parent / "binaries"
    exe = Path(imageio_ffmpeg.get_ffmpeg_exe()).resolve()
    assert exe.is_file() and exe.parent == binary_root.resolve()
    records, fixtures, expected_pcm = [], {}, {}
    for rate, bits in ((44100, 16), (96000, 24)):
        pcm, expected = _deterministic_pcm(rate, bits)
        expected_pcm[rate, bits] = expected.removeprefix("SHA256=")
        source = root / f"owned-{rate}-{bits}.wav"
        source.write_bytes(_wave_bytes(rate=rate, bits=bits, frames=rate * 5, data=pcm))
        for faststart in (False, True):
            target = root / f"owned-{rate}-{bits}-fast{int(faststart)}.bin"
            flags = ["-movflags", "+faststart"] if faststart else []
            _owned_ffmpeg(str(exe), ["-n", "-i", str(source), "-map", "0:a:0", "-c:a", "alac",
                                     *flags, "-f", "ipod", str(target)], root, records, folder)
            observed = _owned_ffmpeg(str(exe), ["-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0",
                                               "-c:a", "alac", "-i", str(target), "-map", "0:a:0", "-c:a", "pcm_s32le",
                                               "-f", "hash", "-hash", "sha256", "pipe:1"], root, records, folder)
            assert observed == expected
            fixtures[(rate, bits, faststart)] = target
        if bits == 16:
            aac = root / "owned-lossy-aac.m4a"
            _owned_ffmpeg(str(exe), ["-n", "-i", str(source), "-map", "0:a:0", "-c:a", "aac",
                                     "-b:a", "128k", "-f", "ipod", str(aac)], root, records, folder)
    if folder is not None:
        payloads = folder / "payloads"
        payloads.mkdir(exist_ok=False)
        entries = []
        for key, path in fixtures.items():
            raw = path.read_bytes()
            persistent = payloads / path.name
            with persistent.open("xb") as stream:
                stream.write(raw)
            assert persistent.read_bytes() == raw
            entries.append({"sample_rate": key[0], "bit_depth": key[1], "faststart": key[2],
                            "path": str(persistent), "temporary_source_path": str(path), "bytes": len(raw),
                            "sha256": hashlib.sha256(raw).hexdigest(),
                            "expected_pcm_s32le_sha256": expected_pcm[key[0], key[1]]})
        (folder / "native-fixtures.json").write_text(json.dumps({
            "schema": "omnigrab.v0281.owned-alac-fixtures.v1", "files": entries,
            "ffmpeg": str(exe), "ffmpeg_sha256": hashlib.sha256(exe.read_bytes()).hexdigest(),
            "commands": records,
            "scope": "generated PCM encoded ALAC; native decoded PCM matches independent Python hash"
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return fixtures, aac


@pytest.mark.skipif(os.name != "nt", reason="Real fixture codec processes use Windows Job containment")
@pytest.mark.parametrize("rate,bits,faststart", [(44100, 16, False), (44100, 16, True),
                                              (96000, 24, False), (96000, 24, True)])
def test_real_alac_sniffs_codec_and_sample_tables_without_filename(native_alac_files, rate, bits, faststart):
    path = native_alac_files[0][rate, bits, faststart]
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    quality = A.inspect_audio_file(path, max_header_bytes=A.MAX_HEADER_BYTES)
    header = A.inspect_alac_file(path)
    assert quality.codec == "alac" and quality.container == "m4a"
    assert (quality.sample_rate, quality.bit_depth, quality.channels) == (rate, bits, 2)
    assert quality.lossless is True and quality.verified is True
    assert "未完整解码" in quality.label
    assert header is not None and header.total_samples == rate * 5
    assert (header.sample_rate, header.bit_depth, header.channels) == (rate, bits, 2)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


@pytest.mark.skipif(os.name != "nt", reason="Real fixture codec processes use Windows Job containment")
def test_real_aac_m4a_is_not_inferred_lossless(native_alac_files):
    path = native_alac_files[1]
    assert A.inspect_alac_file(path) is None
    quality = A.inspect_audio_file(path)
    assert quality.verified is False and quality.lossless is not True


@pytest.mark.skipif(os.name != "nt", reason="Real fixture codec processes use Windows Job containment")
def test_alac_budget_refuses_large_declared_layout_before_trusting_it(native_alac_files):
    path = native_alac_files[0][44100, 16, False]
    assert A.inspect_alac_file(path, max_header_bytes=16) is None
    assert not A.inspect_audio_file(path, max_header_bytes=16).verified


@pytest.mark.parametrize("path", [r"\\server\share\audio.m4a", r"\\.\C:\audio.m4a", r"\\?\UNC\server\a.m4a"])
def test_alac_wrapper_rejects_network_namespaces_before_stat(monkeypatch, path):
    def forbidden(*args, **kwargs):
        raise AssertionError("network/device path accessed")
    monkeypatch.setattr(A.os, "stat", forbidden)
    monkeypatch.setattr(A.os, "open", forbidden)
    assert A.inspect_alac_file(path) is None


@pytest.mark.parametrize("budget", [True, None, 0, -1, A.MAX_HEADER_BYTES + 1])
def test_alac_wrapper_checks_budget_before_open(budget, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("invalid budget accessed filesystem")
    monkeypatch.setattr(A.os, "stat", forbidden)
    with pytest.raises(ValueError):
        A.inspect_alac_file("owned.m4a", max_header_bytes=budget)


def test_alac_wrapper_keeps_preopen_cancellation():
    with pytest.raises(StopRequested):
        A.inspect_alac_file("not-opened.m4a", cancel=lambda: True)


@pytest.mark.skipif(os.name != "nt", reason="Real fixture codec processes use Windows Job containment")
@pytest.mark.parametrize("api", [A.inspect_audio_file, A.inspect_alac_file])
def test_alac_wrapper_does_not_publish_facts_after_file_changes(native_alac_files, og_tmp, monkeypatch, api):
    path = og_tmp / "owned-race.bin"
    path.write_bytes(native_alac_files[0][44100, 16, False].read_bytes())
    parse = A.read_alac_header
    def changed(reader):
        result = parse(reader)
        with path.open("ab") as stream:
            stream.write(b"x")
        return result
    monkeypatch.setattr(A, "read_alac_header", changed)
    result = api(path)
    if api is A.inspect_alac_file:
        assert result is None
    else:
        assert not result.verified
