import asyncio

import httpx
from fastapi import FastAPI

from catalog.concurrency import AdmissionMiddleware, RequestGate, busy_response, request_lane


def test_collector_control_lane_stays_available_during_heavy_work():
    base = '/api/integrations/amazon-collector/jobs/job/'
    for action in ('heartbeat', 'claim', 'progress', 'pause', 'cancel'):
        assert request_lane(dict(method='POST', path=base + action)) == 'source_session'
    assert request_lane(dict(method='POST', path=base + 'page')) == 'work'

    async def scenario():
        app = FastAPI()
        gate = RequestGate(active=8, waiting=0, work=1)
        app.add_middleware(AdmissionMiddleware, gate=gate)
        calls = []

        @app.post(base + '{action}')
        async def action(action: str):
            calls.append(action)
            return {'ok': True}

        async with gate.enter('work'):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
                responses = await asyncio.gather(*(client.post(base + 'heartbeat') for _ in range(5)))
                assert all(r.status_code == 200 for r in responses)
                rejected = await client.post(base + 'page')
                assert rejected.status_code == 503
                assert rejected.json()['code'] == 'admission_busy'
                assert rejected.headers['x-request-not-started'] == '1'
                assert 'page' not in calls
        assert gate.active.total() == 0
    asyncio.run(scenario())


def test_database_failure_does_not_claim_no_work_started():
    response = busy_response('database')
    assert 'x-request-not-started' not in response.headers
    assert b'database_busy' in response.body
    assert busy_response('database', not_started=True).headers['x-request-not-started'] == '1'
