"""Bounded, single-flight temporary files for authenticated Muse playback and exports."""
from contextlib import contextmanager
import hashlib
from pathlib import Path
import shutil
import tempfile
import threading

from werkzeug.exceptions import BadGateway, ServiceUnavailable


class VideoCache:
    # ponytail: process-local cache; use shared storage/leases before adding server processes.
    MAX_FILE = 512 * 1024 ** 2
    MAX_BYTES = 2 * 1024 ** 3
    TTL = 300

    def __init__(self):
        self.lock = threading.Lock()
        self.entries = {}
        self.transfers = threading.BoundedSemaphore(4)

    def remove_locked(self, key, entry):
        if self.entries.get(key) is not entry or entry['refs'] or not entry['ready'].is_set():
            return
        entry['folder'].cleanup()
        self.entries.pop(key, None)
        timer = entry.get('timer')
        if timer:
            timer.cancel()

    def expire(self, key, entry):
        with self.lock:
            entry['expired'] = True
            self.remove_locked(key, entry)

    @contextmanager
    def source(self, descriptor, fetch):
        key = (descriptor['account_id'], descriptor['vm'], descriptor['path'], descriptor['sha256'])
        size = descriptor['size']
        if type(size) is not int or not 0 < size <= self.MAX_FILE:
            raise BadGateway('Video Muse vượt giới hạn 512 MiB hoặc thiếu kích thước.')
        with self.lock:
            entry = self.entries.get(key)
            if entry and entry['expired'] and not entry['refs']:
                self.remove_locked(key, entry)
                entry = None
            first = entry is None
            if first:
                reserved = sum(item['size'] for item in self.entries.values())
                for old_key, old in list(self.entries.items()):
                    if reserved + size <= self.MAX_BYTES:
                        break
                    if not old['refs'] and old['ready'].is_set():
                        self.remove_locked(old_key, old)
                        reserved -= old['size']
                if reserved + size > self.MAX_BYTES or not self.transfers.acquire(blocking=False):
                    raise ServiceUnavailable('Đang tải nhiều video; thử lại sau vài giây.')
                try:
                    folder = tempfile.TemporaryDirectory(prefix='muse-video-')
                    if shutil.disk_usage(folder.name).free < size + 64 * 1024 ** 2:
                        folder.cleanup()
                        raise ServiceUnavailable('Thiếu dung lượng tạm để xem video.')
                except BaseException:
                    self.transfers.release()
                    raise
                entry = dict(folder=folder, path=Path(folder.name) / 'video.mp4', size=size,
                             ready=threading.Event(), refs=0, expired=False, error=None)
                self.entries[key] = entry
            entry['refs'] += 1
        try:
            if first:
                try:
                    fetch(descriptor, entry['path'])
                    path = entry['path']
                    with path.open('rb') as stream:
                        header = stream.read(12)
                        stream.seek(0)
                        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
                    if (path.stat().st_size != size or digest != descriptor['sha256']
                            or not (header[4:8] == b'ftyp' or header.startswith(b'\x1a\x45\xdf\xa3'))):
                        raise BadGateway('Video trên Muse đã thay đổi; không phát nhầm kết quả.')
                except BaseException as exc:
                    entry['error'] = exc
                    entry['expired'] = True
                    raise
                finally:
                    entry['ready'].set()
                    self.transfers.release()
                    if not entry['error']:
                        timer = threading.Timer(self.TTL, self.expire, args=(key, entry))
                        timer.daemon = True
                        entry['timer'] = timer
                        timer.start()
            elif not entry['ready'].wait(240):
                raise ServiceUnavailable('Muse trả video chậm; thử lại sau.')
            if entry['error']:
                raise BadGateway('Không lấy được video từ Muse; thử lại sau.') from entry['error']
            yield entry['path']
        finally:
            with self.lock:
                entry['refs'] -= 1
                if entry['expired']:
                    self.remove_locked(key, entry)
