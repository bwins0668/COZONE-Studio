"""Input/route changes are independent pins: disk/marker/finish never execute these paths."""


def register(bd):
    for name, doc in (
        ('v018-link-ends', 'Independent frozen splitter: only announced trim/base64/archive boundaries, no lost URL.'),
        ('v018-bare-hosts', 'Literal descriptor bare hosts in source order, excluding email/prose/query embeddings.'),
        ('v018-short-hops', 'Literal redirect graph: same final URL and exactly no request to its content endpoint.'),
        ('v018-short-guard', 'Douyin short to Instagram post: no engine, exact destination refusal.'),
        ('v018-unknown-pages', 'Only explicit X home/explore deny pages; preserved unknown content paths stay strict.'),
        ('v018-archive-wrapper', 'Literal bare archive snapshots keep the outer URL; inner live URLs never escape.'),
        ('v018-paste-subpage-identity', 'Four literal subpage pairs survive editor pasting; task keys unchanged.'),
    ):
        bd.category(name, 'pin', doc)(bd.pin_predicate(name))
