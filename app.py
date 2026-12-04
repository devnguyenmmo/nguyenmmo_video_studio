#!/usr/bin/env python3
"""Local Muse studio: python app.py"""
from __future__ import annotations

import asyncio
import base64
import contextvars
import copy
import hashlib
import io
import json
import math
import os
import subprocess
import re
import secrets
import tempfile
import threading
import time
import traceback
import uuid
import zipfile
import warnings
import shutil
from collections import deque
from contextlib import contextmanager, nullcontext
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

from flask import Flask, abort, g, jsonify, redirect, render_template, request, send_file, session
from studio.auth import StudioAuth
from studio.web_guard import WebGuard
from studio.blueprints.workflow_shuffle import create_shuffle_blueprint
from studio.blueprints.audio_tts import create_audio_blueprint
from studio.video_cache import VideoCache
from studio.blueprints.image_edit_api import create_image_edit_blueprint
from PIL import Image, UnidentifiedImageError
from werkzeug.exceptions import HTTPException
from werkzeug.datastructures import FileStorage

from studio.clients.muse_client import GeneratorEmailClient, MuseClient, MuseNoiseWebSocketClient, MediaUploadError, MuseChatHistoryError
from studio.clients import phantich as analysis_module
from studio.clients.phantich import AnalysisError, prepare_mode2_prompt, ORIGINAL_AUDIO_CONTRACT
BASE_DIR = Path(__file__).resolve().parent
if __name__ == "__main__":
    from studio.server_lifecycle import start
    server_startup = start(__file__)

SESSION_PATH = BASE_DIR / "muse_session.json"
OUTPUT_DIR = BASE_DIR / "outputs"
ACCOUNT_DIR = BASE_DIR / "accounts"
CONFIG_PATH = BASE_DIR / "app_config.json"
MAX_IMAGES = 10
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_REFERENCE_BYTES = 80 * 1024 * 1024
MAX_PROMPT = 100000
MAX_PENDING = 30
ASPECT_RATIOS = {"1:1", "9:16", "16:9", "4:3", "3:4", "3:2", "2:3", "4:5", "5:4", "21:9"}
app = Flask(__name__)
app.wsgi_app = WebGuard(app.wsgi_app)
auth = StudioAuth(app, BASE_DIR / "studio.sqlite3")
app.config["MAX_CONTENT_LENGTH"] = 85 * 1024 * 1024
app.config["MAX_FORM_MEMORY_SIZE"] = 512 * 1024
app.config["MAX_FORM_PARTS"] = 100
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
state_lock = threading.RLock()
executor = ThreadPoolExecutor(max_workers=30, thread_name_prefix="muse")
jobs = {}
queue = deque()
batches = {}
busy = set()
refresh_pending = set()
refresh_after = {}
refresh_failures = {}
pending_logins = {}
pending_otp_logins = {}
login_locks = {}
login_failures = {}
video_checks = set()
session_probe = {}
session_probe_pending = {}
SESSION_PROBE_TTL = 120
startup_preparing = False
last_account = None
config_error = None


class GenerationError(Exception):
    pass


def validate_session(data):
    if not isinstance(data, dict):
        raise ValueError("Session phải là JSON object.")
    # Age is not expiry: a saved session stays usable until Muse itself refuses it,
    # so only the shape is checked here and validity is probed against Muse.
    cookies, gateway = data.get("cookies"), data.get("gateway_init")
    if not isinstance(cookies, dict) or not cookies or not all(
        isinstance(k, str) and isinstance(v, str) and k and not any(c in k + v for c in "\r\n")
        for k, v in cookies.items()
    ):
        raise ValueError("Session thiếu cookies hợp lệ.")
    if not isinstance(gateway, dict) or not all(
        isinstance(gateway.get(k), str) and gateway[k].strip()
        for k in ("gatewayUrl", "vmName", "authToken")
    ):
        raise ValueError("Session thiếu gatewayUrl, vmName hoặc authToken.")
    return gateway["vmName"]


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            name = stream.name
            json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def integer(value, low, high, label):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{label} phải là số nguyên {low}–{high}.")
    return value


def validate_email(value):
    if not isinstance(value, str) or len(value) > 254 or (value and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value)):
        raise ValueError("Email không hợp lệ.")
    return value


def validate_config(data):
    if not isinstance(data, dict):
        raise ValueError("Config phải là JSON object.")
    integer(data.get("workers"), 1, 30, "Số luồng")
    data["videos_per_muse"] = integer(data.get("videos_per_muse", 1), 1, 30, "Video đồng thời mỗi Muse")
    integer(data.get("count"), 1, 10, "Số video")
    integer(data.get("columns"), 0, 6, "Số cột")
    integer(data.get("size"), 200, 640, "Kích thước")
    if not isinstance(data.get("prompt"), str) or len(data["prompt"]) > MAX_PROMPT:
        raise ValueError("Prompt không hợp lệ.")
    accounts = data.get("accounts")
    if not isinstance(accounts, list) or len(accounts) > 30:
        raise ValueError("Tối đa 30 tài khoản.")
    ids, vms = set(), set()
    for account in accounts:
        if not isinstance(account, dict):
            raise ValueError("Tài khoản không hợp lệ.")
        aid = account.get("id")
        if not isinstance(aid, str) or not re.fullmatch(r"default|[a-f0-9]{32}", aid) or aid in ids:
            raise ValueError("ID tài khoản không hợp lệ hoặc trùng.")
        if not isinstance(account.get("name"), str) or not 1 <= len(account["name"].strip()) <= 80:
            raise ValueError("Tên tài khoản phải có 1–80 ký tự.")
        validate_email(account.get("email", ""))
        if type(account.get("enabled")) is not bool:
            raise ValueError("Trạng thái tài khoản không hợp lệ.")
        vm = account.get("vm")
        if not isinstance(vm, str) or not vm or vm in vms:
            raise ValueError("VM tài khoản không hợp lệ hoặc trùng.")
        ids.add(aid)
        vms.add(vm)
    return data


def load_config():
    global config_error
    defaults = {"workers": 10, "videos_per_muse": 1, "count": 1, "columns": 0, "size": 320, "prompt": "", "accounts": []}
    try:
        if CONFIG_PATH.exists():
            data = validate_config(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
            for account in data["accounts"]:
                account["stale"] = True
                if not account.get("email"):
                    sp = SESSION_PATH if account["id"] == "default" else ACCOUNT_DIR / f"{account['id']}.json"
                    if sp.exists():
                        sess_email = json.loads(sp.read_text(encoding="utf-8")).get("email", "")
                        if sess_email:
                            account["email"] = sess_email
                            if account.get("name") == "Muse mặc định":
                                account["name"] = sess_email
            return data
        if SESSION_PATH.exists():
            sess_raw = json.loads(SESSION_PATH.read_text(encoding="utf-8"))
            vm = validate_session(sess_raw)
            sess_email = sess_raw.get("email", "")
            defaults["accounts"].append(
                {
                    "id": "default",
                    "name": sess_email or "Muse mặc định",
                    "email": sess_email,
                    "enabled": True,
                    "vm": vm,
                }
            )
    except (OSError, ValueError) as exc:
        config_error = f"Không đọc được config/session: {exc}. Sửa file rồi khởi động lại; không tự ghi đè."
    return defaults


config = load_config()


def session_path(account):
    return SESSION_PATH if account["id"] == "default" else ACCOUNT_DIR / f"{account['id']}.json"


def read_session_file(account):
    """The saved session, or None when there is nothing usable on disk."""
    try:
        data = json.loads(session_path(account).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    cookies = data.get("cookies") if isinstance(data, dict) else None
    return data if isinstance(cookies, dict) and cookies else None


def session_known_dead(account_id):
    """True only when Muse refused this session, never merely because it is old."""
    if refresh_after.get(account_id) == float("inf"):
        return True
    cached = session_probe.get(account_id)
    return bool(cached and cached[1] in ("expired", "missing")
                and time.monotonic() - cached[0] < SESSION_PROBE_TTL)


def account_session_ready(account):
    """Job assignment uses saved Muse sessions only; never auto-OTP a dead session.

    Age is deliberately not a criterion: a session counts as expired when Muse says
    so, which the probe below and the refresh tick both report.
    """
    if read_session_file(account) is None:
        return False
    if session_known_dead(account["id"]):
        return False
    failure = login_failures.get(account["id"])
    return not (failure and time.monotonic() - failure[0] < 60)


def subscription_used_percent(account):
    sub = account.get("subscription") or {}
    for key in ("topupRowValueLabel", "usageRowValueLabel", "usageRowLabel", "statusSubtitle"):
        value = sub.get(key)
        if isinstance(value, str):
            match = re.search(r"(\d+(?:\.\d+)?)%\s*used", value, re.I)
            if match:
                return float(match.group(1))
            left = re.search(r"(\d+(?:\.\d+)?)%\s*(?:còn lại|remaining|left)", value, re.I)
            if left:
                return 100.0 - float(left.group(1))
    return None


def account_video_blocked(account):
    limit_at = account.get("video_limit_at")
    if isinstance(limit_at, (int, float)) and time.time() - limit_at < 24 * 3600:
        return "Tài khoản hết lượt tạo video 24h; chờ reset hoặc đổi tài khoản."
    percent = subscription_used_percent(account)
    if percent is not None and percent >= 99.995:
        return "Tài khoản hết token (0% còn lại); không gửi job mới."
    return None


def job_account_video_blocked(job):
    if job.get("media_kind", "video") != "video":
        return None
    with state_lock:
        account = next((a for a in config["accounts"] if a["id"] == job.get("account_id")), None)
        return account_video_blocked(account) if account else None


def region_block_reason(text):
    if re.search(r"video_not_available|không khả dụng theo quốc gia|restricted in (?:your )?region", text or "", re.I):
        return "Tài khoản Muse bị chặn tạo video theo khu vực (video_not_available); đã xóa khỏi danh sách."
    return None


def drop_blocked_account(account_id):
    if not account_id:
        return
    with state_lock:
        account = next((a for a in config["accounts"] if a["id"] == account_id), None)
        if account is None:
            return
        updated = copy.deepcopy(config)
        retained = any(remote.get('account_id') == account_id for job in jobs.values()
                       for remote in job.get('remote_videos', {}).values())
        if retained:
            next(a for a in updated['accounts'] if a['id'] == account_id)['enabled'] = False
        else:
            updated["accounts"] = [a for a in updated["accounts"] if a["id"] != account_id]
        validate_config(updated)
        atomic_json(CONFIG_PATH, updated)
        config.clear()
        config.update(updated)
        busy.discard(account_id)
        refresh_pending.discard(account_id)
        refresh_after.pop(account_id, None)
        refresh_failures.pop(account_id, None)
        login_failures.pop(account_id, None)
        pending_logins.pop(account_id, None)
        if not retained:
            session_path(account).unlink(missing_ok=True)
        for job in jobs.values():
            if job.get("account_id") != account_id:
                continue
            if retained and job.get('status') not in ('preparing', 'queued', 'running'):
                continue
            job["cancel_requested"] = True
            job["retry_safe"] = False
            try:
                queue.remove(job["id"])
            except ValueError:
                pass
            if job.get("status") in ("preparing", "queued", "running"):
                update_job(job["id"], status="error",
                           message="Tài khoản Muse bị chặn tạo video theo khu vực; đã xóa khỏi danh sách.",
                           retry_safe=False)


VIDEO_LIMIT_PATTERN = re.compile(
    r"(?:reached|hit|exceeded)\s+(?:its|your|the|my|a)?\s*(?:daily\s+|24[- ]hour\s+)?(?:video|generation|render)\s+limit"
    r"|(?:video|generation|render)\s+limit\b[^.\n]{0,80}\b(?:has|have)\s+been\s+(?:reached|hit|exceeded)\b"
    r"|(?:video|generation)\s+limit[^.\n]{0,80}\b429\b|\b429\b[^.\n]{0,80}\blimit"
    r"|giới hạn tạo video[^.\n]{0,40}24 giờ"
    r"|giới hạn (?:tạo )?video[^.\n]{0,80}(?:đã hết|đã đạt|đã vượt|cạn|429)", re.I)


def video_limit_reason(text):
    if VIDEO_LIMIT_PATTERN.search(text or ""):
        return ("Tài khoản Muse đã hết lượt tạo video trong 24 giờ (429); Muse không tạo video nên dừng chờ. "
                "Chờ hạn mức đặt lại hoặc bấm Tạo lại với tài khoản khác.")
    return None


def mark_video_limit(account_id):
    """Record the app-observed 429 so the Accounts tab can show when video creation may reopen."""
    now = time.time()
    with state_lock:
        account = next((a for a in config["accounts"] if a["id"] == account_id), None)
        if account is None:
            return
        account["video_limit_at"] = now
        account["video_check"] = {"status": "no", "detail": "App nhận lỗi hết lượt video (429).", "checked_at": now}
        try:
            atomic_json(CONFIG_PATH, config)
        except OSError:
            app.logger.exception("Cannot persist video limit snapshot")


def reject_region_block(job, text):
    reason = region_block_reason(text)
    if reason:
        drop_blocked_account(job.get("account_id"))
        raise GenerationError(reason)
    # Muse reports the quota only in prose; stop instead of polling the same chat for hours.
    if limit := video_limit_reason(text):
        mark_video_limit(job.get("account_id"))
        raise GenerationError(limit)


def require_writable():
    if config_error:
        abort(409, description=config_error)


def require_idle():
    require_writable()
    if startup_preparing:
        abort(409, description="Đang chuẩn bị tài khoản Muse; chờ đăng nhập hoàn tất trước khi đổi cấu hình.")
    if queue or any(j["status"] in ("preparing", "running") for j in jobs.values()):
        abort(409, description="Chờ tác vụ tạo video hoàn tất trước khi đổi cấu hình.")


@app.before_request
def protect_local_app():
    public_host = request.host in {"auto4chat.site", "www.auto4chat.site"}
    if not public_host and request.host not in {"127.0.0.1:9001", "localhost:9001", "127.0.0.1", "localhost"}:
        abort(403, description="Host không hợp lệ.")
    auth.load_user()
    public = request.endpoint in {"auth_page", "website_login", "website_register", "static"}
    if not public and not g.user:
        if request.path.startswith('/api/'):
            abort(401, description="Phiên đăng nhập đã hết hạn.")
        return redirect('/login')
    if g.user and g.user['must_change'] and request.endpoint not in {
            'password_page', 'website_password', 'website_logout', 'static'}:
        if request.path.startswith('/api/'):
            abort(403, description="Cần đổi mật khẩu tại /password trước khi tiếp tục.")
        return redirect('/password')
    if request.path.startswith('/api/accounts/') or request.path == '/api/config' or request.path.startswith('/api/admin/'):
        auth.admin()
    if request.path == '/api/prompts':
        auth.require_feature('prompt')
    elif request.path.startswith('/api/audio/'):
        auth.require_feature('audio')
    elif request.path == '/api/image-edits' or request.path.startswith('/api/image-edits/'):
        auth.require_feature('image_edit')
    elif request.path == '/api/workflows' or request.path.startswith('/api/workflows/'):
        auth.require_feature('workflow')
    if g.user and request.view_args and 'job_id' in request.view_args:
        auth.authorize_job(request.view_args['job_id'])
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        token = request.headers.get("X-CSRF-Token", "")
        origin = request.headers.get("Origin", "")
        expected_origin = f"https://{request.host}" if public_host else request.host_url.rstrip('/')
        if (not token or not token.isascii() or not secrets.compare_digest(token, session.get('csrf', ''))
                or origin and origin != expected_origin):
            abort(403, description="Phiên web không hợp lệ. Tải lại trang.")


@app.after_request
def response_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Cache-Control"] = "no-store"
    response.headers['Referrer-Policy'] = 'same-origin'
    response.headers['Content-Security-Policy'] = (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; "
        "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
    if request.host in {'auto4chat.site', 'www.auto4chat.site'}:
        response.headers['Strict-Transport-Security'] = 'max-age=31536000'
    return response


@app.errorhandler(HTTPException)
def http_error(error):
    if error.code == 413:
        message = "Dữ liệu tải lên vượt giới hạn request 85 MiB."
    elif error.code == 404 and str(error.description).startswith("The requested URL"):
        message = "Không tìm thấy đường dẫn. Cần khởi động lại server Muse để dùng chức năng mới."
    else:
        message = error.description
    return jsonify(error=message), error.code


@app.errorhandler(ValueError)
def invalid_input(error):
    return jsonify(error=str(error)), 400


@app.errorhandler(OSError)
def storage_error(error):
    app.logger.exception("Storage operation failed")
    return jsonify(error="Không đọc/ghi được dữ liệu trên máy. Xem terminal."), 500


@app.get("/")
def index():
    return render_template("index.html", csrf_token=auth.csrf(), current_user=g.user)


def public_config():
    data = copy.deepcopy(config)
    for account in data["accounts"]:
        account.pop("vm", None)
        account["busy"] = account["id"] in busy
        account["refresh_pending"] = account["id"] in refresh_pending
        account["login_pending"] = account["id"] in pending_logins
        account["video_checking"] = account["id"] in video_checks
    data["held_video_slots"] = [{'id': job['id'], 'account_name': job.get('account_name', '')}
                                for job in jobs.values() if job.get('video_slot_held')]
    data["error"] = config_error
    return data


@app.get("/api/config")
def get_config():
    with state_lock:
        return jsonify(public_config())


@app.post("/api/config")
def save_config():
    data = request.get_json()
    if not isinstance(data, dict):
        raise ValueError("Config không hợp lệ.")
    with state_lock:
        require_writable()
        limit = integer(data.get("videos_per_muse", config.get("videos_per_muse", 1)), 1, 30,
                        "Video đồng thời mỗi Muse")
        if set(data) == {"videos_per_muse"}:
            updated = {**config, "videos_per_muse": limit}
            atomic_json(CONFIG_PATH, updated)
            config.update(videos_per_muse=limit)
            dispatch_locked()
            return jsonify(public_config())
        require_idle()
        updated = copy.deepcopy(config)
        updated["videos_per_muse"] = limit
        for key in ("workers", "count", "columns", "size", "prompt"):
            updated[key] = data.get(key)
        supplied = data.get("accounts")
        if not isinstance(supplied, list) or len(supplied) != len(updated["accounts"]):
            raise ValueError("Danh sách tài khoản đã thay đổi. Tải lại trang.")
        for current, new in zip(updated["accounts"], supplied):
            if not isinstance(new, dict) or new.get("id") != current["id"]:
                raise ValueError("ID tài khoản không khớp.")
            current.update(name=new.get("name"), enabled=new.get("enabled"), email=new.get("email", current.get("email", "")))
        validate_config(updated)
        atomic_json(CONFIG_PATH, updated)
        config.clear()
        config.update(updated)
        return jsonify(public_config())


def add_authenticated_account(muse, email, account_id=None):
    gw = muse.gateway_init
    if not gw or not gw.vm_name:
        raise ValueError("Không lấy được thông tin máy ảo từ Muse sau khi đăng nhập.")
    vm = gw.vm_name
    cookies_dict = muse.sess.cookies.get_dict() if hasattr(muse.sess.cookies, "get_dict") else dict(muse.sess.cookies)
    session_data = {"cookies": cookies_dict, "gateway_init": gw.raw, "email": email, "saved_at": time.time()}
    validate_session(session_data)
    with state_lock:
        if account_id is not None:
            require_writable()
            current = next((a for a in config["accounts"] if a["id"] == account_id), None)
            if current is None:
                abort(404)
            if (current.get("email") or "").strip().casefold() != email.casefold():
                abort(409, description="Email tài khoản đã thay đổi; đăng nhập lại với email hiện tại.")
            if account_id in busy or account_id not in pending_logins:
                abort(409, description="Tài khoản đang bận; thử đăng nhập lại sau.")
            if any(a["id"] != account_id and a.get("vm") == vm for a in config["accounts"]):
                raise ValueError("Phiên đăng nhập thuộc tài khoản khác trong danh sách.")
            updated = copy.deepcopy(config)
            account = next(a for a in updated["accounts"] if a["id"] == account_id)
            account.update(vm=vm, stale=True, usage_error=None)
            # Commit session last: a failed write must preserve the old credentials.
            atomic_json(CONFIG_PATH, updated)
            try:
                atomic_json(session_path(account), session_data)
            except OSError:
                atomic_json(CONFIG_PATH, config)
                raise
            config.clear()
            config.update(updated)
            refresh_failures.pop(account_id, None)
            refresh_after[account_id] = 0
            session_probe.pop(account_id, None)
            refresh_pending.add(account_id)
            return account
        require_writable()
        if any(
            a.get("vm") == vm
            or (email and (a.get("email") or "").strip().lower() == email.lower())
            for a in config["accounts"]
        ):
            raise ValueError(f"Tài khoản '{email}' đã tồn tại trong danh sách.")
        if len(config["accounts"]) >= 30:
            raise ValueError("Tối đa 30 tài khoản.")
        account = {"id": uuid.uuid4().hex, "name": email, "email": email, "enabled": True, "vm": vm}
        target = session_path(account)
        atomic_json(target, session_data)
        updated = copy.deepcopy(config)
        updated["accounts"].append(account)
        try:
            atomic_json(CONFIG_PATH, updated)
        except OSError:
            target.unlink(missing_ok=True)
            raise
        config.clear()
        config.update(updated)
        refresh_pending.add(account["id"])
        return account


@app.post("/api/accounts/<account_id>/delete")
def delete_account(account_id):
    with state_lock:
        require_idle()
        if not any(a["id"] == account_id for a in config["accounts"]):
            abort(404, description="Tài khoản không còn tồn tại.")
        if (account_id in busy or account_id in pending_logins
                or any(j.get('account_id') == account_id and j.get('video_slot_held') for j in jobs.values())):
            abort(409, description="Tài khoản đang bận hoặc còn video chưa rõ kết quả; xác minh trước khi xóa.")
        if any(remote.get('account_id') == account_id for job in jobs.values()
               for remote in job.get('remote_videos', {}).values()):
            abort(409, description='Lịch sử video đang dùng tài khoản Muse này. Tải hoặc xóa lịch sử trước khi gỡ tài khoản.')
        account = next(a for a in config["accounts"] if a["id"] == account_id)
        target = session_path(account)
        updated = copy.deepcopy(config)
        updated["accounts"] = [a for a in updated["accounts"] if a["id"] != account_id]
        validate_config(updated)
        atomic_json(CONFIG_PATH, updated)
        config.clear()
        config.update(updated)
        refresh_pending.discard(account_id)
        refresh_after.pop(account_id, None)
        refresh_failures.pop(account_id, None)
        login_failures.pop(account_id, None)
        target.unlink(missing_ok=True)
        return jsonify(public_config())


def finish_muse_login(muse, otp, progress):
    progress("xác nhận mã OTP")
    muse.confirm_otp(otp)
    progress("tạo phiên Meta")
    muse.bootstrap_meta_session()
    gateway = muse.gateway_init
    if not gateway or not gateway.vm_name:
        landed = getattr(muse, "last_access_path", "") or "không rõ"
        raise ValueError(f"Muse không trả thông tin máy ảo sau khi đăng nhập (trang cuối: {landed}). "
                         "Tài khoản này có thể chưa được cấp quyền dùng Muse/máy ảo; thử đăng nhập trên web muse.ai.")
    progress("khởi động máy ảo")
    muse.wake_vm()
    progress("lấy phiên máy ảo")
    muse.get_vm_session()
    progress("kiểm tra phiên Muse")
    auth = muse.check_auth()
    if not isinstance(auth, dict) or auth.get("ok") is not True:
        raise ValueError("Muse chưa xác nhận phiên đăng nhập.")


def fresh_login(muse, email, progress, otp=None, timeout_sec=180):
    mail = None
    try:
        progress("mở Muse")
        muse.init_aymh_session()
        progress("khởi tạo xác thực")
        muse.restart_native_auth()
        if otp is None:
            mail = GeneratorEmailClient()
            progress("mở hộp thư")
            try:
                existing_otps = set(mail.extract_all_otps_from_html(mail.open_inbox(email)))
            except GeneratorEmailClient.INBOX_ERRORS:
                existing_otps = set()
        progress("chuẩn bị yêu cầu OTP")
        muse.send_caa_event("contactpoint_page_shown", "contactpoint_page_interaction", "contactpoint")
        progress("gửi mã OTP")
        muse.send_otp(email)
        if otp is None:
            progress("chờ mã OTP")
            try:
                otp = mail.poll_for_otp(email, timeout_sec=timeout_sec, ignore_codes=existing_otps)
            except TimeoutError as exc:
                diagnostic = getattr(mail, "otp_diagnostics", None)
                if isinstance(diagnostic, str):
                    exc.otp_diagnostics = diagnostic
                raise
        elif not re.fullmatch(r"\d{6}", str(otp).strip()):
            raise ValueError("Mã OTP phải gồm đúng 6 chữ số.")
        else:
            otp = str(otp).strip()
        finish_muse_login(muse, otp, progress)
    finally:
        if mail is not None:
            mail.sess.close()


@app.post("/api/accounts/login-email")
@app.post("/api/accounts/<account_id>/login")
def login_email(account_id=None):
    data = request.get_json(silent=True) or request.form
    if not hasattr(data, "get"):
        raise ValueError("Dữ liệu đăng nhập không hợp lệ.")
    with state_lock:
        require_writable()
        if account_id is not None:
            account = next((a for a in config["accounts"] if a["id"] == account_id), None)
            if account is None:
                abort(404)
            if account_id in busy:
                abort(409, description="Tài khoản đang chạy tác vụ; chờ hoàn tất rồi đăng nhập lại.")
            raw_email = account.get("email") or ""
        else:
            raw_email = data.get("email") or ""
        if not isinstance(raw_email, str):
            raise ValueError("Email không hợp lệ.")
        email = validate_email(raw_email.strip())
        if not email:
            raise ValueError("Vui lòng thêm email tài khoản trước khi đăng nhập.")
        if any(
            a["id"] != account_id and email.casefold() in
            ((a.get("email") or "").strip().casefold(), (a.get("name") or "").strip().casefold())
            for a in config["accounts"]
        ):
            raise ValueError(f"Tài khoản '{email}' đã tồn tại trong danh sách.")
        if account_id is None and len(config["accounts"]) >= 30:
            raise ValueError("Tối đa 30 tài khoản.")
        key = account_id if account_id is not None else email.casefold()
        otp = data.get("otp")
        if otp is not None and not isinstance(otp, str):
            raise ValueError("Mã OTP không hợp lệ.")
        otp = otp.strip() if isinstance(otp, str) else None
        if otp == "":
            otp = None
        if otp is not None and not re.fullmatch(r"\d{6}", otp):
            raise ValueError("Mã OTP phải gồm đúng 6 chữ số.")
        pending = pending_otp_logins.get(email.casefold())
        if otp and (pending is None or pending.get("email", "").casefold() != email.casefold()):
            raise ValueError("Chưa có phiên chờ OTP cho email này. Gửi mã trước.")
        if otp is None and (key in pending_logins or email.casefold() in pending_logins.values()):
            abort(409, description="Tài khoản đang đăng nhập; chờ hoàn tất.")
        if otp is None:
            pending_logins[key] = email.casefold()

    muse = None
    step = "khởi tạo kết nối"
    session_saved = False
    keep_otp_session = False
    def progress(value):
        nonlocal step
        step = value
    try:
        if otp:
            pending = pending_otp_logins.pop(email.casefold())
            muse = pending["muse"]
            account_id = pending.get("account_id")
            email = pending.get("email") or email
            key = pending.get("key") or key
            try:
                finish_muse_login(muse, otp, progress)
            except Exception:
                pending_otp_logins[email.casefold()] = pending
                keep_otp_session = True
                muse = None
                raise
        else:
            muse = MuseClient()
            try:
                fresh_login(muse, email, progress, timeout_sec=30)
            except TimeoutError as exc:
                pending_otp_logins[email.casefold()] = {
                    "muse": muse, "email": email, "account_id": account_id, "key": key, "at": time.monotonic()}
                keep_otp_session = True
                muse = None
                diagnostic = getattr(exc, "otp_diagnostics", None)
                message = diagnostic if isinstance(diagnostic, str) else "Hết thời gian chờ OTP từ hộp thư."
                return jsonify(status="otp_required", email=email,
                               message=message + " Nhập mã 6 số từ email rồi bấm Xác nhận OTP."), 202
        progress("lưu phiên đăng nhập")
        with state_lock:
            account = add_authenticated_account(muse, email, account_id)
            session_saved = True
            if account_id is None:
                pending_logins.pop(key, None)
                key = account["id"]
                pending_logins[key] = email.casefold()
        progress("cập nhật hạn mức và mã invite")
        read_usage(muse, account)
        with state_lock:
            refresh_pending.discard(account["id"])
            account = copy.deepcopy(next(a for a in config["accounts"] if a["id"] == account["id"]))
        return jsonify(status="done", account=account,
                       message=f"Đã đăng nhập thành công {email}."), 200 if account_id is not None else 201
    except Exception as exc:
        upstream_status = getattr(getattr(exc, "response", None), "status_code", None)
        detail = type(exc).__name__
        if isinstance(upstream_status, int) and 100 <= upstream_status <= 599:
            detail += f", HTTP {upstream_status}"
        for name in ("errno", "winerror"):
            value = getattr(exc, name, None)
            if isinstance(value, int):
                detail += f", {name}={value}"
        reason = ""
        status = 502
        if isinstance(exc, HTTPException):
            reason, status = exc.description, exc.code
        elif isinstance(exc, PermissionError):
            reason, status = "Không có quyền đọc/ghi hoặc file đang bị khóa.", 500
        elif isinstance(exc, TimeoutError) or "Timeout" in type(exc).__name__:
            diagnostic = getattr(exc, "otp_diagnostics", None)
            reason, status = diagnostic if isinstance(diagnostic, str) else "Hết thời gian chờ phản hồi.", 504
        elif isinstance(exc, OSError) and step == "lưu phiên đăng nhập":
            reason, status = "Không lưu được file cấu hình hoặc session trên máy.", 500
        elif isinstance(exc, ValueError):
            reason = str(exc)[:300]
            if step == "lưu phiên đăng nhập":
                status = 400
        app.logger.error("Account login failed at %s (%s)\n%s", step, detail,
                         "".join(traceback.format_tb(exc.__traceback__)))
        saved_note = "Phiên mới đã được lưu." if session_saved else "Chưa hoàn tất lưu phiên mới."
        return jsonify(error=f"Đăng nhập lỗi tại bước {step} ({detail}). {reason} {saved_note}",
                       step=step, error_type=type(exc).__name__), status
    finally:
        try:
            if muse is not None:
                muse.sess.close()
        finally:
            with state_lock:
                if not keep_otp_session:
                    pending_logins.pop(key, None)
                    pending_otp_logins.pop(email.casefold(), None)
                dispatch_locked()


@app.post("/api/accounts/refresh-due")
def refresh_due():
    with state_lock:
        require_writable()
        now = time.monotonic()
        for account in config["accounts"]:
            aid = account["id"]
            if aid not in busy and aid not in refresh_pending and now >= refresh_after.get(aid, 0):
                refresh_pending.add(aid)
        dispatch_locked()
    return jsonify(message="Đã kiểm tra lịch cập nhật."), 202


@app.post("/api/accounts/<account_id>/refresh")
def refresh_account(account_id):
    with state_lock:
        require_writable()
        if not any(a["id"] == account_id for a in config["accounts"]):
            abort(404)
        refresh_pending.add(account_id)
        dispatch_locked()
    return jsonify(message="Đã xếp lịch cập nhật hạn mức."), 202


VIDEO_CHECK_PROMPT = "Hãy tạo video con mèo đi trong 3s"


def parse_video_status(result):
    """Require a downloaded, readable video, not an assistant's claim."""
    durations = [probe_video_duration(path) for path in result.get("saved_files", [])]
    yes = any(duration is not None and duration > 0 for duration in durations)
    detail = ("Đã nhận video tạo thử; yêu cầu 3 giây. " if yes else "Chưa nhận được video tạo thử hợp lệ. ")
    return {"status": "yes" if yes else "no", "detail": (detail + (result.get("text") or "").strip())[:300]}


async def video_check_turn(muse, output):
    ws = MuseNoiseWebSocketClient(muse.build_noise_ws_url(request_id="video-check-" + uuid.uuid4().hex))
    try:
        await ws.connect()
        initialized = await ws.initialize_session(new_chat=True)
        for name, step in initialized.items():
            if isinstance(step, dict) and (step.get("error") or isinstance(step.get("status"), int) and step["status"] >= 400):
                raise GenerationError(f"Muse không khởi tạo được bước {name}.")
        session_id = initialized.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            raise GenerationError("Muse không cấp chat riêng để kiểm tra.")
        send = True
        deadline = time.monotonic() + 1800
        while time.monotonic() < deadline:
            try:
                result = await ws.generate_video(
                    prompt=VIDEO_CHECK_PROMPT, output_mp4_path=str(output), muse_http_client=muse,
                    timeout=min(180.0, deadline - time.monotonic()), new_chat=False,
                    session_id=session_id, send_prompt=send,
                    terminal_text=lambda text: bool(region_block_reason(text) or video_limit_reason(text)))
            except (TimeoutError, ConnectionError):
                session_id = getattr(ws, "active_session_id", None) or session_id
                send = False
                await ws.close()
                await ws.connect()
                await ws.initialize_session(new_chat=False, session_id=session_id)
                continue
            session_id = result.get("session_id") or session_id
            if (result.get("saved_files") or result.get("status") in ("failed", "error", "blocked", "cancelled")
                    or video_limit_reason(result.get("text")) or region_block_reason(result.get("text"))):
                return result
            if result.get("status") == "completed":
                return result
            send = False
            await asyncio.sleep(5)
        raise TimeoutError("Chưa nhận được kết quả tạo thử sau 30 phút; không gửi lại lệnh tạo.")
    finally:
        await ws.close()


def run_video_check(account_id):
    check = {"status": "no", "detail": "Không kiểm tra được."}
    muse = MuseClient()
    try:
        with state_lock:
            account = copy.deepcopy(next((a for a in config["accounts"] if a["id"] == account_id), None))
        if account is None:
            return
        login_for_job(muse, account, None)
        muse.wake_vm()
        muse.get_vm_session()
        with tempfile.TemporaryDirectory(prefix="muse-video-check-") as directory:
            result = asyncio.run(asyncio.wait_for(video_check_turn(muse, Path(directory) / "cat.mp4"), 1920))
            check = parse_video_status(result)
        if video_limit_reason(result.get("text")):
            mark_video_limit(account_id)
    except Exception as exc:
        app.logger.exception("Video ability check failed")
        check = {"status": "no", "detail": f"Không kiểm tra được ({type(exc).__name__}): {exc}"[:300]}
    finally:
        muse.sess.close()
        with state_lock:
            video_checks.discard(account_id)
            current = next((a for a in config["accounts"] if a["id"] == account_id), None)
            if current is not None:
                current["video_check"] = dict(check, checked_at=time.time())
                if check["status"] == "yes":
                    current.pop("video_limit_at", None)
                try:
                    atomic_json(CONFIG_PATH, config)
                except OSError:
                    app.logger.exception("Cannot persist video check result")


@app.post("/api/accounts/<account_id>/video-check")
def check_video_ability(account_id):
    with state_lock:
        require_writable()
        account = next((a for a in config["accounts"] if a["id"] == account_id), None)
        if account is None:
            abort(404)
        if not (account.get("email") or "").strip():
            abort(409, description="Thêm email tài khoản trước khi kiểm tra.")
        if account_id in pending_logins:
            abort(409, description="Tài khoản đang đăng nhập; chờ hoàn tất.")
        if account_id in video_checks:
            return jsonify(message="Đang kiểm tra khả năng tạo video…"), 202
        video_checks.add(account_id)
    try:
        submit_worker(run_video_check, account_id)
    except Exception:
        with state_lock:
            video_checks.discard(account_id)
        raise
    return jsonify(message="Đang tạo thử video mèo 3 giây và chờ kết quả; có sử dụng lượt tạo video."), 202


def record_retry_state(job, result):
    # ponytail: require explicit native rejection; add provider-specific schemas when documented.
    calls = result.get("tool_calls") or []
    codes = {"region_restricted", "unsupported_region", "country_not_supported", "account_disabled", "insufficient_quota"}
    rejected = []
    for call in calls:
        native = call.get("result") if isinstance(call, dict) else None
        if isinstance(native, str):
            try:
                native = json.loads(native)
            except ValueError:
                native = None
        if not isinstance(native, dict):
            return
        if native.get("submitted") is not False and native.get("status") != "rejected":
            return
        error = native.get("error", {})
        code = native.get("code") or (error.get("code") if isinstance(error, dict) else None)
        rejected.append(str(code or "").lower())
    if (rejected and any(code in codes for code in rejected)
            and result.get("status") in ("error", "failed", "blocked")
            and not any(result.get(key) for key in ("saved_files", "video_paths", "image_paths"))):
        job.update(retry_safe=True, retry_reason="native_rejection", retry_codes=rejected)
        save_job_meta(job)
        raise GenerationError("Công cụ Muse từ chối trước khi chạy: " + ", ".join(rejected))


def save_job_meta(job):
    out_dir = OUTPUT_DIR / job["id"]
    if not out_dir.is_dir():
        return
    try:
        atomic_json(out_dir / "meta.json", job)
    except OSError:
        pass


video_cache = VideoCache()


def remember_remote_videos(job, result):
    files, paths = result.get('saved_files', []), result.get('video_paths', [])
    if len(files) != len(paths) or not job.get('muse_account_vm') or not job.get('muse_account_email'):
        return
    for raw, remote in zip(files, paths):
        local = Path(raw).resolve()
        normalized, _ = MuseNoiseWebSocketClient.normalize_workspace_raw_path(remote)
        if (local.parent != (OUTPUT_DIR / job['id']).resolve() or not normalized.startswith('workspace/')
                or any(part in ('.', '..') for part in normalized.split('/'))):
            continue
        with local.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        with state_lock:
            descriptors = job.setdefault('remote_videos', {})
            for previous, descriptor in list(descriptors.items()):
                if (MuseNoiseWebSocketClient.normalize_workspace_raw_path(descriptor['path'])[0] == normalized
                        and descriptor['sha256'] != digest):
                    # An overwritten remote draft must keep its remaining local copy.
                    del descriptors[previous]
            descriptors[str(local)] = {
                'account_id': job['account_id'], 'email': job['muse_account_email'],
                'vm': job['muse_account_vm'], 'session_id': result.get('session_id'), 'path': remote,
                'size': local.stat().st_size, 'sha256': digest}


def fetch_remote_video(descriptor, destination):
    with state_lock:
        account = next((copy.deepcopy(a) for a in config['accounts'] if a['id'] == descriptor['account_id']), None)
    if (not account or (account.get('email') or '').strip().casefold() != descriptor['email']):
        abort(409, description='Tài khoản Muse gốc không còn khớp; không lấy video từ tài khoản khác.')
    muse = MuseClient()
    try:
        if not muse.load_session(str(session_path(account))):
            abort(409, description='Cần đăng nhập lại tài khoản Muse gốc để xem video.')
        if not muse.gateway_init or muse.gateway_init.vm_name != descriptor['vm']:
            abort(409, description='Máy ảo Muse đã thay đổi; không lấy nhầm video.')
        muse.wake_vm(timeout=30)
        muse.get_vm_session(timeout=30)

        async def download():
            ws = MuseNoiseWebSocketClient(muse.build_noise_ws_url(request_id='playback-' + uuid.uuid4().hex))
            try:
                await ws.connect(session_id=descriptor.get('session_id'))
                with destination.open('wb') as stream:
                    await ws.download_raw_file_to(descriptor['path'], stream, timeout=150,
                                                  max_bytes=descriptor['size'])
            finally:
                await ws.close()
        asyncio.run(asyncio.wait_for(download(), timeout=180))
    except HTTPException:
        raise
    except Exception as exc:
        app.logger.warning('Muse video retrieval failed (%s)', type(exc).__name__)
        abort(502, description='Không lấy được video từ Muse; kiểm tra phiên đăng nhập rồi thử lại.')
    finally:
        muse.sess.close()


@contextmanager
def video_source(job_id, index):
    with state_lock:
        job = jobs.get(job_id, {})
        files = job.get('files', [])
        if job.get('media_kind') == 'image' or not 0 <= index < len(files):
            abort(404, description='Không tìm thấy video.')
        path = Path(files[index]).resolve()
        if path.parent != (OUTPUT_DIR / job_id).resolve():
            abort(404, description='Đường dẫn video không hợp lệ.')
        remote = copy.deepcopy(job.get('remote_videos', {}).get(str(path)))
    if remote:
        def fetch(descriptor, destination):
            try:
                stream = path.open('rb')
            except FileNotFoundError:
                fetch_remote_video(descriptor, destination)
            else:
                with stream, destination.open('wb') as target:
                    shutil.copyfileobj(stream, target, 1024 * 1024)
        with video_cache.source(remote, fetch) as cached:
            yield cached
    elif path.is_file():
        yield path
    else:
        abort(404, description='File video không còn tồn tại.')


def release_remote_videos(job):
    if job.get('media_kind') == 'image':
        return
    paths = [Path(raw) for raw in job.get('files', []) if raw in job.get('remote_videos', {})]
    if not paths:
        return
    # Persist the recovery mapping before removing any disposable local copy.
    with state_lock:
        snapshot = copy.deepcopy(job)
    atomic_json(OUTPUT_DIR / job['id'] / 'meta.json', snapshot)
    for path in paths:
        if path.resolve().parent == (OUTPUT_DIR / job['id']).resolve():
            try:
                path.unlink(missing_ok=True)
            except OSError:
                app.logger.warning('Video copy still in use; kept local copy for job %s', job['id'])


def video_delivery(job_id, paths, output, target_duration=30):
    files = []
    for raw in paths:
        path = Path(raw).resolve()
        if path.parent != output.resolve() or not path.is_file() or not path.stat().st_size:
            continue
        with path.open("rb") as stream:
            header = stream.read(12)
        if header[4:8] != b"ftyp" and not header.startswith(b"\x1a\x45\xdf\xa3"):
            continue
        files.append(path)
    if not files:
        raise GenerationError("Dữ liệu tải về không phải video MP4/WebM hợp lệ.")
    stats = [path.stat() for path in files]
    durations = [cached_video_duration(str(path), stat.st_mtime_ns, stat.st_size)
                 for path, stat in zip(files, stats)]
    job = jobs.get(job_id) if isinstance(jobs, dict) else None
    audio_needed = bool(job.get("original_audio") or job.get("speech_required")) if isinstance(job, dict) else False
    matching = [i for i, duration in enumerate(durations)
                if duration is not None and abs(duration - target_duration) <= 0.5
                and (not audio_needed or probe_video_has_audio(files[i]))]
    if not matching:
        matching = [i for i, duration in enumerate(durations)
                    if duration is not None and abs(duration - target_duration) <= 0.5]
    candidates = matching or list(range(len(files)))
    history_index = min(candidates, key=lambda i: (
        0 if matching else abs(durations[i] - target_duration) if durations[i] is not None else float("inf"),
        -stats[i].st_mtime_ns))
    return {"files": [str(path) for path in files], "sizes": [stat.st_size for stat in stats],
            "videos": [f"/api/jobs/{job_id}/videos/{i}" for i in range(len(files))],
            "video_durations": durations,
            "history_index": history_index,
            "video_revision": "|".join(f"{path.name}:{stat.st_mtime_ns}" for path, stat in zip(files, stats))}


def publish_video_draft(job, paths, output, *, prefer=True):
    incoming = [str(Path(path).resolve()) for path in paths]
    fingerprints = {}
    for raw in incoming:
        path = Path(raw)
        if path.parent != output.resolve():
            raise GenerationError("Muse trả file ngoài thư mục job; không nhận video của luồng khác.")
        with path.open("rb") as stream:
            fingerprints[raw] = hashlib.file_digest(stream, "sha256").hexdigest()
    with state_lock:
        for other in jobs.values():
            if other["id"] != job["id"] and set(fingerprints.values()).intersection(
                    other.get("video_fingerprints", {}).values()):
                raise GenerationError("Muse trả video trùng với job khác; đã chặn để tránh giao nhầm giữa các luồng.")
        previous = list(job.get("files", []))
        job.setdefault("video_fingerprints", {}).update(fingerprints)
    files = unique_video_files(dict.fromkeys(incoming + previous if prefer else previous + incoming))
    delivery = video_delivery(job["id"], files, output, job.get("duration", 30))
    update_job(job["id"], **delivery, draft=True,
               forced=bool(job.get("forced_video")), qa_status="checking",
               video_qa=["incomplete"] * len(files))
    return files


def video_task_error(job_id, message):
    job = jobs[job_id]
    values = {}
    status = "error"
    if job.get("cancel_requested"):
        update_job(job_id, status="error", message="Đã hủy xử lý tại ứng dụng; tác vụ đã gửi Muse có thể vẫn chạy từ xa.",
                   retry_safe=False, draft=bool(job.get("files")))
        return
    if job.get("files"):
        try:
            values = video_delivery(job_id, job["files"], OUTPUT_DIR / job_id, job.get("duration", 30))
        except (GenerationError, OSError):
            pass
        else:
            audio_needed = bool(job.get("original_audio") or job.get("speech_required"))
            complete = False
            try:
                verify_video_technical(values["files"][values["history_index"]], audio_needed, job.get("duration", 30),
                                       job.get("aspect_ratio", "9:16"))
            except GenerationError as exc:
                if str(exc) not in message:
                    message = f"{exc} {message}"
            else:
                complete = True
                remote = job.get('remote_videos', {}).get(values['files'][values['history_index']])
                if remote:
                    job['verified_video_sha256'] = remote['sha256']
            status = "done" if complete else "error"
            message = ("Đã tạo video đúng định dạng để xem/tải; QA hoặc sửa tiếp chưa hoàn tất. " if complete
                       else "Bản nháp vẫn xem/tải được. ") + message
            values.update(draft=True, forced=bool(job.get("force_video") or job.get("forced_video")),
                          qa_status="incomplete" if job.get("qa_status") == "checking" else job.get("qa_status", "incomplete"))
    update_job(job_id, status=status, message=message, **values)


def load_saved_jobs():
    if not OUTPUT_DIR.is_dir():
        return
    loaded = []
    try:
        saved_videos = [p.resolve() for folder in OUTPUT_DIR.iterdir()
                        if folder.is_dir() and re.fullmatch(r"[a-f0-9]{32}", folder.name)
                        for p in folder.iterdir()
                        if p.is_file() and p.suffix.lower() in {".mp4", ".webm"} and p.stat().st_size > 0]
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda p: (lambda st: cached_video_duration(str(p), st.st_mtime_ns, st.st_size))(p.stat()),
                          saved_videos))
    except OSError:
        pass
    for folder in OUTPUT_DIR.iterdir():
        if not folder.is_dir() or not re.fullmatch(r"[a-f0-9]{32}", folder.name):
            continue
        job_id = folder.name
        video_files = sorted(
            [p.resolve() for p in folder.iterdir() if p.is_file() and p.suffix.lower() in {".mp4", ".webm"} and p.stat().st_size > 0],
            key=lambda p: p.name,
        )
        meta_path = folder / "meta.json"
        meta = {}
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                meta = {}
        if not isinstance(meta, dict):
            meta = {}
        # Worker slots belong to this process, never to restored history.
        meta.pop("active_slot", None)
        if meta.get('video_sent') and not meta.get('remote_terminal') and not meta.get('retry_safe'):
            meta['video_slot_held'] = True
        if meta.get("media_kind") == "image":
            paths = [str(Path(p).resolve()) for p in meta.get("files", [])
                     if Path(p).resolve().parent == folder.resolve() and Path(p).is_file()]
            meta.update(id=job_id, files=paths, videos=[], images=[f"/api/jobs/{job_id}/images/{i}" for i in range(len(paths))])
            if meta.get("status") != "done" or not paths:
                interrupted = meta.get("status") in ("preparing", "queued", "running")
                # Keep the reason the job actually ended with; only a job cut off
                # mid-flight has no explanation of its own worth showing.
                meta.update(status="error", **({"message": "Tác vụ ảnh đã dừng; không tự gửi lại Muse.",
                                                "finished_at": time.time()} if interrupted
                                               or not str(meta.get("message") or "").strip() else {}))
                if meta.get("workflow"):
                    meta.update(remote_terminal=False, retry_safe=False)
                if interrupted:
                    save_job_meta(meta)
            jobs[job_id] = meta
            continue
        remote = meta.get('remote_videos', {})
        recorded = meta.get('files', [])
        if remote and recorded and all(
                Path(raw).resolve().parent == folder.resolve()
                and (Path(raw).is_file() or (isinstance(remote.get(raw), dict)
                     and remote[raw].get('path') and remote[raw].get('vm')
                     and remote[raw].get('email') and remote[raw].get('account_id')
                     and re.fullmatch(r'[a-f0-9]{64}', remote[raw].get('sha256', ''))
                     and type(remote[raw].get('size')) is int
                     and 0 < remote[raw]['size'] <= VideoCache.MAX_FILE)) for raw in recorded):
            meta.update(id=job_id, videos=[f'/api/jobs/{job_id}/videos/{i}' for i in range(len(recorded))])
            if meta.get('status') not in ('done', 'error'):
                meta.update(status='error', remote_terminal=False, retry_safe=False,
                            message='Ứng dụng đã dừng giữa tác vụ; không tự gửi lại Muse.', finished_at=time.time())
            loaded.append(meta)
            continue
        # Older video jobs stored 1:1 even though generation always requested 9:16.
        if not meta.get("aspect_ratio_explicit"):
            meta["aspect_ratio"] = "9:16"
        # Files alone may be a reference or unfinished download, never proof of success.
        if meta.get("status") != "done":
            if not meta:
                continue
            interrupted = meta.get("status") in ("waiting_image", "preparing", "queued", "running")
            recorded_drafts = list(dict.fromkeys(Path(p).resolve() for p in meta.get("files", [])))
            drafts = [p for p in recorded_drafts if p in video_files]
            if not drafts:
                # Older jobs saved the candidate in QA reports, but lost its delivery metadata on errors.
                for report_path in sorted(folder.glob("frame_qa_round_*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
                    try:
                        report = json.loads(report_path.read_text(encoding="utf-8"))
                        candidate = Path(report["video"]).resolve()
                        if candidate in video_files and cached_video_duration(
                                str(candidate), candidate.stat().st_mtime_ns, candidate.stat().st_size):
                            drafts = [candidate]
                            break
                    except (OSError, ValueError, KeyError, TypeError):
                        continue
            meta.update(id=job_id, status="error", files=[], videos=[], sizes=[])
            if drafts:
                try:
                    meta.update(video_delivery(job_id, drafts, folder, meta.get("duration", 30)), draft=True,
                                forced=bool(meta.get("forced_video") or meta.get("force_video")),
                                qa_status="incomplete", video_qa=["incomplete"] * len(drafts))
                except (GenerationError, OSError):
                    pass
            if interrupted:
                meta.update(message="Ứng dụng đã dừng giữa tác vụ; không tự gửi lại Muse.", finished_at=time.time())
                if meta.get("workflow_id"):
                    meta.update(remote_terminal=False, retry_safe=False)
                meta.setdefault("log", []).append({"at": time.time(), "message": meta["message"]})
            if meta.get("videos"):
                complete = False
                try:
                    verify_video_technical(meta["files"][meta["history_index"]],
                                           bool(meta.get("original_audio") or meta.get("speech_required")),
                                           meta.get("duration", 30), meta.get("aspect_ratio", "9:16"))
                except GenerationError:
                    pass
                else:
                    complete = True
                meta.update(status="done" if complete else "error", finished_at=meta.get("finished_at") or time.time(),
                            message="Bản nháp vẫn xem/tải được; tác vụ chưa hoàn tất. " +
                            meta.get("message", "").replace("Bản nháp vẫn xem/tải được; tác vụ chưa hoàn tất. ", ""))
            save_job_meta(meta)
            loaded.append(meta)
            continue
        recorded = list(dict.fromkeys(Path(p).resolve() for p in meta.get("files", [])))
        video_files = [p for p in recorded if p in video_files]
        if not video_files:
            meta.update(id=job_id, status="error", files=[], videos=[], sizes=[], message="Video kết quả không còn tồn tại.")
            loaded.append(meta)
            continue
        mtime = max(p.stat().st_mtime for p in video_files)
        ctime = min(p.stat().st_ctime for p in video_files)
        refs_dir = folder / "refs"
        ref_files = []
        if refs_dir.is_dir():
            ref_files = sorted(
                [p.resolve() for p in refs_dir.iterdir() if p.is_file() and p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"} and p.stat().st_size > 0],
                key=lambda p: p.name,
            )
        job = {
            "id": job_id,
            "batch_id": meta.get("batch_id") or job_id,
            "mode": meta.get("mode", "1"),
            "duration": meta.get("duration", 30),
            "aspect_ratio": meta.get("aspect_ratio", "9:16"),
            "analysis": meta.get("analysis", False),
            "presenter": meta.get("presenter", False),
            "voiceover": meta.get("voiceover", meta.get("speech_required", False) and not meta.get("presenter", False)),
            "original_audio": meta.get("original_audio", False),
            "speech_required": meta.get("speech_required", False) and not meta.get("original_audio", False),
            "variants": bool(meta.get("variants")),
            "variant_index": meta.get("variant_index"),
            "variant_total": meta.get("variant_total"),
            "prompt": meta.get("prompt") or "Video đã tạo trước đó (khôi phục từ thư mục outputs)",
            "status": "done",
            "message": meta.get("message") or "Tạo video hoàn tất.",
            "created_at": meta.get("created_at") or ctime,
            "started_at": meta.get("started_at") or ctime,
            "finished_at": meta.get("finished_at") or mtime,
            "account_name": meta.get("account_name") or (config["accounts"][0]["name"] if config["accounts"] else "Muse"),
            "files": [str(p) for p in video_files],
            "sizes": [p.stat().st_size for p in video_files],
            "videos": [f"/api/jobs/{job_id}/videos/{i}" for i in range(len(video_files))],
            "ref_files": [str(p) for p in ref_files],
            "ref_names": meta.get("ref_names") or [p.name for p in ref_files],
            "ref_context": meta.get("ref_context") or "",
            "refs": [f"/api/jobs/{job_id}/refs/{i}" for i in range(len(ref_files))],
            "text": meta.get("text") or "",
            "log": meta.get("log") or [{"at": mtime, "message": "Tạo video hoàn tất."}],
        }
        for key in ("pipeline", "requirements", "source_requirements", "prompt_only", "simple_prompt", "owner_id", "remote_terminal",
                    "aspect_ratio_explicit", "workflow_id", "workflow_image_id", "workflow_branch_index", "workflow_rules",
                    "account_id", "video_sent", "video_slot_held"):
            if key in meta:
                job[key] = meta[key]
        job["video_fingerprints"] = meta.get("video_fingerprints", {})
        job.update(video_delivery(job_id, video_files, folder, job["duration"]))
        job.update(draft=bool(meta.get("draft") or meta.get("forced_video") or meta.get("forced")),
                   forced=bool(meta.get("forced_video") or meta.get("forced")),
                   qa_status=meta.get("qa_status", "incomplete"),
                   video_qa=[(dict(zip(meta.get("files", []), meta.get("video_qa", []))))
                             .get(str(p), "incomplete") for p in video_files])
        loaded.append(job)
        if not meta_path.is_file():
            save_job_meta(job)
    loaded.sort(key=lambda j: j.get("finished_at") or j.get("created_at") or 0)
    for j in loaded:
        jobs[j["id"]] = j
    for job in jobs.values():
        workflow = job.get("workflow")
        if workflow and workflow.get("phase") in ("waiting_image", "transitioning"):
            workflow.update(phase="stopped", message="Ứng dụng đã dừng giữa quy trình; video không tự gửi lại. Kiểm tra kết quả trước khi chạy lại.")
            save_job_meta(job)


def settle_job_credit(job):
    auth.record_job(job)
    success = False
    if job.get('status') == 'done' and job.get('media_kind') == 'image':
        success = bool(job.get('images') and all(Path(path).is_file() for path in job.get('files', []))
                       and (not job.get('workflow') or job.get('image_validated')))
    elif job.get('status') == 'done' and not job.get('prompt_only'):
        verified = job.get('verified_video_sha256')
        success = bool(verified and any(item.get('sha256') == verified
                                       for item in job.get('remote_videos', {}).values()))
        for path in ([] if success else job.get('files', [])):
            try:
                verify_video_technical(path, bool(job.get('original_audio') or job.get('speech_required')),
                                       job.get('duration', 30), job.get('aspect_ratio', '9:16'))
            except (GenerationError, OSError):
                continue
            success = True
            break
    auth.settle(job['id'], success=success,
                definite=bool(job.get('remote_terminal') or job.get('retry_safe')) and not job.get('cancel_requested'))


def update_job(job_id, **values):
    with state_lock:
        job = jobs[job_id]
        if job.get("cancel_requested"):
            if values.get("status") != "error":
                raise GenerationError("Đã yêu cầu hủy tác vụ.")
            values.update(message=job.get("workflow_stop_reason") or "Đã hủy xử lý tại ứng dụng; tác vụ đã gửi Muse có thể vẫn chạy từ xa.", retry_safe=False)
        if "message" in values and values["message"] != job.get("message"):
            job["log"].append({"at": time.time(), "message": values["message"]})
        if values.get("status") in ("done", "error"):
            values["finished_at"] = time.time()
        job.update(values)
        if (values.get("status") in ("done", "error") or "files" in values) and not job.get("image_chat_unresolved"):
            save_job_meta(job)
        if values.get('status') in ('done', 'error') and not job.get('active_slot'):
            settle_job_credit(job)






analyst_account = contextvars.ContextVar("analyst_account", default=None)
MUSE_ANALYST_PREAMBLE = (
    "ANALYST MODE: you are a text-only analysis service inside an automated video pipeline. "
    "Do NOT call tools, run code, browse, create files, or generate/edit any image or video in this chat. "
    "Read the sections and attached images, then reply in ONE message containing only the requested answer. "
    "Images are numbered in attachment order and cited below as [Attached image N]."
)
MUSE_ANALYST_ROLES = {"system": "INSTRUCTIONS", "user": "REQUEST", "assistant": "YOUR PREVIOUS ANSWER"}


def muse_analyst_prompt(messages, directory, json_mode=False):
    """Flatten OpenAI-style chat messages into one Muse turn; data-URL images become attachments."""
    parts, images = [MUSE_ANALYST_PREAMBLE], []
    for message in messages:
        content = message.get("content")
        items = [{"type": "text", "text": content}] if isinstance(content, str) else content
        if not isinstance(items, list):
            raise AnalysisError("Tin nhắn phân tích không hợp lệ.")
        section = []
        for item in items:
            kind = item.get("type") if isinstance(item, dict) else None
            if kind == "text":
                section.append(item.get("text") or "")
            elif kind == "image_url":
                header, _, data = ((item.get("image_url") or {}).get("url") or "").partition(",")
                match = re.fullmatch(r"data:image/(jpeg|jpg|png|webp);base64", header)
                if not match:
                    raise AnalysisError("Muse phân tích chỉ nhận ảnh data URL base64 (JPEG/PNG/WebP).")
                path = Path(directory) / f"analyst_{len(images) + 1:02d}.{match.group(1).replace('jpeg', 'jpg')}"
                path.write_bytes(base64.b64decode(data, validate=True))
                images.append(str(path))
                section.append(f"[Attached image {len(images)}]")
            else:
                raise AnalysisError("Tin nhắn phân tích có phần nội dung không hỗ trợ.")
        parts.append(f"=== {MUSE_ANALYST_ROLES.get(message.get('role'), 'REQUEST')} ===\n" + "\n".join(section))
    if json_mode:
        parts.append("=== OUTPUT ===\nReturn ONLY one valid RFC8259 JSON object: no markdown fences, no commentary.")
    return "\n\n".join(parts), images


def analyst_account_for_call():
    with state_lock:
        enabled = [a for a in config["accounts"] if a["enabled"] and a["id"] not in pending_logins]
        account = next((a for a in enabled if a["id"] == analyst_account.get()), None)
        if account is None and enabled:
            # Preparation runs before an account is assigned: use the least-loaded enabled account.
            account = min(enabled, key=lambda a: sum(1 for j in jobs.values()
                                                     if j.get("account_id") == a["id"] and j.get("status") == "running"))
        return copy.deepcopy(account) if account else None


async def muse_analyst_turn(muse, prompt, images, timeout):
    ws = MuseNoiseWebSocketClient(muse.build_noise_ws_url(request_id="analyst-" + uuid.uuid4().hex))
    try:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Hết thời gian kết nối phân tích Muse.")
            try:
                await asyncio.wait_for(ws.connect(), timeout=remaining)
                initialized = await asyncio.wait_for(ws.initialize_session(new_chat=True),
                                                     timeout=max(0.1, deadline - time.monotonic()))
                for name, step in initialized.items():
                    if isinstance(step, dict) and (step.get("error") or isinstance(step.get("status"), int) and step["status"] >= 400):
                        raise ConnectionError(f"Muse không khởi tạo được bước {name} cho phân tích.")
                break
            except Exception as exc:
                message = str(exc).lower()
                if not (isinstance(exc, (ConnectionError, TimeoutError))
                        or "connectionclosed" in type(exc).__name__.lower()
                        or "stream" in message and "reset" in message or "response body error" in message):
                    raise
                await ws.close()
                await asyncio.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
        session_id = initialized.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            raise GenerationError("Muse không cấp chat riêng cho phân tích.")
        # output_mp4_path=None: read the reply text only, never download media from the analyst chat.
        send_prompt, reconnect = True, False
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Hết thời gian khôi phục phân tích Muse.")
            try:
                if reconnect:
                    await ws.close()
                    await asyncio.sleep(min(1.0, remaining / 2))
                    await asyncio.wait_for(ws.connect(), timeout=max(0.1, deadline - time.monotonic()))
                    restored = await asyncio.wait_for(ws.initialize_session(new_chat=False, session_id=session_id),
                                                      timeout=max(0.1, deadline - time.monotonic()))
                    if restored.get("session_id") not in (None, session_id):
                        raise GenerationError("Muse trả phiên phân tích khác; dừng để tránh nhầm kết quả.")
                    for name, step in restored.items():
                        if isinstance(step, dict) and (step.get("error") or isinstance(step.get("status"), int) and step["status"] >= 400):
                            raise ConnectionError(f"Muse không khôi phục được bước {name} cho phân tích.")
                    reconnect = False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Hết thời gian khôi phục phân tích Muse.")
                return await asyncio.wait_for(ws.generate_video(
                    prompt=prompt, image_paths=(images or None) if send_prompt else None,
                    output_mp4_path=None, muse_http_client=muse, timeout=remaining,
                    new_chat=False, session_id=session_id, send_prompt=send_prompt), timeout=remaining)
            except Exception as exc:
                message = str(exc).lower()
                if not (isinstance(exc, (ConnectionError, TimeoutError))
                        or "connectionclosed" in type(exc).__name__.lower()
                        or "stream" in message and "reset" in message or "response body error" in message):
                    raise
                send_prompt, reconnect = False, True
    finally:
        await ws.close()


def muse_analyst(messages, timeout=180, json_mode=False):
    """Muse analysis backend: returns (text, model, error) from a dedicated Muse analyst chat."""
    account = analyst_account_for_call()
    if account is None:
        return "", "", "Không có tài khoản Muse được bật để phân tích."
    muse = MuseClient()
    try:
        deadline = time.monotonic() + timeout
        login_for_job(muse, account, None)
        muse.wake_vm()
        muse.get_vm_session()
        with tempfile.TemporaryDirectory(prefix="muse-analyst-") as directory:
            prompt, images = muse_analyst_prompt(messages, directory, json_mode)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Hết thời gian chuẩn bị phân tích Muse.")
            result = asyncio.run(muse_analyst_turn(muse, prompt, images, remaining))
    except (GenerationError, AnalysisError) as exc:
        return "", "muse", f"Muse phân tích: {exc}"
    except TimeoutError:
        return "", "muse", f"Muse phân tích hết {int(timeout)} giây chờ (TimeoutError); không gửi render."
    except Exception as exc:
        app.logger.exception("Muse analyst turn failed")
        return "", "muse", f"Muse phân tích lỗi ({type(exc).__name__}): {exc}"
    finally:
        muse.sess.close()
    text = (result.get("text") or "").strip()
    if reason := region_block_reason(text):
        return "", "muse", reason
    if result.get("status") in ("failed", "error", "blocked", "cancelled"):
        return "", "muse", f"Muse phân tích dừng ở trạng thái {result.get('status')}."
    if not text:
        return "", "muse", "Muse phân tích không trả nội dung chữ."
    return text, "muse", ""


prompt_requests = set()


@app.post('/api/prompts')
def create_prompt():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400, description='Dữ liệu không hợp lệ.')
    instructions, draft = data.get('instructions'), data.get('draft')
    if (not isinstance(instructions, str) or not 1 <= len(instructions.strip()) <= 12000
            or not isinstance(draft, str) or not 1 <= len(draft.strip()) <= 12000):
        abort(400, description='Nhập hướng dẫn và prompt sơ sài, tối đa 12.000 ký tự mỗi ô.')
    user_id = g.user['id']
    with state_lock:
        if user_id in prompt_requests:
            abort(409, description='Đang tạo prompt; chờ kết quả trước khi gửi tiếp.')
        prompt_requests.add(user_id)
    try:
        text, _, error = muse_analyst([
            {'role': 'system', 'content': instructions.strip()},
            {'role': 'user', 'content': draft.strip()},
        ], timeout=90)
        if error:
            return jsonify(error=error), 502
        return jsonify(prompt=text)
    finally:
        with state_lock:
            prompt_requests.discard(user_id)


analysis_module.MUSE_ANALYST = muse_analyst




def save_images(files, directory):
    if len(files) > MAX_IMAGES:
        raise ValueError(f"Chỉ được chọn tối đa {MAX_IMAGES} ảnh.")
    paths = []
    for idx, upload in enumerate(files):
        data = upload.read(MAX_IMAGE_BYTES + 1)
        if not data or len(data) > MAX_IMAGE_BYTES:
            raise ValueError("Ảnh rỗng hoặc vượt giới hạn 20 MB.")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(data)) as image:
                    extension = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}.get(image.format)
                    if not extension or image.width * image.height > 36_000_000:
                        raise ValueError("Ảnh phải là PNG, JPEG hoặc WebP, tối đa 36 megapixel.")
                    image.verify()
                # Normalize large images (> 2.5 MB or > 2560px) so base64 payload stays within Noise 256-chunk limit
                if len(data) > 2_500_000:
                    with Image.open(io.BytesIO(data)) as img:
                        img.load()
                        max_side = 2560
                        if img.width > max_side or img.height > max_side:
                            img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                        buf = io.BytesIO()
                        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                            rgb = Image.new("RGB", img.size, (255, 255, 255))
                            rgba = img.convert("RGBA")
                            rgb.paste(rgba, mask=rgba.split()[3])
                            img = rgb
                        else:
                            img = img.convert("RGB")
                        img.save(buf, format="JPEG", quality=88, optimize=True)
                        data = buf.getvalue()
                        extension = ".jpg"
        except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning):
            raise ValueError("Không đọc được ảnh tham chiếu.") from None
        raw_name = Path(upload.filename or f"ref_{idx + 1}").stem
        safe_stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", raw_name).strip("._-") or f"ref_{idx + 1}"
        path = Path(directory) / f"{idx + 1:02d}_{safe_stem[:40]}{extension}"
        path.write_bytes(data)
        paths.append(str(path))
    return paths




def save_references(files, directory):
    if len(files) > MAX_IMAGES:
        raise ValueError(f"Chỉ được chọn tối đa {MAX_IMAGES} ảnh tham chiếu.")
    paths, names, context = [], [], []
    total = 0
    for index, upload in enumerate(files, 1):
        name = Path(upload.filename.replace("\\", "/")).name
        extension = Path(name).suffix.lower()
        if extension not in {".png", ".jpg", ".jpeg", ".webp"}:
            raise ValueError("Chỉ nhận PNG, JPEG hoặc WebP.")
        with tempfile.TemporaryDirectory(dir=directory, prefix="ref-") as work:
            source = Path(work) / ("source" + extension)
            size = 0
            with source.open("wb") as target:
                while chunk := upload.read(1024 * 1024):
                    size += len(chunk)
                    total += len(chunk)
                    if size > MAX_IMAGE_BYTES:
                        raise ValueError("Ảnh vượt 20 MiB.")
                    if total > MAX_REFERENCE_BYTES:
                        raise ValueError("Tổng ảnh vượt giới hạn 80 MiB.")
                    target.write(chunk)
            if not size:
                raise ValueError("Tệp tham chiếu rỗng.")
            with source.open("rb") as data:
                normalized = save_images([FileStorage(data, filename=name)], work)[0]
            destination = Path(directory) / f"{index:02d}_{Path(normalized).name}"
            shutil.move(normalized, destination)
            paths.append(str(destination))
        names.append(name)
        context.append(f"Reference {index} is a supplied product image; preserve its visible identity/variant.")
    if context:
        context.append("Use these images as visual references. Generate a continuous video, not a grid or storyboard.")
    return paths, names, "\n".join(context)


DURATION_CACHE_PATH = OUTPUT_DIR / ".video_durations.json"
duration_cache_lock = threading.Lock()
duration_cache = None


@lru_cache(maxsize=2048)
def cached_video_duration(path, modified_ns, size):
    # Persist ffprobe results so startup does not re-probe every saved video.
    global duration_cache
    key = f"{path}|{modified_ns}|{size}"
    with duration_cache_lock:
        if duration_cache is None:
            try:
                data = json.loads(DURATION_CACHE_PATH.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            duration_cache = {k: v for k, v in data.items() if os.path.isfile(k.rsplit("|", 2)[0])} \
                if isinstance(data, dict) else {}
        value = duration_cache.get(key)
    if isinstance(value, (int, float)) and math.isfinite(value) and value > 0:
        return float(value)
    value = probe_video_duration(path)
    if value is not None:
        with duration_cache_lock:
            duration_cache[key] = value
            try:
                atomic_json(DURATION_CACHE_PATH, duration_cache)
            except OSError:
                pass
    return value


def probe_video_duration(path):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe or not Path(path).is_file():
        return None
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, check=True, timeout=5,
        ).stdout.strip()
        value = float(out)
        return value if math.isfinite(value) and value > 0 else None
    except (subprocess.SubprocessError, ValueError, OSError):
        return None


audio_stream_cache = {}
audio_stream_cache_lock = threading.Lock()


def probe_video_has_audio(path):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe or not Path(path).is_file():
        return False
    try:
        st = Path(path).stat()
        key = f"{path}:{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        key = str(path)
    with audio_stream_cache_lock:
        if key in audio_stream_cache:
            return audio_stream_cache[key]
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_type",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, check=True, timeout=5,
        ).stdout.strip().lower()
        has_audio = "audio" in out
        with audio_stream_cache_lock:
            audio_stream_cache[key] = has_audio
        return has_audio
    except (subprocess.SubprocessError, OSError):
        return False


def verify_video_technical(path, speech_required=False, target_duration=30, aspect_ratio="9:16"):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise GenerationError("Thiếu FFprobe; chưa kiểm tra được video kết quả.")
    try:
        probe = subprocess.run(
            [ffprobe, "-v", "error", "-protocol_whitelist", "file", "-show_entries",
             "format=duration:stream=codec_type,width,height,sample_aspect_ratio:stream_tags=rotate:stream_side_data=rotation",
             "-of", "json", str(path)], capture_output=True, check=True, timeout=10)
        info = json.loads(probe.stdout)
        duration = float(info.get("format", {}).get("duration", 0))
        streams = info.get("streams", [])
        video = next(s for s in streams if s.get("codec_type") == "video")
        width, height = int(video["width"]), int(video["height"])
        rotation = float(video.get("tags", {}).get("rotate", 0))
        for side in video.get("side_data_list", []):
            if "rotation" in side:
                rotation = float(side["rotation"])
        if not math.isfinite(rotation):
            raise ValueError("Invalid rotation")
        if int(rotation) % 180:
            width, height = height, width
        if not math.isfinite(target_duration) or not 0 < target_duration <= 150:
            raise GenerationError("Thời lượng đích không hợp lệ.")
        if not math.isfinite(duration) or not target_duration - 0.5 <= duration <= target_duration + 0.5:
            raise GenerationError(f"Video chưa đạt thời lượng {target_duration} giây (sai số tối đa 0,5 giây).")
        if aspect_ratio not in ASPECT_RATIOS:
            raise GenerationError("Tỉ lệ video không hợp lệ.")
        ratio_width, ratio_height = map(int, aspect_ratio.split(":"))
        if min(width, height) <= 0 or abs(width / height / (ratio_width / ratio_height) - 1) > 0.01:
            raise GenerationError(f"Video kết quả không đúng tỉ lệ {aspect_ratio}.")
        if video.get("sample_aspect_ratio", "1:1") not in ("1:1", "N/A"):
            raise GenerationError("Video kết quả không dùng pixel vuông.")
        if speech_required and not any(s.get("codec_type") == "audio" for s in streams):
            raise GenerationError("Video yêu cầu lời thoại/âm thanh gốc nhưng không có luồng âm thanh.")
    except (subprocess.SubprocessError, OSError, ValueError, TypeError, KeyError, StopIteration) as exc:
        raise GenerationError("Không đọc được thông số video; chưa xác nhận chất lượng.") from exc




def image_chat_root(job):
    return job.get("image_chat_root") or job["id"]


def image_chat_busy(job):
    """True when this image's own chat has a turn running or an unknown outcome.

    Each edit opens its own Muse chat, so the lock is per image (anchor) rather
    than per chat tree: editing one version never blocks the others.
    """
    # ponytail: unresolved turns stay locked; add verified remote-turn recovery to unlock.
    anchor, owner = job["id"], job.get("owner_id")
    # A job with an unknown remote outcome locks itself, so its record cannot be dropped
    # while Muse may still be running the turn.
    if job.get("image_chat_unresolved"):
        return True
    return any(other.get("media_kind") == "image" and other.get("image_edit")
               and other.get("image_chat_anchor") == anchor and other.get("owner_id") == owner
               and (other.get("status") in ("preparing", "queued", "running")
                    or other.get("active_slot") or other.get("image_chat_unresolved"))
               for other in jobs.values())


def save_image_chat_state(job, unresolved):
    previous = job.get("image_chat_unresolved", False)
    job["image_chat_unresolved"] = unresolved
    try:
        atomic_json(OUTPUT_DIR / job["id"] / "meta.json", job)
    except OSError as exc:
        job["image_chat_unresolved"] = previous
        raise GenerationError("Không lưu được trạng thái chat ảnh; chưa gửi thêm yêu cầu.") from exc


def claim_muse_session(job, session_id, *, initial=False):
    if not isinstance(session_id, str) or not session_id.strip():
        raise GenerationError("Muse không cấp chat riêng hợp lệ; chưa gửi tiếp.")
    with state_lock:
        previous = job.get("muse_session_id")
        if job.get("media_kind") == "image" and job.get("cancel_requested") and not job.get("image_chat_unresolved"):
            raise GenerationError("Đã yêu cầu hủy tác vụ.")
        if previous and session_id != previous and not initial:
            raise GenerationError("Muse đổi chat giữa job; dừng để tránh gửi lẫn luồng.")
        for other in jobs.values():
            # Every job, including an image edit, owns its own chat; sharing one is always a collision.
            if (other["id"] != job["id"] and other.get("account_id") == job.get("account_id")
                    and session_id in other.get("muse_session_ids", [other.get("muse_session_id")])):
                raise GenerationError("Muse trả chat đã thuộc job khác trên tài khoản; không gửi chung chat.")
        history = job.setdefault("muse_session_ids", [])
        if session_id not in history:
            history.append(session_id)
        job["muse_session_id"] = session_id
        if job.get("media_kind") == "image":
            try:
                atomic_json(OUTPUT_DIR / job["id"] / "meta.json", job)
            except OSError as exc:
                raise GenerationError("Không lưu được phiên Muse; chưa gửi yêu cầu ảnh.") from exc
        else:
            save_job_meta(job)
    return session_id


def prepare_muse_continuation(job, result):
    if (result.get("status") not in ("completed", "failed", "error")
            or (result.get("text") or "").strip() != "Sorry, I ran into a problem while responding. Please try again."
            or result.get("saved_files")):
        return False
    if job.get("cancel_requested"):
        raise GenerationError("Đã yêu cầu hủy tác vụ.")
    if not job.get("muse_session_id"):
        raise GenerationError("Thiếu phiên Muse để gửi Tiếp tục.")
    attempts = job.get("muse_continue_attempts", 0)
    if attempts >= 3:
        raise GenerationError("Muse vẫn lỗi phản hồi sau 3 lần gửi Tiếp tục; đã dừng.")
    job.update(muse_continue_attempts=attempts + 1, remote_terminal=False,
               retry_safe=False, retry_reason="remote_outcome_unknown")
    save_job_meta(job)
    update_job(job["id"], text=result["text"],
               message=f"Muse lỗi phản hồi; gửi Tiếp tục trong cùng chat ({attempts + 1}/3)…")
    return True


async def generate_media_with_recovery(ws, muse, job, deadline, **kwargs):
    reconnect = False
    while True:
        if job.get("cancel_requested"):
            raise GenerationError("Đã yêu cầu hủy tác vụ.")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            if reconnect:
                async def restore():
                    await ws.close()
                    await ws.connect()
                    restored = await ws.initialize_session(new_chat=False, session_id=kwargs["session_id"])
                    for name, step in restored.items():
                        if isinstance(step, dict) and (step.get("error") or isinstance(step.get("status"), int) and step["status"] >= 400):
                            if name == "chat_history":
                                raise MuseChatHistoryError("Muse chat history retrieval failed")
                            raise GenerationError(f"Muse không khôi phục được bước {name}.")
                    claim_muse_session(job, restored.get("session_id") or kwargs["session_id"])
                await asyncio.wait_for(restore(), timeout=min(180.0, remaining))
                reconnect = False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if kwargs.get('send_prompt', True):
                job['remote_terminal'] = False
                if job.get('media_kind') == 'image':
                    with state_lock:
                        if job.get('cancel_requested'):
                            raise GenerationError("Đã yêu cầu hủy tác vụ.")
                        save_image_chat_state(job, True)
                        try:
                            auth.mark_sent(job['id'])
                        except Exception:
                            save_image_chat_state(job, False)
                            raise
                else:
                    auth.mark_sent(job['id'])
            result = await asyncio.wait_for(ws.generate_video(
                **dict(kwargs, timeout=min(kwargs["timeout"], remaining))), timeout=remaining)
            if job.get('image_edit') and result.get('session_id') != job.get('muse_session_id'):
                raise GenerationError("Không xác nhận được phiên chat ảnh; chưa gửi tiếp.")
            job['remote_terminal'] = result.get('status') in ('completed', 'failed', 'error', 'blocked', 'cancelled')
            if job.get('media_kind') == 'image':
                if job['remote_terminal']:
                    with state_lock:
                        save_image_chat_state(job, False)
            else:
                save_job_meta(job)
            if result.get("session_id"):
                claim_muse_session(job, result["session_id"])
            if job.get("media_kind") != "image" and prepare_muse_continuation(job, result):
                kwargs.update(prompt="Tiếp tục", send_prompt=True, new_chat=False,
                              session_id=job["muse_session_id"], file_paths=None, image_paths=None,
                              retrieval_only=False, timeout=2400.0)
                continue
            if (kwargs.get("output_mp4_path") and kwargs.get("media_kind", "video") == "video"
                    and result.get("status") == "completed"
                    and not unique_video_files(result.get("saved_files", []))
                    and not unique_video_files(job.get("files", []))):
                text = result.get("text") or ""
                update_job(job["id"], text=text)
                reject_region_block(job, text)
                raise GenerationError("Muse đã trả kết quả nhưng không có file video; dừng chờ, không gửi lại yêu cầu tạo.")
            return result
        except Exception as exc:
            msg = str(exc).lower()
            history_error = isinstance(exc, MuseChatHistoryError)
            is_conn = (isinstance(exc, (ConnectionError, TimeoutError))
                       or "connectionclosed" in type(exc).__name__.lower()
                       or ("stream" in msg and "reset" in msg)
                       or "response body error" in msg)
            if not is_conn and not history_error:
                raise
            reconnect = True
            if not history_error:
                kwargs.update(send_prompt=False, file_paths=None, image_paths=None, timeout=180.0)
            elif job.get('media_kind') == 'image' and getattr(ws, "_bound_chat_session", None) is None:
                # Chat history failed before Muse acknowledged any prompt; nothing reached the chat.
                try:
                    with state_lock:
                        save_image_chat_state(job, False)
                except GenerationError:
                    app.logger.exception("Cannot clear image chat state")
            update_job(job["id"], message=("Muse chưa trả lịch sử chat; đang thử đọc lại cùng phiên…" if history_error else
                                            "Mất kết nối hoặc quá thời gian chờ Muse; lấy kết quả cùng phiên, không gửi lại lệnh tạo…"))
            if job.get("muse_session_id"):
                kwargs["session_id"] = job["muse_session_id"]
            await asyncio.sleep(min(5.0, max(0.0, deadline - time.monotonic())))
    raise GenerationError("Hết ngân sách chờ pipeline Muse. Chưa xác định kết quả; Muse có thể vẫn chạy từ xa. Không tự gửi lại hoặc đổi tài khoản.")




async def image_pipeline(muse, job, image_paths, output):
    editing = bool(job.get("image_edit"))
    attempts = 4  # ponytail: three new-chat retries after a terminal failure.
    for attempt in range(attempts):
        ws = MuseNoiseWebSocketClient(muse.build_noise_ws_url(request_id="job-" + job["id"]))
        try:
            await ws.connect()
            # Every image turn, including an edit, runs in its own fresh chat so
            # concurrent edits of different versions never interleave.
            initialized = await ws.initialize_session(new_chat=True)
            if initialized.get("session_id") in job.get("muse_session_ids", []):
                raise GenerationError("Muse không cấp chat mới cho lần thử lại; đã dừng.")
            session_id = claim_muse_session(job, initialized.get("session_id"), initial=True)
            def bind_session(sid):
                nonlocal session_id
                session_id = claim_muse_session(job, sid, initial=getattr(ws, "_bound_chat_session", None) is None)
                return session_id
            ws.claim_session = bind_session
            if editing:
                prompt = (f"USER REQUEST:\n{job['prompt']}\n\n"
                          "TASK: EDIT THE ATTACHED IMAGE AND RETURN A NEW STILL IMAGE, NOT A VIDEO. "
                          "Apply the request to the attached image and preserve everything it does not ask to change. "
                          "Invoke the image generation tool and attach exactly ONE new image (PNG/JPEG/WebP). "
                          "Do not return the attached image unchanged, and do not reply with only a plan. "
                          f"Keep aspect ratio {job.get('aspect_ratio', '1:1')} (width:height). "
                          f"Save artifacts only in workspace/job_{job['id'][:8]}/ and attach the final image.")
            else:
                prompt = (
                    f"USER REQUEST:\n{job['prompt']}\n\n"
                    "TASK: CREATE A STILL IMAGE, NOT A VIDEO. First analyze the request and supplied visual references: "
                    "subject, composition, style, lighting, colors and constraints. Write the final image-generation prompt "
                    "between ===IMAGE PROMPT START=== and ===IMAGE PROMPT END===, then invoke the image generation tool. "
                    "Return exactly ONE generated image (PNG/JPEG/WebP), not a plan, collage or video. "
                    "Do not return an uploaded reference as the result. "
                    f"Required image aspect ratio: {job.get('aspect_ratio', '1:1')} (width:height). "
                    "Set the generation canvas to this ratio; no stretching or letterboxing. "
                    f"This is image {job['variant_index']} of {job['variant_total']}; generate only this image. "
                    f"Save artifacts only in workspace/job_{job['id'][:8]}/ and attach the final image."
                )
            update_job(job['id'], message="Muse đang sửa ảnh…" if editing else "Muse đang phân tích, viết prompt và tạo ảnh…")
            result = await generate_media_with_recovery(
                ws, muse, job, time.monotonic() + 1200, prompt=prompt, file_paths=image_paths or None,
                media_kind="image", output_mp4_path=str(output / "image.png"), muse_http_client=muse,
                timeout=1100, new_chat=False, session_id=session_id,
                on_progress=lambda message: update_job(job['id'], message=message))
            text = result.get("text") or ""
            match = re.search(r"===IMAGE PROMPT START===(.*?)===IMAGE PROMPT END===", text, re.S)
            update_job(job['id'], text=text, simple_prompt=match.group(1).strip() if match else "")
            if result.get("status") not in ("failed", "error", "blocked", "cancelled") and result.get("saved_files"):
                return result
            # Keep why Muse returned no image; otherwise the next failure needs live logs again.
            diagnostics = result.get("runtime_diagnostics") or {}
            job["image_failure"] = {
                "attempt": attempt + 1, "status": result.get("status"), "at": time.time(),
                "stream_events": diagnostics.get("stream_events"), "history": diagnostics.get("history"),
                "errors": diagnostics.get("errors"),
                "tools": sorted({str(call.get("name") or call.get("tool_type") or "")
                                 for call in result.get("tool_calls") or []})}
            save_job_meta(job)
            if job.get("remote_terminal") and attempt < attempts - 1:
                update_job(job['id'], message=f"Muse chưa trả ảnh; thử lại bằng chat mới ({attempt + 1}/3)…", image_retry_attempt=attempt + 1)
                continue
            detail = ("Muse không trả ảnh sau 3 lần thử lại bằng chat mới." if job.get("remote_terminal")
                      else "Chưa xác định kết quả tạo ảnh; không tự gửi lại.")
            raise GenerationError(detail + " " + text[:300])
        finally:
            await ws.close()


async def video_pipeline_mode2(muse, job, prompt, image_paths, output):
    ws = MuseNoiseWebSocketClient(muse.build_noise_ws_url(request_id="job-" + job["id"]))
    try:
        update_job(job["id"], message="Đang kết nối Muse…")
        await ws.connect()
        initialized = await ws.initialize_session(new_chat=True)
        for name, result in initialized.items():
            if isinstance(result, dict) and (result.get("error") or isinstance(result.get("status"), int) and result["status"] >= 400):
                raise GenerationError(f"Muse không khởi tạo được bước {name}.")
        session_id = claim_muse_session(job, initialized.get("session_id"), initial=True)
        def claim_session(sid):
            nonlocal session_id
            if new_chat_attempts and getattr(ws, "_bound_chat_session", None) is None and sid == previous_session:
                raise GenerationError("Muse trả lại chat cũ; chưa gửi lại.")
            session_id = claim_muse_session(job, sid, initial=getattr(ws, "_bound_chat_session", None) is None)
            return session_id
        ws.claim_session = claim_session
        duration = job["duration"]
        request_prompt = (f"{prompt}\n\nCreate exactly {duration} seconds (±0.5s), "
                          f"with a {job.get('aspect_ratio', '9:16')} aspect ratio (width:height). "
                          f"Save artifacts only in workspace/job_{job['id']}/. Generate exactly one final video; do not create variants. "
                          "One final video does NOT mean one render call. If the generator caps each clip at 10 seconds, "
                          "generate enough sequential continuation segments to cover the requested timeline, continuing from "
                          "each previous segment's last frame, then concatenate them into ONE final MP4 with ffmpeg. "
                          "Do not repeat the opening, loop footage, freeze frames, or slow playback to pad duration. "
                          "Preserve subject, scene, lighting and audio continuity. Verify the final file duration with ffprobe "
                          "before delivery; a short segment is only a draft, not the final video.")
        segments = [f"{start}–{min(start + 10, duration)}s" for start in range(0, duration, 10)]
        request_prompt += (
            f"\nRequired timeline: {', '.join(segments)}. Render every interval in order; "
            "these are consecutive scenes in ONE video, not alternative versions. "
            "After each segment, continue working without asking the user to approve or send another message. "
            "Keep intermediate clips internal. Match resolution, frame rate and codecs before concatenation. "
            f"Export workspace/job_{job['id']}/final.mp4 and run ffprobe on that exact file. "
            f"Deliver only after its measured duration is {duration}s (±0.5s). "
            "If quota or a tool error prevents completion, state the exact blocker; do not call a short draft complete."
        )
        if job.get("original_audio"):
            request_prompt += (
                f"\n\n{ORIGINAL_AUDIO_CONTRACT} "
                "You (Muse) MUST extract audio from reference_01.mp4 and mux into the final MP4 using ffmpeg inside container."
            )
        async def restore_session():
            await ws.close()
            await ws.connect()
            restored = await ws.initialize_session(new_chat=False, session_id=session_id)
            for name, step in restored.items():
                if isinstance(step, dict) and (step.get("error") or isinstance(step.get("status"), int) and step["status"] >= 400):
                    if name == "chat_history":
                        raise MuseChatHistoryError("Muse chat history retrieval failed")
                    raise GenerationError(f"Muse không khôi phục được bước {name}.")
            return claim_muse_session(job, restored.get("session_id") or session_id)

        deadline = time.monotonic() + 2940.0
        attempt, reconnect, received_files = 0, False, False
        resume_pending = False
        repair_pending, video_repairs = False, 0
        continue_pending = False
        new_chat_pending, new_chat_attempts = True, 0
        previous_session = None
        last_issue = "timeout"
        while time.monotonic() < deadline:
            if job.get("cancel_requested"):
                raise GenerationError("Đã yêu cầu hủy tác vụ.")
            if blocked := job_account_video_blocked(job):
                raise GenerationError(blocked)
            in_generate = False
            try:
                if new_chat_pending and new_chat_attempts and not resume_pending:
                    previous_session = session_id
                    await ws.close()
                    ws = MuseNoiseWebSocketClient(muse.build_noise_ws_url(request_id="job-" + job["id"] + "-new-chat"))
                    await ws.connect()
                    initialized = await ws.initialize_session(new_chat=True)
                    for name, step in initialized.items():
                        if isinstance(step, dict) and (step.get("error") or isinstance(step.get("status"), int) and step["status"] >= 400):
                            raise GenerationError(f"Muse không khởi tạo được bước {name} cho New Chat.")
                    if initialized.get("session_id") == session_id:
                        raise GenerationError("Muse không cấp New Chat mới; chưa gửi lại.")
                    session_id = claim_muse_session(job, initialized.get("session_id"), initial=True)
                    ws.claim_session = claim_session
                    reconnect = False
                if reconnect:
                    update_job(job["id"], message="Đang kết nối lại để lấy video trong cùng phiên Muse…")

                    session_id = await asyncio.wait_for(restore_session(), timeout=min(180.0, deadline - time.monotonic()))
                    reconnect = False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                continuing = continue_pending
                fresh_chat = new_chat_pending
                repairing = repair_pending
                send_prompt = attempt == 0 or repairing or continuing or fresh_chat
                repair_pending = continue_pending = new_chat_pending = False
                resume_pending = False
                attempt += 1
                in_generate = True
                if job.get("cancel_requested"):
                    raise GenerationError("Đã yêu cầu hủy tác vụ.")
                destination = output / f"mode2_turn_{attempt}.mp4"
                if send_prompt:
                    job.update(retry_safe=False, retry_reason="remote_outcome_unknown", remote_terminal=False)
                    save_job_meta(job)
                if send_prompt:
                    auth.mark_sent(job['id'])
                    job['video_sent'] = True
                    atomic_json(output / 'meta.json', job)
                result = await asyncio.wait_for(ws.generate_video(
                    prompt="Tiếp tục" if continuing else request_prompt,
                    file_paths=image_paths if send_prompt and not continuing else None,
                    send_prompt=send_prompt, output_mp4_path=str(destination), muse_http_client=muse,
                    timeout=min(2400.0 if send_prompt else 180.0, remaining), new_chat=fresh_chat, session_id=session_id,
                    no_video_response=attempt == 1,
                    terminal_text=lambda text: bool(region_block_reason(text) or video_limit_reason(text)
                                                    or text.strip() == "Sorry, I ran into a problem while responding. Please try again."),
                    on_progress=lambda message: update_job(job["id"], message=message)), timeout=remaining)

            except TimeoutError:
                reconnect, last_issue = True, "timeout"
            except Exception as exc:
                msg = str(exc).lower()
                is_conn = (isinstance(exc, ConnectionError)
                           or "connectionclosed" in type(exc).__name__.lower()
                           or ("stream" in msg and "reset" in msg)
                           or "response body error" in msg)
                if isinstance(exc, MuseChatHistoryError):
                    if in_generate:
                        repair_pending, continue_pending, new_chat_pending = repairing, continuing, fresh_chat
                        resume_pending = fresh_chat
                    reconnect, last_issue = True, "history"
                    update_job(job["id"], message="Muse chưa trả lịch sử chat; đang thử đọc lại cùng phiên…")
                elif is_conn:
                    reconnect, last_issue = True, "connection"
                else:
                    raise
            else:
                last_issue = "timeout"
                # A completed assistant message is not proof that the video render has finished.
                job['remote_terminal'] = (result.get('status') in ('failed', 'error', 'blocked', 'cancelled')
                                          or result.get('status') == 'completed' and bool(result.get('saved_files')))
                save_job_meta(job)
                record_retry_state(job, result)
                session_id = claim_muse_session(job, result.get("session_id") or session_id)
                if prepare_muse_continuation(job, result):
                    continue_pending = True
                    continue
                update_job(job["id"], text=result.get("text") or "")
                files = unique_video_files(result.get("saved_files", []))
                if files:
                    received_files = True
                    remember_remote_videos(job, result)
                    publish_video_draft(job, files, output, prefer=False)
                reject_region_block(job, result.get("text") or "")
                if result.get("status") in ("failed", "error", "blocked", "cancelled"):
                    raise GenerationError(f"Muse không tạo được video: {result.get('status')}. {result.get('text', '')}")
                audio_needed = bool(job.get("original_audio") or job.get("speech_required"))
                matching = [path for path in files
                            if (actual := probe_video_duration(path)) is not None
                            and abs(actual - duration) <= 0.5
                            and (not audio_needed or probe_video_has_audio(path))]
                if matching:
                    return {"saved_files": job["files"], "text": result.get("text", ""), "technical_passed": True}
                if result.get("status") == "completed" and files:
                    measured = [probe_video_duration(path) for path in job.get("files", [])]
                    lengths = ", ".join(f"{value:g}s" for value in measured if value is not None) or "chưa xác định thời lượng"
                    if (video_repairs == 0
                            and any(value is None or value < duration - 0.5 for value in measured)):
                        video_repairs += 1
                        repair_pending = True
                        request_prompt += (
                            f"\n\nDURATION CORRECTION: downloaded clip durations: {lengths}; required {duration}s. "
                            "Inspect and repair or re-export any unreadable video as a valid MP4. If it is short, "
                            "continue the existing footage from its final frame; generate only the missing timeline "
                            "segments, then stitch into ONE full-length final MP4. Do not regenerate the opening. "
                            f"Verify {duration}s (±0.5s) with ffprobe. Return the final file, not a plan or short clip.")
                        update_job(job["id"], message=f"Clip {lengths}; gửi lại yêu cầu Muse kiểm tra/sửa và trả đủ {duration}s (1/1)…")
                        continue
                    raise GenerationError(f"Muse đã kết thúc, trả clip {lengths} nhưng chưa đạt yêu cầu {duration}s"
                                          + (" và âm thanh." if audio_needed else ".")
                                          + " Đã giữ video để xem/tải; dừng chờ, không tự tạo lại.")
                if not files:
                    job['remote_terminal'] = False
                    save_job_meta(job)
                    if not received_files and result.get("status") == "completed":
                        if not new_chat_attempts:
                            new_chat_attempts += 1
                            new_chat_pending = True
                            update_job(job["id"], message="Muse chưa trả video; mở New Chat và gửi ngay prompt kèm ảnh (1/1)…")
                            continue
                        update_job(job["id"], message="Đã gửi ở New Chat; Muse mới phản hồi chữ, tiếp tục chờ video…")
            update_job(job["id"], message="Đang lấy kết quả cùng phiên Muse; không gửi lại render…")
            await asyncio.sleep(min(5.0, max(0.0, deadline - time.monotonic())))
        if received_files:
            audio_needed = bool(job.get("original_audio") or job.get("speech_required"))
            suffix = " và âm thanh gốc" if audio_needed else ""
            raise GenerationError(f"Đã nhận clip nhưng chưa có video đúng {duration} giây (±0.5s){suffix}; đã giữ bản nháp.")
        if last_issue == "history":
            raise GenerationError("Không đọc được lịch sử chat Muse; hết thời gian khôi phục. Chưa xác định kết quả render; không gửi lại render.")
        if last_issue == "connection":
            raise GenerationError("Mất kết nối Muse; hết thời gian khôi phục để lấy video. Chưa xác định kết quả render; không gửi lại render.")
        raise GenerationError("Hết 49 phút chờ lấy video từ Muse. Chưa xác định kết quả render; không gửi lại render.")
    finally:
        await ws.close()


async def video_pipeline(muse, job_id, prompt, image_paths, output):
    job = jobs[job_id]
    if job.get("mode") != "2" or job.get("pipeline") == "simple":
        raise GenerationError("Mode 1 đã được xóa; không thể chạy lại tác vụ cũ.")
    return await video_pipeline_mode2(muse, job, prompt, image_paths, output)


def read_usage(muse, account):
    aid = account["id"]
    try:
        subscription = muse.get_subscription()
        # Only publish usage fields, never arbitrary server response/account credentials.
        fields = ("tier", "usage", "statusSubtitle", "usageRowLabel", "usageRowValueLabel",
                  "usageRowFooter", "topupBalance", "topupTotal", "topupRowLabel", "topupRowValueLabel")
        values = dict(subscription={key: subscription.get(key) for key in fields},
                      updated_at=time.time(), stale=False, usage_error=None)
    except Exception as exc:
        values = dict(stale=True, usage_error=f"Không đọc được hạn mức ({type(exc).__name__}); kiểm tra phiên/server action.")
    try:
        values.update(invite=muse.get_invite(), invite_error=None)
    except Exception as exc:
        values["invite_error"] = f"Không cập nhật được mã invite ({type(exc).__name__}); giữ mã cũ."
        if isinstance(account.get("invite"), dict):
            values["invite"] = account["invite"]
    with state_lock:
        account = next(a for a in config["accounts"] if a["id"] == aid)
        account.update(values)
        failures = min(refresh_failures.get(aid, 0) + 1, 5) if values["usage_error"] else 0
        refresh_failures[aid] = failures
        refresh_after[aid] = time.monotonic() + (min(10 * 2 ** failures, 300) if failures else 10)
        try:
            atomic_json(CONFIG_PATH, config)
        except OSError:
            account["usage_error"] = "Đã đọc hạn mức nhưng không lưu được snapshot."


def unique_video_files(paths):
    unique, hashes = [], set()
    for raw_path in paths:
        path = Path(raw_path).resolve()
        with path.open("rb") as stream:
            header = stream.read(12)
            if header[4:8] != b"ftyp" and not header.startswith(b"\x1a\x45\xdf\xa3"):
                continue
            stream.seek(0)
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest not in hashes:
            hashes.add(digest)
            unique.append(str(path))
    return unique


def choose_mode2_final(paths, duration):
    unique = unique_video_files(paths)
    matching = [path for path in unique if (actual := probe_video_duration(path)) is not None
                and duration - 0.5 <= actual <= duration + 0.5]
    candidates = matching or unique
    return max(candidates, key=lambda path: Path(path).stat().st_mtime_ns) if candidates else None


def generate_job(muse, job_id, image_paths):
    job = jobs[job_id]
    update_job(job_id, message="Đang đánh thức máy ảo Muse (chờ tối đa 60 giây)…")
    muse.wake_vm(timeout=60)
    if job.get("cancel_requested"):
        raise GenerationError("Đã yêu cầu hủy tác vụ.")
    update_job(job_id, message="Đang lấy phiên máy ảo Muse (chờ tối đa 60 giây)…")
    muse.get_vm_session(timeout=60)
    if job.get("cancel_requested"):
        raise GenerationError("Đã yêu cầu hủy tác vụ.")
    output = OUTPUT_DIR / job_id
    output.mkdir(parents=True, exist_ok=True)
    save_job_meta(job)

    async def run():
        task = asyncio.create_task(image_pipeline(muse, job, image_paths, output) if job.get("media_kind") == "image"
                                   else video_pipeline(muse, job_id, job["prompt"], image_paths, output))
        try:
            while not task.done():
                if job.get("cancel_requested"):
                    raise GenerationError("Đã hủy xử lý tại ứng dụng; tác vụ đã gửi Muse có thể vẫn chạy từ xa.")
                if blocked := job_account_video_blocked(job):
                    raise GenerationError(blocked)
                await asyncio.wait({task}, timeout=0.5)
            return await task
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    result = asyncio.run(run())
    if job.get("media_kind") == "image":
        from PIL import Image
        path = Path(result["saved_files"][0]).resolve()
        if path.parent != output.resolve():
            raise GenerationError("Ảnh trả về nằm ngoài thư mục tác vụ.")
        with Image.open(path) as image:
            if image.format != "PNG":
                raise GenerationError("Ảnh trả về không đúng định dạng PNG đã chuẩn hóa.")
            image.verify()
        if job.get("workflow"):
            # ponytail: exact duplicates only; add perceptual comparison for re-encoded references.
            with path.open("rb") as stream:
                output_hash = hashlib.file_digest(stream, "sha256").digest()
            for reference in image_paths:
                with Path(reference).open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").digest() == output_hash:
                        raise GenerationError("Muse trả lại ảnh tham chiếu thay vì tạo ảnh mới.")
        update_job(job_id, status="done", files=[str(path)], sizes=[path.stat().st_size],
                   images=[f"/api/jobs/{job_id}/images/0"], message="Đã tạo ảnh.", text=result.get("text", ""),
                   image_validated=True, image_sha256=output_hash.hex() if job.get("workflow") else None)
        return
    files = unique_video_files(result.get("saved_files", []) or job.get("files", []))
    if not files:
        update_job(job_id, text=result.get("text", ""))
        raise GenerationError("Muse chưa trả thêm video mới; giữ mọi tệp đã tải trong tác vụ.")
    target = job["duration"]
    files = unique_video_files([*files, *job.get("files", [])])
    delivery = video_delivery(job_id, files, output, target)
    selected = delivery["history_index"]
    qa = ["incomplete"] * len(files)
    update_job(job_id, **delivery, draft=True, qa_status="incomplete", video_qa=qa,
               text=result.get("text", ""))
    try:
        verify_video_technical(files[selected], bool(job.get("original_audio") or job.get("speech_required")),
                               target, job.get("aspect_ratio", "9:16"))
    except GenerationError as exc:
        video_task_error(job_id, str(exc))
        return
    qa[selected] = "technical_pass"
    remote = job.get('remote_videos', {}).get(files[selected])
    if remote:
        job['verified_video_sha256'] = remote['sha256']
    update_job(job_id, status="done", draft=False, qa_status=qa[selected], video_qa=qa,
               message=f"Đã tạo video {target} giây; định dạng và thời lượng đạt. Hình ảnh, âm thanh chưa xác minh.")


def finish_locked(account_id, job_id):
    if job_id:
        if job_id in jobs:
            job = jobs[job_id]
            job["active_slot"] = False
            if job.get('video_sent') and not job.get('remote_terminal') and not job.get('retry_safe'):
                job['video_slot_held'] = True
            save_job_meta(job)
            settle_job_credit(job)
            if jobs[job_id].get("workflow"):
                finish_workflow_image(jobs[job_id])
        batch_id = jobs[job_id]["batch_id"]
        if batch_id in batches:
            batch = batches[batch_id]
            batch["remaining"] -= 1
            if batch["remaining"] == 0:
                try:
                    batch["temporary"].cleanup()
                except OSError:
                    app.logger.exception("Cannot remove temporary images")
                del batches[batch_id]
    if account_id is not None:
        still_running = any(
            j.get("account_id") == account_id and j.get("active_slot")
            for j in jobs.values()
        )
        if not still_running:
            busy.discard(account_id)


def retry_job_locked(parent, manual=False):
    if parent.get("image_edit") or (parent.get("media_kind") == "image" and parent.get("image_chat_unresolved")):
        raise GenerationError("Kết quả chat ảnh chưa xác định; không tự chuyển tài khoản hoặc tạo chat mới.")
    if parent.get("mode") != "2" or parent.get("pipeline") == "simple":
        raise GenerationError("Mode 1 đã được xóa; không thể chạy lại tác vụ cũ.")
    existing = parent.get("retry_child_id") or next((j["id"] for j in jobs.values()
        if j.get("parent_job_id") == parent["id"]), None)
    if existing:
        return existing
    if (parent.get("status") != "error" or parent.get("active_slot") or parent.get("preparation_active")
            or parent["id"] in queue):
        raise GenerationError("Tác vụ chưa dừng hẳn; chờ giải phóng luồng trước khi thử tài khoản khác.")
    if not manual and not parent.get("retry_safe"):
        raise GenerationError("Chưa xác định yêu cầu từ xa đã bị từ chối; không gửi render trùng. Cần bản ghi lỗi native, không chỉ lời Muse.")
    if manual:
        tried = [parent.get("account_id")] if parent.get("account_id") else []
    else:
        tried = [aid for aid in dict.fromkeys(parent.get("attempted_accounts", []) + [parent.get("account_id")]) if aid]
        if not any(a["enabled"] and a["id"] not in tried for a in config["accounts"]):
            raise GenerationError("Không còn tài khoản được bật chưa thử trong chuỗi này.")
    if sum(j.get("status") in ("waiting_image", "preparing", "queued", "running") for j in jobs.values()) >= MAX_PENDING:
        raise GenerationError("Hàng chờ đã đầy; chưa tạo lượt thử mới.")
    refs = parent.get("ref_files")
    if refs is None or len(refs) != len(parent.get("ref_names", [])):
        raise GenerationError("Thiếu danh sách tham chiếu đã lưu; chưa thử lại.")
    if parent.get("media_kind") == "image":
        if sum(j.get("media_kind") == "image" and j.get("status") in ("preparing", "queued", "running")
               for j in jobs.values()) >= 4:
            raise GenerationError("Tối đa 4 ảnh đang tạo/chờ cùng lúc.")
    source_dir = (OUTPUT_DIR / parent["id"] / "refs").resolve()
    sources = [Path(p).resolve() for p in refs]
    if any(p.parent != source_dir or not p.is_file() or not p.stat().st_size for p in sources):
        raise GenerationError("Ảnh tham chiếu không còn hợp lệ; chưa thử lại.")
    reprepare = bool(manual and parent.get("analysis") and not isinstance(parent.get("preparation"), dict))
    child_id = uuid.uuid4().hex
    owner_id = auth.owner(parent['id'])
    auth.reserve(owner_id, [child_id], free=False)
    folder = OUTPUT_DIR / child_id
    if reprepare:
        message = f"Tạo lại từ {parent['id'][:6]}; Muse phân tích lại tài nguyên đã lưu."
    elif manual:
        message = f"Tạo lại từ {parent['id'][:6]}; chờ tài khoản rảnh, dùng chat mới."
    else:
        message = f"Thử lại từ {parent['id'][:6]}; chờ tài khoản khác rảnh, dùng chat mới."
    fields = ("prompt", "requirements", "speech_required", "preparation", "ref_names", "ref_context",
              "mode", "duration", "aspect_ratio", "aspect_ratio_explicit", "analysis", "variant_index", "variant_total", "media_kind", "workflow_rules")
    child = {key: copy.deepcopy(parent[key]) for key in fields if key in parent}
    if not child.get("aspect_ratio_explicit"):
        child.update(aspect_ratio="9:16", aspect_ratio_explicit=True)
    child.update(id=child_id, owner_id=owner_id, batch_id=parent.get("batch_id") or parent["id"], parent_job_id=parent["id"],
                 attempted_accounts=tried, status="preparing" if reprepare else "queued",
                 created_at=time.time(), started_at=None,
                 finished_at=None, account_name=None, videos=[], files=[], sizes=[], text="", message=message,
                 log=[{"at": time.time(), "message": message}])
    try:
        (folder / "refs").mkdir(parents=True)
        child["ref_files"] = []
        for index, source in enumerate(sources):
            target = (folder / "refs" / f"{index:02d}_{source.name}").resolve()
            shutil.copy2(source, target)
            child["ref_files"].append(str(target))
        child["refs"] = [f"/api/jobs/{child_id}/refs/{i}" for i in range(len(sources))]
        orig_src = source_dir.parent / "originals"
        if orig_src.is_dir():
            orig_dst = folder / "originals"
            orig_dst.mkdir(exist_ok=True)
            for src in orig_src.iterdir():
                if src.is_file():
                    shutil.copy2(src, orig_dst / src.name)
        atomic_json(folder / "meta.json", child)
    except OSError:
        auth.settle(child_id, definite=True)
        shutil.rmtree(folder, ignore_errors=True)
        raise
    # Persist child first: recovery can find it even if saving parent link fails.
    jobs[child_id] = child
    parent["retry_child_id"] = child_id
    batch_id = child["batch_id"]
    if batch_id in batches:
        batches[batch_id]["remaining"] += 1
    try:
        atomic_json(OUTPUT_DIR / parent["id"] / "meta.json", parent)
    except OSError:
        auth.settle(child_id, definite=True)
        child.update(status="error", message="Không lưu được liên kết retry; chưa gửi Muse.")
        save_job_meta(child)
        raise
    if reprepare:
        batches[child_id] = {"temporary": tempfile.TemporaryDirectory(prefix="muse-prep-"),
                             "images": list(child["ref_files"]), "remaining": 1}
        submit_worker(prepare_batch, child_id, [child_id],
                      child.get("requirements", ""), child.get("ref_names", []),
                      child.get("ref_context", ""))
    else:
        queue.append(child_id)
    return child_id


def login_for_job(muse, account, job_id):
    with state_lock:
        lock = login_locks.setdefault(account["id"], threading.Lock())
    with lock:
        if muse.load_session(str(session_path(account))):
            login_failures.pop(account["id"], None)
            return
        failure = login_failures.get(account["id"])
        if failure and time.monotonic() - failure[0] < 60:
            raise GenerationError(failure[1])
        message = ("Phiên Muse hết hạn hoặc không tải được; không gửi OTP tự động. "
                   "Chạy job trên tài khoản đã đăng nhập.")
        login_failures[account["id"]] = (time.monotonic(), message)
        raise GenerationError(message)


def _login_for_job(muse, account, job_id):
    step = "kiểm tra email"
    def progress(value):
        nonlocal step
        step = value
        if job_id is not None:
            update_job(job_id, message=f"Đang chuẩn bị: đăng nhập Muse, {value}…")
    try:
        email = validate_email((account.get("email") or "").strip())
        if not email:
            raise ValueError("Thiếu email tài khoản.")
        fresh_login(muse, email, progress)
        progress("lưu phiên mới")
        gw = muse.gateway_init
        if not gw or not gw.vm_name:
            raise ValueError("Thiếu thông tin máy ảo.")
        cookies = muse.sess.cookies
        data = {"cookies": cookies.get_dict() if hasattr(cookies, "get_dict") else dict(cookies),
                "gateway_init": gw.raw, "email": email, "saved_at": time.time()}
        validate_session(data)
        with state_lock:
            current = next(a for a in config["accounts"] if a["id"] == account["id"])
            if (current.get("email") or "").strip().casefold() != email.casefold():
                raise ValueError("Email tài khoản đã thay đổi.")
            if any(a["id"] != account["id"] and a.get("vm") == gw.vm_name for a in config["accounts"]):
                raise ValueError("Phiên thuộc tài khoản khác.")
            updated = copy.deepcopy(config)
            target = next(a for a in updated["accounts"] if a["id"] == account["id"])
            target.update(vm=gw.vm_name, stale=True, usage_error=None)
            atomic_json(CONFIG_PATH, updated)
            try:
                atomic_json(session_path(current), data)
            except OSError:
                atomic_json(CONFIG_PATH, config)
                raise
            config.clear()
            config.update(updated)
    except Exception as exc:
        diagnostic = getattr(exc, "otp_diagnostics", "")
        diagnostic = diagnostic if isinstance(diagnostic, str) else ""
        app.logger.error("Job login failed at %s (%s): %s\n%s", step, type(exc).__name__, diagnostic,
                         "".join(traceback.format_tb(exc.__traceback__)))
        raise GenerationError(f"Đăng nhập mới thất bại tại bước {step} ({type(exc).__name__}); chưa gửi render. {diagnostic}".strip()) from None


def prepare_startup_accounts():
    global startup_preparing
    try:
        with state_lock:
            accounts = [copy.deepcopy(a) for a in config["accounts"] if a["enabled"]]
        for account in accounts:
            muse = None
            try:
                muse = MuseClient()
                login_for_job(muse, account, None)
                read_usage(muse, account)
            except Exception as exc:
                with state_lock:
                    current = next((a for a in config["accounts"] if a["id"] == account["id"]), None)
                    if current is not None:
                        current.update(usage_error=str(exc), stale=True)
                app.logger.error("Startup login failed for account %s (%s)", account["id"], type(exc).__name__)
            finally:
                if muse is not None:
                    muse.sess.close()
    finally:
        with state_lock:
            startup_preparing = False
            dispatch_locked()


def run_task(account, job_id):
    muse = None
    authenticated = False
    try:
        if job_id:
            owner = auth.user(auth.owner(job_id))
            if not owner or owner['status'] != 'active':
                raise GenerationError('Tài khoản website đã bị khóa; chưa gửi Muse.')
            update_job(job_id, message="Đang kiểm tra phiên đăng nhập…")
        muse = MuseClient()
        if not muse.load_session(str(session_path(account))):
            if job_id:
                jobs[job_id].update(retry_safe=True, retry_reason="session_invalid")
                save_job_meta(jobs[job_id])
            raise GenerationError("Phiên Muse hết hạn hoặc không tải được; chưa gửi OTP. "
                                  "Chuyển tài khoản đã đăng nhập.")
        authenticated = True
        with state_lock:
            # Muse just accepted these cookies; drop any stale "expired" verdict.
            session_probe.pop(account["id"], None)
        if job_id:
            job = jobs[job_id]
            job["muse_account_email"] = (account.get("email") or "").strip().casefold()
            job["muse_account_vm"] = muse.gateway_init.vm_name if muse.gateway_init else ""
            if jobs[job_id].get("cancel_requested"):
                raise GenerationError("Đã hủy tác vụ theo yêu cầu.")
            blocked = job_account_video_blocked(jobs[job_id])
            if blocked:
                jobs[job_id].update(retry_safe=False, retry_reason="quota_exhausted")
                save_job_meta(jobs[job_id])
                raise GenerationError(blocked)
            owner = auth.user(auth.owner(job_id))
            if not owner or owner['status'] != 'active':
                raise GenerationError('Tài khoản website đã bị khóa; chưa gửi Muse.')
            job_images = jobs[job_id]["ref_files"] if "ref_files" in jobs[job_id] else batches[jobs[job_id]["batch_id"]]["images"]
            generate_job(muse, job_id, job_images)
        else:
            read_usage(muse, account)
    except Exception as exc:
        message = str(exc) if isinstance(exc, (GenerationError, MediaUploadError, AnalysisError)) else (
            "Hết thời gian chờ Muse; tác vụ phía Muse có thể vẫn chạy." if isinstance(exc, TimeoutError)
            else f"Tác vụ lỗi ({type(exc).__name__}): {exc}. Xem terminal để biết chi tiết.")
        if job_id:
            video_task_error(job_id, message)
        if not authenticated and not (job_id and jobs[job_id].get("cancel_requested")):
            with state_lock:
                current = next(a for a in config["accounts"] if a["id"] == account["id"])
                current.update(usage_error=message, stale=True)
                refresh_after[account["id"]] = float("inf")
        if not isinstance(exc, (GenerationError, TimeoutError)):
            app.logger.exception("Muse task failed")
    finally:
        try:
            if authenticated and job_id:
                read_usage(muse, account)
            if muse is not None:
                muse.sess.close()
        except Exception:
            app.logger.exception("Muse cleanup failed")
        finally:
            if job_id:
                try:
                    release_remote_videos(jobs[job_id])
                except OSError:
                    app.logger.exception('Cannot release disposable video files')
            with state_lock:
                # A generation includes a final usage refresh; satisfy pending refresh clicks.
                refresh_pending.discard(account["id"])
                finish_locked(account["id"], job_id)
                failed = job_id and jobs[job_id].get("status") == "error" and not jobs[job_id].get("cancel_requested")
                account_fail = failed and (jobs[job_id].get("retry_safe") or not authenticated
                                           or jobs[job_id].get("retry_reason") == "session_invalid")
                if account_fail and jobs[job_id].get("media_kind") != "image" and not jobs[job_id].get("workflow_id") and not jobs[job_id].get("workflow"):
                    jobs[job_id]["retry_safe"] = True
                    try:
                        retry_job_locked(jobs[job_id])
                    except (GenerationError, OSError, HTTPException) as exc:
                        update_job(job_id, message=jobs[job_id]["message"] + f"\nKhông chuyển tài khoản: {exc}")
                dispatch_locked()


def submit_worker(fn, *args):
    global executor
    with state_lock:
        if getattr(executor, "_shutdown", False) is True:
            executor = ThreadPoolExecutor(max_workers=30, thread_name_prefix="muse")
        try:
            return executor.submit(fn, *args)
        except RuntimeError:
            executor = ThreadPoolExecutor(max_workers=30, thread_name_prefix="muse")
            return executor.submit(fn, *args)


def probe_session(account):
    """Ask Muse whether the saved cookies still authenticate. Never holds state_lock."""
    aid = account["id"]
    with state_lock:
        cached = session_probe.get(aid)
        if cached and time.monotonic() - cached[0] < SESSION_PROBE_TTL:
            return cached[1]
        pending = session_probe_pending.get(aid)
        if pending is None:
            pending = session_probe_pending[aid] = threading.Event()
            first = True
        else:
            first = False
    if not first:
        if not pending.wait(20):
            return 'unknown'
        with state_lock:
            return session_probe.get(aid, (0, 'unknown'))[1]
    data = read_session_file(account)
    if data is None:
        state = "missing"
    else:
        muse = None
        try:
            muse = MuseClient()
            for key, value in data["cookies"].items():
                muse.sess.cookies.set(key, value, domain="muse.ai", path="/")
            answer = muse.check_auth()
            state = "ready" if isinstance(answer, dict) and answer.get("ok") is True else "expired"
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            # Our own network trouble is not the user's expired session.
            state = "expired" if status in (401, 403) else "unknown"
        finally:
            if muse is not None:
                try:
                    muse.sess.close()
                except Exception:
                    app.logger.exception("Cannot close session probe")
    with state_lock:
        if read_session_file(account) != data:
            state = 'unknown'
        else:
            session_probe[aid] = (time.monotonic(), state)
        session_probe_pending.pop(aid, None)
        pending.set()
    return state


def require_muse_session():
    """Refuse new work while every Muse session is dead, instead of queueing it.

    Runs before anything is created, so the answer arrives at submit time; an
    inconclusive probe must never block the user's work.
    """
    with state_lock:
        accounts = [copy.deepcopy(a) for a in config["accounts"] if a["enabled"]]
    if not accounts:
        abort(409, description="Chưa có tài khoản Muse được bật; bật hoặc thêm tài khoản trước khi gửi.")
    states = []
    for account in accounts:
        state = probe_session(account)
        if state not in ("expired", "missing"):
            return
        states.append(state)
    if all(state in ("expired", "missing") for state in states):
        abort(409, description="Phiên đăng nhập Muse đã hết hạn; đăng nhập lại tài khoản Muse rồi gửi lại. "
                               "Chưa tạo tác vụ nào.")


def dispatch_locked():
    global last_account
    active, video_active = {}, {}
    for job in jobs.values():
        running = job.get("active_slot") or (job.get("status") == "running" and "active_slot" not in job)
        aid = job.get("account_id")
        if running:
            active[aid] = active.get(aid, 0) + 1
        if (running or job.get('video_slot_held')) and job.get("media_kind", "video") == "video" and not job.get("prompt_only"):
            video_active[aid] = video_active.get(aid, 0) + 1
    def active_count(aid):
        return active.get(aid, 0)
    def total_active():
        return sum(active.values()) + sum(1 for aid in busy if not active_count(aid))
    limit = config.get("videos_per_muse", 1)
    owners = {}
    session_ready = {a["id"]: account_session_ready(a) for a in config["accounts"] if a["enabled"]}
    enabled = [a for a in config["accounts"] if a["enabled"]]
    for queued_id in list(queue):
        pending = jobs[queued_id]
        eligible = [a for a in enabled if a["id"] not in pending.get("attempted_accounts", [])]
        if (pending.get("media_kind", "video") == "video" and eligible
                and all(account_video_blocked(a) for a in eligible)):
            queue.remove(queued_id)
            update_job(queued_id, status="error",
                       message="Tất cả tài khoản đã hết token hoặc lượt video 24h; đăng nhập hoặc chờ reset.")
            finish_locked(None, queued_id)
    if startup_preparing:
        for job_id in queue:
            update_job(job_id, message="Đang chuẩn bị: chờ đăng nhập tài khoản Muse…")
        return
    ready = sum(1 for a in config["accounts"] if a["enabled"] and not a.get("stale")
                and a["id"] not in pending_logins and session_ready[a["id"]])
    # Without a ready account nothing in the queue can start, and the loop below just
    # returns: each job would keep the message it was created with while its timer
    # climbs, looking as if Muse had been sent the request. Say why it is waiting.
    if queue and not ready:
        usable = [a for a in config["accounts"] if a["enabled"]]
        if not usable:
            reason = "Chưa có tài khoản Muse được bật; bật hoặc thêm tài khoản để tác vụ tự chạy."
        elif any(a["id"] in pending_logins for a in usable):
            reason = "Đang đăng nhập tài khoản Muse; tác vụ sẽ tự chạy khi xong."
        elif not any(session_ready[a["id"]] for a in usable):
            reason = ("Chưa gửi tới Muse: phiên đăng nhập Muse không còn hiệu lực. "
                      "Đăng nhập lại tài khoản Muse để tác vụ tự chạy tiếp.")
        else:
            reason = "Đang cập nhật hạn mức tài khoản Muse; tác vụ sẽ tự chạy khi xong."
        for queued_id in list(queue):
            # A cancelled job rejects message updates; leave its own reason in place.
            if not jobs[queued_id].get("cancel_requested"):
                update_job(queued_id, message=reason)
    capacity = min(MAX_PENDING, max(config["workers"], ready, 1))
    while total_active() < capacity:
        # Render jobs may share an account; only refresh-only work waits for busy accounts.
        available = [a for a in config["accounts"] if a["enabled"]
                     and a["id"] not in busy and a["id"] not in pending_logins]
        enabled = [a for a in config["accounts"] if a["enabled"]]
        job_id = None
        candidates = []
        for queued_id in list(queue):
            pending = jobs[queued_id]
            owner_id = pending.get("owner_id") or auth.owner(queued_id)
            if owner_id not in owners:
                owners[owner_id] = auth.user(owner_id)
            owner = owners[owner_id]
            if not owner or owner['status'] != 'active':
                queue.remove(queued_id)
                update_job(queued_id, status='error', message='Tài khoản website đã bị khóa; chưa gửi Muse.')
                finish_locked(None, queued_id)
                continue
            untried = [a for a in enabled if a["id"] not in pending.get("attempted_accounts", [])]
            if pending.get("parent_job_id") and not untried:
                queue.remove(queued_id)
                update_job(queued_id, status="error", message="Không còn tài khoản được bật chưa thử; dừng chuyển tài khoản.")
                finish_locked(None, queued_id)
                continue
            eligible = [a for a in untried if a["id"] not in pending_logins
                        and not a.get("stale") and session_ready[a["id"]]
                        and (pending.get("media_kind", "video") != "video" or not account_video_blocked(a))
                        and not (a["id"] in busy and active_count(a["id"]) == 0)]
            if pending.get("media_kind", "video") == "video" and not pending.get("prompt_only"):
                available_video = [a for a in eligible if video_active.get(a["id"], 0) < limit]
                if eligible and not available_video and not pending.get("cancel_requested"):
                    update_job(queued_id, message=f"Đang chờ lượt: mỗi Muse tối đa {limit} video đồng thời.")
                eligible = available_video
            if eligible:
                job_id, candidates = queued_id, eligible
                break
        if job_id is not None:
            ordered = config["accounts"]
            start = next((i + 1 for i, a in enumerate(ordered) if a["id"] == last_account), 0)
            rank = {a["id"]: i for i, a in enumerate(ordered[start:] + ordered[:start])}
            account = min(candidates, key=lambda a: (active_count(a["id"]), rank[a["id"]]))
            queue.remove(job_id)
            last_account = account["id"]
            jobs[job_id]["active_slot"] = True
            thread_tag = f"[Luồng #{jobs[job_id]['variant_index']}/{jobs[job_id]['variant_total']}] " if jobs[job_id].get("variant_total", 1) > 1 else ""
            update_job(job_id, status="running", started_at=time.time(), account_id=account["id"],
                       account_name=account.get("email") or account["name"], message=thread_tag + "Đã cấp tài khoản; đang bắt đầu…")
            save_job_meta(jobs[job_id])
        else:
            account = next((a for a in available if a["id"] in refresh_pending), None)
            if account is None:
                return
        refresh_after[account["id"]] = time.monotonic() + 10
        refresh_pending.discard(account["id"])
        busy.add(account["id"])
        try:
            submit_worker(run_task, account, job_id)
            if job_id:
                aid = account["id"]
                active[aid] = active.get(aid, 0) + 1
                if jobs[job_id].get("media_kind", "video") == "video" and not jobs[job_id].get("prompt_only"):
                    video_active[aid] = video_active.get(aid, 0) + 1
        except Exception:
            app.logger.exception("Cannot submit worker")
            if job_id:
                update_job(job_id, status="error", message="Không khởi chạy được worker; chưa gửi yêu cầu tới Muse.")
            else:
                account["usage_error"] = "Không khởi chạy được cập nhật hạn mức."
            finish_locked(account["id"], job_id)
            if job_id:
                # Credit was released on failure; never requeue this unreserved job.
                return



def prepare_batch(batch_id, ids, requirements, names, context):
    with state_lock:
        for job_id in ids:
            jobs[job_id]["preparation_active"] = True
    try:
        return _prepare_batch(batch_id, ids, requirements, names, context)
    finally:
        with state_lock:
            for job_id in ids:
                jobs[job_id]["preparation_active"] = False


def _prepare_batch(batch_id, ids, requirements, names, context):
    try:
        job = jobs[ids[0]]
        rules = job.get('workflow_rules', '')
        result = prepare_mode2_prompt(with_workflow_rules(requirements, rules), job.get("ref_files", []), names,
                                      job["duration"], log=lambda message: update_job(job["id"], message=message))
        preparation = {"status": "ready", "muse_prompt": with_workflow_rules(result["muse_prompt"], rules),
                       "timeline": result["timeline"], "model": result["model"],
                       "duration": job["duration"]}
        with state_lock:
            update_job(job["id"], preparation=preparation, prompt=preparation["muse_prompt"],
                       requirements=requirements, status="queued",
                       message="Muse đã hoàn tất timeline; chờ Muse…")
            save_job_meta(job)
            queue.extend(ids)
            dispatch_locked()
    except Exception as exc:
        known = isinstance(exc, (AnalysisError, GenerationError)) or type(exc).__name__ == "AnalysisError"
        if not known:
            app.logger.exception("Mode 2 preparation failed")
        jobs[ids[0]]["analysis_error"] = {"stage": "mode2_preparation", "message": str(exc),
            "model": getattr(exc, "model", ""), "response": getattr(exc, "response", "")}
        update_job(ids[0], status="error", message=str(exc) if known
                   else "Muse chưa tạo được timeline. Xem terminal.")
        with state_lock:
            finish_locked(None, ids[0])


def workflow_stop_videos(image_job, message):
    workflow = image_job["workflow"]
    workflow["phase"] = "stopped"
    workflow["message"] = message
    try:
        atomic_json(OUTPUT_DIR / image_job["id"] / "meta.json", image_job)
    except OSError:
        app.logger.exception("Cannot persist stopped workflow")
    for job_id in workflow["video_ids"]:
        job = jobs.get(job_id)
        if not job or job.get("status") not in ("waiting_image", "queued", "preparing"):
            continue
        job["workflow_stop_reason"] = message
        if workflow.get("cancel_requested"):
            job["cancel_requested"] = True
        try:
            queue.remove(job_id)
        except ValueError:
            pass
        update_job(job_id, status="error", message=message, retry_safe=False)


def finish_workflow_image(image_job):
    workflow = image_job["workflow"]
    if workflow.get("phase") != "waiting_image":
        return
    if image_job.get("cancel_requested") or workflow.get("cancel_requested"):
        workflow_stop_videos(image_job, "Quy trình đã hủy; video chưa gửi Muse.")
        return
    if image_job.get("status") != "done" or not image_job.get("files") or not image_job.get("image_validated"):
        workflow_stop_videos(image_job, "Bước tạo ảnh thất bại; video chưa gửi Muse.")
        return
    owner = auth.user(image_job["owner_id"])
    if not owner or owner["status"] != "active":
        workflow_stop_videos(image_job, "Tài khoản website đã bị khóa; video chưa gửi Muse.")
        return
    if not any(account["enabled"] and not account_video_blocked(account) for account in config["accounts"]):
        workflow_stop_videos(image_job, "Hết token hoặc lượt video 24h; video chưa gửi Muse.")
        return
    try:
        source = Path(image_job["files"][0]).resolve()
        if source.parent != (OUTPUT_DIR / image_job["id"]).resolve() or not source.is_file():
            raise GenerationError("Ảnh B1 không còn hợp lệ.")
        with source.open("rb") as data:
            if hashlib.file_digest(data, "sha256").hexdigest() != image_job.get("image_sha256"):
                raise GenerationError("Ảnh B1 đã thay đổi sau khi kiểm tra.")
        with Image.open(source) as image:
            if image.format != "PNG":
                raise GenerationError("Ảnh B1 không đúng định dạng PNG.")
            image.verify()
        videos = [jobs[job_id] for job_id in workflow["video_ids"]]
        if any(job.get("status") != "waiting_image" for job in videos):
            raise GenerationError("Trạng thái video B2 không còn hợp lệ.")
        workflow["phase"] = "transitioning"
        atomic_json(OUTPUT_DIR / image_job["id"] / "meta.json", image_job)
        for job in videos:
            directory = OUTPUT_DIR / job["id"] / "refs"
            directory.mkdir(parents=True, exist_ok=True)
            target = (directory / "workflow-image.png").resolve()
            shutil.copy2(source, target)
            with target.open("rb") as data:
                if hashlib.file_digest(data, "sha256").hexdigest() != image_job["image_sha256"]:
                    raise GenerationError("Không sao chép chính xác ảnh B1.")
            job.update(ref_files=[str(target)], ref_names=["Ảnh tạo từ B1.png"],
                       refs=[f"/api/jobs/{job['id']}/refs/0"],
                       status="preparing" if job["analysis"] else "queued",
                       message="Đang chuẩn bị video từ ảnh B1." if job["analysis"] else "Đang chờ Muse tạo video từ ảnh B1.")
            atomic_json(OUTPUT_DIR / job["id"] / "meta.json", job)
        workflow.update(phase="videos", message="Đã tạo ảnh B1; đang xử lý video B2.")
        atomic_json(OUTPUT_DIR / image_job["id"] / "meta.json", image_job)
    except (OSError, ValueError, GenerationError, KeyError, UnidentifiedImageError, Image.DecompressionBombError):
        app.logger.exception("Cannot transition workflow to video")
        workflow_stop_videos(image_job, "Không thể lưu hoặc chuẩn bị ảnh B1; video chưa gửi Muse. Kiểm tra kết quả trước khi chạy lại.")
        return
    for job in videos:
        if job["analysis"]:
            try:
                submit_worker(prepare_batch, job["batch_id"], [job["id"]], job["requirements"], job["ref_names"], "")
            except Exception:
                app.logger.exception("Cannot submit workflow preparation")
                update_job(job["id"], status="error", message="Không khởi chạy được bước chuẩn bị; chưa gửi Muse.")
        else:
            queue.append(job["id"])


def generate_mode2():
    image_job = request.form.get("media_kind") == "image"
    aspect_ratio = request.form.get("aspect_ratio", "9:16")
    if aspect_ratio not in ASPECT_RATIOS:
        raise ValueError(f"Tỉ lệ {'ảnh' if image_job else 'video'} không hợp lệ.")
    prompt = request.form.get("prompt", "").strip()
    if not prompt:
        raise ValueError("Mode 2 cần prompt.")
    if len(prompt) > MAX_PROMPT:
        raise ValueError(f"Prompt vượt giới hạn {MAX_PROMPT} ký tự.")
    raw_duration = request.form.get("duration", "10")
    if not re.fullmatch(r"(?:[1-9][0-9]|1[0-4][0-9]|150)", raw_duration):
        raise ValueError("Thời lượng phải là số nguyên 10–150 giây.")
    duration = int(raw_duration)
    if duration < 10:
        raise ValueError("Thời lượng phải là số nguyên 10–150 giây.")
    analysis = not image_job and (duration > 10 or request.form.get("analysis") == "1")
    raw_count = request.form.get("count", "1")
    if not re.fullmatch(r"[0-9]{1,2}", raw_count):
        raise ValueError("Số video phải là số nguyên 1–10.")
    count = integer(int(raw_count), 1, 4 if image_job else 10, "Số ảnh" if image_job else "Số video")
    raw_workers = request.form.get("workers") if g.user['role'] == 'admin' else None
    workers = None
    if raw_workers is not None:
        if not re.fullmatch(r"[0-9]{1,2}", raw_workers):
            raise ValueError("Số luồng phải là số nguyên 1–10.")
        workers = integer(int(raw_workers), 1, 30, "Số luồng")
    uploads = [f for f in request.files.getlist("images") if f.filename]
    if any(Path(f.filename.replace("\\", "/")).suffix.lower() in {".mp4", ".mov", ".webm"} for f in uploads):
        raise ValueError("Mode 2 chỉ nhận ảnh PNG, JPEG hoặc WebP.")
    require_muse_session()
    temporary = tempfile.TemporaryDirectory(prefix="muse-images-")
    accepted = False
    batch_id, ids = None, []
    try:
        images, names, _ = save_references(uploads, temporary.name)
        direct_prompt = (prompt + f"\n\nCreate exactly {duration} seconds (±0.5s), "
                         f"with a {aspect_ratio} aspect ratio (width:height). "
                         "Treat supplied images as visual references. Return one finished video only; do not create variants.")
        queued_prompt = prompt if analysis or image_job else direct_prompt
        if len(queued_prompt) > MAX_PROMPT:
            raise ValueError(f"Prompt vượt giới hạn {MAX_PROMPT} ký tự.")
        with state_lock:
            require_writable()
            if (not image_job and not any(account["enabled"] and not account_video_blocked(account)
                                          for account in config["accounts"])):
                abort(409, description="Tất cả tài khoản đã hết token hoặc lượt video 24h; đăng nhập hoặc chờ reset.")
            if image_job and sum(job.get("media_kind") == "image" and job["status"] in ("preparing", "queued", "running")
                                 for job in jobs.values()) + count > 4:
                abort(409, description="Tối đa 4 ảnh đang tạo/chờ cùng lúc.")
            pending = sum(job["status"] in ("waiting_image", "preparing", "queued", "running") for job in jobs.values())
            if pending + count > MAX_PENDING:
                abort(409, description=f"Tối đa {MAX_PENDING} video chạy/chờ. Hiện còn {MAX_PENDING - pending} chỗ.")
            batch_id = uuid.uuid4().hex
            ids = [uuid.uuid4().hex for _ in range(count)]
            auth.reserve(g.user['id'], ids, free=False)
            for variant_index, job_id in enumerate(ids, 1):
                ref_dir = OUTPUT_DIR / job_id / "refs"
                ref_dir.mkdir(parents=True, exist_ok=True)
                ref_files = []
                for image in images:
                    source = Path(image)
                    target = (ref_dir / source.name).resolve()
                    shutil.copy2(source, target)
                    ref_files.append(str(target))
                jobs[job_id] = {
                    "id": job_id, "owner_id": g.user['id'], "batch_id": batch_id, "mode": "2", "duration": duration,
                    "media_kind": "image" if image_job else "video", "images": [], "aspect_ratio": aspect_ratio,
                    "aspect_ratio_explicit": True, "analysis": analysis, "prompt": queued_prompt, "requirements": prompt,
                    "speech_required": False, "presenter": False, "force_video": False,
                    "variant_index": variant_index, "variant_total": count,
                    "status": "preparing" if analysis else "queued",
                    "message": "Muse đang tạo timeline theo từng giây…" if analysis else "Đang chờ Muse…",
                    "created_at": time.time(), "started_at": None, "finished_at": None,
                    "account_name": None, "videos": [], "files": [], "sizes": [],
                    "ref_files": ref_files, "ref_names": list(names), "ref_context": "",
                    "refs": [f"/api/jobs/{job_id}/refs/{i}" for i in range(len(ref_files))],
                    "text": "", "log": []}
                atomic_json(OUTPUT_DIR / job_id / 'meta.json', jobs[job_id])
            batches[batch_id] = {"temporary": temporary, "images": images, "remaining": count}
            if g.user['role'] == 'admin':
                config["count"] = count
            if workers is not None:
                config["workers"] = workers
            else:
                ready = sum(1 for a in config["accounts"] if a["enabled"] and not a.get("stale")
                            and a["id"] not in pending_logins and account_session_ready(a))
                pending_now = sum(j["status"] in ("preparing", "queued", "running") for j in jobs.values())
                config["workers"] = min(MAX_PENDING, max(config.get("workers", 1), pending_now, ready))
            accepted = True
            if analysis:
                for job_id in ids:
                    try:
                        submit_worker(prepare_batch, batch_id, [job_id], prompt, names, "")
                    except Exception:
                        app.logger.exception('Cannot submit preparation worker')
                        update_job(job_id, status='error', message='Không khởi chạy được bước chuẩn bị; chưa gửi Muse.')
                        finish_locked(None, job_id)
            else:
                queue.extend(ids)
            dispatch_locked()
        return jsonify(ids=ids, id=ids[0], refs_count=len(images)), 202
    finally:
        if not accepted:
            with state_lock:
                if batch_id:
                    batches.pop(batch_id, None)
                for job_id in ids:
                    auth.settle(job_id)
                    jobs.pop(job_id, None)
                    shutil.rmtree(OUTPUT_DIR / job_id, ignore_errors=True)
            temporary.cleanup()


@app.post("/api/jobs/<job_id>/image-edit")
def edit_image(job_id):
    auth.require_feature('image_edit')
    previous = auth.begin_submission()
    if previous:
        return app.response_class(previous, status=202, mimetype="application/json")
    child_id = None
    accepted = False
    reserved = False
    created_folder = False
    try:
        source_id = request.form.get("source_id", "")
        prompt = request.form.get("prompt", "").strip()
        if not re.fullmatch(r"[a-f0-9]{32}", job_id) or not re.fullmatch(r"[a-f0-9]{32}", source_id):
            abort(404, description="Không tìm thấy ảnh.")
        if not prompt or len(prompt) > MAX_PROMPT:
            raise ValueError(f"Nhập yêu cầu sửa ảnh, tối đa {MAX_PROMPT} ký tự.")
        require_muse_session()
        with state_lock:
            require_writable()
            anchor, source = jobs.get(job_id), jobs.get(source_id)
            if (not anchor or not source or auth.owner(job_id) != g.user['id']
                    or auth.owner(source_id) != g.user['id']
                    or anchor.get('owner_id') != g.user['id'] or source.get('owner_id') != g.user['id']
                    or anchor.get('media_kind') != 'image' or source.get('media_kind') != 'image'
                    or anchor.get('workflow_id') or source.get('workflow_id')
                    or anchor.get('status') != 'done' or source.get('status') != 'done'
                    or image_chat_root(anchor) != image_chat_root(source)
                    or (source_id != job_id and source.get('image_chat_anchor') != job_id)):
                abort(404, description="Không tìm thấy ảnh thuộc cuộc trò chuyện này.")
            if not any(a['enabled'] for a in config['accounts']):
                abort(409, description="Không có tài khoản Muse nào đang bật; chưa gửi yêu cầu sửa.")
            # Cached only: this runs under state_lock, so it must not touch the network.
            if all(session_known_dead(a['id']) for a in config['accounts'] if a['enabled']):
                abort(409, description="Phiên đăng nhập Muse đã hết hạn; đăng nhập lại rồi gửi lại yêu cầu sửa.")
            if image_chat_busy(anchor):
                abort(409, description="Chat ảnh đang xử lý hoặc chưa xác định kết quả; không gửi thêm yêu cầu.")
            if sum(j.get('media_kind') == 'image' and j.get('status') in ('preparing', 'queued', 'running')
                   for j in jobs.values()) >= 4:
                abort(409, description="Tối đa 4 ảnh đang tạo/chờ cùng lúc.")
            if sum(j.get('status') in ('waiting_image', 'preparing', 'queued', 'running') for j in jobs.values()) >= MAX_PENDING:
                abort(409, description="Hàng chờ đã đầy.")
            files = source.get('files') or []
            folder = OUTPUT_DIR / source_id
            if (len(files) != 1 or folder.is_symlink() or (folder / 'image.png').is_symlink()
                    or Path(files[0]).resolve() != (folder / 'image.png').resolve()
                    or not (folder / 'image.png').is_file() or not (folder / 'image.png').stat().st_size):
                abort(409, description="File ảnh được chọn không còn hợp lệ.")
            child_id = uuid.uuid4().hex
            auth.reserve(g.user['id'], [child_id], free=False)
            reserved = True
            folder_new = OUTPUT_DIR / child_id
            folder_new.mkdir(parents=True, exist_ok=False)
            created_folder = True
            ref_dir = folder_new / 'refs'
            ref_dir.mkdir()
            ref = (ref_dir / 'selected.png').resolve()
            shutil.copy2(folder / 'image.png', ref)
            child = {'id': child_id, 'owner_id': g.user['id'], 'batch_id': child_id, 'mode': '2',
                     'duration': 10, 'media_kind': 'image', 'images': [], 'aspect_ratio': source.get('aspect_ratio', '1:1'),
                     'aspect_ratio_explicit': True, 'analysis': False, 'prompt': prompt, 'requirements': prompt,
                     'variant_index': 1, 'variant_total': 1, 'status': 'queued', 'message': 'Đang chờ sửa ảnh…',
                     'created_at': time.time(), 'started_at': None, 'finished_at': None, 'account_id': None,
                     'account_name': None, 'image_edit': True,
                     'image_chat_root': image_chat_root(source), 'image_chat_anchor': job_id,
                     'image_source_id': source_id, 'image_chat_unresolved': False,
                     'videos': [], 'files': [], 'sizes': [], 'ref_files': [str(ref)], 'ref_names': ['selected.png'],
                     'refs': [f'/api/jobs/{child_id}/refs/0'], 'text': '', 'log': []}
            atomic_json(OUTPUT_DIR / child_id / 'meta.json', child)
            jobs[child_id] = child
            response = jsonify(id=child_id, ids=[child_id])
            with auth.db() as db:
                db.execute("UPDATE submissions SET state='accepted',result=? WHERE user_id=? AND key=?",
                           (response.get_data(as_text=True), g.user['id'], g.submission_key))
            accepted = True
            queue.append(child_id)
            try:
                dispatch_locked()
            except Exception:
                app.logger.exception("Cannot dispatch accepted image edit")
        return response, 202
    finally:
        if not accepted and reserved:
            with state_lock:
                auth.settle(child_id, definite=True)
                if created_folder:
                    jobs.pop(child_id, None)
                    shutil.rmtree(OUTPUT_DIR / child_id, ignore_errors=True)
        with auth.db() as db:
            db.execute("UPDATE submissions SET state='interrupted' WHERE user_id=? AND key=? AND state='pending'",
                       (g.user['id'], g.submission_key))


@app.post("/api/generate")
def generate():
    auth.require_feature('image' if request.form.get('media_kind') == 'image' else 'video')
    previous = auth.begin_submission()
    if previous:
        return app.response_class(previous, status=202, mimetype='application/json')
    try:
        response, status = generate_request()
        with auth.db() as db:
            db.execute("UPDATE submissions SET state='accepted',result=? WHERE user_id=? AND key=?",
                       (response.get_data(as_text=True), g.user['id'], g.submission_key))
        return response, status
    finally:
        with auth.db() as db:
            db.execute("UPDATE submissions SET state='interrupted' WHERE user_id=? AND key=? AND state='pending'",
                       (g.user['id'], g.submission_key))


def workflow_rules():
    with auth.db() as db:
        row = db.execute("SELECT value FROM settings WHERE key=?", (f"workflow_rules:{g.user['id']}",)).fetchone()
    return json.loads(row['value']) if row else {'image': '', 'video': ''}


@app.route('/api/workflows/rules', methods=['GET', 'POST'])
def workflow_rules_settings():
    if request.method == 'GET':
        return jsonify(workflow_rules())
    data = request.get_json(silent=True)
    if (not isinstance(data, dict) or any(not isinstance(data.get(key), str) or len(data[key]) > 12000
                                         for key in ('image', 'video'))):
        abort(400, description='Quy tắc ảnh và video phải là văn bản, tối đa 12.000 ký tự mỗi ô.')
    rules = {key: data[key].strip() for key in ('image', 'video')}
    with auth.db() as db:
        db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (f"workflow_rules:{g.user['id']}", json.dumps(rules, ensure_ascii=False)))
    return jsonify(rules)


def with_workflow_rules(prompt, rules):
    return f'{prompt}\n\nQuy tắc bổ sung:\n{rules}' if rules else prompt


@app.post("/api/workflows")
def create_workflow():
    previous = auth.begin_submission()
    if previous:
        return app.response_class(previous, status=202, mimetype="application/json")
    try:
        return workflow_request()
    finally:
        with auth.db() as db:
            db.execute("UPDATE submissions SET state='interrupted' WHERE user_id=? AND key=? AND state='pending'",
                       (g.user['id'], g.submission_key))


def workflow_request():
    image_prompt = request.form.get("image_prompt", "").strip()
    video_prompts = [prompt.strip() for prompt in request.form.getlist("video_prompt")]
    if not image_prompt or not video_prompts or any(not prompt for prompt in video_prompts):
        raise ValueError("Nhập prompt cho cả bước tạo ảnh và từng nhánh video.")
    rules = workflow_rules()
    image_request = with_workflow_rules(image_prompt, rules['image'])
    video_requests = [with_workflow_rules(prompt, rules['video']) for prompt in video_prompts]
    image_instruction = ("Analyze the supplied product images and identify the product and its visible details. "
                         "Separate the product from its original background, preserve its identity and appearance, "
                         "then create a new image according to this request:\n" + image_request)
    if len(image_request) > MAX_PROMPT or any(len(prompt) > MAX_PROMPT for prompt in video_requests):
        raise ValueError(f"Prompt kèm quy tắc vượt giới hạn {MAX_PROMPT} ký tự.")
    raw_count, raw_duration = request.form.get("count", "1"), request.form.get("duration", "10")
    if not re.fullmatch(r"(?:[1-9]|[1-4][0-9]|50)", raw_count):
        raise ValueError("Số video mỗi nhánh phải là số nguyên 1–50.")
    if not re.fullmatch(r"(?:[1-9][0-9]|1[0-4][0-9]|150)", raw_duration) or int(raw_duration) < 10:
        raise ValueError("Thời lượng phải là số nguyên 10–150 giây.")
    per_branch, duration = int(raw_count), int(raw_duration)
    count = per_branch * len(video_prompts)
    if count > 50:
        raise ValueError("Tổng số video của các nhánh không được vượt quá 50.")
    ratio = request.form.get("aspect_ratio", "9:16")
    if ratio not in ASPECT_RATIOS:
        raise ValueError("Tỉ lệ không hợp lệ.")
    uploads = [f for f in request.files.getlist("images") if f.filename]
    if not uploads:
        raise ValueError("Chọn ít nhất một ảnh sản phẩm.")
    require_muse_session()
    analysis = duration > 10 or request.form.get("analysis") == "1"
    with tempfile.TemporaryDirectory(prefix="muse-workflow-") as temporary:
        images, names, _ = save_references(uploads, temporary)
        ids = [uuid.uuid4().hex for _ in range(count + 1)]
        image_id, video_ids = ids[0], ids[1:]
        accepted = False
        response = None
        with state_lock:
            require_writable()
            if not any(account["enabled"] and not account_video_blocked(account) for account in config["accounts"]):
                abort(409, description="Tất cả tài khoản đã hết token hoặc lượt video 24h; đăng nhập hoặc chờ reset.")
            if sum(job.get("media_kind") == "image" and job.get("status") in ("preparing", "queued", "running")
                   for job in jobs.values()) >= 4:
                abort(409, description="Tối đa 4 ảnh đang tạo/chờ cùng lúc.")
            pending = sum(job.get("status") in ("waiting_image", "preparing", "queued", "running") for job in jobs.values())
            # ponytail: workflow admission permits 50 videos plus B1; worker concurrency remains capped separately.
            if pending + len(ids) > max(MAX_PENDING, 51):
                abort(409, description=f"Hàng chờ không đủ {len(ids)} chỗ cho quy trình.")
            auth.reserve(g.user['id'], ids, free=False)
            try:
                ref_dir = OUTPUT_DIR / image_id / "refs"
                ref_dir.mkdir(parents=True)
                ref_files = []
                for image in images:
                    target = (ref_dir / Path(image).name).resolve()
                    shutil.copy2(image, target)
                    ref_files.append(str(target))
                now = time.time()
                video_batch_id = uuid.uuid4().hex
                for index, job_id in enumerate(ids):
                    image_job = index == 0
                    video_prompt = video_prompts[(index - 1) // per_branch] if not image_job else ""
                    video_request = video_requests[(index - 1) // per_branch] if not image_job else ""
                    direct_prompt = (video_request + f"\n\nCreate exactly {duration} seconds (±0.5s), "
                                     f"with a {ratio} aspect ratio (width:height). "
                                     "Treat supplied images as visual references. Return one finished video only; do not create variants.")
                    job = {"id": job_id, "owner_id": g.user['id'], "batch_id": image_id if image_job else video_batch_id, "mode": "2",
                           "duration": duration, "media_kind": "image" if image_job else "video", "images": [],
                           "aspect_ratio": ratio, "aspect_ratio_explicit": True, "analysis": analysis and not image_job,
                           "prompt": image_instruction if image_job else video_request if analysis else direct_prompt,
                           "requirements": image_prompt if image_job else video_prompt, "speech_required": False,
                           "workflow_rules": rules['image'] if image_job else rules['video'],
                           "presenter": False, "force_video": False, "variant_index": 1 if image_job else index,
                           "variant_total": 1 if image_job else count,
                           "status": "queued" if image_job else "waiting_image",
                           "message": "Đang chờ Muse tạo ảnh sản phẩm." if image_job else "Đang chờ ảnh B1.",
                           "created_at": now, "started_at": None, "finished_at": None, "account_name": None,
                           "videos": [], "files": [], "sizes": [], "ref_files": ref_files if image_job else [],
                           "ref_names": list(names) if image_job else [], "ref_context": "",
                           "refs": [f"/api/jobs/{job_id}/refs/{i}" for i in range(len(ref_files))] if image_job else [],
                           "text": "", "log": [], "workflow_id": image_id, "workflow_image_id": image_id}
                    if image_job:
                        job["workflow"] = {"phase": "waiting_image", "video_ids": video_ids,
                                           "video_branches": [video_ids[i:i + per_branch] for i in range(0, count, per_branch)],
                                           "cancel_requested": False, "message": "Đang chờ ảnh B1."}
                    else:
                        job["workflow_branch_index"] = (index - 1) // per_branch + 1
                    jobs[job_id] = job
                    atomic_json(OUTPUT_DIR / job_id / "meta.json", job)
                response = jsonify(id=image_id, ids=ids, video_ids=video_ids)
                with auth.db() as db:
                    db.execute("UPDATE submissions SET state='accepted',result=? WHERE user_id=? AND key=?",
                               (response.get_data(as_text=True), g.user['id'], g.submission_key))
                accepted = True
                queue.append(image_id)
                try:
                    dispatch_locked()
                except Exception:
                    app.logger.exception("Cannot dispatch workflow")
            finally:
                if not accepted:
                    for job_id in ids:
                        auth.settle(job_id)
                        jobs.pop(job_id, None)
                        shutil.rmtree(OUTPUT_DIR / job_id, ignore_errors=True)
        return response, 202


def generate_request():
    media_kind = request.form.get("media_kind", "video")
    if media_kind not in {"video", "image"}:
        raise ValueError("Loại nội dung không hợp lệ.")
    if media_kind == "video" and request.form.get("mode", "2") != "2":
        raise ValueError("Chế độ tạo video không hợp lệ; Mode 1 đã được xóa.")
    return generate_mode2()


def workflow_public_message(job):
    status, message = job.get('status'), job.get('message') or ''
    if status == 'error':
        stopped = {
            'Quy trình đã hủy; video chưa gửi Muse.',
            'Bước tạo ảnh thất bại; video chưa gửi Muse.',
            'Tài khoản website đã bị khóa; video chưa gửi Muse.',
            'Hết token hoặc lượt video 24h; video chưa gửi Muse.',
            'Không thể lưu hoặc chuẩn bị ảnh B1; video chưa gửi Muse. Kiểm tra kết quả trước khi chạy lại.',
        }
        if job.get('workflow_stop_reason') in stopped:
            return job['workflow_stop_reason']
        if job.get('cancel_requested'):
            return 'Đã hủy tại ứng dụng; tác vụ đã gửi Muse có thể vẫn chạy từ xa.'
        if (job.get('analysis_error') or job.get('luna_error')):
            return 'Không phân tích được yêu cầu video; chưa gửi render.'
        message = message.removeprefix('Bản nháp vẫn xem/tải được. ')
        errors = (
            ('Tài khoản hết token', 'Tài khoản Muse hết token; chờ hoặc đổi tài khoản.'),
            ('Tài khoản hết lượt tạo video', 'Tài khoản Muse hết lượt tạo video; chờ đặt lại hạn mức.'),
            ('Tài khoản Muse đã hết lượt tạo video', 'Tài khoản Muse hết lượt tạo video; chờ đặt lại hạn mức.'),
            ('Tài khoản Muse bị chặn tạo video', 'Tài khoản Muse bị chặn tạo video theo khu vực.'),
            ('Phiên Muse hết hạn', 'Phiên Muse hết hạn; chưa gửi render.'),
            ('Đăng nhập mới thất bại', 'Không đăng nhập được Muse; chưa gửi render.'),
            ('Tài khoản website đã bị khóa', 'Tài khoản website đã bị khóa; dừng tác vụ.'),
            ('Không khởi chạy được', 'Không khởi chạy được tác vụ; chưa gửi Muse.'),
            ('Ứng dụng đã dừng giữa tác vụ', 'Ứng dụng đã dừng giữa tác vụ; không tự gửi lại Muse.'),
            ('Không đọc được lịch sử chat Muse', 'Không đọc được lịch sử Muse; chưa xác định kết quả render.'),
            ('Mất kết nối Muse', 'Mất kết nối Muse; chưa xác định kết quả render.'),
            ('Hết 49 phút chờ', 'Hết thời gian chờ; chưa xác định kết quả render.'),
            ('Hết ngân sách chờ pipeline Muse', 'Hết thời gian chờ; chưa xác định kết quả render.'),
            ('Hết thời gian chờ Muse', 'Hết thời gian chờ; chưa xác định kết quả render.'),
            ('Muse đã kết thúc, trả clip', 'Video chưa đạt thời lượng yêu cầu; đã giữ bản nháp.'),
            ('Video chưa đạt thời lượng', 'Video chưa đạt thời lượng yêu cầu; đã giữ bản nháp.'),
            ('Video kết quả không đúng tỉ lệ', 'Video không đúng tỉ lệ yêu cầu; đã giữ bản nháp.'),
            ('Video kết quả không dùng pixel vuông', 'Video không đúng định dạng pixel; đã giữ bản nháp.'),
            ('Video yêu cầu lời thoại', 'Video thiếu âm thanh yêu cầu; đã giữ bản nháp.'),
            ('Thiếu FFprobe', 'Không kiểm tra được video vì thiếu FFprobe; đã giữ bản nháp.'),
            ('Không đọc được thông số video', 'Không đọc được thông số video; đã giữ bản nháp.'),
            ('Không thể lưu hoặc chuẩn bị ảnh B1;', 'Không chuẩn bị được ảnh B1; video chưa gửi Muse.'),
            ('Muse đã trả kết quả nhưng không có', 'Muse không trả tệp kết quả; không tự gửi lại.'),
            ('Muse không khôi phục được bước', 'Không khôi phục được phiên Muse; kiểm tra kết quả trước khi thử lại.'),
            ('Muse không khởi tạo được bước', 'Không khởi tạo được phiên Muse; chưa gửi render.'),
            ('Muse chat history retrieval failed', 'Không đọc được lịch sử Muse; chưa xác định kết quả render.'),
            ('Tác vụ lỗi (MuseChatHistoryError):', 'Không đọc được lịch sử Muse; chưa xác định kết quả render.'),
            ('Tác vụ lỗi (ConnectionError):', 'Mất kết nối Muse; chưa xác định kết quả render.'),
            ('Tác vụ ảnh đã dừng;', 'Tác vụ ảnh đã dừng; không tự gửi lại Muse.'),
            ('Video kết quả không còn tồn tại.', 'Video kết quả không còn tồn tại.'),
            ('Muse chưa trả thêm video', 'Muse chưa trả video; không tự gửi lại.'),
            ('Muse không tạo được', 'Muse báo không tạo được kết quả.'),
            ('Muse trả lại ảnh tham chiếu', 'Muse trả lại ảnh tham chiếu thay vì ảnh mới.'),
        )
        return next((text for prefix, text in errors if message.startswith(prefix)),
                    'Tác vụ đã dừng; kiểm tra kết quả hoặc liên hệ quản trị viên.')
    if status == 'waiting_image':
        return 'Đang chờ ảnh B1.'
    if status == 'queued':
        return 'Đang chờ xử lý.'
    if status == 'preparing':
        return ('Đang kiểm tra và sửa kịch bản.' if message.startswith('Muse tự sửa đầu ra')
                else 'Đang phân tích yêu cầu và tạo kịch bản.')
    if status == 'running':
        stages = (
            ('Đang kiểm tra phiên đăng nhập', 'Đang kiểm tra phiên Muse.'),
            ('Đang đánh thức máy ảo', 'Đang khởi động máy ảo Muse.'),
            ('Đang lấy phiên máy ảo', 'Đang lấy phiên máy ảo Muse.'),
            ('Đang kết nối lại', 'Đang kết nối lại cùng phiên Muse.'),
            ('Đang kết nối Muse', 'Đang kết nối Muse.'),
            ('Muse chưa trả lịch sử chat', 'Đang thử đọc lại lịch sử cùng phiên Muse.'),
            ('Mất kết nối', 'Đang khôi phục kết nối cùng phiên Muse.'),
            ('Đang chờ file video', 'Đang chờ video trong cùng phiên Muse.'),
            ('Đang chờ ảnh khung mẫu', 'Đang chờ ảnh trong cùng phiên Muse.'),
            ('Đang lấy kết quả cùng phiên', 'Đang lấy kết quả trong cùng phiên Muse.'),
            ('Đang tải ', 'Đang tải ảnh và gửi yêu cầu tới Muse.'),
            ('Đang gửi ', 'Đang gửi yêu cầu tới Muse.'),
            ('Đã gửi ', 'Đã gửi yêu cầu; Muse đang tạo nội dung.'),
            ('Đã tải lên ', 'Đã tải ảnh; Muse đang tạo nội dung.'),
            ('Muse đang phân tích', 'Muse đang phân tích và tạo ảnh.'),
            ('Muse: đang tạo nội dung', 'Muse đang tạo nội dung.'),
            ('Muse: đã nhận phản hồi tạo nội dung', 'Muse đã nhận phản hồi tạo nội dung.'),
            ('Muse: đang ghép nội dung', 'Muse đang ghép nội dung.'),
            ('Muse: đang kiểm tra tệp', 'Muse đang kiểm tra tệp.'),
            ('Muse: đang chuẩn bị', 'Muse đang chuẩn bị.'),
            ('Muse: đang xử lý', 'Muse đang xử lý.'),
            ('Clip ', 'Muse đang kiểm tra và sửa thời lượng video.'),
            ('Muse chưa trả video', 'Muse chưa trả video; đang xử lý tiếp.'),
            ('Muse lỗi phản hồi', 'Muse lỗi phản hồi; đang xử lý tiếp.'),
        )
        return next((text for prefix, text in stages if message.startswith(prefix)), 'Đang xử lý với Muse.')
    if status == 'done':
        return 'Đã có bản nháp; kiểm tra kết quả.' if job.get('draft') else 'Đã hoàn tất.'
    return 'Không rõ trạng thái tác vụ.'


def workflow_video_branches(job):
    workflow = job['workflow']
    video_ids = workflow.get('video_ids', [])
    branches = workflow.get('video_branches')
    if (isinstance(branches, list) and all(isinstance(branch, list) and branch for branch in branches)
            and [video_id for branch in branches for video_id in branch] == video_ids):
        return branches, 'exact'
    owner = auth.owner(job['id'])
    requirements = []
    for video_id in video_ids:
        child = jobs.get(video_id)
        value = child.get('requirements') if child and child.get('workflow_id') == job['id'] and child.get('owner_id') == owner else None
        requirements.append(value if isinstance(value, str) and value.strip() else None)
    # ponytail: incomplete or identical legacy prompts are ambiguous; explicit branch IDs remove this limit.
    groups = []
    if not all(requirements):
        return [video_ids] if video_ids else [], 'unknown'
    for video_id, value in zip(video_ids, requirements):
        if not groups or groups[-1][0] != value:
            groups.append((value, [video_id]))
        else:
            groups[-1][1].append(video_id)
    return [ids for _, ids in groups], 'inferred'


def public_job(job):
    fields = ("id", "batch_id", "variant_index", "variant_total", "prompt", "requirements", "status", "message", "created_at", "started_at",
              "finished_at", "account_id", "account_name", "videos", "sizes", "refs", "ref_names", "text", "log", "draft",
              "forced", "qa_status", "video_qa", "video_durations", "video_revision", "parent_job_id", "retry_child_id", "retry_safe",
              "mode", "duration", "analysis", "history_index", "prompt_only", "simple_prompt", "media_kind", "images", "aspect_ratio",
              "preparation_stage", "cancel_requested", "workflow_branch_index", "image_edit", "image_chat_root",
              "image_chat_anchor", "image_source_id", "image_chat_unresolved", "image_retry_attempt")
    owner = (g.job_owners.get(job['id']) if hasattr(g, 'job_owners') else auth.owner(job['id']))
    result = {key: job[key] for key in fields if key in job}
    # Old history retains its diagnostics; only the obsolete provider label changes.
    if isinstance(result.get('message'), str):
        result['message'] = result['message'].replace('Luna', 'Muse')
    if job.get('media_kind') == 'image' and job.get('status') == 'done' and not job.get('workflow_id'):
        # Each edit opens its own chat, so availability only needs an enabled account.
        result['image_chat_available'] = bool(owner == g.user['id'] and auth.can_use('image_edit')
                                              and any(a['enabled'] for a in config['accounts']))
        result['image_chat_busy'] = image_chat_busy(job)
        result['image_chat_unresolved'] = any(
            other.get('image_edit') and other.get('owner_id') == job.get('owner_id')
            and other.get('image_chat_anchor') == job['id'] and other.get('image_chat_unresolved')
            and not other.get('active_slot') for other in jobs.values())
    if job.get('workflow_id'):
        result['workflow_id'] = job['workflow_id']
    if job.get('workflow'):
        result['workflow'] = copy.deepcopy(job['workflow'])
        branches, branch_source = workflow_video_branches(job)
        result['workflow'].update(video_branches=branches, branch_source=branch_source)
    if g.user['role'] != 'admin':
        for key in ('account_id', 'account_name', 'log', 'text'):
            result.pop(key, None)
        if job.get('workflow_id'):
            if result.get('workflow'):
                result['workflow']['message'] = {
                    'waiting_image': 'Đang chờ ảnh B1.',
                    'transitioning': 'Đang chuẩn bị video từ ảnh B1.',
                    'videos': 'Đã tạo ảnh B1; đang xử lý video B2.',
                    'stopped': 'Quy trình đã dừng; kiểm tra từng tác vụ.',
                }.get(result['workflow'].get('phase'), '')
        if job.get('prompt_only'):
            result['text'] = job.get('text', '')
        if not job.get('workflow_id'):
            result['message'] = {'queued': 'Đang chờ xử lý…', 'preparing': 'Đang chuẩn bị nội dung…',
                                 'running': 'Đang tạo video…', 'done': 'Đã hoàn tất.',
                                 'error': 'Tác vụ đã dừng. Bản nháp (nếu có) vẫn được giữ.'}.get(job.get('status'), '')
        else:
            result['message'] = workflow_public_message(job)
    else:
        result['owner_id'] = owner
    if job.get('image_edit') and job.get('status') == 'error':
        result['message'] = ('Kết quả sửa ảnh chưa xác định; Muse có thể vẫn đang chạy.' if job.get('image_chat_unresolved')
                             else job.get('message', 'Không sửa được ảnh.') if g.user['role'] == 'admin'
                             else 'Không sửa được ảnh; hãy kiểm tra rồi thử lại.')
    if job.get('status') == 'queued' and re.fullmatch(
            r'Đang chờ lượt: mỗi Muse tối đa [0-9]{1,2} video đồng thời\.', job.get('message', '')):
        result['message'] = job['message']
    if startup_preparing and job.get("status") in ("preparing", "queued"):
        result["message"] = "Đang chuẩn bị: chờ đăng nhập tài khoản Muse…"
    return result


@app.get("/api/jobs")
def list_jobs():
    is_admin = g.user['role'] == 'admin'
    owner_filter = request.args.get('owner', '') if is_admin else ''
    if owner_filter and not re.fullmatch(r'[0-9]{1,10}', owner_filter):
        raise ValueError('Bộ lọc người dùng không hợp lệ.')
    with auth.db() as db:
        g.job_owners = {row['job_id']: row['user_id'] for row in db.execute('SELECT job_id,user_id FROM usage')}
        balance = auth.balance(g.user['id'], db)
    with state_lock:
        visible = [j for j in reversed(list(jobs.values()))
                   if (is_admin or g.job_owners.get(j['id']) == g.user['id'])
                   and (not owner_filter or g.job_owners.get(j['id']) == int(owner_filter))]
        safe_config = public_config() if is_admin else {'workers': config['workers'], 'count': 1, 'size': 320, 'accounts': []}
        payload = copy.deepcopy([public_job(j) for j in visible])
    return jsonify(jobs=payload, config=safe_config, user=balance,
                   router_error=None, workflow_multi_prompt=True)


@app.post("/api/workflows/<workflow_id>/cancel")
def cancel_workflow(workflow_id):
    if not re.fullmatch(r"[a-f0-9]{32}", workflow_id):
        abort(404)
    auth.authorize_job(workflow_id)
    with state_lock:
        image_job = jobs.get(workflow_id)
        if not image_job or not image_job.get("workflow"):
            abort(404, description="Không tìm thấy quy trình.")
        workflow = image_job["workflow"]
        members = [image_job] + [jobs[job_id] for job_id in workflow["video_ids"] if job_id in jobs]
        active = [job for job in members if job.get("status") in ("waiting_image", "preparing", "queued", "running")]
        if not active:
            abort(409, description="Quy trình đã dừng.")
        workflow.update(cancel_requested=True, message="Đã yêu cầu hủy; tác vụ đã gửi Muse có thể vẫn chạy từ xa.")
        atomic_json(OUTPUT_DIR / workflow_id / "meta.json", image_job)
        for job in active:
            job_id = job["id"]
            queued = job.get("status") == "queued" and not job.get("active_slot")
            job["cancel_requested"] = True
            try:
                atomic_json(OUTPUT_DIR / job_id / "meta.json", job)
            except OSError:
                app.logger.exception("Cannot persist workflow cancellation")
            try:
                queue.remove(job_id)
            except ValueError:
                pass
            update_job(job_id, status="error", message=workflow["message"], retry_safe=False)
            if queued:
                finish_locked(None, job_id)
        if workflow.get("phase") == "waiting_image":
            workflow_stop_videos(image_job, "Quy trình đã hủy; video chưa gửi Muse.")
        dispatch_locked()
    return jsonify(status="cancelled", id=workflow_id)


@app.get("/api/jobs/<job_id>")
def job_status(job_id):
    with state_lock:
        if job_id not in jobs:
            abort(404, description="Không tìm thấy tác vụ; ứng dụng có thể đã khởi động lại.")
        return jsonify(public_job(jobs[job_id]))


@app.get("/api/jobs/<job_id>/refs/<int:index>")
def ref_file(job_id, index):
    with state_lock:
        files = jobs.get(job_id, {}).get("ref_files", [])
        if index >= len(files):
            abort(404, description="Không tìm thấy ảnh tham chiếu.")
        path = Path(files[index])
    if not path.is_file():
        abort(404, description="Ảnh tham chiếu không còn tồn tại.")
    ext = path.suffix.lower()
    mime = {".png": "image/png", ".webp": "image/webp"}.get(ext, "image/jpeg")
    return send_file(path, mimetype=mime, conditional=True)


def workflow_members(workflow_id):
    if not re.fullmatch(r"[a-f0-9]{32}", workflow_id):
        abort(404)
    auth.authorize_job(workflow_id)
    owner = auth.owner(workflow_id)
    root = jobs.get(workflow_id)
    if root and not root.get("workflow") and not (
            root.get("workflow_id") == workflow_id and root.get("media_kind") == "image"):
        abort(404, description="Không tìm thấy quy trình.")
    if root and root.get("owner_id", owner) != owner:
        abort(409, description="Không xác minh được chủ sở hữu quy trình.")
    listed = root.get("workflow", {}).get("video_ids", []) if root else []
    if (not isinstance(listed, list) or any(not isinstance(i, str) or not re.fullmatch(r"[a-f0-9]{32}", i)
                                            or i == workflow_id for i in listed)
            or len(set(listed)) != len(listed)):
        abort(409, description="Thông tin thành viên quy trình không hợp lệ.")
    members = {}
    if root:
        members[workflow_id] = root
    for job_id, job in jobs.items():
        if job_id == workflow_id or (job_id not in listed and job.get("workflow_id") != workflow_id):
            continue
        if (not re.fullmatch(r"[a-f0-9]{32}", job_id) or job.get("workflow_id") != workflow_id
                or auth.owner(job_id) != owner or job.get("owner_id", owner) != owner):
            abort(409, description="Không xác minh được thành viên quy trình.")
        auth.authorize_job(job_id)
        members[job_id] = job
    if not root or not root.get("workflow"):
        if not any(job_id != workflow_id for job_id in members):
            abort(404, description="Không tìm thấy quy trình.")
    return root, listed, members


audio_jobs = {}
workflow_shuffle = create_shuffle_blueprint(jobs, state_lock, auth, workflow_members, workflow_video_branches, OUTPUT_DIR, audio_jobs,
                                            video_source=video_source)
app.register_blueprint(workflow_shuffle)
app.register_blueprint(create_audio_blueprint(OUTPUT_DIR, state_lock, audio_jobs, atomic_json))
image_edit_jobs = {}
app.register_blueprint(create_image_edit_blueprint(OUTPUT_DIR, state_lock, image_edit_jobs, atomic_json))


@app.get("/api/workflows/<workflow_id>/download")
def download_workflow(workflow_id):
    selected = request.args.getlist("video")
    if not 1 <= len(selected) <= 100 or len(set(selected)) != len(selected):
        abort(400, description="Chọn từ 1 đến 100 video, không trùng nhau.")
    paths = []
    with state_lock:
        root, _, members = workflow_members(workflow_id)
        branches = {}
        if root and root.get("workflow"):
            groups, source = workflow_video_branches(root)
            if source != "unknown":
                branches = {job_id: index for index, group in enumerate(groups, 1) for job_id in group}
        else:
            branches = {job_id: job.get("workflow_branch_index") for job_id, job in members.items()
                        if type(job.get("workflow_branch_index")) is int and job["workflow_branch_index"] > 0}
        for value in selected:
            match = re.fullmatch(r"([a-f0-9]{32}):([0-9]{1,5})", value)
            if not match:
                abort(400, description="Lựa chọn video không hợp lệ.")
            job_id, index = match[1], int(match[2])
            job = members.get(job_id)
            if (not job or job_id == workflow_id or job.get("media_kind") == "image"
                    or job.get("status") not in ("done", "error")):
                abort(404, description="Không tìm thấy video trong quy trình.")
            files, videos = job.get("files", []), job.get("videos", [])
            if index >= len(files) or index >= len(videos) or videos[index] != f"/api/jobs/{job_id}/videos/{index}":
                abort(404, description="Không tìm thấy video đã chọn.")
            directory = OUTPUT_DIR / job_id
            path = Path(files[index]).resolve()
            if (directory.resolve().parent != OUTPUT_DIR.resolve() or path.parent != directory.resolve()
                    or (not path.is_file() and str(path) not in job.get('remote_videos', {}))):
                abort(404, description="File video không còn tồn tại.")
            branch = branches.get(job_id)
            folder = f"B2_prompt{branch}" if branch else "B2_chua_xac_dinh"
            paths.append((folder, job_id, index, path))
    archive = tempfile.TemporaryFile()
    try:
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as bundle:
            for folder, job_id, index, _ in paths:
                with video_source(job_id, index) as path:
                    with path.open("rb") as stream:
                        extension = "webm" if stream.read(4) == b"\x1a\x45\xdf\xa3" else "mp4"
                    bundle.write(path, f"{folder}/video-{job_id}-{index + 1}.{extension}")
        archive.seek(0)
        response = send_file(archive, mimetype="application/zip", as_attachment=True,
                             download_name=f"muse-workflow-{workflow_id[:6]}.zip", conditional=False)
        response.direct_passthrough = False
        response.call_on_close(archive.close)
        return response
    except BaseException:
        archive.close()
        raise


@app.route("/api/videos/download", methods=["GET", "POST"])
@app.route("/api/images/download", methods=["GET", "POST"])
def download_videos():
    image_download = request.path == "/api/images/download"
    kind = "image" if image_download else "video"
    if request.method == 'POST':
        data = request.get_json(silent=True)
        selected = data.get(kind) if isinstance(data, dict) else None
    else:
        selected = request.args.getlist(kind)
    if (not isinstance(selected, list) or not 1 <= len(selected) <= 100
            or any(not isinstance(value, str) for value in selected)
            or len(set(selected)) != len(selected)):
        abort(400, description="Chọn từ 1 đến 100 tệp, không trùng nhau.")
    paths = []
    with state_lock:
        for value in selected:
            match = re.fullmatch(r"([a-f0-9]{32}):([0-9]{1,5})", value)
            if not match:
                abort(400, description="Lựa chọn video không hợp lệ.")
            job_id, index = match[1], int(match[2])
            auth.authorize_job(job_id)
            job = jobs.get(job_id, {})
            if (job.get("media_kind") == "image") != image_download:
                abort(400, description="Loại tệp đã chọn không hợp lệ.")
            files = job.get("files", [])
            if index >= len(files):
                abort(404, description="Không tìm thấy video đã chọn.")
            path = Path(files[index]).resolve()
            if (path.parent != (OUTPUT_DIR / job_id).resolve()
                    or (not path.is_file() and (image_download or str(path) not in job.get('remote_videos', {})))):
                abort(404, description="File video không còn tồn tại.")
            paths.append((job_id, index, path))
    archive = tempfile.TemporaryFile()
    try:
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as bundle:
            for job_id, index, local in paths:
                with (nullcontext(local) if image_download else video_source(job_id, index)) as path:
                    with path.open("rb") as stream:
                        extension = "png" if image_download else "webm" if stream.read(4) == b"\x1a\x45\xdf\xa3" else "mp4"
                    bundle.write(path, f"{kind}-{job_id}-{index + 1}.{extension}")
        archive.seek(0)
        response = send_file(archive, mimetype="application/zip", as_attachment=True,
                             download_name="muse-images.zip" if image_download else "muse-videos.zip", conditional=False)
        response.direct_passthrough = False
        response.call_on_close(archive.close)
        return response
    except BaseException:
        archive.close()
        raise


@app.get("/api/jobs/<job_id>/images/<int:index>")
def image_file(job_id, index):
    with state_lock:
        job = jobs.get(job_id, {})
        files = job.get("files", [])
        if job.get("media_kind") != "image" or index >= len(files):
            abort(404)
        path = Path(files[index]).resolve()
        if path.parent != (OUTPUT_DIR / job_id).resolve() or not path.is_file():
            abort(404)
    return send_file(path, mimetype="image/png", conditional=True,
                     as_attachment=request.args.get("download") == "1", download_name=f"image-{job_id[:6]}.png")


@app.get("/api/jobs/<job_id>/videos/<int:index>")
def video_file(job_id, index):
    source = video_source(job_id, index)
    path = source.__enter__()
    try:
        with path.open('rb') as stream:
            webm = stream.read(4) == b'\x1a\x45\xdf\xa3'
        response = send_file(path, mimetype='video/webm' if webm else 'video/mp4', conditional=True,
            as_attachment=request.args.get('download') == '1',
            download_name=f"video-{job_id[:6]}-{index + 1}.{'webm' if webm else 'mp4'}")
        response.direct_passthrough = False
        response.call_on_close(lambda: source.__exit__(None, None, None))
        return response
    except BaseException:
        source.__exit__(None, None, None)
        raise


@app.post('/api/admin/video-slots/<job_id>/release')
def release_video_slot(job_id):
    auth.admin()
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get('confirmed_stopped') is not True:
        abort(400, description='Cần xác nhận đã kiểm tra tác vụ Muse kết thúc.')
    with state_lock:
        job = jobs.get(job_id)
        if not job or not job.get('video_slot_held'):
            abort(404, description='Không có lượt Muse đang giữ.')
        if job.get('active_slot'):
            abort(409, description='Worker chưa dừng; hãy chờ.')
        updated = {**job, 'video_slot_held': False, 'remote_terminal': True}
        atomic_json(OUTPUT_DIR / job_id / 'meta.json', updated)
        job.update(video_slot_held=False, remote_terminal=True)
        with auth.db() as db:
            db.execute('INSERT INTO events(actor,user_id,action,note,created) VALUES(?,?,?,?,?)',
                       (g.user['id'], job.get('owner_id'), 'release_video_slot',
                        job_id + ': admin đã xác nhận Muse kết thúc', time.time()))
        dispatch_locked()
    return jsonify(ok=True)


@app.post('/api/admin/usage/<job_id>')
def resolve_usage(job_id):
    auth.admin()
    data = auth.data()
    action, note = data.get('action'), data.get('note', '')
    if action not in ('used', 'released') or not isinstance(note, str) or not 5 <= len(note.strip()) <= 500:
        raise ValueError('Chọn cách xử lý và nhập lý do 5–500 ký tự.')
    with state_lock:
        job = jobs.get(job_id, {})
        if job.get('active_slot') or job.get('preparation_active') or job.get('status') in ('queued', 'preparing', 'running'):
            abort(409, description='Chờ tác vụ dừng trước khi xử lý lượt.')
        with auth.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT * FROM usage WHERE job_id=? AND state='reserved'", (job_id,)).fetchone()
            if not row:
                abort(409, description='Lượt đã được xử lý hoặc không tồn tại.')
            db.execute('UPDATE usage SET state=? WHERE job_id=?', (action, job_id))
            db.execute('INSERT INTO events(actor,user_id,action,amount,note,created) VALUES(?,?,?,?,?,?)',
                       (g.user['id'], row['user_id'], action, row['units'], job_id + ': ' + note.strip(), time.time()))
    return jsonify(ok=True)


@app.post("/api/jobs/<job_id>/retry")
def retry_job(job_id):
    with state_lock:
        parent = jobs.get(job_id)
        if parent is None:
            abort(404, description="Không tìm thấy tác vụ.")
        auth.require_feature('workflow' if parent.get('workflow_id') else
                             'image_edit' if parent.get('image_edit') else
                             'image' if parent.get('media_kind') == 'image' else 'video')
        try:
            child_id = retry_job_locked(parent, manual=True)
        except GenerationError as exc:
            abort(409, description=str(exc))
        except OSError:
            app.logger.exception("Cannot persist retry job")
            abort(500, description="Không lưu được lượt thử mới; chưa gửi Muse.")
        dispatch_locked()
        return jsonify(id=child_id, parent_job_id=job_id), 202


@app.post("/api/jobs/<job_id>/cancel")
def cancel_job(job_id):
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        abort(404)
    with state_lock:
        job = jobs.get(job_id)
        if not job:
            abort(404, description="Không tìm thấy tác vụ.")
        if job.get("status") not in ("preparing", "queued", "running"):
            abort(409, description="Tác vụ đã dừng.")
        queued = job.get("status") == "queued" and not job.get("active_slot")
        job["cancel_requested"] = True
        try:
            queue.remove(job_id)
        except ValueError:
            pass
        update_job(job_id, status="error", message="Đã yêu cầu hủy; tác vụ đã gửi Muse có thể vẫn chạy từ xa.", retry_safe=False)
        if queued:
            finish_locked(None, job_id)
        dispatch_locked()
    return jsonify(status="cancelled", id=job_id)


@app.get('/api/accounts/<account_id>/analytics')
def account_analytics(account_id):
    auth.admin()
    with state_lock:
        if not any(account['id'] == account_id for account in config['accounts']):
            abort(404, description='Tài khoản không còn tồn tại.')
        snapshot = {key: dict(job) for key, job in jobs.items()}
    return jsonify(auth.muse_analytics(account_id, snapshot))


@app.get('/api/admin/analytics')
def admin_analytics():
    auth.admin()
    with state_lock:
        snapshot = {key: dict(job) for key, job in jobs.items()}
    return jsonify(auth.analytics(snapshot))


@app.post("/api/workflows/<workflow_id>/delete")
def delete_workflow(workflow_id):
    with state_lock:
        root, listed, members = workflow_members(workflow_id)
        if workflow_shuffle.is_copying(workflow_id):
            abort(409, description="Đang sao chép video để xào; hãy thử xóa sau.")
        if any(job.get("status") in ("waiting_image", "preparing", "queued", "running")
               or job.get('video_slot_held') or job.get("active_slot") or job.get("preparation_active") or job_id in queue
               or (job.get("cancel_requested") and job.get("batch_id") in batches)
               or job.get("workflow", {}).get("phase") in ("waiting_image", "transitioning")
               for job_id, job in members.items()):
            abort(409, description="Không thể xóa quy trình khi tác vụ vẫn đang chạy.")
        if not root and ((OUTPUT_DIR / workflow_id).exists() or (OUTPUT_DIR / workflow_id).is_symlink()):
            abort(409, description="Không xác minh được tệp gốc quy trình; chưa xóa.")
        if any(job_id not in members and ((OUTPUT_DIR / job_id).exists() or (OUTPUT_DIR / job_id).is_symlink())
               for job_id in listed):
            abort(409, description="Không xác minh được tệp của một tác vụ; chưa xóa quy trình.")
        directories = {}
        for job_id in members:
            directory = OUTPUT_DIR / job_id
            if directory.is_symlink() or directory.resolve().parent != OUTPUT_DIR.resolve():
                abort(409, description="Thư mục tác vụ không hợp lệ; chưa xóa quy trình.")
            if directory.exists() and not directory.is_dir():
                abort(409, description="Đường dẫn tác vụ không hợp lệ; chưa xóa quy trình.")
            directories[job_id] = directory
        for job in members.values():
            auth.record_job(job)
        # ponytail: deletion is not transactional; root stays until children are removed for retry.
        order = [job_id for job_id in members if job_id != workflow_id]
        if root:
            order.append(workflow_id)
        for job_id in order:
            try:
                if directories[job_id].is_dir():
                    shutil.rmtree(directories[job_id])
            except OSError:
                app.logger.exception("Cannot remove workflow files")
                abort(500, description="Không xóa hết tệp quy trình; một số tệp có thể đã xóa. Hãy thử lại.")
            del jobs[job_id]
    return jsonify(status="deleted", id=workflow_id)


@app.post("/api/jobs/<job_id>/delete")
def delete_job(job_id):
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        abort(404)
    with state_lock:
        job = jobs.get(job_id)
        if not job:
            abort(404, description="Không tìm thấy video.")
        if (job.get('media_kind') == 'image' and image_chat_busy(job)
                and (job.get('status') == 'done' or job.get('image_edit'))):
            abort(409, description="Không thể xóa ảnh khi chat ảnh đang chạy hoặc chưa xác định kết quả.")
        if workflow_shuffle.is_copying(job_id):
            abort(409, description="Đang sao chép video để xào; hãy thử xóa sau.")
        if (job.get("status") in ("waiting_image", "preparing", "queued", "running") or job.get("active_slot")
                or job.get('video_slot_held') or job.get("preparation_active") or (job.get("cancel_requested") and job.get("batch_id") in batches)
                or job.get("workflow", {}).get("phase") in ("waiting_image", "transitioning")):
            abort(409, description="Không thể xóa tác vụ đang chạy hoặc ảnh đang cần cho quy trình.")
        if job.get("workflow") and any(
                jobs.get(video_id, {}).get("status") in ("waiting_image", "preparing", "queued", "running")
                for video_id in job["workflow"]["video_ids"]):
            abort(409, description="Không thể xóa quy trình khi video vẫn đang chạy.")
        auth.record_job(job)
        del jobs[job_id]
    out_dir = (OUTPUT_DIR / job_id).resolve()
    if out_dir.parent == OUTPUT_DIR.resolve() and out_dir.is_dir():
        shutil.rmtree(out_dir, ignore_errors=True)
    return jsonify(status="deleted", id=job_id)


load_saved_jobs()
auth.reconcile(jobs)
with auth.db() as db:
    unsettled_jobs = {row['job_id'] for row in db.execute("SELECT job_id FROM usage WHERE state='reserved'")}
for restored_job in jobs.values():
    if restored_job['id'] in unsettled_jobs:
        settle_job_credit(restored_job)
    else:
        auth.record_job(restored_job)


if __name__ == "__main__":
    # ponytail: one local process; use persistent queue/storage before multi-process deployment.
    startup_preparing = True
    server_startup.serve(app, on_ready=prepare_startup_accounts)
