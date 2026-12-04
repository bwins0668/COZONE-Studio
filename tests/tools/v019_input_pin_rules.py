"""Three narrow v019 input declarations. The old random models do not drive GUI intents."""
SHORT = 'https://t.cn/v019_pin'
TARGET = 'https://www.instagram.com/v019_pin/'
REJECTED = 'https://x.com/v019_pin/likes'
OTHER = 'https://x.com/v019_other/status/199999999'
MAGNET = 'magnet:?xt=urn:btih:' + 'c' * 40


def preview_local_only(old, new):
    """Only automatic short resolution and its target label are removed; all inputs/routes stay exact."""
    base = dict(cookies=[], saved=0, input=SHORT, tasks=[])
    return (old == dict(base, resolve=[SHORT], unresolved=False, routes=new.get('routes'))
            and new == dict(base, resolve=[], unresolved=True, routes=old.get('routes'))
            and old.get('routes') == [[SHORT, 'weibo', 'short', SHORT]])


def explicit_input_intent(old, new):
    """Explicit resolution is side-effect free; Start retains the exact target spec and Cookie station."""
    initial = dict(resolve=[], cookies=[], saved=0, input=SHORT, tasks=[])
    resolved = dict(initial, resolve=[SHORT])
    started = dict(resolve=[SHORT], cookies=['instagram'], saved=1, input='',
                   tasks=[dict(url=TARGET, platform='instagram', kind='profile', cookies=None, max_items=None)])
    expected = dict(before=initial, resolved=resolved, started=started)
    return old == expected and new == expected


def input_receipt(old, new, old_late, new_late):
    """Actual row IDs, retained problem, and the one invalidated source-short Start branch only."""
    # Old normalizes kept input into one URL; new preserves original separators around that URL.
    common = dict(resolve=[], cookies=['instagram'], saved=1,
                  tasks=[dict(url=TARGET, platform='instagram', kind='profile', cookies=None, max_items=None)])
    expected_old = dict(common, input=REJECTED)
    expected_new = dict(common, input=REJECTED + '\n\n')
    rows = dict(statuses=['refused', 'added', 'duplicate_input'], urls=[REJECTED, TARGET, TARGET],
                lines=[[1, 1], [2, 2], [3, 3]], task_count=1, actual_ids_match=True, item_ids_match=True,
                counts={'refused': 1, 'added': 1, 'duplicate_input': 1})
    late_old = dict(resolve=[], cookies=['weibo'], saved=1, input=OTHER,
                    tasks=[dict(url=SHORT, platform='weibo', kind='short', cookies=None, max_items=None)])
    late_new = dict(resolve=[SHORT], cookies=[], saved=0, input=OTHER, tasks=[])
    return (old == dict(common=expected_old, receipt=None) and new == dict(common=expected_new, receipt=rows)
            and old_late == late_old and new_late == late_new)


def bt_local_wait(old, new):
    """BT root checking moves off the GUI; revived admission has no retired notice or Cookie lookup."""
    common = dict(resolve=[], cookies=[], roots_match=True)
    before = dict(common, saved=0, input=MAGNET, tasks=[], root_probes=['bt-root'],
                  questions=['BT 保存位置不可用'], notices=[])
    after = dict(common, saved=1, input='', root_probes=[], questions=[], notices=[],
                 tasks=[dict(url=MAGNET, platform='bt', kind='single', cookies=None, max_items=None)])
    return old == before and new == after
