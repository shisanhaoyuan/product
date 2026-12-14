import hashlib
import json

import pytest

from catalog.db import Catalog, encoded
from catalog.import_sources import US_SOURCE_ALIASES, initialize
from catalog.models import ImportBundle, ImportContext
from test_catalog import listing


def bundle(items, namespace='digitemperor', context=None):
    return ImportBundle(namespace=namespace, label='US import', listings=items, import_context=context)


@pytest.mark.parametrize('source', US_SOURCE_ALIASES)
def test_alias_import_and_retry_keep_identity_and_receipt(tmp_path, source):
    catalog = Catalog(tmp_path / 'catalog.db')
    item = listing(source=source)
    context = ImportContext(batch_id='00000000-0000-0000-0000-000000000001',
                            file_id='00000000-0000-0000-0000-000000000002',
                            name='US', kind='files', path='US.json')
    incoming = bundle([item], context=context)
    first = catalog.ingest(incoming)
    assert first['created'] == 1
    assert catalog.ingest(incoming) == first
    assert item.source == source  # Caller input and original request digest stay stable.
    assert catalog.ingest(bundle([item]))['unchanged'] == 1
    assert catalog.ingest(bundle([item.model_copy(update={'source': 'Amazon'})]))['unchanged'] == 1
    assert catalog.stats('Amazon')['listings'] == 1
    assert catalog.stats('Amazon')['variants'] == 1
    assert catalog.stats(source)['listings'] == 0
    assert catalog.find(source='Amazon')['items'][0]['source'] == 'Amazon'


@pytest.mark.parametrize('source,namespace', [
    ('Amazon_CA', 'digitemperor'), ('collectListing', 'digitemperor'),
    ('ERP', 'digitemperor'), ('GigaB2B', 'digitemperor'),
    ('Walmart 在线Listing', 'other'),
])
def test_unconfirmed_sources_are_unchanged(tmp_path, source, namespace):
    catalog = Catalog(tmp_path / 'catalog.db')
    catalog.ingest(bundle([listing(source=source)], namespace))
    assert catalog.find(source=source)['total'] == 1
    assert catalog.stats('Amazon')['listings'] == 0


def seed_legacy(catalog, monkeypatch):
    import catalog.import_sources as sources
    # Create the exact legacy state through the old ingestion behavior.
    with monkeypatch.context() as patch:
        patch.setattr(sources, 'canonical_source', lambda namespace, source: source)
        items = [listing()]
        for index, source in enumerate(US_SOURCE_ALIASES):
            items.append(listing(source=source).model_copy(update={'external_id': f'legacy-{index}'}))
        catalog.ingest(bundle(items))
    lids = {item.external_id: hashlib.sha256(f'digitemperor:{item.external_id}'.encode()).hexdigest()[:24]
            for item in items}
    with catalog.connect() as db:
        db.execute('DELETE FROM migrations WHERE version=28')
        rows = db.execute('SELECT id,digest FROM listings ORDER BY id').fetchall()
        for row in rows:
            changes = [{'variant_sku': '', 'field': 'copy.title', 'key': '', 'value': 'Manual title'},
                       {'variant_sku': '', 'field': '_manual_review', 'value': {
                           'source_digest': row['digest'], 'complete': True}}]
            db.execute('INSERT INTO product_edits VALUES(?,?,?,?,?)',
                       (row['id'], 1, row['digest'], encoded(changes), '2026-12-14T00:00:00+00:00'))
            catalog.refresh(db, row['id'])
        snapshots = [tuple(r[k] for k in r.keys()) for r in db.execute('SELECT listing_id,digest,data_json FROM snapshots ORDER BY id')]
        imports = [tuple(r[k] for k in r.keys()) for r in db.execute('SELECT digest,result_json FROM imports ORDER BY id')]
    return items, lids, snapshots, imports


def test_migration_reuses_product_and_preserves_edits_history_and_ids(tmp_path, monkeypatch):
    path = tmp_path / 'catalog.db'
    catalog = Catalog(path)
    items, lids, snapshots, imports = seed_legacy(catalog, monkeypatch)
    # Normal startup applies the migration, also on PostgreSQL parity runs.
    catalog.close()
    catalog = Catalog(path)
    stats = catalog.stats('Amazon')
    assert stats['listings'] == 3 and stats['variants'] == 3 and stats['products'] == 1
    for item in items:
        product = catalog.get(lids[item.external_id])
        assert product['source'] == 'Amazon'
        assert product['copy']['title'] == 'Manual title'
        assert not product['local_edit']['source_changed']
        assert product['manual_review']['valid']
        assert product['variants'][0]['price'] == '30.99'
    assert catalog.ingest(bundle(items))['unchanged'] == 3
    with catalog.connect() as db:
        assert [tuple(r[k] for k in r.keys()) for r in db.execute('SELECT listing_id,digest,data_json FROM snapshots ORDER BY id')] == snapshots
        assert [tuple(r[k] for k in r.keys()) for r in db.execute('SELECT digest,result_json FROM imports ORDER BY id')][:1] == imports
        assert db.execute('SELECT COUNT(DISTINCT product_id) FROM listings').fetchone()[0] == 1
        before = [tuple(r[k] for k in r.keys()) for r in db.execute('SELECT id,digest FROM listings ORDER BY id')]
        initialize(db, catalog.postgres)
        assert [tuple(r[k] for k in r.keys()) for r in db.execute('SELECT id,digest FROM listings ORDER BY id')] == before


def test_migration_rolls_back_on_inconsistent_source(tmp_path, monkeypatch):
    catalog = Catalog(tmp_path / 'catalog.db')
    _, lids, _, _ = seed_legacy(catalog, monkeypatch)
    with catalog.connect() as db:
        row = db.execute('SELECT data_json FROM listings WHERE id=?', (lids['legacy-1'],)).fetchone()
        data = json.loads(row[0])
        data['source'] = 'Amazon_CA'
        db.execute('UPDATE listings SET data_json=? WHERE id=?', (encoded(data), lids['legacy-1']))
        before = [tuple(r[k] for k in r.keys()) for r in db.execute('SELECT id,product_id,digest FROM listings ORDER BY id')]
    with pytest.raises(ValueError, match='不一致'):
        with catalog.connect() as db:
            initialize(db, catalog.postgres)
    with catalog.connect() as db:
        assert [tuple(r[k] for k in r.keys()) for r in db.execute('SELECT id,product_id,digest FROM listings ORDER BY id')] == before
        assert not db.execute('SELECT 1 FROM migrations WHERE version=28').fetchone()


def test_migration_processes_multiple_pages_and_keeps_stale_edits_stale(tmp_path, monkeypatch):
    import catalog.import_sources as sources
    catalog = Catalog(tmp_path / 'catalog.db')
    with monkeypatch.context() as patch:
        patch.setattr(sources, 'canonical_source', lambda namespace, source: source)
        items = [listing(source=US_SOURCE_ALIASES[i % 2]).model_copy(update={'external_id': f'legacy-{i}'})
                 for i in range(205)]
        catalog.ingest(bundle(items))
    with catalog.connect() as db:
        lid = db.execute('SELECT id FROM listings ORDER BY id LIMIT 1').fetchone()[0]
        changes = [{'variant_sku': '', 'field': 'copy.title', 'key': '', 'value': 'Stale edit'},
                   {'field': '_manual_review', 'value': {'source_digest': 'stale', 'complete': True}}]
        db.execute('INSERT INTO product_edits VALUES(?,?,?,?,?)',
                   (lid, 1, 'stale', encoded(changes), '2026-12-14T00:00:00+00:00'))
        db.execute('DELETE FROM migrations WHERE version=28')
        initialize(db, catalog.postgres)
    assert catalog.stats('Amazon')['listings'] == 205
    product = catalog.get(lid)
    assert product['copy']['title'] == 'Stale edit'
    assert product['local_edit']['source_changed']
    assert not product['manual_review']['valid']
