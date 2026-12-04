"""T: owned parser children enforce hard diagnostic deadlines; no public network."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from cozone.core import resource_parsers as P
from cozone.core.resource_models import ResourceSource
from cozone.core.resource_transport import ResourceCancelled, ResourceFetchError

VALIDATION_PHASE = "timing"
_ROOT = Path(__file__).resolve().parents[1]
_CHILD_SECONDS = 3.0  # fixed before the original red execution; unchanged for green
_CHILD = r'''
import json,sys
sys.path.insert(0, sys.argv[1])
from cozone.core.resource_models import ResourceSource
from cozone.core.resource_parsers import parse_page
source=ResourceSource('bounded','bounded','https://fixture.example/search',division='<h2>')
kind=sys.argv[2]
if kind == 'unmatched_end':
    text='<h2><a href="/detail">title</a></h2>' + '<div>'*39000 + '</x>'*100000
elif kind == 'unfinished_start':
    text='<div '*100000
else:
    raise AssertionError(kind)
print(json.dumps({'phase':'parse_entered','characters':len(text),'kind':kind}),flush=True)
page=parse_page(source,text,url='https://fixture.example/search')
print(json.dumps({'phase':'returned','error':page.error,'warnings':page.warnings,'hits':len(page.hits)}),flush=True)
'''


def _source():
    return ResourceSource('bounded', 'bounded', 'https://fixture.example/search', division='<h2>')


def _owned_parse(kind, cwd):
    proc = subprocess.Popen([sys.executable, '-I', '-B', '-X', 'utf8', '-c', _CHILD, str(_ROOT), kind],
                            cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    timed_out = False
    try:
        try:
            stdout, stderr = proc.communicate(timeout=_CHILD_SECONDS)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()  # exclusively the original Popen; never a PID/name scan
            stdout, stderr = proc.communicate(timeout=5)
        return dict(timed_out=timed_out, code=proc.returncode,
                    stdout=stdout.decode('utf-8'), stderr=stderr.decode('utf-8', errors='replace'))
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
        handle = getattr(proc, '_handle', None)
        if handle is not None and not getattr(handle, 'closed', False):
            handle.Close()


@pytest.mark.parametrize('kind', ['unmatched_end', 'unfinished_start'])
def test_malformed_html_returns_explicit_limit_inside_owned_deadline(kind, tmp_path):
    result = _owned_parse(kind, tmp_path)
    lines = [json.loads(line) for line in result['stdout'].splitlines()]
    assert lines and lines[0]['phase'] == 'parse_entered', result
    assert lines[0]['characters'] < 2 * 1024 * 1024
    assert not result['timed_out'], result
    assert result['code'] == 0 and not result['stderr'], result
    assert lines[-1]['phase'] == 'returned' and lines[-1]['error'], result


def test_original_positional_calls_and_ancestor_state_recovery():
    source = _source()
    h = 'ab' * 20
    # Closing an ancestor must restore the hidden/heading/anchor state together.
    text = ('<h2><a href="/first">First <b>bold</b></a></h2>'
            '<div class="related"><span><a href="magnet:?xt=urn:btih:' + 'cd' * 20 + '">bad</a></div>'
            '<div><a href="magnet:?xt=urn:btih:' + h + '">download</a></div>')
    page = P.parse_page(source, text, 1, 'https://fixture.example/search')
    assert not page.error and page.hits[0].title == 'First bold' and page.hits[0].info_hash == h
    detail = P.parse_detail(source, '<h1>Title</h1><span><b>x</span><a href="magnet:?xt=urn:btih:' + h + '">download</a>',
                            'https://fixture.example/item')
    assert len(detail) == 1 and detail[0].info_hash == h and detail[0].title == 'Title'


def test_page_budget_spans_fragments_and_end_tokens(monkeypatch):
    monkeypatch.setattr(P, '_MAX_NODES', 12)
    page = P.parse_page(_source(), ''.join('<h2><a href="/x">ok</a></h2>' for _ in range(10)))
    assert page.error and not page.hits
    monkeypatch.setattr(P, '_MAX_TOKENS', 12)
    page = P.parse_page(_source(), '<h2>ok</h2>' + '</missing>' * 30)
    assert page.error and not page.hits


def test_long_hidden_script_is_streamed_without_leaking_text_or_false_login():
    h = 'ab' * 20
    script = "var sample='<div class=\"login\"><input type=\"password\">';" + 'x' * 180000
    body = '<script>' + script + '</script><h2><a href="/x">Visible</a></h2><a href="magnet:?xt=urn:btih:' + h + '">download</a>'
    page = P.parse_page(_source(), body, url='https://fixture.example/search')
    assert not page.error and len(page.hits) == 1 and page.hits[0].title == 'Visible'
    assert page.hits[0].info_hash == h


def test_stream_boundaries_preserve_contiguous_heading_and_anchor_text():
    title = 'q' * 17000
    body = '<h2><a href="/detail">' + title + '</a></h2>'
    page = P.parse_page(_source(), body, url='https://fixture.example/search')
    assert not page.error and len(page.hits) == 1
    assert page.hits[0].title == title[:16384]
    detail = P.parse_detail(_source(), body, url='https://fixture.example/detail')
    assert len(detail) == 1 and detail[0].title == title[:16384]


@pytest.mark.parametrize('tag,prefix', [('li', '<ul>'), ('p', '<main>'), ('tr', '<table>'),
                                       ('td', '<table><tr>'), ('h2', '<main>')])
def test_flat_optional_end_tags_do_not_consume_nesting_budget(tag, prefix):
    source = ResourceSource('optional', 'optional', 'https://fixture.example/search', division='<' + tag + '>')
    body = prefix + ''.join('<' + tag + '><a href="/item/' + str(i) + '">Item ' + str(i) + '</a>' for i in range(300))
    page = P.parse_page(source, body, url='https://fixture.example/search')
    assert not page.error and len(page.hits) == 300
    assert page.hits[0].title == 'Item 0' and page.hits[-1].title == 'Item 299'


def test_implicit_close_does_not_escape_excluded_related_subtree():
    valid, related = 'ab' * 20, 'cd' * 20
    body = ('<h1>Title<div class="related"><h2>Related</h2>'
            '<a href="magnet:?xt=urn:btih:' + related + '">download</a></div></h1>'
            '<a href="magnet:?xt=urn:btih:' + valid + '">download</a>')
    hits = P.parse_detail(_source(), body, url='https://fixture.example/detail')
    assert len(hits) == 1 and hits[0].info_hash == valid and hits[0].title == 'Title'


def test_implicit_close_can_end_excluded_list_item_itself():
    valid, related = 'ab' * 20, 'cd' * 20
    body = ('<h1>Title</h1><ul><li class="related">'
            '<a href="magnet:?xt=urn:btih:' + related + '">bad</a><li>'
            '<a href="magnet:?xt=urn:btih:' + valid + '">download</a></ul>')
    hits = P.parse_detail(_source(), body, url='https://fixture.example/detail')
    assert len(hits) == 1 and hits[0].info_hash == valid and hits[0].title == 'Title'


@pytest.mark.parametrize('opening,closing', [('<script>var sample="', '";</script>'),
                                             ('<style>', '</style>'), ('<template>', '</template>'),
                                             ('<noscript>', '</noscript>'), ('<nav>', '</nav>'),
                                             ('<aside>', '</aside>'), ('<footer>', '</footer>'),
                                             ('<div class="related">', '</div>'),
                                             ('<div class="ad-banner">', '</div>'),
                                             ('<!--', '-->'), ("<section data-template='", "'></section>")])
@pytest.mark.parametrize('placement', ['before', 'between'])
def test_division_inside_hidden_or_nonmarkup_context_cannot_create_download(opening, closing, placement):
    valid, fake = 'ab' * 20, 'cd' * 20
    source = ResourceSource('context', 'context', 'https://fixture.example/search',
                            division='<h2>', next_page='下一页')
    hidden = (opening + '<h2><a href="/fake">Fake</a></h2>'
              '<a href="magnet:?xt=urn:btih:' + fake + '">download</a>' + closing)
    real = ('<h2><a href="/real">Real</a></h2>'
            '<a href="magnet:?xt=urn:btih:' + valid + '">download</a>')
    last = '<h2><a href="/unresolved">Unresolved</a></h2>'
    body = (hidden + real + last if placement == 'before' else real + hidden + last)
    page = P.parse_page(source, body + '<a href="?page=2">下一页</a>', url=source.search_url)
    assert not page.error and page.has_more
    assert [hit.title for hit in page.hits] == ['Real', 'Unresolved']
    assert [hit.info_hash for hit in page.hits] == [valid, '']
    assert [hit.detail_url for hit in page.hits] == ['https://fixture.example/real',
                                                    'https://fixture.example/unresolved']


def test_hidden_divisions_do_not_consume_the_visible_result_limit():
    fake = '<h2><a href="/fake">Fake</a></h2>'
    real = '<h2><a href="/real">Real</a></h2>'
    page = P.parse_page(_source(), '<nav>' + fake * 1100 + '</nav>' + real)
    assert not page.error and [hit.title for hit in page.hits] == ['Real']
    assert not any('条目限制' in warning for warning in page.warnings)


def test_hidden_only_divisions_report_unknown_without_fabricated_results():
    body = '<nav><h2><a href="/fake">Fake</a></h2></nav>'
    page = P.parse_page(_source(), body)
    assert not page.error and not page.hits and not page.has_more
    assert any('未匹配结果分割规则' in warning for warning in page.warnings)


@pytest.mark.parametrize('tail', ["<a title='" + 'x' * 100000, '<!--' + 'x' * 100000,
                                  '<?' + 'x' * 100000])
def test_unfinished_tokens_are_explicit_errors(tail):
    assert P.parse_page(_source(), '<h2>Title</h2>' + tail).error
    with pytest.raises(ResourceFetchError, match='解析'):
        P.parse_detail(_source(), '<h1>Title</h1>' + tail)


@pytest.mark.parametrize('method', ['page', 'detail'])
def test_cancellation_and_expired_deadline_propagate(method):
    parse = P.parse_page if method == 'page' else P.parse_detail
    source = _source()
    with pytest.raises(ResourceCancelled):
        parse(source, '<h2>Title</h2>', stop=lambda: True)
    event = threading.Event()
    event.set()
    with pytest.raises(ResourceCancelled):
        parse(source, '<h2>Title</h2>', stop=event)
    with pytest.raises(ResourceFetchError, match='时限'):
        parse(source, '<h2>Title</h2>', deadline=time.monotonic() - 1)


def test_cancel_mid_parse_is_not_a_damaged_fragment_warning():
    calls = 0
    def stop():
        nonlocal calls
        calls += 1
        return calls > 30
    body = '<h2><a href="/x">Title</a></h2>' + '<span>x</span>' * 20000
    with pytest.raises(ResourceCancelled):
        P.parse_page(_source(), body, stop=stop)
    assert calls <= 40


def test_json_structure_budget_and_cancellation():
    from cozone.core.resource_models import ApiMapping
    source = ResourceSource('api', 'api', 'https://fixture.example', is_api=True,
                            api=ApiMapping(list_path='list'))
    assert P.parse_page(source, '{"list":' + '[' * 1000 + ']' * 1000 + '}').error
    assert P.parse_page(source, json.dumps({'list': [], 'irrelevant': [0] * 100000})).error
    with pytest.raises(ResourceCancelled):
        P.parse_page(source, '{"list":[]}', stop=lambda: True)


@pytest.mark.parametrize('deadline', [True, float('nan'), float('inf'), 'bad'])
def test_invalid_deadline_is_rejected(deadline):
    with pytest.raises(ValueError, match='时限'):
        P.parse_page(_source(), '<h2>Title</h2>', deadline=deadline)
