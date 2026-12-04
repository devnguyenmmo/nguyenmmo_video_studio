"""Build all ordered combinations of workflow videos without changing the sources."""
from contextlib import nullcontext
import hashlib
import itertools
import json
import re
import logging
import math
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile

from flask import Blueprint, abort, g, jsonify, request, send_file

MAX_COMBINATIONS = 2000
MAX_ARCHIVE_BYTES = 10 * 1024 ** 3
ZIP_LIFETIME = 3600


def create_shuffle_blueprint(jobs, state_lock, auth, workflow_members, workflow_video_branches, output_dir, audio_jobs,
                             video_source=None):
    blueprint = Blueprint('workflow_shuffle', __name__)
    tasks = {}
    active = None

    def selected_keys(values):
        if values is None:
            return None
        if not isinstance(values, list) or len(values) > 2000:
            abort(400, description='Danh sách video chọn không hợp lệ.')
        keys = set()
        for value in values:
            if not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{32}:[0-9]{1,5}', value):
                abort(400, description='Lựa chọn video không hợp lệ.')
            if value in keys:
                abort(400, description='Danh sách video chọn không hợp lệ.')
            keys.add(value)
        return keys

    def snapshot(workflow_id, chosen=None):
        with state_lock:
            root, _, members = workflow_members(workflow_id)
            if not root or not root.get('workflow'):
                abort(409, description='Thiếu dữ liệu quy trình gốc; không xác định đủ các nhánh.')
            groups, source = workflow_video_branches(root)
            if source == 'unknown' or len(groups) < 2:
                abort(409, description='Cần ít nhất hai nhánh prompt xác định để xào video.')
            pending = root.get('status') in ('waiting_image', 'preparing', 'queued', 'running')
            planned = []
            for ids in groups:
                branch = []
                for job_id in ids:
                    job = members.get(job_id)
                    if not job:
                        continue
                    if (job.get('status') in ('waiting_image', 'preparing', 'queued', 'running')
                            or job.get('active_slot') or job.get('preparation_active')):
                        pending = True
                        continue
                    if job.get('status') not in ('done', 'error') or job.get('media_kind') == 'image':
                        continue
                    files, videos = list(job.get('files', [])), list(job.get('videos', []))
                    for index, raw in enumerate(files):
                        if index >= len(videos) or videos[index] != f'/api/jobs/{job_id}/videos/{index}':
                            continue
                        key = f'{job_id}:{index}'
                        if chosen is not None and key not in chosen:
                            continue
                        branch.append({'key': key, 'job_id': job_id, 'raw': raw,
                                       'remote': job.get('remote_videos', {}).get(raw)})
                planned.append(branch)
        base = Path(output_dir).resolve()
        result = []
        for branch in planned:
            items = []
            for item in branch:
                directory = (base / item['job_id']).resolve()
                if directory.parent != base:
                    abort(409, description='Đường dẫn video không hợp lệ.')
                path = Path(item['raw']).resolve()
                if path.parent != directory:
                    abort(409, description='Đường dẫn video không hợp lệ.')
                if item['remote'] and video_source:
                    remote = item['remote']
                    items.append({'key': item['key'], 'path': str(path), 'size': remote['size'],
                                  'mtime': remote['sha256'], 'remote': True})
                    continue
                if not path.is_file() or path.suffix.lower() not in ('.mp4', '.webm'):
                    abort(409, description='Tệp video không còn tồn tại hoặc không hợp lệ; tải lại danh sách.')
                try:
                    stat = path.stat()
                except OSError:
                    abort(409, description='Không đọc được video; tải lại danh sách.')
                items.append({'key': item['key'], 'path': str(path), 'size': stat.st_size, 'mtime': stat.st_mtime_ns})
            result.append(items)
        if chosen is not None:
            available = {item['key'] for branch in result for item in branch}
            if chosen - available:
                abort(409, description='Video đã chọn không còn trong quy trình; hãy tính lại.')
        identity = [[(item['key'], item['path'], item['size'], item['mtime']) for item in branch] for branch in result]
        token = hashlib.sha256(json.dumps([source, identity], ensure_ascii=True).encode()).hexdigest()
        counts = [len(branch) for branch in result]
        return {'groups': result, 'source': source, 'counts': counts,
                'total': math.prod(counts) if counts else 0, 'token': token, 'pending': pending}

    def selected_audio(values):
        if not isinstance(values, list) or len(values) > 50:
            abort(400, description='Chọn tối đa 50 file âm thanh.')
        if any(not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{32}', value) for value in values):
            abort(400, description='Lựa chọn âm thanh không hợp lệ.')
        if len(set(values)) != len(values):
            abort(400, description='Danh sách âm thanh bị trùng.')
        base = Path(output_dir) / 'audio'
        paths = []
        for audio_id in values:
            job = audio_jobs.get(audio_id)
            if not job or (job.get('owner_id') != g.user['id'] and g.user.get('role') != 'admin'):
                abort(404, description='Không tìm thấy âm thanh đã chọn.')
            if job.get('status') != 'done' or job.get('deleting'):
                abort(409, description='Âm thanh chưa sẵn sàng hoặc đang bị xóa.')
            folder = base / audio_id
            path = folder / 'voice.wav'
            if (base.is_symlink() or folder.is_symlink() or path.is_symlink()
                    or folder.resolve().parent != base.resolve() or not path.is_file()):
                abort(409, description='File âm thanh không còn tồn tại hoặc không hợp lệ.')
            paths.append(path)
        return paths

    def public_task(task):
        result = {key: task[key] for key in ('id', 'workflow_id', 'status', 'completed', 'total', 'message')}
        if task['status'] == 'done':
            base = f'/api/workflows/{task["workflow_id"]}/shuffle/{task["id"]}/videos'
            result['videos'] = [{'index': index, 'name': f'video-{index + 1:03d}.mp4', 'url': f'{base}/{index}'}
                                for index in range(task['total'])]
        return result

    def lookup(workflow_id, task_id):
        if not isinstance(task_id, str) or len(task_id) != 32:
            abort(404, description='Không tìm thấy lượt xào; có thể server đã khởi động lại.')
        task = tasks.get(task_id)
        if not task or task['workflow_id'] != workflow_id or task['owner'] != g.user['id']:
            abort(404, description='Không tìm thấy lượt xào; có thể server đã khởi động lại.')
        return task

    def check_cancel(task):
        if task['cancel'].is_set():
            raise InterruptedError('Đã hủy xào video.')

    def run_command(task, args, timeout=1800, capture=False):
        check_cancel(task)
        with tempfile.TemporaryFile() as stderr, tempfile.TemporaryFile() as stdout:
            proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=stdout if capture else subprocess.DEVNULL,
                                    stderr=stderr, shell=False)
            try:
                end = time.monotonic() + timeout
                while proc.poll() is None:
                    if task['cancel'].wait(.2):
                        raise InterruptedError('Đã hủy xào video.')
                    if time.monotonic() >= end:
                        raise TimeoutError('FFmpeg xử lý quá thời gian cho phép.')
                if proc.returncode:
                    raise RuntimeError('Không đọc hoặc xử lý được video bằng FFmpeg.')
                stdout.seek(0)
                return stdout.read() if capture else b''
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def probe(task, ffprobe, path):
        output = run_command(task, [ffprobe, '-v', 'error', '-protocol_whitelist', 'file',
                                   '-show_entries', 'format=duration:stream=codec_type,width,height',
                                   '-of', 'json', str(path)], timeout=30, capture=True)
        try:
            info = json.loads(output)
            duration = float(info['format']['duration'])
            video = next(stream for stream in info['streams'] if stream['codec_type'] == 'video')
            width, height = int(video['width']), int(video['height'])
            if not math.isfinite(duration) or duration <= 0 or min(width, height) <= 0:
                raise ValueError()
            return duration, width, height, any(stream['codec_type'] == 'audio' for stream in info['streams'])
        except (KeyError, ValueError, TypeError, StopIteration, json.JSONDecodeError):
            raise RuntimeError('Không đọc được thông số video nguồn.')

    def ensure_space(folder, needed):
        if shutil.disk_usage(folder).free < needed:
            raise RuntimeError('Không đủ dung lượng trống để xào video.')

    def worker(task, snapshot_data, ffmpeg, ffprobe):
        nonlocal active
        folder = Path(task['folder'].name)
        try:
            copied = []
            for branch in snapshot_data['groups']:
                copied_branch = []
                for item in branch:
                    check_cancel(task)
                    ensure_space(folder, item['size'] * 2 + 16 * 1024 ** 2)
                    job_id, index = item['key'].split(':')
                    source_context = (video_source(job_id, int(index)) if item.get('remote')
                                      else nullcontext(Path(item['path'])))
                    with source_context as source:
                        target = folder / f'source-{len(copied) + len(copied_branch)}{source.suffix.lower()}'
                        digest = hashlib.sha256()
                        with source.open('rb') as incoming, target.open('wb') as outgoing:
                            for chunk in iter(lambda: incoming.read(1024 * 1024), b''):
                                check_cancel(task)
                                digest.update(chunk)
                                outgoing.write(chunk)
                            stat = os.fstat(incoming.fileno())
                        current = source.stat()
                        content_key = digest.hexdigest()
                        if (stat.st_size != item['size'] or current.st_size != item['size']
                                or (content_key != item['mtime'] if item.get('remote') else
                                    stat.st_mtime_ns != item['mtime'] or current.st_mtime_ns != item['mtime'])):
                            raise RuntimeError('Video nguồn đã thay đổi; hãy thử lại.')
                    if any(existing[1] == content_key for existing in copied_branch):
                        raise RuntimeError('Hai video trong cùng nhánh có nội dung trùng nhau; không thể tạo tổ hợp duy nhất.')
                    copied_branch.append((target, content_key))
                copied.extend(path for path, _ in copied_branch)
            with state_lock:
                task['copying'] = False
            probes = [probe(task, ffprobe, path) for path in copied]
            _, width, height, _ = probes[0]
            # ponytail: normalized dimensions cap encoding memory; raise after measuring larger jobs.
            scale = min(1, 1920 / max(width, height))
            width, height = max(2, int(width * scale) // 2 * 2), max(2, int(height * scale) // 2 * 2)
            normalized = []
            for index, (path, (duration, _, _, has_audio)) in enumerate(zip(copied, probes)):
                check_cancel(task)
                task['message'] = f'Đang chuẩn hóa video {index + 1}/{len(copied)}.'
                ensure_space(folder, max(path.stat().st_size * 2, 16 * 1024 ** 2))
                target = folder / f'normalized-{index:03d}.mp4'
                args = [ffmpeg, '-nostdin', '-v', 'error', '-protocol_whitelist', 'file,pipe', '-i', str(path)]
                if task['audio_count']:
                    args += ['-map', '0:v:0', '-an']
                else:
                    if not has_audio:
                        args += ['-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo']
                    args += ['-map', '0:v:0', '-map', '0:a:0' if has_audio else '1:a:0',
                             '-af', 'aresample=48000,apad', '-c:a', 'aac', '-ar', '48000', '-ac', '2']
                args += ['-vf', f'scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2,'
                                f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30',
                         '-t', f'{duration:.6f}', '-c:v', 'libx264', '-preset', 'veryfast',
                         '-pix_fmt', 'yuv420p', '-movflags', '+faststart', '-y', str(target)]
                run_command(task, args)
                normalized.append(target)
                path.unlink()
            index_groups = []
            offset = 0
            for branch in snapshot_data['groups']:
                index_groups.append(list(range(offset, offset + len(branch))))
                offset += len(branch)
            audio_count = min(task['audio_count'], task['total'])
            max_duration = sum(max(probes[index][0] for index in group) for group in index_groups)
            for index in range(audio_count):
                task['message'] = f'Đang chuẩn bị âm thanh {index + 1}/{audio_count}.'
                ensure_space(folder, int(max_duration * 64000) + 16 * 1024 ** 2)
                run_command(task, [ffmpeg, '-nostdin', '-v', 'error', '-protocol_whitelist', 'file,pipe',
                                   '-i', str(folder / f'audio-{index:03d}.wav'), '-map', '0:a:0', '-vn',
                                   '-af', 'apad', '-t', f'{max_duration:.6f}', '-c:a', 'aac', '-ar', '48000',
                                   '-ac', '2', '-y', str(folder / f'audio-{index:03d}.m4a')])
            archive_path = folder / 'videos.zip'
            with zipfile.ZipFile(archive_path, 'w', compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
                combinations = list(itertools.product(*index_groups))
                secrets.SystemRandom().shuffle(combinations)
                for number, combination in enumerate(combinations, 1):
                    check_cancel(task)
                    estimated = sum(normalized[index].stat().st_size for index in combination)
                    if archive_path.stat().st_size + estimated > MAX_ARCHIVE_BYTES:
                        raise RuntimeError('ZIP vượt giới hạn 10 GiB; không tạo ZIP thiếu.')
                    ensure_space(folder, estimated * 2 + 16 * 1024 ** 2)
                    manifest = folder / 'concat.txt'
                    manifest.write_text(''.join(f"file '{normalized[index].name}'\n" for index in combination), encoding='utf-8')
                    merged = folder / f'video-{number:03d}.mp4'
                    task['message'] = f'Đang ghép video {number}/{task["total"]}.'
                    args = [ffmpeg, '-nostdin', '-v', 'error', '-f', 'concat', '-safe', '0',
                            '-protocol_whitelist', 'file,pipe', '-i', str(manifest)]
                    if task['audio_count']:
                        audio = folder / f'audio-{(number - 1) % audio_count:03d}.m4a'
                        duration = sum(probes[index][0] for index in combination)
                        args += ['-protocol_whitelist', 'file,pipe', '-i', str(audio),
                                 '-map', '0:v:0', '-map', '1:a:0', '-c', 'copy', '-t', f'{duration:.6f}']
                    else:
                        args += ['-c', 'copy']
                    args += ['-movflags', '+faststart', '-y', str(merged)]
                    run_command(task, args)
                    if archive_path.stat().st_size + merged.stat().st_size > MAX_ARCHIVE_BYTES:
                        raise RuntimeError('ZIP vượt giới hạn 10 GiB; không tạo ZIP thiếu.')
                    archive.write(merged, merged.name)
                    with state_lock:
                        task['completed'] = number
            check_cancel(task)
            for path in normalized:
                path.unlink()
            (folder / 'concat.txt').unlink()
            for index in range(task['audio_count']):
                (folder / f'audio-{index:03d}.wav').unlink()
            for index in range(audio_count):
                (folder / f'audio-{index:03d}.m4a').unlink()
            with state_lock:
                check_cancel(task)
                task.update(status='done', message='Đã xào xong; có thể xem và tải video trong một giờ.',
                            archive=str(archive_path), expires=time.time() + ZIP_LIFETIME)
                active = None
                timer = threading.Timer(ZIP_LIFETIME, expire, args=(task['id'],))
                timer.daemon = True
                task['timer'] = timer
                timer.start()
            return
        except InterruptedError:
            status, message = 'cancelled', 'Đã hủy xào video.'
        except (OSError, RuntimeError, TimeoutError, subprocess.SubprocessError) as exc:
            status, message = 'error', str(exc) if isinstance(exc, (RuntimeError, TimeoutError)) else 'Không đọc/ghi được tệp xào video.'
        except Exception:
            status, message = 'error', 'Không xử lý được video; xem terminal.'
            logging.exception('Workflow shuffle failed')
        try:
            task['folder'].cleanup()
        except OSError:
            logging.exception('Cannot remove workflow shuffle files')
        finally:
            with state_lock:
                task.update(status=status, message=message, expires=time.time() + ZIP_LIFETIME)
                active = None
                timer = threading.Timer(ZIP_LIFETIME, expire, args=(task['id'],))
                timer.daemon = True
                task['timer'] = timer
                timer.start()

    def expire(task_id):
        with state_lock:
            task = tasks.get(task_id)
            if not task:
                return
            if task.get('downloads', 0):
                task['expire_after_download'] = True
                return
            try:
                task['folder'].cleanup()
            except OSError:
                logging.exception('Cannot remove workflow shuffle files')
                timer = threading.Timer(60, expire, args=(task_id,))
                timer.daemon = True
                timer.start()
            else:
                tasks.pop(task_id, None)

    @blueprint.get('/api/workflows/<workflow_id>/shuffle')
    def preview(workflow_id):
        chosen = selected_keys(request.args.getlist('video') or None)
        data = snapshot(workflow_id, chosen)
        return jsonify(counts=data['counts'], total=data['total'], token=data['token'],
                       source=data['source'], pending=data['pending'], limit=MAX_COMBINATIONS,
                       selected=bool(chosen))

    @blueprint.get('/api/workflows/<workflow_id>/shuffle/current')
    def current(workflow_id):
        auth.authorize_job(workflow_id)
        with state_lock:
            task = next((task for task in reversed(list(tasks.values()))
                         if task['workflow_id'] == workflow_id and task['owner'] == g.user['id']
                         and (task['status'] == 'running' or task.get('expires', 0) > time.time())), None)
            return jsonify(task=public_task(task) if task else None)

    @blueprint.post('/api/workflows/<workflow_id>/shuffle')
    def start(workflow_id):
        nonlocal active
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or not isinstance(payload.get('token'), str):
            abort(400, description='Thiếu thông tin tổ hợp; hãy tính lại.')
        ffmpeg, ffprobe = shutil.which('ffmpeg'), shutil.which('ffprobe')
        if not ffmpeg or not ffprobe:
            abort(409, description='Thiếu FFmpeg hoặc FFprobe trên máy.')
        videos = payload.get('videos')
        chosen = selected_keys(videos)
        if chosen is not None and not chosen:
            chosen = None
        with state_lock:
            data = snapshot(workflow_id, chosen)
            if data['token'] != payload['token']:
                abort(409, description='Video nguồn đã thay đổi; hãy tính lại tổ hợp.')
            if data['source'] == 'inferred' and payload.get('confirm_inferred') is not True:
                abort(409, description='Cần xác nhận nhánh suy luận có thể bị gộp.')
            if not data['total']:
                abort(409, description='Mỗi nhánh cần ít nhất một video sẵn sàng.')
            if data['total'] > MAX_COMBINATIONS:
                abort(409, description=f'Tổng {data["total"]} tổ hợp vượt giới hạn {MAX_COMBINATIONS}; không tạo một phần.')
            if active is not None:
                abort(409, description='Đang có lượt xào khác; hãy chờ hoặc hủy lượt đó.')
            audio_paths = selected_audio(payload.get('audio_ids', []))
            folder = tempfile.TemporaryDirectory(prefix='muse-shuffle-')
            audio_streams = []
            try:
                for path in audio_paths:
                    audio_streams.append(path.open('rb'))
            except OSError:
                for stream in audio_streams:
                    stream.close()
                folder.cleanup()
                abort(409, description='Không mở được âm thanh; hãy chọn lại file.')
            task_id = os.urandom(16).hex()
            task = {'id': task_id, 'workflow_id': workflow_id, 'owner': g.user['id'],
                    'status': 'running', 'completed': 0, 'total': data['total'],
                    'message': 'Đang sao chép video nguồn.', 'cancel': threading.Event(), 'folder': folder,
                    'audio_count': len(audio_paths),
                    'source_ids': {item['key'].split(':')[0] for branch in data['groups'] for item in branch}}
            tasks[task_id] = task
            active = task_id
        try:
            for index, stream in enumerate(audio_streams):
                ensure_space(folder.name, os.fstat(stream.fileno()).st_size + 16 * 1024 ** 2)
                with (Path(folder.name) / f'audio-{index:03d}.wav').open('wb') as target:
                    shutil.copyfileobj(stream, target, 1024 * 1024)
            thread = threading.Thread(target=worker, args=(task, data, ffmpeg, ffprobe), daemon=True)
            thread.start()
        except Exception:
            with state_lock:
                tasks.pop(task_id, None)
                active = None
            folder.cleanup()
            abort(409, description='Không chuẩn bị được lượt xào; kiểm tra file và dung lượng trống.')
        finally:
            for stream in audio_streams:
                stream.close()
        with state_lock:
            return jsonify(public_task(task)), 202

    @blueprint.get('/api/workflows/<workflow_id>/shuffle/<task_id>')
    def status(workflow_id, task_id):
        auth.authorize_job(workflow_id)
        with state_lock:
            return jsonify(public_task(lookup(workflow_id, task_id)))

    @blueprint.post('/api/workflows/<workflow_id>/shuffle/<task_id>/cancel')
    def cancel(workflow_id, task_id):
        auth.authorize_job(workflow_id)
        with state_lock:
            task = lookup(workflow_id, task_id)
            if task['status'] != 'running':
                abort(409, description='Lượt xào đã dừng.')
            task['cancel'].set()
            task['message'] = 'Đang hủy xào video.'
            return jsonify(public_task(task))

    @blueprint.get('/api/workflows/<workflow_id>/shuffle/<task_id>/download')
    @blueprint.get('/api/workflows/<workflow_id>/shuffle/<task_id>/videos/<int:video_index>')
    def download(workflow_id, task_id, video_index=None):
        auth.authorize_job(workflow_id)
        selected = request.args.getlist('video') if video_index is None else []
        if len(selected) > 100 or any(not re.fullmatch(r'[0-9]{1,4}', value) for value in selected):
            abort(400, description='Chọn từ 1 đến 100 video, không trùng nhau.')
        indices = [int(value) for value in selected]
        if len(set(indices)) != len(indices):
            abort(400, description='Danh sách video chọn không hợp lệ.')
        with state_lock:
            task = lookup(workflow_id, task_id)
            if task['status'] != 'done' or time.time() >= task['expires']:
                abort(404, description='Video chưa sẵn sàng hoặc đã hết hạn.')
            if video_index is not None and video_index >= task['total']:
                abort(404, description='Không tìm thấy video đã xào.')
            if any(index >= task['total'] for index in indices):
                abort(400, description='Danh sách video chọn không hợp lệ.')
            task['downloads'] = task.get('downloads', 0) + 1
        stream = None
        closed = False
        def close_download():
            nonlocal closed
            with state_lock:
                if closed:
                    return
                closed = True
                if stream is not None:
                    stream.close()
                task['downloads'] -= 1
                if task.get('expire_after_download') and not task['downloads']:
                    expire(task['id'])
        try:
            folder = Path(task['folder'].name)
            if video_index is not None:
                path = folder / f'video-{video_index + 1:03d}.mp4'
                response = send_file(path, mimetype='video/mp4', conditional=True,
                                     as_attachment=request.args.get('download') == '1', download_name=path.name)
            else:
                if indices:
                    stream = tempfile.TemporaryFile()
                    with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
                        for index in indices:
                            path = folder / f'video-{index + 1:03d}.mp4'
                            archive.write(path, path.name)
                    stream.seek(0)
                else:
                    stream = open(task['archive'], 'rb')
                response = send_file(stream, mimetype='application/zip', as_attachment=True,
                                     download_name=f'muse-xao-{workflow_id[:6]}.zip', conditional=False)
            response.direct_passthrough = False
            response.call_on_close(close_download)
            return response
        except OSError:
            close_download()
            abort(404, description='Không đọc/ghi được tệp video đã xào.')
        except BaseException:
            close_download()
            raise

    def is_copying(job_id):
        with state_lock:
            return bool(active and tasks[active].get('copying', True)
                        and (tasks[active]['workflow_id'] == job_id or job_id in tasks[active]['source_ids']))

    blueprint.is_copying = is_copying
    return blueprint
