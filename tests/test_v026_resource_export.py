import csv
import io
import json
import pytest
from cozone.core.resource_export import export_hits, import_hits, ResourceExportCancelled
from cozone.core.resource_models import ResourceHit


def test_redacted_and_explicit_full_export(tmp_path):
    hit = ResourceHit('a', '=evil()', 'magnet:?xt=urn:btih:' + 'ab' * 20 + '&tr=https%3A%2F%2Fhost%2Fsecret', 'https://user:pass@example.test/private?token=secret')
    path = tmp_path / 'hits.json'
    export_hits([hit], path)
    text = path.read_text(encoding='utf8')
    assert 'secret' not in text and 'user' not in text and 'private' not in text
    assert json.loads(text)['links_redacted'] is True
    assert import_hits(path)[0].key == hit.key
    export_hits([hit], path, include_sensitive=True)
    assert import_hits(path) == (hit,)
    assert json.loads(path.read_text(encoding='utf8'))['links_redacted'] is False
    csv_path = tmp_path / 'hits.csv'
    export_hits([hit], csv_path, format='csv')
    assert "'=evil()" in csv_path.read_text(encoding='utf8')
    assert 'secret' not in csv_path.read_text(encoding='utf8')
    assert import_hits(csv_path)[0].title == "'=evil()"


def test_origin_keys_roundtrip_and_old_csv_compatibility(tmp_path):
    aliases = ('result:' + 'ab' * 32, 'bt:' + 'cd' * 20)
    hit = ResourceHit('source', 'title', origin_keys=aliases, sources=('one', 'two'))
    for fmt in ('json', 'csv'):
        path = tmp_path / ('aliases.' + fmt)
        export_hits([hit], path, format=fmt)
        assert import_hits(path) == (hit,)
    path = tmp_path / 'aliases.csv'
    with path.open(encoding='utf-8', newline='') as f:
        reader = csv.DictReader(f)
        rows = list(reader)
        fields = [field for field in reader.fieldnames if field != 'origin_keys']
    out = io.StringIO(newline='')
    writer = csv.DictWriter(out, fieldnames=fields, extrasaction='ignore')
    writer.writeheader()
    writer.writerows(rows)
    path.write_text(out.getvalue(), encoding='utf-8')
    assert import_hits(path)[0].origin_keys == ()


def test_untrusted_alias_with_credentials_is_redacted(tmp_path):
    alias = 'https://user:password@example.test/private?token=secret'
    hit = ResourceHit('a', 'title', origin_keys=(alias,))
    for fmt in ('json', 'csv'):
        path = tmp_path / ('redacted.' + fmt)
        export_hits([hit], path, format=fmt)
        assert 'secret' not in path.read_text(encoding='utf-8')
        assert import_hits(path)[0].origin_keys == ()
        export_hits([hit], path, format=fmt, include_sensitive=True)
        assert import_hits(path)[0].origin_keys == (alias,)


def test_cancel_and_replace_failure_leave_original(tmp_path, monkeypatch):
    path = tmp_path / 'hits.json'
    path.write_text('original')
    hit = ResourceHit('a', 'x')
    with pytest.raises(ResourceExportCancelled):
        export_hits([hit], path, stop=lambda: True)
    from cozone.core import resource_export
    def fail(*args):
        raise OSError('blocked')
    monkeypatch.setattr(resource_export.durable, 'fsync_replace', fail)
    with pytest.raises(OSError):
        export_hits([hit], path)
    assert path.read_text() == 'original'
    assert list(tmp_path.iterdir()) == [path]
