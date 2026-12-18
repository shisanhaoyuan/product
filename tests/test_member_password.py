"""成员管理重置密码需撤销旧会话，并且回执和审计不能泄露密码。"""
from fastapi.testclient import TestClient

from test_auth import ORIGIN, PASSWORD, login, team

NEW_PASSWORD = 'replacement-password-12345'


def password_admin(team):
    team.state.auth.create_user('catalog_admin', PASSWORD, temporary=False, catalog_admin=True)
    return login(team, 'catalog_admin')[0]


def test_member_reset_revokes_sessions_and_requires_password_change(team):
    operator = password_admin(team)
    member, _ = login(team, 'editor')
    other_device, _ = login(team, 'editor')
    response = operator.post('/api/admin/users/2/password', json={'new_password': NEW_PASSWORD})
    assert response.status_code == 200
    assert member.get('/api/products').status_code == 401
    assert other_device.get('/api/products').status_code == 401
    assert member.post('/api/auth/login', json={'username': 'editor', 'password': PASSWORD}).status_code == 401
    result = member.post('/api/auth/login', json={'username': 'editor', 'password': NEW_PASSWORD})
    assert result.status_code == 200
    assert result.json()['user']['must_change_password'] == 1
    for path in ('/api/admin/users', '/api/admin/audit'):
        result = operator.get(path)
        assert result.status_code == 200
        assert NEW_PASSWORD not in result.text and 'pbkdf2_sha256$' not in result.text
    with team.state.catalog.connect() as db:
        event = db.execute("SELECT actor_id,target FROM audit_events WHERE action='password.reset'").fetchone()
        assert event['actor_id'] == 4 and event['target'] == '2'


def test_reset_self_logs_out_and_accepts_new_password(team):
    client, _ = login(team)
    result = client.post('/api/admin/users/1/password', json={'new_password': NEW_PASSWORD})
    assert result.status_code == 200 and 'Max-Age=0' in result.headers['set-cookie']
    assert client.get('/api/products').status_code == 401
    result = client.post('/api/auth/login', json={'username': 'admin', 'password': NEW_PASSWORD})
    assert result.status_code == 200 and result.json()['user']['must_change_password'] == 0


def test_reset_checks_session_csrf_input_and_account(team):
    client, _ = login(team)
    body = {'new_password': NEW_PASSWORD}
    path = '/api/admin/users/2/password'
    outsider = TestClient(team, base_url=ORIGIN, headers={'Origin': ORIGIN})
    assert outsider.post(path, json=body).status_code == 401
    assert client.post(path, json=body, headers={'X-CSRF-Token': ''}).status_code == 403
    for value in ('short', 'a' * 257):
        assert client.post(path, json={'new_password': value}).status_code == 400
    malformed = client.post(path, json={'new_password': {'secret': NEW_PASSWORD}})
    assert malformed.status_code == 422 and NEW_PASSWORD not in malformed.text
    assert client.post('/api/admin/users/99999/password', json=body).status_code == 404
    # 校验失败没有更改成员密码。
    login(team, 'editor')


def test_reset_disabled_account_does_not_enable_it(team):
    client = password_admin(team)
    assert client.patch('/api/admin/users/2', json={'role': 'admin', 'active': False}).status_code == 200
    assert client.post('/api/admin/users/2/password', json={'new_password': NEW_PASSWORD}).status_code == 200
    member = TestClient(team, base_url=ORIGIN, headers={'Origin': ORIGIN})
    assert member.post('/api/auth/login', json={'username': 'editor', 'password': NEW_PASSWORD}).status_code == 401
