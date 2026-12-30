"""Server-side sessions and role checks for an explicitly enabled team deployment."""
import hashlib
import re
import secrets
import time
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from .database import INTEGRITY_ERRORS, write_lock, insert_id

COOKIE = 'catalog_session'
SESSION_SECONDS = 12 * 60 * 60
ITERATIONS = 600_000
PATROL_ROLE = 'stock_patrol'
ROLES = {'admin', 'editor', 'viewer', PATROL_ROLE}
# Browser persistence is renewed on startup and during the hourly shop sync check.
PATROL_COOKIE_SECONDS = 365 * 86400


def patrol_access(method, path):
    if method == 'POST':
        return path in {'/api/auth/logout', '/api/auth/password'} or bool(re.fullmatch(
            r'/api/store-items/stock-patrol/(US|CA)/(sync|claim|result|heartbeat)', path))
    return method == 'GET' and (path in ('/api/store-items/stock-patrol/helper.zip', '/api/store-items/stock-patrol/monitor') or bool(re.fullmatch(
        r'/api/store-items/stock-patrol/(US|CA)', path)))


def session_cookie(response, token, secure, persistent):
    response.set_cookie(COOKIE, token, max_age=PATROL_COOKIE_SECONDS if persistent else SESSION_SECONDS,
                        httponly=True, secure=secure, samesite='strict', path='/')


def password_hash(password):
    if not 12 <= len(password) <= 256:
        raise ValueError('密码须为 12–256 个字符')
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), ITERATIONS).hex()
    return f'pbkdf2_sha256${ITERATIONS}${salt}${digest}'


def password_matches(password, stored):
    algorithm, count, salt, expected = stored.split('$')
    if algorithm != 'pbkdf2_sha256':
        return False
    actual = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), int(count)).hex()
    return secrets.compare_digest(actual, expected)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def public_user(row):
    return {k: row[k] for k in ('id', 'username', 'active', 'must_change_password')} | {
        'role': row['role'], 'catalog_admin': bool(row['catalog_admin'])}


class AuthStore:
    def __init__(self, catalog):
        self.catalog = catalog
        self.dummy_hash = password_hash(secrets.token_urlsafe(32))
        if catalog.postgres:
            with catalog.connect() as db:
                write_lock(db, 'auth')
                db.execute("UPDATE users SET role='admin' WHERE role NOT IN ('admin',?)", (PATROL_ROLE,))
            return  # Versioned PostgreSQL schema is initialized by Catalog.
        with catalog.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS users(
                    id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL, role TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    must_change_password INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS sessions(
                    token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
                    csrf_token TEXT NOT NULL, expires_at INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS session_user ON sessions(user_id);
                CREATE TABLE IF NOT EXISTS auth_attempts(
                    key TEXT PRIMARY KEY, started INTEGER NOT NULL, attempts INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS audit_events(
                    id INTEGER PRIMARY KEY, at INTEGER NOT NULL, actor_id INTEGER,
                    action TEXT NOT NULL, target TEXT NOT NULL);
                INSERT OR IGNORE INTO migrations VALUES(2);
            ''')
            if 'catalog_admin' not in {row['name'] for row in db.execute('PRAGMA table_info(users)')}:
                db.execute('ALTER TABLE users ADD COLUMN catalog_admin INTEGER NOT NULL DEFAULT 0')
            db.execute("UPDATE users SET role='admin' WHERE role NOT IN ('admin',?)", (PATROL_ROLE,))

    def audit(self, db, actor, action, target=''):
        db.execute('INSERT INTO audit_events(at,actor_id,action,target) VALUES(?,?,?,?)',
                   (int(time.time()), actor, action, str(target)))

    def create_user(self, username, password, role='viewer', actor=None, temporary=True, *, catalog_admin=False):
        if catalog_admin and actor is not None:
            raise ValueError('商品库管理员只能通过服务器创建新账号')
        username = username.strip().lower()
        if not re.fullmatch(r'[a-z0-9][a-z0-9_.-]{2,63}', username):
            raise ValueError('账号须为 3–64 位小写英文字母、数字、点、横线或下划线')
        role = PATROL_ROLE if role == PATROL_ROLE else 'admin'
        if role == PATROL_ROLE and catalog_admin:
            raise ValueError('巡检专用账号不能兼任商品库管理员')
        hashed = password_hash(password)
        try:
            with self.catalog.connect() as db:
                write_lock(db, 'auth')
                if role == PATROL_ROLE and actor is not None:
                    self.require_catalog_admin(db, actor)
                user_id = insert_id(db, 'INSERT INTO users(username,password_hash,role,must_change_password,catalog_admin) VALUES(?,?,?,?,?)',
                                    (username, hashed, role, int(temporary), int(catalog_admin)))
                action = 'catalog_admin.create' if catalog_admin else 'user.create'
                self.audit(db, actor, 'stock_patrol.create' if role == PATROL_ROLE else action, username)
                return public_user(db.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone())
        except INTEGRITY_ERRORS as exc:
            raise ValueError('账号已经存在') from exc

    def login(self, username, password, ip):
        username = username.strip().lower()
        now = int(time.time())
        # Bound both one account across IPs and many accounts from one IP.
        keys = [(digest('user:' + username), 10), (digest('ip:' + ip), 60)]
        blocked = False
        with self.catalog.connect() as db:
            write_lock(db, 'auth')
            db.execute('DELETE FROM auth_attempts WHERE started < ?', (now - 900,))
            for key, limit in keys:
                db.execute('INSERT INTO auth_attempts VALUES(?,?,1) ON CONFLICT(key) DO UPDATE SET attempts=auth_attempts.attempts+1', (key, now))
                count = db.execute('SELECT attempts FROM auth_attempts WHERE key=?', (key,)).fetchone()[0]
                blocked |= count > limit
            row = db.execute('SELECT * FROM users WHERE username=?', (username,)).fetchone()
        if blocked:
            raise HTTPException(429, '登录尝试过多，请在 15 分钟后重试', headers={'Retry-After': '900'})
        valid = password_matches(password, row['password_hash'] if row else self.dummy_hash)
        if not valid or not row or not row['active']:
            raise HTTPException(401, '账号或密码错误')
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self.catalog.connect() as db:
            write_lock(db, 'auth')
            # Recheck under the write lock so disable/reset cannot race a login.
            current = db.execute('SELECT * FROM users WHERE id=?', (row['id'],)).fetchone()
            if not current['active'] or current['password_hash'] != row['password_hash']:
                raise HTTPException(401, '账号或密码错误')
            # Zero is non-expiring only for a dedicated patrol account with a permanent password.
            persistent = current['role'] == PATROL_ROLE and not current['must_change_password']
            db.execute('DELETE FROM sessions WHERE expires_at <> 0 AND expires_at <= ?', (now,))
            db.execute('INSERT INTO sessions VALUES(?,?,?,?)',
                       (digest(token), row['id'], csrf, 0 if persistent else now + SESSION_SECONDS))
            db.execute('DELETE FROM auth_attempts WHERE key=?', (keys[0][0],))
            self.audit(db, row['id'], 'login')
        return token, csrf, public_user(current)

    def session(self, token):
        if not token or len(token) > 128:
            return None
        with self.catalog.connect() as db:
            row = db.execute('''SELECT users.*, sessions.csrf_token FROM sessions JOIN users ON users.id=sessions.user_id
                WHERE token_hash=? AND active=1 AND (expires_at>? OR
                    (expires_at=0 AND role=? AND must_change_password=0))''',
                             (digest(token), int(time.time()), PATROL_ROLE)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def require_catalog_admin(db, actor):
        if not db.execute('SELECT 1 FROM users WHERE id=? AND catalog_admin=1 AND active=1',
                          (actor,)).fetchone():
            raise HTTPException(403, '仅商品库管理员可维护巡检专用账号')

    def update_user(self, user_id, role, active, actor):
        with self.catalog.connect() as db:
            write_lock(db, 'auth')
            row = db.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
            if not row:
                raise HTTPException(404, '账号不存在')
            if row['catalog_admin']:
                raise HTTPException(403, '不能在团队页面修改商品库管理员状态')
            if row['role'] == PATROL_ROLE:
                self.require_catalog_admin(db, actor)
            if (row['role'] == PATROL_ROLE) != (role == PATROL_ROLE):
                raise HTTPException(403, '不能在巡检专用账号与普通账号之间转换')
            role = row['role']
            if (role != PATROL_ROLE and row['active'] and not active and db.execute(
                    'SELECT COUNT(*) FROM users WHERE active=1 AND role<>?', (PATROL_ROLE,)).fetchone()[0] <= 1):
                raise HTTPException(409, '必须保留至少一个启用账号')
            db.execute('UPDATE users SET role=?,active=? WHERE id=?', (role, int(active), user_id))
            db.execute('DELETE FROM sessions WHERE user_id=?', (user_id,))
            self.audit(db, actor, 'user.update', f'{user_id}:{role}:{active}')

    def reset_password(self, user_id, new_password, actor):
        """团队成员重置账号密码，原子撤销旧会话，审计仅记录账号 ID。"""
        hashed = password_hash(new_password)
        with self.catalog.connect() as db:
            write_lock(db, 'auth')
            if not db.execute('SELECT id FROM users WHERE id=?', (user_id,)).fetchone():
                raise HTTPException(404, '账号不存在')
            if actor != user_id and not db.execute(
                    'SELECT 1 FROM users WHERE id=? AND catalog_admin=1 AND active=1', (actor,)).fetchone():
                raise HTTPException(403, '只有商品库管理员可以重置其他成员密码')
            db.execute('UPDATE users SET password_hash=?,must_change_password=? WHERE id=?',
                       (hashed, int(user_id != actor), user_id))
            db.execute('DELETE FROM sessions WHERE user_id=?', (user_id,))
            self.audit(db, actor, 'password.reset', user_id)

    # 验证旧密码后写入新密码，撤销此前设备上的会话。
    def change_password(self, user_id, old_password, new_password):
        hashed = password_hash(new_password)
        with self.catalog.connect() as db:
            write_lock(db, 'auth')
            row = db.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
            if not password_matches(old_password, row['password_hash']):
                raise HTTPException(400, '当前密码不正确')
            if password_matches(new_password, row['password_hash']):
                raise HTTPException(400, '新密码不能与当前密码相同')
            db.execute('UPDATE users SET password_hash=?,must_change_password=0 WHERE id=?', (hashed, user_id))
            db.execute('DELETE FROM sessions WHERE user_id=?', (user_id,))
            self.audit(db, user_id, 'password.change')


class LoginInput(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class NewUser(LoginInput):
    role: Literal['admin', 'editor', 'viewer', 'stock_patrol'] = 'viewer'


class UpdateUser(BaseModel):
    role: Literal['admin', 'editor', 'viewer', 'stock_patrol']
    active: bool


class PasswordInput(BaseModel):
    old_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=12, max_length=256)


class ResetPasswordInput(BaseModel):
    """团队管理页提交新密码，长度策略由共用的密码哈希函数校验。"""
    new_password: str


# 生成团队模式的登录、会话及管理员账号维护路由。
def auth_routes(store, secure_cookie):
    router = APIRouter()

    @router.get('/api/auth/me')
    def me(request: Request, response: Response):
        if not store:
            return {'enabled': False, 'user': None, 'csrf': ''}
        token = request.cookies.get(COOKIE)
        user = store.session(token)
        if user and user['role'] == PATROL_ROLE and not user['must_change_password']:
            session_cookie(response, token, secure_cookie, True)
        return {'enabled': True, 'user': public_user(user) if user else None, 'csrf': user['csrf_token'] if user else ''}

    @router.post('/api/auth/login')
    def login(data: LoginInput, request: Request, response: Response):
        if not store:
            raise HTTPException(404)
        token, csrf, user = store.login(data.username, data.password, request.client.host if request.client else 'unknown')
        with store.catalog.connect() as db:
            db.execute('DELETE FROM sessions WHERE token_hash=?', (digest(request.cookies.get(COOKIE, '')),))
        session_cookie(response, token, secure_cookie, user['role'] == PATROL_ROLE and not user['must_change_password'])
        return {'enabled': True, 'user': user, 'csrf': csrf}

    @router.post('/api/auth/logout')
    def logout(request: Request, response: Response):
        with store.catalog.connect() as db:
            db.execute('DELETE FROM sessions WHERE token_hash=?', (digest(request.cookies.get(COOKIE, '')),))
            store.audit(db, request.state.user['id'], 'logout')
        response.delete_cookie(COOKIE, secure=secure_cookie, httponly=True, samesite='strict', path='/')
        return {'ok': True}

    @router.post('/api/auth/password')
    def change_password(data: PasswordInput, request: Request, response: Response):
        store.change_password(request.state.user['id'], data.old_password, data.new_password)
        response.delete_cookie(COOKIE, secure=secure_cookie, httponly=True, samesite='strict', path='/')
        return {'ok': True}

    @router.get('/api/admin/users')
    def users():
        with store.catalog.connect() as db:
            return [public_user(row) for row in db.execute('SELECT * FROM users ORDER BY id')]

    @router.post('/api/admin/users')
    def create(data: NewUser, request: Request):
        try:
            return store.create_user(data.username, data.password, data.role, request.state.user['id'])
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @router.patch('/api/admin/users/{user_id}')
    def update(user_id: int, data: UpdateUser, request: Request):
        store.update_user(user_id, data.role, data.active, request.state.user['id'])
        return {'ok': True}

    @router.post('/api/admin/users/{user_id}/password')
    def reset_password(user_id: int, data: ResetPasswordInput, request: Request, response: Response):
        """重置成员密码。自身改密后清除 Cookie，其他成员下次登录需修改临时密码。"""
        actor = request.state.user['id']
        try:
            store.reset_password(user_id, data.new_password, actor)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        if user_id == actor:
            response.delete_cookie(COOKIE, secure=secure_cookie, httponly=True, samesite='strict', path='/')
        return {'ok': True}

    # 读取近期账号操作的审计记录，供管理员追溯。
    # HTTP 接口 GET /api/admin/audit。
    @router.get('/api/admin/audit')
    def audit():
        with store.catalog.connect() as db:
            return [dict(row) for row in db.execute('''SELECT audit_events.*,users.username FROM audit_events
                LEFT JOIN users ON actor_id=users.id ORDER BY audit_events.id DESC LIMIT 200''')]

    return router
