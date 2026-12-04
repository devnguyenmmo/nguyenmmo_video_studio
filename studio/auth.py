"""Website users and video credits; independent from Muse service accounts."""
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from flask import abort, g, jsonify, redirect, render_template, request, session
from werkzeug.security import check_password_hash, generate_password_hash
from flask.sessions import SecureCookieSessionInterface


class StudioSessionInterface(SecureCookieSessionInterface):
    def get_cookie_secure(self, app):
        return request.host in {'auto4chat.site', 'www.auto4chat.site'} or super().get_cookie_secure(app)


class StudioAuth:
    FEATURES = {'workflow': 'Quy trình', 'video': 'Tạo video', 'image': 'Tạo ảnh',
                'prompt': 'Tạo prompt', 'image_edit': 'Sửa ảnh', 'audio': 'Tạo audio'}
    DEFAULT_PERMISSIONS = ['workflow', 'video', 'image', 'prompt', 'audio']

    def __init__(self, app, path):
        self.path = str(path)
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    password TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user',
                    status TEXT NOT NULL DEFAULT 'pending', credits INTEGER NOT NULL DEFAULT 0 CHECK(credits >= 0),
                    version INTEGER NOT NULL DEFAULT 1, must_change INTEGER NOT NULL DEFAULT 0,
                    created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS usage (
                    job_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
                    units INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'reserved',
                    sent INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS job_stats (
                    job_id TEXT PRIMARY KEY, media_kind TEXT NOT NULL, status TEXT NOT NULL,
                    finished REAL, elapsed REAL, outputs INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS muse_job_stats (
                    job_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, finished REAL NOT NULL,
                    media_kind TEXT NOT NULL, outputs INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS muse_job_stats_account_date ON muse_job_stats(account_id, finished);
                CREATE TABLE IF NOT EXISTS submissions (
                    user_id INTEGER NOT NULL, key TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending', result TEXT,
                    PRIMARY KEY(user_id, key));
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY, actor INTEGER, user_id INTEGER, action TEXT NOT NULL,
                    amount INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '', created REAL NOT NULL,
                    key TEXT, UNIQUE(actor, key));
                CREATE TABLE IF NOT EXISTS attempts (key TEXT PRIMARY KEY, count INTEGER NOT NULL, started REAL NOT NULL);
            """)
            if 'permissions' not in {row['name'] for row in db.execute('PRAGMA table_info(users)')}:
                db.execute("ALTER TABLE users ADD COLUMN permissions TEXT NOT NULL DEFAULT '[\"workflow\",\"video\",\"image\",\"prompt\",\"audio\"]'")
            db.execute("INSERT OR IGNORE INTO settings VALUES ('default_permissions', ?)",
                       (json.dumps(self.DEFAULT_PERMISSIONS),))
            db.execute("INSERT OR IGNORE INTO settings VALUES ('registration', 'pending')")
            db.execute("INSERT OR IGNORE INTO settings VALUES ('secret', ?)", (secrets.token_hex(32),))
            if not db.execute("SELECT 1 FROM settings WHERE key='initialized'").fetchone():
                password = os.environ.get('STUDIO_ADMIN_PASSWORD')
                if not password:
                    raise RuntimeError('Set STUDIO_ADMIN_PASSWORD before initializing the studio database.')
                db.execute("INSERT INTO users(username,password,role,status,must_change,created) VALUES(?,?,'admin','active',1,?)",
                           ('nguyenmmo', generate_password_hash(password), time.time()))
                db.execute("INSERT INTO settings VALUES ('initialized','1')")
            self.admin_id = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()['id']
            app.secret_key = db.execute("SELECT value FROM settings WHERE key='secret'").fetchone()['value']
            # ponytail: one server process; persistent queue required before multi-process deployment.
            db.execute("UPDATE submissions SET state='interrupted' WHERE state='pending'")
        app.session_interface = StudioSessionInterface()
        app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax',
                          PERMANENT_SESSION_LIFETIME=timedelta(hours=12))
        app.jinja_env.globals.update(studio_features=self.FEATURES, can_use=self.can_use)
        self.routes(app)

    def permissions(self, value):
        if not isinstance(value, list) or any(not isinstance(key, str) or key not in self.FEATURES for key in value):
            raise ValueError('Danh sách quyền không hợp lệ.')
        return [key for key in self.FEATURES if key in value]

    def default_permissions(self, db):
        return json.loads(db.execute("SELECT value FROM settings WHERE key='default_permissions'").fetchone()['value'])

    def can_use(self, feature):
        return bool(g.user and (g.user['role'] == 'admin' or feature in g.user.get('permissions', [])))

    def require_feature(self, feature):
        if not self.can_use(feature):
            abort(403, description='Bạn chưa được cấp quyền dùng ' + self.FEATURES[feature] + '.')

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        try:
            with db:
                yield db
        finally:
            db.close()

    def user(self, user_id):
        with self.db() as db:
            row = db.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
            if row is None:
                return None
            user = dict(row)
            user['permissions'] = list(self.FEATURES) if user['role'] == 'admin' else json.loads(user['permissions'])
            return user

    def balance(self, user_id, db=None):
        if db is None:
            with self.db() as connection:
                return self.balance(user_id, connection)
        user = db.execute('SELECT id,username,role,status,credits,must_change,created,permissions FROM users WHERE id=?', (user_id,)).fetchone()
        result = dict(user)
        result['permissions'] = list(self.FEATURES) if user['role'] == 'admin' else json.loads(user['permissions'])
        rows = db.execute("SELECT state,COALESCE(SUM(units),0) AS n FROM usage WHERE user_id=? GROUP BY state", (user_id,))
        totals = {row['state']: row['n'] for row in rows}
        result.update(used=totals.get('used', 0), reserved=totals.get('reserved', 0))
        result['remaining'] = result['credits'] - result['used'] - result['reserved']
        return result

    def csrf(self):
        if 'csrf' not in session:
            session['csrf'] = secrets.token_urlsafe(32)
        return session['csrf']

    def load_user(self):
        g.user = self.user(session.get('uid'))
        if g.user and (g.user['status'] != 'active' or g.user['version'] != session.get('version')):
            session.clear()
            g.user = None

    def admin(self):
        if not g.user or g.user['role'] != 'admin':
            abort(403, description='Chỉ quản trị viên được thực hiện thao tác này.')

    def owner(self, job_id):
        with self.db() as db:
            row = db.execute('SELECT user_id FROM usage WHERE job_id=?', (job_id,)).fetchone()
            return row['user_id'] if row else self.admin_id

    def authorize_job(self, job_id):
        if g.user['role'] != 'admin' and self.owner(job_id) != g.user['id']:
            abort(404, description='Không tìm thấy tác vụ.')

    def reserve(self, user_id, ids, free=False):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            user = self.balance(user_id, db)
            if user['status'] != 'active':
                abort(403, description='Tài khoản không hoạt động.')
            units = 0 if free or user['role'] == 'admin' else 1
            if units and user['remaining'] < len(ids):
                abort(409, description=f"Không đủ lượt. Còn {user['remaining']} lượt, cần {len(ids)} lượt.")
            db.executemany('INSERT INTO usage(job_id,user_id,units,created) VALUES(?,?,?,?)',
                           [(jid, user_id, units, time.time()) for jid in ids])

    def mark_sent(self, job_id):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT u.status,j.state FROM usage j JOIN users u ON u.id=j.user_id WHERE j.job_id=?', (job_id,)).fetchone()
            if row and row['status'] != 'active':
                raise ValueError('Tài khoản website đã bị khóa; không gửi thêm yêu cầu Muse.')
            if not row or row['state'] != 'reserved':
                raise ValueError('Tác vụ chưa giữ lượt hoặc đã được xử lý; không gửi Muse.')
            db.execute("UPDATE usage SET sent=1 WHERE job_id=? AND state='reserved'", (job_id,))

    def settle(self, job_id, success=False, definite=False):
        with self.db() as db:
            db.execute("UPDATE usage SET state=? WHERE job_id=? AND state='reserved' AND (? OR ? OR sent=0 OR units=0)",
                       ('used' if success else 'released', job_id, success, definite))

    def record_job(self, job):
        finished = job.get('finished_at')
        started = job.get('started_at')
        elapsed = max(0, finished - started) if finished and started else None
        kind = 'prompt' if job.get('prompt_only') else job.get('media_kind', 'video')
        status = 'cancelled' if job.get('cancel_requested') else job.get('status', 'unknown')
        with self.db() as db:
            db.execute('INSERT OR REPLACE INTO job_stats VALUES(?,?,?,?,?,?)',
                       (job['id'], kind, status, finished, elapsed,
                        len(job.get('images') or job.get('videos') or [])))
            if job.get('account_id') and finished and status == 'done' and kind in {'video', 'image'}:
                db.execute('INSERT OR REPLACE INTO muse_job_stats VALUES(?,?,?,?,?)',
                           (job['id'], job['account_id'], finished, kind,
                            len(job.get('images') or job.get('videos') or [])))

    def muse_analytics(self, account_id, jobs):
        self.admin()
        tz = timezone(timedelta(hours=7))
        today = datetime.now(tz).date()
        try:
            start = datetime.strptime(request.args.get('start', str(today)), '%Y-%m-%d').replace(tzinfo=tz)
            end = datetime.strptime(request.args.get('end', str(today)), '%Y-%m-%d').replace(tzinfo=tz) + timedelta(days=1)
        except (ValueError, OverflowError):
            abort(400, description='Ngày không hợp lệ.')
        if start >= end or (end - start).days > 366:
            abort(400, description='Chọn khoảng từ 1 đến 366 ngày.')
        with self.db() as db:
            records = {row['job_id']: dict(row) for row in db.execute(
                'SELECT * FROM muse_job_stats WHERE account_id=? AND finished>=? AND finished<?',
                (account_id, start.timestamp(), end.timestamp()))}
        for job in jobs.values():
            if job.get('account_id') != account_id:
                continue
            records.pop(job['id'], None)
            finished = job.get('finished_at')
            if (job.get('status') == 'done' and not job.get('cancel_requested') and not job.get('prompt_only')
                    and finished and start.timestamp() <= finished < end.timestamp()):
                kind = job.get('media_kind', 'video')
                if kind in {'video', 'image'}:
                    records[job['id']] = dict(finished=finished, media_kind=kind,
                                             outputs=len(job.get('images') or job.get('videos') or []))
        periods = {}
        for day in range((end - start).days):
            periods[str((start + timedelta(days=day)).date())] = dict(video=0, image=0)
        for row in records.values():
            periods[str(datetime.fromtimestamp(row['finished'], tz).date())][row['media_kind']] += row['outputs']
        return dict(timezone='UTC+07:00', start=str(start.date()), end=str((end - timedelta(days=1)).date()),
                    total={kind: sum(row[kind] for row in periods.values()) for kind in ('video', 'image')},
                    periods=[dict(date=day, **counts) for day, counts in periods.items()])

    def analytics(self, jobs):
        self.admin()
        tz = timezone(timedelta(hours=7))
        today = datetime.now(tz).date()
        try:
            start = datetime.strptime(request.args.get('start', str(today.replace(day=1))), '%Y-%m-%d').replace(tzinfo=tz)
            end = datetime.strptime(request.args.get('end', str(today)), '%Y-%m-%d').replace(tzinfo=tz) + timedelta(days=1)
            owner = int(request.args.get('user', '0'))
        except (ValueError, OverflowError):
            abort(400, description='Ngày hoặc tài khoản không hợp lệ.')
        group = request.args.get('group', 'day')
        if group not in {'day', 'month', 'year'} or start >= end or (end - start).days > 3660 or owner < 0:
            abort(400, description='Chọn khoảng tối đa 10 năm và nhóm ngày/tháng/năm hợp lệ.')
        with self.db() as db:
            users = [dict(row) for row in db.execute('SELECT id,username,role,status,created FROM users ORDER BY username')]
            if owner and owner not in {user['id'] for user in users}:
                abort(400, description='Tài khoản không tồn tại.')
            records = [dict(row) for row in db.execute('''
                SELECT u.*, s.media_kind, s.status, s.elapsed, s.outputs FROM usage u
                LEFT JOIN job_stats s ON s.job_id=u.job_id
                WHERE u.created>=? AND u.created<? AND (?=0 OR u.user_id=?)
            ''', (start.timestamp(), end.timestamp(), owner, owner))]
        fields = ('total', 'video', 'image', 'prompt', 'unknown_kind', 'done', 'error', 'cancelled',
                  'active', 'unknown', 'outputs', 'sent', 'used', 'reserved', 'released', 'accounts')
        def empty():
            return {**dict.fromkeys(fields, 0), 'elapsed_sum': 0, 'timed': 0}
        def bucket(timestamp):
            return datetime.fromtimestamp(timestamp, tz).strftime({'day': '%Y-%m-%d', 'month': '%Y-%m', 'year': '%Y'}[group])
        total, periods, people = empty(), {}, {}
        cursor = start
        while cursor < end:
            periods.setdefault(bucket(cursor.timestamp()), empty())
            cursor += timedelta(days=1)
        for user in users:
            if owner and user['id'] != owner:
                continue
            people[user['id']] = {**empty(), **user}
            if start.timestamp() <= user['created'] < end.timestamp():
                for target in (total, periods[bucket(user['created'])], people[user['id']]):
                    target['accounts'] += 1
        for record in records:
            job = jobs.get(record['job_id'])
            kind, status, elapsed, outputs = record['media_kind'], record['status'], record['elapsed'], record['outputs'] or 0
            if job:
                kind = 'prompt' if job.get('prompt_only') else job.get('media_kind', 'video')
                status = 'cancelled' if job.get('cancel_requested') else job.get('status')
                outputs = len(job.get('images') or job.get('videos') or [])
                if job.get('finished_at') and job.get('started_at'):
                    elapsed = max(0, job['finished_at'] - job['started_at'])
            kind = kind if kind in {'video', 'image', 'prompt'} else 'unknown_kind'
            state = status if status in {'done', 'error', 'cancelled'} else 'active' if status in {'queued', 'preparing', 'running'} else 'unknown'
            for target in (total, periods[bucket(record['created'])], people[record['user_id']]):
                target['total'] += 1
                target[kind] += 1
                target[state] += 1
                target['outputs'] += outputs
                target['sent'] += bool(record['sent'])
                if record['state'] in {'used', 'reserved', 'released'}:
                    target[record['state']] += record['units']
                if elapsed is not None and state in {'done', 'error', 'cancelled'}:
                    target['elapsed_sum'] += elapsed
                    target['timed'] += 1
        for row in [total, *periods.values(), *people.values()]:
            terminal = row['done'] + row['error'] + row['cancelled']
            row['success_rate'] = round(row['done'] * 100 / terminal, 1) if terminal else None
            elapsed_sum = row.pop('elapsed_sum')
            row['avg_seconds'] = round(elapsed_sum / row['timed'], 1) if row['timed'] else None
        return {'total': total, 'periods': [dict(period=key, **value) for key, value in periods.items()],
                'people': sorted(people.values(), key=lambda row: (-row['total'], row['username'])),
                'users': users, 'timezone': 'UTC+07:00', 'group': group,
                'start': str(start.date()), 'end': str((end - timedelta(days=1)).date())}

    def reconcile(self, jobs):
        with self.db() as db:
            db.execute("UPDATE usage SET state='released' WHERE state='reserved' AND sent=0")
            for job in jobs.values():
                db.execute("INSERT OR IGNORE INTO usage(job_id,user_id,units,state,created) VALUES(?,?,0,'released',?)",
                           (job['id'], job.get('owner_id', self.admin_id), job.get('created_at', time.time())))
                job['owner_id'] = db.execute('SELECT user_id FROM usage WHERE job_id=?', (job['id'],)).fetchone()['user_id']

    def begin_submission(self):
        key = request.headers.get('X-Request-ID', '')
        if not re.fullmatch(r'[a-f0-9-]{32,36}', key):
            raise ValueError('Thiếu mã yêu cầu tạo video. Tải lại trang.')
        digest = hashlib.sha256(repr(sorted(request.form.lists())).encode())
        if request.endpoint == 'edit_image':
            digest.update(('\0' + request.path).encode())
        for field, upload in request.files.items(multi=True):
            digest.update((field + '\0' + (upload.filename or '')).encode())
            while chunk := upload.stream.read(1024 * 1024):
                digest.update(chunk)
            upload.stream.seek(0)
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM submissions WHERE user_id=? AND key=?', (g.user['id'], key)).fetchone()
            if row:
                if row['fingerprint'] != digest.hexdigest():
                    abort(409, description='Mã yêu cầu đã dùng cho nội dung khác.')
                if row['state'] == 'accepted':
                    return row['result']
                abort(409, description='Yêu cầu đã được nhận hoặc gián đoạn; kiểm tra lịch sử trước khi tạo mới.')
            db.execute('INSERT INTO submissions(user_id,key,fingerprint) VALUES(?,?,?)',
                       (g.user['id'], key, digest.hexdigest()))
        g.submission_key = key
        return None

    def throttle(self, key, limit):
        now = time.time()
        key = hashlib.sha256(key.encode()).hexdigest()
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM attempts WHERE started < ?', (now - 900,))
            row = db.execute('SELECT count FROM attempts WHERE key=?', (key,)).fetchone()
            if row and row['count'] >= limit:
                abort(429, description='Thử quá nhiều lần. Vui lòng quay lại sau 15 phút.')
            db.execute('INSERT INTO attempts VALUES(?,1,?) ON CONFLICT(key) DO UPDATE SET count=count+1', (key, now))

    @staticmethod
    def credentials(data):
        username, password = data.get('username', ''), data.get('password', '')
        if not isinstance(username, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{3,32}', username):
            raise ValueError('Tên đăng nhập cần 3–32 ký tự: chữ, số, dấu chấm, gạch ngang hoặc gạch dưới.')
        if not isinstance(password, str) or not 8 <= len(password) <= 128:
            raise ValueError('Mật khẩu cần 8–128 ký tự.')
        return username.lower(), password

    @staticmethod
    def new_password(data):
        """Validate only the new password; the account's existing username is not under review."""
        password = data.get('password')
        if not isinstance(password, str) or not 8 <= len(password) <= 128:
            raise ValueError('Mật khẩu cần 8–128 ký tự.')
        return password

    @staticmethod
    def data():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ValueError('Dữ liệu không hợp lệ.')
        return data

    def routes(self, app):
        @app.get('/login')
        @app.get('/register')
        def auth_page():
            if g.user:
                return redirect('/password' if g.user['must_change'] else '/')
            with self.db() as db:
                mode = db.execute("SELECT value FROM settings WHERE key='registration'").fetchone()['value']
            return render_template('auth.html', page='register' if request.path == '/register' else 'login',
                                   registration=mode, csrf_token=self.csrf())

        @app.get('/password')
        def password_page():
            return render_template('auth.html', page='password', csrf_token=self.csrf(), current_user=g.user)

        @app.get('/admin')
        def admin_page():
            self.admin()
            return render_template('admin.html', csrf_token=self.csrf(), current_user=g.user)

        @app.post('/api/auth/login')
        def website_login():
            data = self.data()
            username, password = data.get('username', ''), data.get('password', '')
            if not isinstance(username, str) or not isinstance(password, str) or len(username) > 32 or len(password) > 128:
                raise ValueError('Tên đăng nhập hoặc mật khẩu không hợp lệ.')
            self.throttle('login-ip:' + (request.remote_addr or ''), 40)
            self.throttle('login-user:' + username.lower(), 15)
            with self.db() as db:
                row = db.execute('SELECT * FROM users WHERE username=?', (username,)).fetchone()
            if not row or not check_password_hash(row['password'], password):
                abort(401, description='Tên đăng nhập hoặc mật khẩu không đúng.')
            if row['status'] != 'active':
                abort(403, description={'pending': 'Tài khoản đang chờ duyệt.', 'blocked': 'Tài khoản đã bị khóa.',
                                        'rejected': 'Yêu cầu đăng ký đã bị từ chối.'}[row['status']])
            session.clear()
            session.update(uid=row['id'], version=row['version'])
            session.permanent = True
            return jsonify(redirect='/password' if row['must_change'] else '/admin' if row['role'] == 'admin' else '/')

        @app.post('/api/auth/register')
        def website_register():
            self.throttle('register:' + (request.remote_addr or ''), 10)
            data = self.data()
            username, password = self.credentials(data)
            if password != data.get('confirm'):
                raise ValueError('Mật khẩu xác nhận không khớp.')
            hashed = generate_password_hash(password)
            try:
                with self.db() as db:
                    db.execute('BEGIN IMMEDIATE')
                    mode = db.execute("SELECT value FROM settings WHERE key='registration'").fetchone()['value']
                    uid = db.execute('INSERT INTO users(username,password,status,created,permissions) VALUES(?,?,?,?,?)',
                                     (username, hashed, mode, time.time(), json.dumps(self.default_permissions(db)))).lastrowid
            except sqlite3.IntegrityError:
                abort(409, description='Tên đăng nhập đã được sử dụng.')
            if mode == 'active':
                session.clear()
                session.update(uid=uid, version=1)
                session.permanent = True
                return jsonify(redirect='/')
            return jsonify(message='Đăng ký thành công. Chờ quản trị viên duyệt tài khoản.', pending=True)

        @app.post('/api/auth/logout')
        def website_logout():
            session.clear()
            return jsonify(redirect='/login')

        @app.post('/api/auth/password')
        def website_password():
            data = self.data()
            password = self.new_password(data)
            if password != data.get('confirm'):
                raise ValueError('Mật khẩu xác nhận không khớp.')
            with self.db() as db:
                db.execute('UPDATE users SET password=?,version=version+1,must_change=0 WHERE id=?',
                           (generate_password_hash(password), g.user['id']))
            session.clear()
            return jsonify(redirect='/login')

        @app.get('/api/auth/me')
        def website_me():
            return jsonify(user=self.balance(g.user['id']))

        @app.get('/api/admin/users')
        def users_list():
            self.admin()
            with self.db() as db:
                ids = [row['id'] for row in db.execute('SELECT id FROM users ORDER BY created DESC')]
                users = [self.balance(uid, db) for uid in ids]
                mode = db.execute("SELECT value FROM settings WHERE key='registration'").fetchone()['value']
                events = [dict(row) for row in db.execute('SELECT e.*,u.username FROM events e JOIN users u ON u.id=e.user_id ORDER BY e.id DESC LIMIT 100')]
                held = [dict(row) for row in db.execute("SELECT j.*,u.username FROM usage j JOIN users u ON u.id=j.user_id WHERE j.state='reserved' AND j.sent=1 ORDER BY j.created DESC")]
                defaults = self.default_permissions(db)
            return jsonify(users=users, registration=mode, events=events, held=held, default_permissions=defaults)

        @app.post('/api/admin/permissions-default')
        def permissions_default():
            self.admin()
            permissions = self.permissions(self.data().get('permissions'))
            with self.db() as db:
                db.execute("UPDATE settings SET value=? WHERE key='default_permissions'", (json.dumps(permissions),))
            return jsonify(ok=True)

        @app.post('/api/admin/registration')
        def registration_mode():
            self.admin()
            mode = self.data().get('mode')
            if mode not in ('active', 'pending'):
                raise ValueError('Chế độ đăng ký không hợp lệ.')
            with self.db() as db:
                db.execute("UPDATE settings SET value=? WHERE key='registration'", (mode,))
            return jsonify(ok=True)

        @app.post('/api/admin/users')
        def create_user():
            self.admin()
            data = self.data()
            username, password = self.credentials(data)
            status = data.get('status', 'active')
            if status not in ('active', 'pending'):
                raise ValueError('Trạng thái không hợp lệ.')
            amount = data.get('credits', 0)
            if type(amount) is not int or not 0 <= amount <= 1000000:
                raise ValueError('Số lượt phải từ 0 đến 1000000.')
            try:
                with self.db() as db:
                    permissions = self.permissions(data['permissions']) if 'permissions' in data else self.default_permissions(db)
                    uid = db.execute('INSERT INTO users(username,password,status,credits,created,permissions) VALUES(?,?,?,?,?,?)',
                                     (username, generate_password_hash(password), status, amount, time.time(), json.dumps(permissions))).lastrowid
                    db.execute('INSERT INTO events(actor,user_id,action,amount,created) VALUES(?,?,?,?,?)',
                               (g.user['id'], uid, 'create', amount, time.time()))
            except sqlite3.IntegrityError:
                abort(409, description='Tên đăng nhập đã được sử dụng.')
            return jsonify(ok=True)

        @app.post('/api/admin/users/<int:uid>')
        def manage_user(uid):
            self.admin()
            data = self.data()
            action = data.get('action')
            with self.db() as db:
                db.execute('BEGIN IMMEDIATE')
                target = db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
                if not target or target['role'] == 'admin':
                    abort(400, description='Chỉ chỉnh sửa tài khoản user tại đây.')
                amount, key = 0, None
                if action == 'credits':
                    amount, key = data.get('amount'), data.get('key')
                    if type(amount) is not int or not 1 <= amount <= 1000000:
                        raise ValueError('Số lượt cộng cần từ 1 đến 1000000.')
                    if not isinstance(key, str) or not re.fullmatch(r'[a-f0-9-]{32,36}', key):
                        raise ValueError('Thiếu mã chống cộng lượt trùng.')
                    previous = db.execute('SELECT * FROM events WHERE actor=? AND key=?', (g.user['id'], key)).fetchone()
                    if previous:
                        if previous['user_id'] != uid or previous['amount'] != amount:
                            abort(409, description='Mã thao tác đã dùng cho yêu cầu khác.')
                        return jsonify(ok=True)
                    db.execute('UPDATE users SET credits=credits+? WHERE id=?', (amount, uid))
                elif action in ('active', 'blocked', 'rejected'):
                    db.execute('UPDATE users SET status=?,version=version+1 WHERE id=?', (action, uid))
                elif action == 'permissions':
                    permissions = self.permissions(data.get('permissions'))
                    db.execute('UPDATE users SET permissions=? WHERE id=?', (json.dumps(permissions), uid))
                elif action == 'password':
                    password = self.new_password(data)
                    db.execute('UPDATE users SET password=?,version=version+1,must_change=1 WHERE id=?',
                               (generate_password_hash(password), uid))
                else:
                    raise ValueError('Thao tác không hợp lệ.')
                db.execute('INSERT INTO events(actor,user_id,action,amount,created,key) VALUES(?,?,?,?,?,?)',
                           (g.user['id'], uid, action, amount, time.time(), key))
            return jsonify(ok=True)
