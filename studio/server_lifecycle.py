"""Windows-only startup takeover for this local Muse server."""
import atexit
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess


def canonical(path):
    return os.path.normcase(str(Path(path).resolve()))


def process_snapshot():
    script = (
        "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[System.Text.UTF8Encoding]::new(); @("
        "Get-CimInstance Win32_Process | ForEach-Object { "
        "[pscustomobject]@{pid=[int]$_.ProcessId; parent=[int]$_.ParentProcessId; "
        "name=$_.Name; command=$_.CommandLine; "
        "created=$_.CreationDate.ToUniversalTime().ToFileTimeUtc()} "
        "}) | ConvertTo-Json -Compress"
    )
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, encoding="utf-8", timeout=20, check=True,
    )
    return json.loads(result.stdout)


class Windows:
    def __init__(self):
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.shell = ctypes.WinDLL("shell32", use_last_error=True)
        signatures = {
            "OpenProcess": ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
            "GetProcessTimes": ([wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4, wintypes.BOOL),
            "TerminateProcess": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
            "WaitForSingleObject": ([wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
            "CreateMutexW": ([ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR], wintypes.HANDLE),
            "ReleaseMutex": ([wintypes.HANDLE], wintypes.BOOL),
            "LocalFree": ([ctypes.c_void_p], ctypes.c_void_p),
        }
        for name, (args, result) in signatures.items():
            fn = getattr(self.kernel, name)
            fn.argtypes, fn.restype = args, result
        self.shell.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
        self.shell.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)

    def split(self, command):
        count = ctypes.c_int()
        ptr = self.shell.CommandLineToArgvW(command, ctypes.byref(count))
        if not ptr:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return list(ptr[:count.value])
        finally:
            self.kernel.LocalFree(ptr)

    def open(self, pid):
        handle = self.kernel.OpenProcess(0x1000 | 0x100000 | 1, False, pid)
        if not handle:
            code = ctypes.get_last_error()
            if code == 87:  # Process already exited.
                return None
            raise ctypes.WinError(code)
        return handle

    def created(self, handle):
        times = [wintypes.FILETIME() for _ in range(4)]
        if not self.kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            raise ctypes.WinError(ctypes.get_last_error())
        return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime

    def lock(self, name):
        handle = self.kernel.CreateMutexW(None, False, name)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        result = self.kernel.WaitForSingleObject(handle, 0)
        if result not in (0, 0x80):  # Acquired or abandoned by exited owner.
            self.close(handle)
            raise RuntimeError("Một lần khởi động Muse khác đang chạy; không mở thêm server.")
        return handle

    def unlock(self, handle):
        self.kernel.ReleaseMutex(handle)
        self.close(handle)

    def close(self, handle):
        self.kernel.CloseHandle(handle)

    def stop(self, handle):
        if self.kernel.WaitForSingleObject(handle, 0) == 0:
            return
        if not self.kernel.TerminateProcess(handle, 1):
            if self.kernel.WaitForSingleObject(handle, 0) != 0:
                raise ctypes.WinError(ctypes.get_last_error())
        if self.kernel.WaitForSingleObject(handle, 10000) != 0:
            raise RuntimeError("Không dừng được tiến trình Muse trong 10 giây; hủy khởi động.")


def script_argument(argv):
    # ponytail: direct Python script launch only; unknown launchers need explicit ownership.
    for arg in argv[1:]:
        if arg in ("-c", "-m", "--"):
            return None
        if arg.startswith("-"):
            if arg not in ("-u", "-B", "-I", "-E", "-s", "-S", "-O", "-OO"):
                return None
            continue
        return arg
    return None


def select_roots(rows, script, owner, pid, split):
    roots, ambiguous = [], []
    for row in rows:
        if row["pid"] == pid:
            continue
        registered = (owner and owner.get("script") == script and
                      owner.get("pid") == row["pid"] and
                      owner.get("created", -1) // 10 == row["created"] // 10)
        if registered:
            roots.append(row)
            continue
        if row["name"].lower() not in ("python.exe", "pythonw.exe"):
            continue
        if not row.get("command"):
            continue
        arg = script_argument(split(row["command"]))
        if arg and Path(arg).is_absolute() and canonical(arg) == script:
            roots.append(row)
        elif arg and not Path(arg).is_absolute() and Path(arg).name.lower() == Path(script).name.lower():
            ambiguous.append(row["pid"])
    if ambiguous:
        raise RuntimeError(
            f"Không xác minh được thư mục của server cũ PID {ambiguous}. "
            "Hãy dừng đúng server Muse cũ một lần; không tự dừng Python khác."
        )
    return roots


def descendants(rows, roots):
    found = {r["pid"]: r for r in roots}
    current = {r["pid"]: r for r in rows}
    while True:
        additions = [r for r in rows if r["pid"] not in found and r["parent"] in found
                     and current.get(r["parent"], found[r["parent"]])["created"] == found[r["parent"]]["created"]
                     and r["created"] >= found[r["parent"]]["created"]]
        if not additions:
            return list(found.values())
        found.update((r["pid"], r) for r in additions)


class Startup:
    def __init__(self, script):
        self.script = canonical(script)
        self.path = Path(script).resolve().parent / ".muse-server.json"
        self.native = Windows()
        self.pid = os.getpid()
        self.owner = None
        self.mutex = self.native.lock("Local\\MuseStart-" + hashlib.sha256(self.script.encode()).hexdigest())
        atexit.register(self.close)
        try:
            try:
                previous = json.loads(self.path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                previous = None
            if previous is not None and not isinstance(previous, dict):
                raise RuntimeError("Bản ghi server Muse không hợp lệ; hủy khởi động.")
            rows = process_snapshot()
            roots = select_roots(rows, self.script, previous, self.pid, self.native.split)
            self.stop_tree(rows, roots)
            handle = self.native.open(self.pid)
            try:
                self.owner = {"script": self.script, "pid": self.pid, "created": self.native.created(handle)}
            finally:
                self.native.close(handle)
        except BaseException:
            self.close()
            raise

    def stop_tree(self, rows, roots):
        known = roots
        # Rescan descendants spawned during shutdown, but never retry forever.
        for _ in range(5):
            known = descendants(rows, known)
            if any(row["pid"] == self.pid for row in known):
                raise RuntimeError("Cây tiến trình chứa server mới; hủy khởi động.")
            stopped = False
            for row in known:
                handle = self.native.open(row["pid"])
                if handle is None:
                    continue
                try:
                    # CIM timestamps have microsecond resolution; native handles prevent PID reuse after validation.
                    if self.native.created(handle) // 10 != row["created"] // 10:
                        continue
                    if self.native.kernel.WaitForSingleObject(handle, 0) == 0:
                        continue
                    self.native.stop(handle)
                    stopped = True
                finally:
                    self.native.close(handle)
            if not stopped:
                return
            rows = process_snapshot()
        raise RuntimeError("Cây tiến trình Muse chưa dừng hoàn toàn; hủy khởi động.")

    def publish(self):
        temporary = self.path.with_suffix(f".{self.pid}.tmp")
        try:
            temporary.write_text(json.dumps(self.owner), encoding="utf-8")
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def release(self):
        if self.mutex is not None:
            self.native.unlock(self.mutex)
            self.mutex = None

    def close(self):
        self.release()
        # Keep ownership while executor threads may still run after the HTTP listener exits.
        # A stale record is harmless: next startup validates PID and creation time.

    def serve(self, app, host="127.0.0.1", port=9001, on_ready=None):
        from werkzeug.serving import ThreadedWSGIServer
        import threading

        class ExclusiveServer(ThreadedWSGIServer):
            allow_reuse_address = False
            slots = threading.BoundedSemaphore(48)

            def get_request(self):
                connection, address = super().get_request()
                connection.settimeout(30)
                return connection, address

            def process_request(self, request, client_address):
                if not self.slots.acquire(blocking=False):
                    self.shutdown_request(request)
                    return
                try:
                    super().process_request(request, client_address)
                except BaseException:
                    self.slots.release()
                    raise

            def process_request_thread(self, request, client_address):
                try:
                    super().process_request_thread(request, client_address)
                finally:
                    self.slots.release()

            def server_bind(self):
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                super().server_bind()

        server = None
        try:
            server = ExclusiveServer(host, port, app)
            self.publish()
            self.release()
            url = f"http://{host}:{server.server_port}"
            print(f"Muse Video: {url}", flush=True)
            if on_ready is not None:
                import threading
                threading.Thread(target=on_ready, name="muse-startup", daemon=True).start()
            server.serve_forever()
        finally:
            if server is not None:
                server.server_close()
            self.close()


def start(script):
    if os.name != "nt":
        raise RuntimeError("Cơ chế restart Muse này yêu cầu Windows.")
    return Startup(script)
