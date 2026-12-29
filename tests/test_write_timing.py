import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import Response

from catalog.database import write_lock
from catalog.write_timing import WriteTimingMiddleware, current
from deploy.write_times import summarize
from test_storage import pg


def test_write_report_isolates_errors_and_never_logs_input(caplog):
    caplog.set_level(logging.INFO, logger='uvicorn.error')
    app = FastAPI()
    app.add_middleware(WriteTimingMiddleware)

    @app.patch('/api/item/{key}')
    def update(key: str):
        if key == 'broken':
            raise RuntimeError('private')
        return Response(status_code=409, headers={'Server-Timing': 'write;dur=11'})

    client = TestClient(app, raise_server_exceptions=False)
    reply = client.patch('/api/item/private?test=private', json={'title': 'private'})
    assert reply.status_code == 409
    assert 'write;dur=11' in reply.headers['server-timing'] and 'app;dur=' in reply.headers['server-timing']
    assert client.patch('/api/item/broken').status_code == 500
    assert 'server-timing' not in client.get('/api/item/private').headers
    records = [m for m in caplog.messages if m.startswith('WriteTiming ')]
    assert len(records) == 2 and 'private' not in str(records)
    assert [r[0] for r in summarize(records)] == [('PATCH', '/api/item/{key}', code) for code in (409, 500)]


@pytest.mark.storage_integration
def test_pg_request_combines_connections_and_separates_background_transactions(pg, caplog):
    caplog.set_level(logging.INFO, logger='uvicorn.error')
    app = FastAPI()
    app.add_middleware(WriteTimingMiddleware)

    @app.post('/api/save')
    def save():
        with pg.connect() as db:
            write_lock(db)
            db.execute('SELECT pg_sleep(0.01)')
        with pg.connect() as db:
            db.execute("UPDATE listing_stores SET name=name")
        return {}

    client = TestClient(app)
    assert client.post('/api/save').status_code == 200
    assert current.get() is None
    with pg.connect() as db:
        db.execute("UPDATE listing_stores SET name=name")
    http, tx = list(summarize(caplog.messages))
    assert http[0] == ('POST', '/api/save', 200)
    assert http[-1][3] > 0 and http[-1][4] >= 10 and http[-1][-1] == 7
    assert tx[0][0] == 'TX' and tx[-1][-1] == 3
