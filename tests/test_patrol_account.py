"""Dedicated inventory terminals keep their session, not team-wide access."""
import io
import json
import time
import zipfile

from catalog.auth import AuthStore, COOKIE, PATROL_ROLE, SESSION_SECONDS, digest
from test_auth import PASSWORD, login, team


def test_persistent_patrol_is_scoped_across_restart_and_revocable(team):
    auth = team.state.auth
    owner = auth.create_user('owner', PASSWORD, temporary=False, catalog_admin=True)
    user = auth.create_user('patrol', PASSWORD, PATROL_ROLE, temporary=False)
    us, response = login(team, 'patrol')
    ca, _ = login(team, 'patrol')
    member, ordinary = login(team, 'viewer')
    assert f'Max-Age={SESSION_SECONDS}' in ordinary.headers['set-cookie']
    assert response.json()['user']['role'] == PATROL_ROLE and not user['catalog_admin']
    assert 'Max-Age=31536000' in response.headers['set-cookie']
    assert 'Max-Age=31536000' in ca.get('/api/auth/me').headers['set-cookie']
    assert ca.post('/api/store-items/stock-patrol/CA/sync').status_code == 200
    assert us.get('/api/products/images/helper.zip').status_code == 403
    package = us.get('/api/store-items/stock-patrol/helper.zip')
    assert package.status_code == 200
    assert member.get('/api/store-items/stock-patrol/helper.zip').status_code == 403
    with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
        manifest = json.loads(archive.read('manifest.json'))
        assert manifest['background']['service_worker'] == 'stock-worker.js'
        assert set(manifest['content_scripts'][0]['js']) <= set(archive.namelist())
        assert {'worker.js', 'stock-worker.js', 'bridge.js', 'popup.js', 'popup.html', 'waiting.html'} <= set(archive.namelist())
        assert not {'gallery.js', 'product.js'} & set(archive.namelist())
    assert ca.post('/api/store-items/stock-patrol/CA/claim').json() == []
    assert us.post('/api/store-items/stock-patrol/US/result', json={'failure':'cancel'}).status_code == 422
    assert us.post('/api/store-items/stock-patrol/US/claim', headers={'X-CSRF-Token':''}).status_code == 403
    for path in ['/api/products','/api/store-items','/api/admin/users','/api/admin/keepa','/api/keepa/quota','/docs']:
        assert us.get(path).status_code == 403
    for path in ['/api/admin/users', '/api/store-items/1/changes', '/api/imports']:
        assert us.post(path, json={}).status_code == 403
    with auth.catalog.connect() as db:
        assert db.execute('SELECT expires_at FROM sessions WHERE token_hash=?',
                          (digest(us.cookies[COOKIE]),)).fetchone()[0] == 0
        db.execute('UPDATE sessions SET expires_at=? WHERE user_id=?', (int(time.time())-1, 3))
    assert member.get('/api/products').status_code == 401
    assert AuthStore(auth.catalog).session(us.cookies[COOKIE])['role'] == PATROL_ROLE
    admin, _ = login(team, 'owner')
    assert us.get('/api/store-items/stock-patrol/US').status_code == 200
    assert ca.post('/api/auth/logout').status_code == 200
    assert us.get('/api/store-items/stock-patrol/US').status_code == 200
    path = f"/api/admin/users/{user['id']}"
    assert admin.patch(path, json={'role':'admin','active':True}).status_code == 403
    assert admin.patch(path, json={'role':PATROL_ROLE,'active':False}).status_code == 200
    assert us.get('/api/store-items/stock-patrol/US').status_code == 401
    assert admin.patch(path, json={'role':PATROL_ROLE,'active':True}).status_code == 200
    again, _ = login(team, 'patrol')
    auth.reset_password(user['id'], 'changed-passphrase-123', owner['id'])
    assert again.get('/api/store-items/stock-patrol/US').status_code == 401


def test_patrol_creation_and_temporary_password(team):
    member, _ = login(team, 'editor')
    data = dict(username='patrol', password=PASSWORD, role=PATROL_ROLE)
    assert member.post('/api/admin/users', json=data).status_code == 403
    team.state.auth.create_user('owner', PASSWORD, temporary=False, catalog_admin=True)
    admin, _ = login(team, 'owner')
    user = admin.post('/api/admin/users', json=data).json()
    assert user['must_change_password'] and user['role'] == PATROL_ROLE
    assert member.patch(f"/api/admin/users/{user['id']}", json={'role':PATROL_ROLE,'active':False}).status_code == 403
    assert admin.patch('/api/admin/users/2', json={'role':PATROL_ROLE,'active':True}).status_code == 403
    temporary, response = login(team, 'patrol')
    assert f'Max-Age={SESSION_SECONDS}' in response.headers['set-cookie']
    assert temporary.get('/api/store-items/stock-patrol/US').status_code == 403
    assert temporary.post('/api/auth/password', json={'old_password':PASSWORD,'new_password':'fresh-passphrase-123'}).status_code == 200
    permanent = temporary.post('/api/auth/login', json={'username':'patrol','password':'fresh-passphrase-123'})
    assert 'Max-Age=31536000' in permanent.headers['set-cookie']
    assert temporary.get('/api/store-items/stock-patrol/US').status_code == 200
