"""Data and system identifiers shared with releases through v0.90.0."""

import os
from pathlib import Path
import sys

PRODUCT_NAME = "COZONE"
LEGACY_APP_NAME = "OmniGrab"
LEGACY_PACKAGE = "omnigrab"
LEGACY_RUN_VALUE = LEGACY_APP_NAME
LEGACY_PIN_HEADER = "X-OmniGrab-Pin"
LEGACY_TRANSFER_ROOT = "OmniGrab临时转存"
TRANSFER_ROOT = "COZONE临时转存"
LEGACY_USERDATA_FORMAT = "omnigrab-userdata"
LEGACY_MEDIA_BUDGET_ENV = "OG_OMNIGRAB_MEDIA_BUDGET_V1"
LEGACY_SITE_SESSION_KEY = "_omnigrab_session_state"
REDUCE_MOTION_ENV = "COZONE_REDUCE_MOTION"
LEGACY_REDUCE_MOTION_ENV = "OMNIGRAB_REDUCE_MOTION"

PROXY_ENTROPY = b"COZONE/proxy-subscriptions/v1"
LEGACY_PROXY_ENTROPY = b"OmniGrab/proxy-subscriptions/v1"
LEGACY_VAULT_ENTROPY = b"OmniGrab/unpack-password-vault/v1"
LEGACY_CNHIFI_ENTROPY = b"OmniGrab/cnhifi-account/v1"
LEGACY_ZLIB_ENTROPY = b"OmniGrab/zlib-account/v1"


def legacy_schema(current: str) -> str:
    """Return the previous name of a cozone-prefixed document schema."""
    return LEGACY_PACKAGE + current.removeprefix("cozone")


# The pinned self-built Mihomo core keeps the version string it was built with: it names
# the legacy product and matches assets/native/mihomo/distribution.json ("version" field).
MIHOMO_CORE_VERSION = "v1.19.34-omnigrab"


def _darwin_home() -> Path:
    home = Path.home()
    if os.name == "nt":
        env_home = os.environ.get("HOME", "").strip()
        env_up = os.environ.get("USERPROFILE", "").strip()
        if env_home and env_up and home == Path(env_up) and env_home != env_up:
            return Path(env_home)
    return home


def profile_base() -> Path:
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        return Path(appdata).absolute()
    if sys.platform == "darwin":
        return (_darwin_home() / "Library" / "Application Support").resolve()
    return Path.home().absolute()


def profile_directory() -> Path:
    return profile_base() / PRODUCT_NAME


def legacy_profile_directory() -> Path:
    return profile_base() / LEGACY_APP_NAME
