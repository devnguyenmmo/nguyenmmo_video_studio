"""Proxy text-to-speech from audio.aidancing.net without exposing cookies to the browser."""
import json
import logging
import os
import re
import threading
import time
import uuid
from html.parser import HTMLParser
from io import BytesIO
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import HTTPCookieProcessor, Request, build_opener

from flask import Blueprint, abort, g, jsonify, request, send_file

AUDIO_ORIGIN = 'https://audio.aidancing.net'
MAX_TEXT = 2000
POLL_SECONDS = 90


def parse_voice_demo(text):
    voices = []
    for line in text.splitlines():
        line = line.strip()
        if '|' not in line:
            continue
        name, preview = line.split('|', 1)
        name, preview = name.strip(), preview.strip()
        if not name or not re.match(r'https?://', preview):
            continue
        voices.append({'index': len(voices), 'name': name, 'preview': preview, 'source': preview})
    return voices


class VoiceParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.voices = []
        self._index = None
        self._name = None
        self._capture = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'input' and attrs.get('name') == 'voiceDemo' and re.fullmatch(r'\d{1,4}', attrs.get('value', '')):
            self._index = int(attrs['value'])
        elif tag == 'span' and 'voice-name' in attrs.get('class', '').split() and self._index is not None:
            self._capture = True
            self._name = ''
        elif tag == 'button' and self._index is not None and attrs.get('data-url'):
            preview = urljoin(AUDIO_ORIGIN + '/', attrs['data-url'])
            name = (self._name or f'Giọng {self._index}').strip()
            self.voices.append({'index': self._index, 'name': name, 'preview': preview, 'source': preview})
            self._index = None
            self._name = None

    def handle_data(self, data):
        if self._capture:
            self._name = (self._name or '') + data

    def handle_endtag(self, tag):
        if tag == 'span' and self._capture:
            self._capture = False


def create_audio_blueprint(output_dir, state_lock, jobs_store, atomic_json):
    blueprint = Blueprint('audio_tts', __name__)
    jar = CookieJar()
    opener = build_opener(HTTPCookieProcessor(jar))
    voices_cache = {'at': 0, 'voices': []}
    worker_slots = threading.BoundedSemaphore(4)
    audio_dir = Path(output_dir) / 'audio'
    logger = logging.getLogger(__name__)

    def save_job(job):
        if audio_dir.is_symlink() or (audio_dir / job['id']).is_symlink():
            raise OSError('Invalid audio directory')
        atomic_json(audio_dir / job['id'] / 'meta.json', job)

    def restore_jobs():
        if audio_dir.is_symlink():
            raise OSError('Invalid audio directory')
        if not audio_dir.exists():
            return
        for folder in audio_dir.iterdir():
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
                        or not isinstance(job.get('text'), str) or len(job['text']) > MAX_TEXT
                        or type(job.get('created_at')) not in (int, float)
                        or not 0 <= job['created_at'] <= 1e12
                        or not isinstance(job.get('message', ''), str)
                        or not isinstance(job.get('voice_name', ''), str)
                        or type(job.get('voice_index')) is not int
                        or (job.get('audio') is not None and not isinstance(job['audio'], str))
                        or (job.get('path') is not None and not isinstance(job['path'], str))):
                    raise ValueError('Invalid audio metadata')
                job.pop('deleting', None)
                path = folder / 'voice.wav'
                exists = not path.is_symlink() and path.is_file() and path.stat().st_size > 0
                if job['status'] in ('queued', 'running'):
                    job.update(status='done' if exists else 'error',
                               message='Đã tạo audio.' if exists else 'Tác vụ audio bị gián đoạn khi server dừng.')
                elif job['status'] == 'done' and not exists:
                    job.update(status='error', message='File audio không còn tồn tại.')
                if job['status'] == 'done' and exists:
                    job.update(audio=f'/api/audio/jobs/{folder.name}/file', path=str(path.resolve()))
                else:
                    job.pop('audio', None)
                    job.pop('path', None)
                jobs_store[folder.name] = job
            except (OSError, ValueError, TypeError):
                logger.exception('Cannot restore audio metadata: %s', meta)

    restore_jobs()

    def http(method, path, *, data=None, headers=None, timeout=30, fail=True):
        url = path if path.startswith('http') else AUDIO_ORIGIN + path
        extra = {'User-Agent': 'Mozilla/5.0', 'Accept': '*/*', 'Origin': AUDIO_ORIGIN, 'Referer': AUDIO_ORIGIN + '/'}
        extra.update(headers or {})
        body = None if data is None else (data if isinstance(data, (bytes, bytearray)) else json.dumps(data).encode())
        if body is not None and not isinstance(data, (bytes, bytearray)):
            extra.setdefault('Content-Type', 'application/json')
        req = Request(url, data=body, headers=extra, method=method)
        try:
            with opener.open(req, timeout=timeout) as response:
                payload = response.read(64 * 1024 * 1024 + 1)
                if len(payload) > 64 * 1024 * 1024:
                    raise RuntimeError('Dữ liệu audio vượt giới hạn 64 MiB.')
                ctype = response.headers.get('Content-Type', '')
                return response.status, payload, ctype
        except HTTPError as error:
            payload = error.read()
            try:
                message = json.loads(payload.decode('utf-8', 'replace')).get('error')
            except ValueError:
                message = None
            if not fail:
                raise RuntimeError(message or 'Dịch vụ audio trả lỗi.')
            abort(error.code if error.code in (400, 409, 429) else 502,
                  description=message or 'Dịch vụ audio trả lỗi.')
        except (URLError, TimeoutError, OSError) as error:
            if not fail:
                raise RuntimeError('Không kết nối được dịch vụ audio.') from error
            abort(502, description='Không kết nối được dịch vụ audio.')

    def load_voices(force=False):
        now = time.time()
        if not force and voices_cache['voices'] and now - voices_cache['at'] < 3600:
            return voices_cache['voices']
        http('GET', '/')
        voices = []
        try:
            status, payload, _ = http('GET', '/voice-demo/vi.txt', fail=False)
            if status == 200:
                voices = parse_voice_demo(payload.decode('utf-8', 'replace'))
        except RuntimeError:
            voices = []
        if not voices:
            status, payload, _ = http('GET', '/')
            if status != 200:
                abort(502, description='Không tải được danh sách giọng.')
            parser = VoiceParser()
            parser.feed(payload.decode('utf-8', 'replace'))
            seen = set()
            for voice in parser.voices:
                if voice['index'] in seen:
                    continue
                seen.add(voice['index'])
                voices.append(voice)
        if not voices:
            abort(502, description='Trang audio không trả danh sách giọng.')
        for voice in voices:
            source = voice.get('source') or voice['preview']
            voice['source'] = source
            voice['preview'] = f"/api/audio/voices/{voice['index']}/preview"
        voices_cache.update(at=now, voices=voices)
        return voices

    @blueprint.get('/api/audio/voices/<int:index>/preview')
    def voice_preview(index):
        voice = next((item for item in load_voices() if item['index'] == index), None)
        if not voice:
            abort(404, description='Không tìm thấy giọng.')
        status, payload, ctype = http('GET', voice['source'])
        if status not in (200, 206) or not payload:
            abort(502, description='Không tải được mẫu giọng.')
        return send_file(BytesIO(payload), mimetype=ctype.split(';')[0] or 'audio/mpeg', conditional=False)

    def public_job(job):
        return {key: job[key] for key in ('id', 'status', 'text', 'voice_index', 'voice_name', 'message', 'created_at')
                if key in job} | ({'audio': job['audio']} if job.get('audio') else {})

    def worker(job_id):
        with state_lock:
            job = jobs_store[job_id]
            remote = job['remote_id']
        try:
            http('POST', f'/jobs/{remote}/start', data=b'', fail=False)
            deadline = time.monotonic() + POLL_SECONDS
            while time.monotonic() < deadline:
                _, payload, _ = http('GET', '/jobs', fail=False)
                rows = json.loads(payload.decode('utf-8'))
                match = next((row for row in rows if row.get('jobUid') == remote), None)
                if not match:
                    time.sleep(1)
                    continue
                status = match.get('status')
                if status == 'COMPLETED' and match.get('outputUrl'):
                    file_status, audio, ctype = http('GET', match['outputUrl'], fail=False)
                    if file_status not in (200, 206) or not audio:
                        raise RuntimeError('Không tải được file audio.')
                    folder = audio_dir / job_id
                    path = folder / 'voice.wav'
                    temporary = folder / 'voice.wav.tmp'
                    if (audio_dir.is_symlink() or folder.is_symlink() or path.exists() or path.is_symlink()):
                        raise OSError('Invalid audio path')
                    stream = temporary.open('xb')
                    try:
                        with stream:
                            stream.write(audio)
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.replace(temporary, path)
                    except OSError:
                        try:
                            temporary.unlink(missing_ok=True)
                        except OSError:
                            logger.exception('Cannot remove temporary audio: %s', job_id)
                        raise
                    with state_lock:
                        job.update(status='done', message='Đã tạo audio.',
                                   audio=f'/api/audio/jobs/{job_id}/file', path=str(path.resolve()), mime=ctype.split(';')[0])
                        try:
                            save_job(job)
                        except OSError:
                            logger.exception('Cannot save completed audio metadata: %s', job_id)
                            job['message'] = 'Đã lưu file audio, nhưng không lưu được trạng thái lịch sử.'
                    return
                if status in ('FAILED', 'ERROR'):
                    raise RuntimeError(match.get('error') or 'Tạo audio thất bại.')
                with state_lock:
                    job.update(status='running', message='Đang tạo audio…')
                time.sleep(1)
            raise RuntimeError('Hết thời gian chờ audio.')
        except Exception as exc:
            logger.exception('Cannot create audio: %s', job_id)
            with state_lock:
                job.update(status='error', message=str(exc) if isinstance(exc, RuntimeError) else 'Không tạo được audio.')
                try:
                    save_job(job)
                except OSError:
                    logger.exception('Cannot save failed audio metadata: %s', job_id)
                    job['message'] += ' Không lưu được trạng thái lịch sử.'

        finally:
            worker_slots.release()

    @blueprint.get('/api/audio/voices')
    def voices():
        return jsonify(voices=[{'index': v['index'], 'name': v['name'], 'preview': v['preview']} for v in load_voices()])

    @blueprint.get('/api/audio/jobs')
    def list_jobs():
        with state_lock:
            visible = [job for job in jobs_store.values() if job.get('owner_id') == g.user['id'] or g.user['role'] == 'admin']
            visible.sort(key=lambda job: job.get('created_at') or 0, reverse=True)
            return jsonify(jobs=[public_job(job) for job in visible[:50]])

    @blueprint.post('/api/audio/jobs')
    def create_job():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            abort(400, description='Dữ liệu audio không hợp lệ.')
        if not worker_slots.acquire(blocking=False):
            abort(429, description='Tối đa 4 tác vụ audio đồng thời. Chờ tác vụ trước hoàn tất.')
        try:
            return submit_audio(data)
        except BaseException:
            worker_slots.release()
            raise

    def submit_audio(data):
        text = data.get('text', '')
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
            abort(400, description=f'Nhập văn bản 1–{MAX_TEXT} ký tự.')
        text = text.strip()
        try:
            index = int(data.get('voice_index'))
        except (TypeError, ValueError):
            abort(400, description='Chọn một giọng hợp lệ.')
        voice = next((item for item in load_voices() if item['index'] == index), None)
        if not voice:
            abort(400, description='Giọng đã chọn không còn trên API.')
        _, payload, _ = http('POST', '/jobs', data={'text': text, 'lang': 'vi', 'voiceIndex': str(index)})
        try:
            remote = json.loads(payload.decode('utf-8'))['jobUid']
        except (ValueError, KeyError, TypeError):
            abort(502, description='Dịch vụ audio không trả mã tác vụ.')
        if not isinstance(remote, str) or not re.fullmatch(r'[a-f0-9-]{16,64}', remote):
            abort(502, description='Mã tác vụ audio không hợp lệ.')
        job_id = uuid.uuid4().hex
        job = {'id': job_id, 'owner_id': g.user['id'], 'status': 'queued', 'text': text,
               'voice_index': index, 'voice_name': voice['name'], 'message': 'Đã gửi yêu cầu audio.',
               'created_at': time.time(), 'remote_id': remote}
        with state_lock:
            try:
                save_job(job)
            except OSError:
                logger.exception('Cannot save audio metadata: %s', job_id)
                abort(500, description='Không lưu được lịch sử audio; tác vụ từ xa có thể đã được tạo.')
            jobs_store[job_id] = job
        threading.Thread(target=worker, args=(job_id,), daemon=True).start()
        return jsonify(public_job(job)), 202

    @blueprint.post('/api/audio/jobs/<audio_id>/delete')
    def delete_audio(audio_id):
        if not re.fullmatch(r'[a-f0-9]{32}', audio_id):
            abort(404)
        with state_lock:
            job = jobs_store.get(audio_id)
            if not job or (job.get('owner_id') != g.user['id'] and g.user['role'] != 'admin'):
                abort(404, description='Không tìm thấy audio.')
            if job.get('status') not in ('done', 'error') or job.get('deleting'):
                abort(409, description='Không thể xóa audio đang tạo hoặc đang xóa.')
            job['deleting'] = True
        try:
            if audio_dir.is_symlink():
                abort(409, description='Đường dẫn audio không hợp lệ.')
            base = audio_dir.resolve()
            folder = base / audio_id
            if folder.resolve().parent != base:
                abort(409, description='Đường dẫn audio không hợp lệ.')
            if folder.is_symlink():
                abort(409, description='Đường dẫn audio không hợp lệ.')
            if folder.exists():
                files = list(folder.iterdir())
                if any(path.name not in ('voice.wav', 'meta.json', 'voice.wav.tmp') or path.is_symlink()
                       or not path.is_file() for path in files):
                    abort(409, description='Thư mục audio chứa tệp không hợp lệ.')
                for name in ('voice.wav', 'voice.wav.tmp', 'meta.json'):
                    (folder / name).unlink(missing_ok=True)
                folder.rmdir()
            with state_lock:
                del jobs_store[audio_id]
        except OSError:
            abort(500, description='Không thể xóa tệp audio; hãy thử lại.')
        finally:
            with state_lock:
                job.pop('deleting', None)
        return jsonify(status='deleted', id=audio_id)

    @blueprint.get('/api/audio/jobs/<audio_id>/file')
    def audio_file(audio_id):
        job_id = audio_id
        if not re.fullmatch(r'[a-f0-9]{32}', job_id):
            abort(404)
        with state_lock:
            job = jobs_store.get(job_id)
            if not job or (job.get('owner_id') != g.user['id'] and g.user['role'] != 'admin'):
                abort(404, description='Không tìm thấy audio.')
            path = Path(job.get('path', '')).resolve() if job.get('path') else Path()
        folder = audio_dir / job_id
        if (audio_dir.is_symlink() or folder.is_symlink() or (folder / 'voice.wav').is_symlink()
                or not path.is_file() or path != (folder / 'voice.wav').resolve()):
            abort(404, description='File audio không còn tồn tại.')
        return send_file(path, mimetype='audio/wav', conditional=True,
                         as_attachment=request.args.get('download') == '1', download_name=f'audio-{job_id[:6]}.wav')

    return blueprint
