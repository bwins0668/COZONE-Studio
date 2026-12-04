"""Offscreen GUI feature tests, each run in a child interpreter (see conftest.run_gui_script and
tests/test_gui_smoke.py for why)."""


def test_gui_features(run_gui_script):
    """subscriptions (store, dialog, 加入订阅, last_run/last_new bookkeeping), date range + captions ->
    TaskOptions, update-check plumbing, settings dialog tab preselection."""
    run_gui_script("gui_features.py", "FEATURE GUI TEST OK", timeout=300)


def test_gui_lite_build_without_webengine(run_gui_script):
    """QtWebEngine unimportable: LoginBrowser() falls back to ManualLoginDialog, cookies.txt / browser
    modes are saved to the live Settings, LoginManager rows reflect them, no WebEngine import sneaks in."""
    run_gui_script("gui_lite.py", "LITE GUI TEST OK", timeout=240)
