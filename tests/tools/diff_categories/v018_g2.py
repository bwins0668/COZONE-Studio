"""Actual scheduler-model delta from the v0.18 protection review, not a network-engine exemption."""


VERIFY_LOG = ['warn', '哔哩哔哩 要求人工验证：带登录的 哔哩哔哩 任务已暂停，右键任务「处理验证」完成验证后继续']
VERIFY_NOTICE = ['需要人工验证',
                 '哔哩哔哩 要求人工验证（滑块 / 验证码 / 登录被拒）：带登录的 哔哩哔哩 任务已暂停。'
                 '右键该任务「处理验证」，在窗口里完成验证后自动继续']


def register(bd):
    for name, doc in (
        ('v018-new-platforms', 'Old descriptor fields unchanged; four ordered new entries and exact typed defaults.'),
        ('v018-new-hosts', 'Only the literal independent v018 scout table and exact expected route fields.'),
        ('v018-no-kernel-update', 'Keep old-platform update decisions; disable exactly Bluesky/Sites/new platforms.'),
        ('v018-settings-platforms', 'Exactly four defaults: literal limits/sleep/proxy/cookies/caps/pacing.'),
        ('v018-dry-run-after-video', 'Only dry-run skip_download adds simulate=True and _DryFinish after_video.'),
    ):
        bd.category(name, 'pin', doc)(bd.pin_predicate(name))

    @bd.category('v018-verify-before-watchdog', 'finish',
                 'Only need_verify + watchdog: preserve all outcome fields; insert the exact B站 verification '
                 'warning and the exact one-time verification notice before a watchdog loses that protection.')
    def verify_before_watchdog(old, new):
        if old['case'] != new['case']:
            return False
        inputs = old['case'].get('inputs', {})
        if inputs.get('kind') != 'need_verify' or inputs.get('end') != 'watchdog':
            return False
        a, b = old['rec'], new['rec']
        if set(bd.changed_fields(a, b)) != {'logs', 'notices'}:
            return False
        logs = a['logs']
        watchdog = [i for i, row in enumerate(logs) if row[0] == 'error'
                    and row[1].startswith('下载进程 30 分钟没有任何输出，结束进程')]
        if len(watchdog) != 1:
            return False
        at = watchdog[0] + 1
        notices = [VERIFY_NOTICE] * (int(inputs.get('history', 0)) + 1) + a['notices']
        return b['logs'] == logs[:at] + [VERIFY_LOG] + logs[at:] and b['notices'] == notices
