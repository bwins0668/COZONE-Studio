"""T: resource SQLite storage, bounded locking, and atomic catalog provenance."""
from dataclasses import replace
import copy
import json
import sqlite3
import pytest
from cozone.core.resource_models import ApiMapping, ResourceHit, ResourceSource
from cozone.core.resource_store import (ResourceStore, make_catalog_provenance, reconcile_catalog_sources,
                                         stage_public_catalog_sources)


def test_lazy_roundtrip_and_rollback(tmp_path):
    path = tmp_path / 'independent.sqlite'
    store = ResourceStore(path)
    assert not path.exists()
    a = ResourceHit('a', 'title', 'magnet:?xt=urn:btih:' + 'ab' * 20)
    assert store.save_favorites([a]) == 1
    assert store.favorites('TITLE')[0].key == a.key
    source = ResourceSource('a', 'A', 'https://example.test/?q={keyword}')
    store.save_sources([source])
    with pytest.raises(ValueError):
        store.save_sources([source, source])
    assert store.sources() == (source,)
    assert store.remove_favorites([a.key, a.key]) == 1
    store.close()
    with pytest.raises(RuntimeError):
        store.favorites()


def test_foreign_and_future_database_untouched(tmp_path):
    path = tmp_path / 'foreign.db'
    with sqlite3.connect(path) as db:
        db.execute('create table important (value text)')
    with pytest.raises(ValueError):
        ResourceStore(path).favorites()
    with sqlite3.connect(path) as db:
        assert db.execute('pragma application_id').fetchone()[0] == 0
        assert db.execute('select count(*) from important').fetchone()[0] == 0
    path2 = tmp_path / 'future.db'
    store = ResourceStore(path2)
    store.favorites()
    with sqlite3.connect(path2) as db:
        db.execute('pragma user_version=999')
    with pytest.raises(ValueError):
        store.save_favorites([ResourceHit('a', 'x')])
    with sqlite3.connect(path2) as db:
        assert db.execute('pragma user_version').fetchone()[0] == 999


def test_mid_transaction_failure_rolls_back(tmp_path):
    path = tmp_path / 'rollback.db'
    store = ResourceStore(path)
    original = ResourceHit('original', 'original')
    store.save_favorites([original])
    with sqlite3.connect(path) as db:
        db.execute("CREATE TRIGGER refuse BEFORE INSERT ON favorites WHEN NEW.data LIKE '%refuse%' BEGIN SELECT RAISE(ABORT, 'no'); END")
    with pytest.raises(sqlite3.IntegrityError):
        store.save_favorites([ResourceHit('new', 'new'), ResourceHit('bad', 'refuse')])
    assert store.favorites() == (original.__class__.from_dict({**original.to_dict(), 'sources': ['original']}),)
    old = ResourceSource('old', 'old', 'https://example.test')
    store.save_sources([old])
    with sqlite3.connect(path) as db:
        db.execute("CREATE TRIGGER refuse_source BEFORE INSERT ON sources WHEN NEW.id = 'bad' BEGIN SELECT RAISE(ABORT, 'no'); END")
    with pytest.raises(sqlite3.IntegrityError):
        store.save_sources([ResourceSource('new', 'new', 'https://example.test'), ResourceSource('bad', 'bad', 'https://example.test')])
    assert store.sources() == (old,)


def test_readonly_write_does_not_mutate(tmp_path, monkeypatch):
    from cozone.core import resource_store
    path = tmp_path / 'readonly.db'
    store = ResourceStore(path)
    store.save_favorites([ResourceHit('a', 'before')])
    connect = sqlite3.connect
    def readonly(*args, **kwargs):
        return connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.25)
    monkeypatch.setattr(resource_store.sqlite3, 'connect', readonly)
    with pytest.raises(sqlite3.OperationalError):
        store.save_favorites([ResourceHit('b', 'after')])
    with connect(path) as db:
        assert db.execute('select count(*) from favorites').fetchone()[0] == 1


def test_locked_database_preserves_write(tmp_path):
    path = tmp_path / 'locked.db'
    store = ResourceStore(path)
    store.favorites()
    with sqlite3.connect(path) as lock:
        lock.execute('begin exclusive')
        with pytest.raises(sqlite3.OperationalError):
            store.save_favorites([ResourceHit('a', 'x')])
    assert store.favorites() == ()


def _catalog_fixture():
    builtin = ResourceSource('shared', 'Shared', 'https://old.invalid/search?q={keyword}',
        is_api=True, api=ApiMapping(name='Old', title_field='old_title'))
    removed = ResourceSource('removed', 'Removed', 'https://removed.invalid/{keyword}')
    confirmed = replace(builtin, search_url='https://new.invalid/search?q={keyword}',
        division='new result boundary', api=ApiMapping(name='New', title_field='new_title'))
    marker = make_catalog_provenance((confirmed,), (builtin, removed), {'version': 'public-fixture-2'})
    return (builtin, removed), confirmed, marker


def test_new_builtin_sources_cannot_displace_saved_64_custom_sources(tmp_path):
    from cozone.core.resource_models import MAX_SOURCES
    from cozone.core.resource_rules import additional_source_ids, load_builtin_catalog

    saved = tuple(ResourceSource(f'custom-{i}', f'Custom {i}', 'https://custom.invalid/{keyword}',
                                 enabled=bool(i % 2)) for i in range(MAX_SOURCES))
    store = ResourceStore(tmp_path / 'full-saved-catalog.sqlite')
    store.save_sources(saved)
    before = store.path.read_bytes()
    builtin = load_builtin_catalog().sources
    sources, omitted = reconcile_catalog_sources(builtin, store.sources(), additional_ids=additional_source_ids())
    assert sources == saved
    assert omitted == tuple(source.id for source in builtin)
    assert store.sources() == saved and store.path.read_bytes() == before
    candidate = (ResourceSource('new-public', 'New public', 'https://public.invalid/{keyword}'),)
    with pytest.raises(ValueError, match='数量过多'):
        stage_public_catalog_sources(sources, candidate, builtin, additional_ids=additional_source_ids())
    assert store.sources() == saved and store.path.read_bytes() == before


def test_extra_switches_custom_rules_and_confirmed_deletion_survive_public_refresh_and_reopen(tmp_path):
    public = ResourceSource('public', 'Public', 'https://old.invalid/{keyword}')
    removed = ResourceSource('removed', 'Deleted public', 'https://deleted.invalid/{keyword}')
    extra = ResourceSource('extra', 'Independent extra', 'https://extra.invalid/{keyword}')
    disabled_extra = replace(extra, enabled=False, note='retained local choice')
    custom = ResourceSource('custom', 'Custom', 'https://custom.invalid/{keyword}', enabled=False)
    initial = (replace(public, enabled=False), disabled_extra, custom)
    builtin = (public, removed, extra)
    marker = make_catalog_provenance((initial[0], disabled_extra), builtin, {'version': 'old'},
                                     additional_ids=(extra.id,))
    assert marker['source_ids'] == ['public'] and marker['baseline_builtin_ids'] == ['public', 'removed']
    equivalent = make_catalog_provenance((initial[0],), (public, removed), {'version': 'old'})
    assert marker['rules_sha256'] == equivalent['rules_sha256']
    assert marker['builtin_sha256'] == equivalent['builtin_sha256']
    path = tmp_path / 'independent-extra.sqlite'
    store = ResourceStore(path)
    store.save_catalog(initial, marker)
    refreshed = replace(public, search_url='https://new-public.invalid/{keyword}', enabled=True)
    staged = stage_public_catalog_sources(initial, (refreshed,), builtin, marker, additional_ids=(extra.id,))
    assert staged == (replace(refreshed, enabled=False), disabled_extra, custom)
    new_marker = make_catalog_provenance((staged[0],), builtin, {'version': 'new'}, additional_ids=(extra.id,))
    store.save_catalog(staged, new_marker)
    store.close()
    reopened = ResourceStore(path)
    saved, actual_marker = reopened.catalog_state()
    assert saved == staged and actual_marker == new_marker
    before = path.read_bytes()
    reconciled, omitted = reconcile_catalog_sources(builtin, saved, actual_marker, additional_ids=(extra.id,))
    assert not omitted and reconciled == staged
    assert removed.id not in {source.id for source in reconciled}
    assert reopened.catalog_state() == (saved, actual_marker) and path.read_bytes() == before


def test_public_candidate_cannot_claim_independent_source_id_or_replace_its_descriptor():
    legacy = ResourceSource('legacy', 'Legacy', 'https://new.invalid/{keyword}')
    old_legacy = replace(legacy, enabled=False, search_url='https://old.invalid/{keyword}')
    extra = ResourceSource('extra', 'Extra', 'https://extra.invalid/{keyword}')
    old_extra = replace(extra, enabled=False, note='saved custom extra descriptor')
    combined, omitted = reconcile_catalog_sources((legacy, extra), (old_legacy, old_extra),
                                                   additional_ids=(extra.id,))
    assert not omitted and combined == (replace(legacy, enabled=False), old_extra)
    with pytest.raises(ValueError, match='ID 冲突'):
        stage_public_catalog_sources(combined, (replace(extra, enabled=True),), (legacy, extra),
                                     additional_ids=(extra.id,))


def test_legacy_schema_catalog_read_does_not_create_metadata_table(tmp_path):
    path = tmp_path / 'legacy.db'
    source = ResourceSource('legacy', 'Legacy', 'https://legacy.invalid/{keyword}')
    store = ResourceStore(path)
    store.save_sources((source,))
    store.close()
    before = path.read_bytes()
    reopened = ResourceStore(path)
    assert reopened.catalog_state() == ((source,), None)
    assert reopened.sources() == (source,)
    with sqlite3.connect(path) as db:
        assert {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")} == {'sources', 'favorites'}
        assert db.execute('PRAGMA user_version').fetchone()[0] == 1
    assert path.read_bytes() == before


def test_confirmed_public_same_id_rules_and_version_survive_store_reopen(tmp_path):
    path = tmp_path / 'confirmed.db'
    builtins, confirmed, marker = _catalog_fixture()
    store = ResourceStore(path)
    store.save_catalog((confirmed,), marker)
    store.close()
    reopened = ResourceStore(path)
    sources, actual = reopened.catalog_state()
    assert sources == (confirmed,)
    assert sources[0].search_url != builtins[0].search_url
    assert sources[0].api.title_field == 'new_title'
    assert actual == marker and actual['version'] == 'public-fixture-2'
    assert actual['source_ids'] == ['shared']
    assert actual['baseline_builtin_ids'] == ['shared', 'removed']
    with sqlite3.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 1
        envelope = json.loads(db.execute('SELECT data FROM resource_metadata').fetchone()[0])
    assert envelope['provenance'] == marker and len(envelope['sha256']) == 64


def test_enabled_switches_and_added_nonpublic_sources_preserve_confirmed_origin(tmp_path):
    store = ResourceStore(tmp_path / 'switches.db')
    _builtins, confirmed, marker = _catalog_fixture()
    store.save_catalog((confirmed,), marker)
    custom = ResourceSource('custom', 'Custom', 'https://custom.invalid/{keyword}')
    switched = replace(confirmed, enabled=False)
    store.save_sources((custom, switched))
    saved, actual = store.catalog_state()
    assert saved == (custom, switched)
    assert actual == marker
    assert actual['source_ids'] == ['shared']  # custom did not inherit a public-origin claim
    store.save_sources((replace(custom, enabled=False), replace(switched, enabled=True)))
    assert store.catalog_state()[1] == marker


@pytest.mark.parametrize('change', ['rule', 'remove'])
def test_plain_source_save_cannot_relabel_changed_or_removed_public_rules(tmp_path, change):
    path = tmp_path / 'explicit-confirmation.db'
    store = ResourceStore(path)
    _builtins, confirmed, marker = _catalog_fixture()
    store.save_catalog((confirmed,), marker)
    before = path.read_bytes()
    candidate = (replace(confirmed, search_url='https://unconfirmed.invalid/{keyword}'),) if change == 'rule' else ()
    with pytest.raises(ValueError, match='来源|指纹'):
        store.save_sources(candidate)
    assert store.catalog_state() == ((confirmed,), marker)
    assert path.read_bytes() == before


def test_new_marker_table_and_sources_rollback_together_on_source_insert_failure(tmp_path):
    path = tmp_path / 'first-marker-rollback.db'
    store = ResourceStore(path)
    old = ResourceSource('legacy', 'Legacy', 'https://legacy.invalid')
    store.save_sources((old,))
    with sqlite3.connect(path) as db:
        db.execute("CREATE TRIGGER refuse_catalog BEFORE INSERT ON sources WHEN NEW.id = 'bad' BEGIN SELECT RAISE(ABORT, 'no'); END")
    bad = ResourceSource('bad', 'Bad', 'https://candidate.invalid')
    marker = make_catalog_provenance((bad,), (old,), {'version': 'candidate'})
    with pytest.raises(sqlite3.IntegrityError):
        store.save_catalog((bad,), marker)
    assert store.catalog_state() == ((old,), None)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='resource_metadata'").fetchone() is None


def test_first_metadata_create_and_sources_rollback_if_marker_insert_fails(tmp_path, monkeypatch):
    from cozone.core import resource_store
    path = tmp_path / 'first-metadata-rollback.db'
    store = ResourceStore(path)
    old = ResourceSource('legacy', 'Legacy', 'https://legacy.invalid')
    store.save_sources((old,))
    candidate = ResourceSource('candidate', 'Candidate', 'https://candidate.invalid')
    marker = make_catalog_provenance((candidate,), (old,), {'version': 'candidate'})
    connect = sqlite3.connect
    observations = []

    class FailMarkerInsert(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if sql.startswith('INSERT INTO resource_metadata'):
                observations.append('marker_insert_failed')
                raise sqlite3.OperationalError('injected marker write failure')
            result = super().execute(sql, parameters)
            if sql.startswith('CREATE TABLE IF NOT EXISTS resource_metadata'):
                observations.append('metadata_table_created')
            return result

    monkeypatch.setattr(resource_store.sqlite3, 'connect',
        lambda *args, **kwargs: connect(*args, factory=FailMarkerInsert, **kwargs))
    with pytest.raises(sqlite3.OperationalError, match='injected marker'):
        store.save_catalog((candidate,), marker)
    assert observations == ['metadata_table_created', 'marker_insert_failed']
    with connect(path) as db:
        saved = ResourceSource.from_dict(json.loads(db.execute('SELECT data FROM sources').fetchone()[0]))
        assert saved == old
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='resource_metadata'").fetchone() is None
    assert store.catalog_state() == ((old,), None)


def test_source_and_existing_marker_rollback_together_on_marker_write_failure(tmp_path):
    path = tmp_path / 'marker-rollback.db'
    store = ResourceStore(path)
    builtins, confirmed, marker = _catalog_fixture()
    store.save_catalog((confirmed,), marker)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TRIGGER refuse_marker BEFORE INSERT ON resource_metadata WHEN NEW.data LIKE '%\"version\":\"refuse\"%' BEGIN SELECT RAISE(ABORT, 'no'); END")
    changed = replace(confirmed, search_url='https://candidate.invalid/{keyword}')
    candidate = make_catalog_provenance((changed,), builtins, {'version': 'refuse'})
    with pytest.raises(sqlite3.IntegrityError):
        store.save_catalog((changed,), candidate)
    assert store.catalog_state() == ((confirmed,), marker)


def test_explicit_rollback_can_restore_legacy_sources_and_remove_public_origin(tmp_path):
    store = ResourceStore(tmp_path / 'restore-legacy.db')
    builtins, confirmed, marker = _catalog_fixture()
    store.save_sources(builtins)
    old_sources, old_marker = store.catalog_state()
    assert old_marker is None
    store.save_catalog((confirmed,), marker)
    store.save_catalog(old_sources, old_marker)
    assert store.catalog_state() == (builtins, None)


@pytest.mark.parametrize('damage', ['json', 'checksum', 'baseline', 'schema', 'origin', 'version',
                                   'duplicate_ids', 'missing_id', 'hash', 'time', 'unknown_field'])
def test_damaged_marker_refuses_reads_and_all_overwrite_actions(tmp_path, damage):
    path = tmp_path / f'damaged-{damage}.db'
    store = ResourceStore(path)
    builtins, confirmed, marker = _catalog_fixture()
    store.save_catalog((confirmed,), marker)
    with sqlite3.connect(path) as db:
        envelope = json.loads(db.execute('SELECT data FROM resource_metadata').fetchone()[0])
        if damage == 'json':
            damaged = '{malformed'
        else:
            if damage == 'checksum':
                envelope['sha256'] = '0' * 64
            elif damage == 'baseline':
                envelope['provenance']['baseline_builtin_ids'] = ['silently changed']
            else:
                target = envelope['provenance']
                if damage == 'schema':
                    target['schema'] = True
                elif damage == 'origin':
                    target['origin'] = 'unconfirmed'
                elif damage == 'version':
                    target['version'] = {'private': 'not allowed'}
                elif damage == 'duplicate_ids':
                    target['source_ids'] = ['shared', 'shared']
                elif damage == 'missing_id':
                    target['source_ids'] = ['not-saved']
                elif damage == 'hash':
                    target['rules_sha256'] = '0' * 64
                elif damage == 'time':
                    target['confirmed_at'] = '2026-11-14T12:00:00'
                else:
                    target['unknown'] = 'no implicit extension'
                # An intact envelope is still insufficient for an invalid marker.
                import hashlib
                raw = json.dumps(target, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
                envelope['sha256'] = hashlib.sha256(raw.encode('utf-8')).hexdigest()
            damaged = json.dumps(envelope, ensure_ascii=False)
        db.execute('UPDATE resource_metadata SET data=?', (damaged,))
    before = path.read_bytes()
    for action in (store.catalog_state, store.sources,
                   lambda: store.save_sources(builtins),
                   lambda: store.save_catalog((confirmed,), marker),
                   lambda: store.save_catalog(builtins, None),
                   lambda: store.save_favorites((ResourceHit('new', 'must not write'),))):
        with pytest.raises(ValueError):
            action()
        assert path.read_bytes() == before
    with sqlite3.connect(path) as db:
        actual = ResourceSource.from_dict(json.loads(db.execute('SELECT data FROM sources').fetchone()[0]))
        assert actual == confirmed


def test_candidate_provenance_is_detached_and_invalid_marker_never_replaces_old_state(tmp_path):
    store = ResourceStore(tmp_path / 'candidate.db')
    builtins, confirmed, marker = _catalog_fixture()
    store.save_catalog((confirmed,), marker)
    changed_marker = copy.deepcopy(marker)
    changed_marker['version'] = 'client mutation'
    assert store.catalog_state()[1] == marker
    invalid = dict(marker, baseline_builtin_ids=['duplicate', 'duplicate'])
    with pytest.raises(ValueError):
        store.save_catalog(builtins, invalid)
    assert store.catalog_state() == ((confirmed,), marker)
