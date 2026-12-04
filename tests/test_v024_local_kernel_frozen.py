"""DRAFT: future real full/lite helper checks; gated by --frozen, never run in preparation."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from tests.test_v024_local_kernel_check import assert_real_helper_calls

pytestmark = pytest.mark.frozen


@pytest.mark.parametrize("variant", ["full", "lite"])
@pytest.mark.parametrize("kernels", [("gallery_dl",), ("yt_dlp",)])
def test_frozen_variant_actual_local_calls_without_bootstrap_or_account_access(variant, kernels, og_tmp, child_env):
    base = Path(os.environ.get("OG_FROZEN_DIST") or Path(os.environ.get("LOCALAPPDATA", "")) / "Temp/og")
    exe = base / f"dist-{variant}/COZONE/COZONE.exe"
    if not exe.is_file():
        pytest.skip(f"no {variant} build at {exe}")
    before = hashlib.sha256(exe.read_bytes()).hexdigest()
    assert_real_helper_calls(og_tmp, child_env, kernels,
        command=[str(exe), "--local-kernel-check-helper"], expected_source="frozen")
    assert hashlib.sha256(exe.read_bytes()).hexdigest() == before
