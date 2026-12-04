"""Visible colour declarations have JSON pins and remain outside scheduler/model allowances."""


def register(bd):
    for name, doc in (
        ('v018-semantic-colors', 'Ten old platform semantic pairs become their unchanged token colours.'),
        ('v018-bluesky-colour', 'Only the exact released purple pair to the approved blue pair.'),
        ('v018-manual-permanent-retry', 'Unknown permanent reason is manual, never deleted; retry stays disabled.'),
        ('v018-summary-retains-removed', 'Preserve one started row after removal with its latest known outcome.'),
    ):
        bd.category(name, 'pin', doc)(bd.pin_predicate(name))
