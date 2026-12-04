"""Bounded, single-process request admission before Flask or SQLite."""
import ipaddress
import json
import re
import threading
import time

from werkzeug.wsgi import ClosingIterator


class WebGuard:
    # ponytail: one Muse process; use shared rate limits at the edge for multiple replicas.
    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.clients = {}
        self.global_buckets = {}
        self.active = 0
        self.active_by_kind = {'media': 0, 'api': 0}
        self.auth_active = 0
        self.next_cleanup = 0

    @staticmethod
    def client_ip(environ):
        peer = environ.get('REMOTE_ADDR', '')
        host = environ.get('HTTP_HOST', '')
        if peer in ('127.0.0.1', '::1') and host in ('auto4chat.site', 'www.auto4chat.site'):
            try:
                return str(ipaddress.ip_address(environ.get('HTTP_CF_CONNECTING_IP', '')))
            except ValueError:
                pass
        return peer

    @staticmethod
    def take(buckets, key, rate, burst, now):
        tokens, previous = buckets.get(key, (burst, now))
        tokens = min(burst, tokens + max(0, now - previous) * rate)
        buckets[key] = (tokens - 1 if tokens >= 1 else tokens, now)
        return tokens >= 1

    @staticmethod
    def reject(start_response, status, message):
        body = json.dumps({'error': message}, ensure_ascii=False).encode('utf-8')
        start_response(status, [('Content-Type', 'application/json; charset=utf-8'),
                                ('Content-Length', str(len(body))), ('Retry-After', '30'),
                                ('Cache-Control', 'no-store'), ('X-Content-Type-Options', 'nosniff')])
        return [body]

    def __call__(self, environ, start_response):
        ip = self.client_ip(environ)
        # Existing login throttling must see the visitor, not the tunnel's loopback IP.
        environ['REMOTE_ADDR'] = ip
        path = environ.get('PATH_INFO', '')
        method = environ.get('REQUEST_METHOD', 'GET')
        # CSS/JS must never be 503 JSON — browser then renders unstyled SVG at 300×150.
        if method in ('GET', 'HEAD') and path.startswith('/static/') and path.rsplit('.', 1)[-1].lower() in (
                'css', 'js', 'map', 'ico', 'svg', 'woff', 'woff2', 'png', 'jpg', 'jpeg', 'webp'):
            return self.app(environ, start_response)
        write = method not in ('GET', 'HEAD', 'OPTIONS')
        auth = write and path in ('/api/auth/login', '/api/auth/register', '/api/auth/password')
        # Media streams must not consume API admission or its request-rate budget.
        media = path.startswith('/static/') or re.fullmatch(
            r'/api/(?:jobs/[^/]+/(?:refs|images|videos)/\d+'
            r'|(?:videos|images)/download|workflows/[^/]+/download'
            r'|workflows/[^/]+/shuffle/[^/]+/(?:download|videos/\d+)'
            r'|audio/(?:voices/\d+/preview|jobs/[^/]+/file)'
            r'|image-edits/[^/]+/(?:result|source))', path) is not None
        kind = 'media' if media else 'api'
        now = time.monotonic()
        with self.lock:
            if now >= self.next_cleanup:
                self.clients = {key: value for key, value in self.clients.items()
                                if value['active'] or now - value['seen'] < 300}
                self.next_cleanup = now + 60
            client = self.clients.get(ip)
            if client is None:
                if len(self.clients) >= 4096:
                    return self.reject(start_response, '503 Service Unavailable', 'Máy chủ đang bận. Thử lại sau.')
                client = self.clients[ip] = {'active': 0, 'media': 0, 'api': 0, 'seen': now, 'buckets': {}}
            client['seen'] = now
            if (self.active >= 32 or self.active_by_kind[kind] >= (24 if media else 8)
                    or client[kind] >= (6 if media else 4)
                    or auth and self.auth_active >= 4):
                return self.reject(start_response, '503 Service Unavailable', 'Quá nhiều kết nối đồng thời. Thử lại sau.')
            allowed = (self.take(self.global_buckets, kind, 90 if media else 30, 180 if media else 60, now)
                       and self.take(client['buckets'], kind, 10, 60, now))
            if allowed and write:
                allowed = self.take(client['buckets'], 'write', 0.5, 10, now)
            if allowed and auth:
                allowed = (self.take(self.global_buckets, 'auth', 2, 4, now)
                           and self.take(client['buckets'], 'auth', 5 / 60, 5, now))
            if not allowed:
                return self.reject(start_response, '429 Too Many Requests', 'Gửi yêu cầu quá nhanh. Thử lại sau.')
            self.active += 1
            self.active_by_kind[kind] += 1
            client['active'] += 1
            client[kind] += 1
            if auth:
                self.auth_active += 1
        try:
            response = self.app(environ, start_response)
        except BaseException:
            self.release(client, auth, kind)
            raise

        closed = False
        def close():
            nonlocal closed
            if closed:
                return
            closed = True
            try:
                if hasattr(response, 'close'):
                    response.close()
            finally:
                self.release(client, auth, kind)
        return ClosingIterator((chunk for chunk in response), close)

    def release(self, client, auth, kind):
        with self.lock:
            self.active -= 1
            self.active_by_kind[kind] -= 1
            client['active'] -= 1
            client[kind] -= 1
            if auth:
                self.auth_active -= 1
