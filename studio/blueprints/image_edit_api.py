"""Advanced image editing through image.aidancing.net, proxied so the browser never
calls the third-party host directly.

Verified contract (a real job was submitted and downloaded end to end):
    POST /jobs   multipart: type=EDIT_IMAGE, prompt=<non-empty>, image1=<file>
                 -> 200 {"jobUid": "<32 hex>"}
    GET  /jobs?type=EDIT_IMAGE
                 -> [{"jobUid":..., "status": "PENDING|PROCESSING|COMPLETED|FAILED",
                      "title":..., "createdAt":..., "outputUrl": "/files/123", "type":...}]
    GET  <origin><outputUrl> -> image bytes (no cookie required)

The remote host accepts non-image payloads, so uploads are validated locally first.
This feature sends user images to a third party, so it is restricted to admins.
"""
import json
import logging
import mimetypes
import os
import re
import threading
import time
import uuid
from collections import deque
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, Request, build_opener

from flask import Blueprint, abort, g, jsonify, request, send_file

IMAGE_ORIGIN = 'https://image.aidancing.net'
JOB_TYPE = 'EDIT_IMAGE'
MAX_PROMPT = 1000
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_PIXELS = 36_000_000
MAX_PENDING = 30
POLL_SECONDS = 600
POLL_INTERVAL = 3.0
ACTIVE_REMOTE = ('PENDING', 'PROCESSING')
EXTENSIONS = {'PNG': '.png', 'JPEG': '.jpg', 'WEBP': '.webp'}


def create_image_edit_blueprint(output_dir, state_lock, jobs_store, atomic_json):
    blueprint = Blueprint('image_edit_api', __name__)
    jar = CookieJar()
    opener = build_opener(HTTPCookieProcessor(jar))
    edit_dir = Path(output_dir) / 'image-edits'
    logger = logging.getLogger(__name__)
    # ponytail: one remote slot per process; use a shared queue before adding server processes.
    pending = deque()
    worker_active = False

    def require_access():
        if not g.user or (g.user.get('role') != 'admin' and 'image_edit' not in g.user.get('permissions', [])):
            abort(403, description='Bạn chưa được cấp quyền sửa ảnh.')

    def save_job(job):
        if edit_dir.is_symlink() or (edit_dir / job['id']).is_symlink():
            raise OSError('Invalid image edit directory')
        atomic_json(edit_dir / job['id'] / 'meta.json', job)

    def restore_jobs():
        if edit_dir.is_symlink():
            raise OSError('Invalid image edit directory')
        if not edit_dir.exists():
            return
        for folder in edit_dir.iterdir():
            if not re.fullmatch(r'[a-f0-9]{32}', folder.name) or folder.is_symlink() or not folder.is_dir():
                continue
            meta = folder / 'meta.json'
            if meta.is_symlink() or not meta.is_file():
                continue
            try:
                job = json.loads(meta.read_text(encoding='utf-8'))
                if (not isinstance(job, dict) or job.get('id') != folder.name
                        or type(job.get('owner_id')) is not int or job['owner_id'] <= 0
                        or job.get('status') not in ('queued', 'running', 'done', 'error')
                        or not isinstance(job.get('prompt'), str) or len(job['prompt']) > MAX_PROMPT
                        or type(job.get('created_at')) not in (int, float)
                        or not 0 <= job['created_at'] <= 1e12
                        or not isinstance(job.get('message', ''), str)):
                    raise ValueError('Invalid image edit metadata')
                job.pop('deleting', None)
                result = folder / 'result.png'
                source = folder / 'source.png'
                ready = not result.is_symlink() and result.is_file() and result.stat().st_size > 0
                if job['status'] in ('queued', 'running'):
                    job.update(status='done' if ready else 'error',
                               message='Đã sửa ảnh.' if ready
                               else 'Tác vụ sửa ảnh bị gián đoạn khi server dừng; không tự gửi lại.')
                elif job['status'] == 'done' and not ready:
                    job.update(status='error', message='File ảnh kết quả không còn tồn tại.')
                if job['status'] == 'done' and ready:
                    job['result'] = f'/api/image-edits/{folder.name}/result'
                else:
                    job.pop('result', None)
                job['source'] = (f'/api/image-edits/{folder.name}/source'
                                 if not source.is_symlink() and source.is_file() else None)
                jobs_store[folder.name] = job
            except (OSError, ValueError, TypeError):
                logger.exception('Cannot restore image edit metadata: %s', meta)

    restore_jobs()

    def http(method, path, *, data=None, headers=None, timeout=60):
        url = path if path.startswith('http') else IMAGE_ORIGIN + path
        extra = {'User-Agent': 'Mozilla/5.0', 'Accept': '*/*',
                 'Origin': IMAGE_ORIGIN, 'Referer': IMAGE_ORIGIN + '/edit-image'}
        extra.update(headers or {})
        req = Request(url, data=data, headers=extra, method=method)
        try:
            with opener.open(req, timeout=timeout) as response:
                return response.status, response.read(), response.headers.get('Content-Type', '')
        except HTTPError as error:
            payload = error.read()
            try:
                message = json.loads(payload.decode('utf-8', 'replace')).get('error')
            except ValueError:
                message = None
            raise RuntimeError(message or 'Dịch vụ sửa ảnh trả lỗi.') from error
        except (URLError, TimeoutError, OSError) as error:
            raise RuntimeError('Không kết nối được dịch vụ sửa ảnh.') from error

    def multipart(prompt, filename, payload, mime):
        boundary = '----MuseEdit' + uuid.uuid4().hex
        line = f'--{boundary}'.encode()
        parts = [line,
                 b'Content-Disposition: form-data; name="type"', b'', JOB_TYPE.encode(), line,
                 b'Content-Disposition: form-data; name="prompt"', b'', prompt.encode('utf-8'), line,
                 ('Content-Disposition: form-data; name="image1"; filename="%s"' % filename).encode('utf-8'),
                 f'Content-Type: {mime}'.encode(), b'', payload,
                 f'--{boundary}--'.encode(), b'']
        body = b'\r\n'.join(parts)
        return body, f'multipart/form-data; boundary={boundary}'

    def remote_jobs():
        _, payload, _ = http('GET', f'/jobs?type={JOB_TYPE}')
        try:
            rows = json.loads(payload.decode('utf-8', 'replace'))
        except ValueError as exc:
            raise RuntimeError('Không đọc được trạng thái dịch vụ sửa ảnh.') from exc
        if not isinstance(rows, list):
            raise RuntimeError('Không đọc được trạng thái dịch vụ sửa ảnh.')
        return rows

    def run_queue():
        nonlocal worker_active
        while True:
            with state_lock:
                if not pending:
                    worker_active = False
                    return
                job_id = pending.popleft()
            worker(job_id)

    def worker(job_id):
        with state_lock:
            job = jobs_store[job_id]
        try:
            source = edit_dir / job_id / 'source.png'
            extension = Path(job['source_name']).suffix
            body, content_type = multipart(job['prompt'], job['source_name'], source.read_bytes(),
                                           mimetypes.types_map.get(extension, 'image/png'))
            http('GET', '/edit-image', timeout=30)
            deadline = time.monotonic() + POLL_SECONDS
            while time.monotonic() < deadline:
                # A previous timed-out request may still be running remotely.
                if not any(row.get('status') in ACTIVE_REMOTE for row in remote_jobs() if isinstance(row, dict)):
                    try:
                        _, response, _ = http('POST', '/jobs', data=body,
                                              headers={'Content-Type': content_type}, timeout=180)
                    except RuntimeError as exc:
                        # Retry only an explicit refusal, never an ambiguous POST failure.
                        if str(exc) != 'active_job_exists':
                            raise
                    else:
                        result = json.loads(response.decode('utf-8', 'replace'))
                        remote = result.get('jobUid') if isinstance(result, dict) else None
                        if not isinstance(remote, str) or not re.fullmatch(r'[a-f0-9-]{16,64}', remote):
                            raise RuntimeError('Dịch vụ sửa ảnh không trả mã tác vụ hợp lệ; không tự gửi lại.')
                        with state_lock:
                            job.update(remote_id=remote, status='running', message='Dịch vụ đang sửa ảnh…')
                            save_job(job)
                        break
                time.sleep(POLL_INTERVAL)
            else:
                raise RuntimeError('Hết thời gian chờ lượt sửa ảnh. Chưa gửi ảnh tới dịch vụ.')
            deadline = time.monotonic() + POLL_SECONDS
            while time.monotonic() < deadline:
                rows = remote_jobs()
                match = next((row for row in rows if isinstance(row, dict) and row.get('jobUid') == remote), None)
                if match is None:
                    time.sleep(POLL_INTERVAL)
                    continue
                status = match.get('status')
                if status == 'COMPLETED' and match.get('outputUrl'):
                    download(job_id, job, str(match['outputUrl']))
                    return
                if status not in ACTIVE_REMOTE:
                    raise RuntimeError(match.get('error') or f'Dịch vụ sửa ảnh dừng ở trạng thái {status}.')
                with state_lock:
                    if job.get('status') != 'running':
                        job.update(status='running', message='Dịch vụ đang sửa ảnh…')
                time.sleep(POLL_INTERVAL)
            raise RuntimeError('Hết thời gian chờ dịch vụ sửa ảnh; không tự gửi lại.')
        except Exception as exc:
            logger.exception('Cannot edit image: %s', job_id)
            with state_lock:
                job.update(status='error',
                           message=str(exc) if isinstance(exc, RuntimeError) else 'Không sửa được ảnh.')
                try:
                    save_job(job)
                except OSError:
                    logger.exception('Cannot save failed image edit metadata: %s', job_id)
                    job['message'] += ' Không lưu được trạng thái lịch sử.'

    def download(job_id, job, output_url):
        from PIL import Image
        import io
        url = output_url if output_url.startswith('http') else IMAGE_ORIGIN + (
            '' if output_url.startswith('/') else '/') + output_url
        status, payload, _ = http('GET', url, timeout=180)
        if status not in (200, 206) or not payload:
            raise RuntimeError('Không tải được ảnh kết quả.')
        if len(payload) > MAX_UPLOAD_BYTES:
            raise RuntimeError('Ảnh kết quả vượt giới hạn 20 MiB.')
        with Image.open(io.BytesIO(payload)) as image:
            if image.format not in EXTENSIONS or image.width * image.height > MAX_PIXELS:
                raise RuntimeError('Ảnh kết quả không phải PNG/JPEG/WebP hợp lệ.')
            image.load()
            normalized = image.convert('RGB')
            buffer = io.BytesIO()
            normalized.save(buffer, 'PNG')
            data = buffer.getvalue()
        folder = edit_dir / job_id
        target, temporary = folder / 'result.png', folder / 'result.png.tmp'
        if edit_dir.is_symlink() or folder.is_symlink() or target.exists() or target.is_symlink():
            raise OSError('Invalid image edit path')
        stream = temporary.open('xb')
        try:
            with stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        except OSError:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                logger.exception('Cannot remove temporary image: %s', job_id)
            raise
        with state_lock:
            job.update(status='done', message='Đã sửa ảnh.',
                       result=f'/api/image-edits/{job_id}/result')
            try:
                save_job(job)
            except OSError:
                logger.exception('Cannot save completed image edit metadata: %s', job_id)
                job['message'] = 'Đã lưu ảnh, nhưng không lưu được trạng thái lịch sử.'

    def public_job(job):
        fields = ('id', 'status', 'prompt', 'message', 'created_at', 'source_name')
        data = {key: job[key] for key in fields if key in job}
        for key in ('result', 'source'):
            if job.get(key):
                data[key] = job[key]
        return data

    def validate_upload(upload):
        from PIL import Image, UnidentifiedImageError
        import io
        payload = upload.read(MAX_UPLOAD_BYTES + 1)
        if not payload:
            abort(400, description='Ảnh nguồn rỗng.')
        if len(payload) > MAX_UPLOAD_BYTES:
            abort(400, description='Ảnh nguồn vượt giới hạn 20 MiB.')
        try:
            with Image.open(io.BytesIO(payload)) as image:
                extension = EXTENSIONS.get(image.format)
                if not extension or image.width * image.height > MAX_PIXELS:
                    abort(400, description='Ảnh phải là PNG, JPEG hoặc WebP, tối đa 36 megapixel.')
                image.verify()
        except (UnidentifiedImageError, OSError, SyntaxError):
            abort(400, description='Không đọc được ảnh nguồn.')
        name = Path((upload.filename or 'source').replace('\\', '/')).name
        safe = re.sub(r'[^A-Za-z0-9._-]+', '_', name).strip('._-')[:60] or 'source'
        # Drop any existing image suffix; the caller appends the one PIL actually detected,
        # otherwise the remote receives names like "photo.png.png".
        stem = re.sub(r'\.(png|jpe?g|webp)$', '', safe, flags=re.I) or 'source'
        return payload, stem, extension

    @blueprint.get('/api/image-edits')
    def list_jobs():
        require_access()
        with state_lock:
            visible = [job for job in jobs_store.values() if job.get('owner_id') == g.user['id']]
            visible.sort(key=lambda job: job.get('created_at') or 0, reverse=True)
            return jsonify(jobs=[public_job(job) for job in visible[:50]])

    @blueprint.post('/api/image-edits')
    def create_job():
        nonlocal worker_active
        require_access()
        prompt = (request.form.get('prompt') or '').strip()
        if not prompt or len(prompt) > MAX_PROMPT:
            abort(400, description=f'Nhập yêu cầu sửa ảnh, tối đa {MAX_PROMPT} ký tự.')
        uploads = [f for f in request.files.getlist('image') if f and f.filename]
        if len(uploads) != 1:
            abort(400, description='Chọn đúng một ảnh nguồn.')
        payload, safe_name, extension = validate_upload(uploads[0])

        job_id = uuid.uuid4().hex
        folder = edit_dir / job_id
        folder.mkdir(parents=True, exist_ok=False)
        source = folder / 'source.png'
        try:
            source.write_bytes(payload)
        except OSError:
            logger.exception('Cannot store source image: %s', job_id)
            abort(500, description='Không lưu được ảnh nguồn.')

        job = {'id': job_id, 'owner_id': g.user['id'], 'status': 'queued', 'prompt': prompt,
               'source_name': safe_name + extension, 'message': 'Đang chờ lượt sửa ảnh; mỗi lần xử lý một ảnh.',
               'created_at': time.time(), 'source': f'/api/image-edits/{job_id}/source'}
        with state_lock:
            if sum(item.get('status') in ('queued', 'running') for item in jobs_store.values()) >= MAX_PENDING:
                source.unlink()
                folder.rmdir()
                abort(429, description='Hàng chờ sửa ảnh đã đầy; chờ các ảnh trước hoàn tất.')
            try:
                save_job(job)
            except OSError:
                logger.exception('Cannot save image edit metadata: %s', job_id)
                abort(500, description='Không lưu được lịch sử. Chưa gửi ảnh tới dịch vụ.')
            jobs_store[job_id] = job
            pending.append(job_id)
            if not worker_active:
                worker_active = True
                threading.Thread(target=run_queue, daemon=True).start()
            response = public_job(job)
        return jsonify(response), 202

    def owned(edit_id):
        if not re.fullmatch(r'[a-f0-9]{32}', edit_id):
            abort(404)
        job = jobs_store.get(edit_id)
        if not job or job.get('owner_id') != g.user['id']:
            abort(404, description='Không tìm thấy tác vụ sửa ảnh.')
        return job

    @blueprint.post('/api/image-edits/<edit_id>/delete')
    def delete_edit(edit_id):
        require_access()
        with state_lock:
            job = owned(edit_id)
            if job.get('status') not in ('done', 'error') or job.get('deleting'):
                abort(409, description='Không thể xóa tác vụ đang chạy hoặc đang xóa.')
            job['deleting'] = True
        try:
            if edit_dir.is_symlink():
                abort(409, description='Đường dẫn không hợp lệ.')
            base = edit_dir.resolve()
            folder = base / edit_id
            if folder.resolve().parent != base or folder.is_symlink():
                abort(409, description='Đường dẫn không hợp lệ.')
            allowed = ('result.png', 'result.png.tmp', 'source.png', 'meta.json')
            if folder.exists():
                if any(path.name not in allowed or path.is_symlink() or not path.is_file()
                       for path in folder.iterdir()):
                    abort(409, description='Thư mục chứa tệp không hợp lệ.')
                for name in allowed:
                    (folder / name).unlink(missing_ok=True)
                folder.rmdir()
            with state_lock:
                jobs_store.pop(edit_id, None)
        except OSError:
            # Log it: a silent 500 here is very hard to diagnose from the outside.
            logger.exception('Cannot delete image edit files: %s', edit_id)
            abort(500, description='Không xóa được tệp; hãy thử lại.')
        finally:
            with state_lock:
                job.pop('deleting', None)
        return jsonify(status='deleted', id=edit_id)

    def serve(edit_id, name, download_name):
        require_access()
        with state_lock:
            owned(edit_id)
        folder = edit_dir / edit_id
        path = folder / name
        if (edit_dir.is_symlink() or folder.is_symlink() or path.is_symlink()
                or not path.is_file() or path.resolve().parent != folder.resolve()):
            abort(404, description='File ảnh không còn tồn tại.')
        return send_file(path, mimetype='image/png', conditional=True,
                         as_attachment=request.args.get('download') == '1',
                         download_name=download_name)

    @blueprint.get('/api/image-edits/<edit_id>/result')
    def result_file(edit_id):
        return serve(edit_id, 'result.png', f'edit-{edit_id[:6]}.png')

    @blueprint.get('/api/image-edits/<edit_id>/source')
    def source_file(edit_id):
        return serve(edit_id, 'source.png', f'source-{edit_id[:6]}.png')

    return blueprint
