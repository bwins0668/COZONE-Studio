"""Durable files and generic-site identity are separate pins, not disk-model exemptions."""


def register(bd):
    for name, doc in (
        ('v018-site-cooldown', 'Exactly the extra per-site cooldown map; all old waits unchanged.'),
        ('v018-waits-fail-safe', 'Unread/locked empty waits give exactly 1800s Instagram hold; missing stays empty.'),
        ('v018-subs-durable', 'Same rows and no ordinary-save backup; read-only add/save leaves disk/items unchanged.'),
        ('v018-bulk-site', 'Same built-in batch counts; append site plus invalid_reasons/undecided metadata columns.'),
        ('v018-wait-hours', 'Exact h/min and non-Instagram 429 formatter grammar; unrelated lines unchanged.'),
        ('v018-bulk-site-url-identity', 'Generic keys only: lowercase scheme/host; path/query case kept; no fragment.'),
        ('v018-sites-subscribe-refusal', 'Exact old unsupported refusal becomes Sites refusal; route stays frozen.'),
    ):
        bd.category(name, 'pin', doc)(bd.pin_predicate(name))
