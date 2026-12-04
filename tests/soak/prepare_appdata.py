"""Write the soak-test %APPDATA%\\OmniGrab (settings.json + subscriptions.json) through the app's own API.

Run with PYTHONPATH pointing at a *snapshot* of the source (run_soak.ps1 / run_soak2.ps1 -Phase prepare do
that) and APPDATA already redirected::

    $env:APPDATA = "<soak>\\appdata"; python -X utf8 tests\\soak\\prepare_appdata.py --out <soak>\\downloads

Public profiles from ``cozone.core.probe_urls.PROBE_PROFILE`` are subscribed (default: the five of soak 1;
``--subs`` picks others, e.g. ``--subs threads,x,tiktok,weibo,bilibili,instagram`` for soak 2).  The Douyin
profile is never subscribed here (it starts the signing service on every run; separate scenario).  No cookies,
no login, no PyPI traffic (``check_updates`` off).

soak 2 additions: ``--archive-days / --archive-keep`` (small on purpose so archiving triggers during the run),
``--proxy-direct weibo,bilibili,douyin`` (per-platform proxy policy "direct", others "global"),
``--default-max-items N`` (bounds the first full download of every profile), and a print-out of what
``Settings.proxy_for(platform)`` resolves to for every platform.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="download directory (Settings.out_dir)")
    ap.add_argument("--max-tasks", type=int, default=4)
    ap.add_argument("--subs", default="threads,x,tiktok,weibo,bilibili",
                    help="comma list of PROBE_PROFILE platforms to subscribe (never douyin)")
    ap.add_argument("--archive-days", type=int, default=None, help="Settings.archive_days (default: leave the app default)")
    ap.add_argument("--archive-keep", type=int, default=None, help="Settings.archive_keep (default: leave the app default)")
    ap.add_argument("--proxy-direct", default="", help="comma list of platforms whose proxy_policy becomes 'direct'")
    ap.add_argument("--default-max-items", type=int, default=None,
                    help="Settings.default_max_items (0 = all); bounds the first full run of every subscription")
    a = ap.parse_args()

    if "OmniGrab" in os.environ.get("APPDATA", "") or not os.environ.get("APPDATA", "").lower().startswith(
            os.environ.get("LOCALAPPDATA", "~~").lower()):
        print("refusing: APPDATA is not redirected under %LOCALAPPDATA% (would touch the real profile)", file=sys.stderr)
        return 2

    from importlib import import_module

    package = os.environ.get("OG_SOAK_PACKAGE", "cozone")
    PROBE_PROFILE = import_module(f"{package}.core.probe_urls").PROBE_PROFILE
    settings = import_module(f"{package}.core.settings")
    Settings, app_dir = settings.Settings, settings.app_dir
    SubscriptionStore = import_module(f"{package}.core.subscriptions").SubscriptionStore

    s = Settings()
    s.out_dir = str(Path(a.out))
    s.sub_auto_hours = 1
    s.sub_last_auto_run = 0.0
    s.health_probe = True
    s.minimize_to_tray = True
    s.max_tasks = a.max_tasks
    s.incremental = True
    s.stop_on_existing = 10
    s.check_updates = False
    s.tray_notify = True
    s.restore_tasks = True
    if a.archive_days is not None and hasattr(s, "archive_days"):
        s.archive_days = a.archive_days
    if a.archive_keep is not None and hasattr(s, "archive_keep"):
        s.archive_keep = a.archive_keep
    if a.default_max_items is not None:
        s.default_max_items = a.default_max_items
    direct = [p.strip() for p in a.proxy_direct.split(",") if p.strip()]
    if direct and isinstance(getattr(s, "proxy_policy", None), dict):
        for p in direct:
            s.proxy_policy[p] = "direct"
    s.save()

    store = SubscriptionStore.load()
    for p in [x.strip() for x in a.subs.split(",") if x.strip()]:
        if p == "douyin":
            print("douyin    skipped on purpose (signing service scenario)")
            continue
        sub, created = store.add(PROBE_PROFILE[p], name=f"soak-{p}")
        print(f"{p:9s} {'added' if created else 'exists'}  {sub.url if sub else '!! not subscribable'}")

    print("appdata:", app_dir())
    keys = ('out_dir', 'sub_auto_hours', 'sub_last_auto_run', 'health_probe', 'minimize_to_tray', 'max_tasks',
            'incremental', 'stop_on_existing', 'check_updates', 'tray_notify', 'archive_days', 'archive_keep',
            'default_max_items', 'proxy', 'use_system_proxy', 'proxy_policy')
    saved = json.loads((app_dir() / 'settings.json').read_text('utf-8'))
    print("settings.json:", json.dumps({k: v for k, v in saved.items() if k in keys}, ensure_ascii=False))
    if hasattr(s, "proxy_for"):
        eff = s.effective_proxy() if hasattr(s, "effective_proxy") else None
        print(f"effective_proxy (global): {eff!r}")
        print("proxy_for:", json.dumps({p: s.proxy_for(p) for p in sorted(PROBE_PROFILE)}, ensure_ascii=False))
    print("subscriptions:", len(store))
    return 0


if __name__ == "__main__":
    sys.exit(main())
