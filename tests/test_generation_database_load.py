"""Batch-sized source checks and empty identifier pools must not amplify DB work."""
import json

import pytest
from fastapi import HTTPException

from catalog.walmart_publishing import unchanged_sources
from catalog.listing_prerequisites import pool_assignment
from catalog.database import write_lock
from test_walmart_publishing import publishing
from test_giga_prelisting import warehouse
from test_giga import settings
from test_walmart_accounts import vault


class SourceDB:
    def __init__(self, items):
        self.values = {i['listing_id']: i['source_digest'] for i in items}
        self.calls = []

    def execute(self, query, args):
        self.calls.append((query, args))
        return [{'id': lid, 'digest': self.values[lid]} for lid in args if lid in self.values]


def test_large_batch_source_check_still_detects_changes_with_two_queries():
    basis = {'items': [{'listing_id': str(i), 'source_digest': 'digest-' + str(i)} for i in range(544)]}
    stored = {'basis_json': json.dumps(basis)}
    db = SourceDB(basis['items'])
    assert unchanged_sources(db, stored) == basis
    assert len(db.calls) == 2
    assert all(len(args) <= 400 for _, args in db.calls)
    db.values['543'] = 'changed'
    with pytest.raises(HTTPException, match='来源'):
        unchanged_sources(db, stored)
    del db.values['543']
    with pytest.raises(HTTPException, match='来源'):
        unchanged_sources(db, stored)


def test_empty_and_unrelated_identifier_pools_skip_history_reads(publishing):
    client, catalog, *_ = publishing
    class Tracked:
        def __init__(self, db):
            self.db, self.queries = db, []
        def execute(self, query, args=()):
            self.queries.append(query)
            return self.db.execute(query, args)
    with catalog.connect() as db:
        write_lock(db)
        tracked = Tracked(db)
        assert pool_assignment(tracked, 'GigaB2B', 'W1', 'NewBrand') is None
        assert not any('walmart_listing_documents' in q for q in tracked.queries)
    from test_listing_preparation import code
    assert client.post('/api/walmart/identifiers', json={'items': [code(brand='Other')]}).status_code == 200
    with catalog.connect() as db:
        write_lock(db)
        tracked = Tracked(db)
        assert pool_assignment(tracked, 'GigaB2B', 'W1', 'NewBrand') is None
        assert not any('walmart_listing_documents' in q for q in tracked.queries)


@pytest.mark.parametrize('kind,reason', [
    ('pool', 'pool_timeout'), ('queue', 'pool_queue_full'),
    ('lock', 'lock_timeout'), ('query', 'query_canceled'),
])
def test_database_diagnostics_distinguish_waits_without_logging_driver_details(kind, reason, caplog):
    from contextlib import contextmanager
    from types import SimpleNamespace
    import psycopg
    from psycopg_pool import PoolTimeout, TooManyRequests
    from catalog.db import Catalog
    from catalog.database import DatabaseBusy
    errors = {'pool': PoolTimeout, 'queue': TooManyRequests,
              'lock': psycopg.errors.LockNotAvailable, 'query': psycopg.errors.QueryCanceled}
    @contextmanager
    def connection():
        raise errors[kind]('private-dsn-and-sql')
        yield
    catalog = Catalog.__new__(Catalog)
    catalog.postgres = True
    catalog.pool = lambda: SimpleNamespace(connection=connection)
    with pytest.raises(DatabaseBusy):
        with catalog.connect():
            pytest.fail('must not enter a failed connection')
    assert f'reason={reason}' in caplog.text
    assert 'private-dsn-and-sql' not in caplog.text
