"""Archive wrappers stay intact, including scheme-less snapshots; no live inner task is exposed."""
import pytest

from cozone.core.router import extract_urls, safe_classify


@pytest.mark.parametrize('inner', ['https://www.instagram.com/p/AbCdEfGhI/', 'https://x.com/alice/status/123'])
def test_bare_archive_does_not_generate_an_inner_live_task(inner):
    bare = 'web.archive.org/web/2024/' + inner
    whole = 'https://' + bare
    for text in (bare, '看看 ' + bare, whole + '\n' + bare):
        assert extract_urls(text) == [whole]
        assert extract_urls(extract_urls(text)[0]) == [whole]
        assert safe_classify(extract_urls(text)[0]).platform.value == 'unknown'
