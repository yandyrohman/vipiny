"""Chrome that goes through one server, and nothing else does.

An SSH SOCKS5 tunnel to the server (with the key Vipiny already installed there) is opened
on a local port, and Chrome is started with its own profile pointed at that port. The
rest of the system keeps its normal connection. While the tunnel is down Chrome cannot
reach anything (it never falls back to a direct connection); the tunnel is restarted
until the browser is closed, then closed with it.
"""

import json
import os
import shutil
import signal
import socket
import subprocess
import threading
import time

from . import provision, store

# Tried in order: Chrome first, then Edge, then Chromium. All take the same switches.
BROWSERS = (
    ("google-chrome-stable", "Google Chrome"),
    ("google-chrome", "Google Chrome"),
    ("microsoft-edge-stable", "Microsoft Edge"),
    ("microsoft-edge", "Microsoft Edge"),
    ("chromium", "Chromium"),
    ("chromium-browser", "Chromium"),
)

# WebRTC may only use UDP that goes through the proxy, i.e. none: no STUN request can
# reveal the real IP. Set as a preference of the Vipiny profile only, so the user's own
# Chrome is untouched (a policy would apply to every Chrome on the machine).
PREFS = {"webrtc": {"ip_handling_policy": "disable_non_proxied_udp",
                    "multiple_routes_enabled": False,
                    "nonproxied_udp_enabled": False}}


class BrowserError(Exception):
    pass


# System locations come before $PATH, so a same-named wrapper script earlier in $PATH
# (one that ignores our switches or exits at once) is never picked over the real browser.
SYSTEM_PATH = "/usr/bin:/bin:/usr/local/bin:/snap/bin:/var/lib/flatpak/exports/bin"


def find_browser():
    """(path, name) of the first installed browser, or None."""
    search = SYSTEM_PATH + os.pathsep + os.environ.get("PATH", "")
    for cmd, name in BROWSERS:
        path = shutil.which(cmd, path=search)
        if path:
            return path, name
    return None


def profile_dir(key):
    return os.path.join(store.CONFIG_DIR, "browser", key)


def remove_profile(key):
    shutil.rmtree(profile_dir(key), ignore_errors=True)


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _merge(dst, src):
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _merge(dst[k], v)
        else:
            dst[k] = v


def _prepare_profile(path):
    os.makedirs(os.path.join(path, "Default"), mode=0o700, exist_ok=True)
    prefs_path = os.path.join(path, "Default", "Preferences")
    try:
        with open(prefs_path) as f:
            prefs = json.load(f)
    except (OSError, ValueError):
        prefs = {}
    _merge(prefs, PREFS)
    with open(prefs_path, "w") as f:
        json.dump(prefs, f)


def _owner_pid(path):
    """Pid of a browser still running on this profile (e.g. left over after a crash)."""
    try:
        host, pid = os.readlink(os.path.join(path, "SingletonLock")).rsplit("-", 1)
        pid = int(pid)
    except (OSError, ValueError):
        return None
    if host != socket.gethostname():
        return None
    try:
        os.kill(pid, 0)
    except OSError:
        return None
    return pid


def _stop(proc, timeout=5):
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


class Session:
    """One browser window set going through one server."""

    def __init__(self, key, ip, on_end=lambda s: None):
        self.key = key
        self.ip = ip
        self.on_end = on_end
        self.port = _free_port()
        self.profile = profile_dir(key)
        self.tunnel = None
        self.browser = None
        self.closed = False
        found = find_browser()
        if not found:
            raise BrowserError("Google Chrome tidak ditemukan. Install Chrome dulu "
                               "(atau Microsoft Edge).")
        self.exe, self.browser_name = found

    # ---- tunnel ---------------------------------------------------------------

    def _start_tunnel(self, timeout=20):
        cmd = provision.ssh_cmd(self.key, self.ip)
        cmd[-1:-1] = ["-N", "-D", f"127.0.0.1:{self.port}",
                      "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveCountMax=3"]
        self.tunnel = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.tunnel.poll() is not None:
                err = self.tunnel.stderr.read().decode(errors="replace").strip()
                raise BrowserError(f"Tunnel ke {self.ip} gagal: {err or 'ssh keluar'}")
            if _port_open(self.port):
                return
            time.sleep(0.2)
        _stop(self.tunnel)
        raise BrowserError(f"Tunnel ke {self.ip} tidak kunjung siap")

    # ---- browser --------------------------------------------------------------

    def _args(self):
        return [self.exe,
                f"--user-data-dir={self.profile}",
                f"--proxy-server=socks5://127.0.0.1:{self.port}",
                # Never resolve names locally: DNS goes through the tunnel too.
                "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
                # QUIC is UDP, which a SOCKS proxy does not carry.
                "--disable-quic",
                "--no-first-run", "--no-default-browser-check"]

    def start(self):
        """Open the tunnel, then the browser. Blocks until both are up."""
        leftover = _owner_pid(self.profile)
        if leftover:  # its proxy port is gone; it would swallow our launch
            try:
                os.kill(leftover, signal.SIGTERM)
            except OSError:
                pass
            for _ in range(50):
                if not _owner_pid(self.profile):
                    break
                time.sleep(0.1)
        _prepare_profile(self.profile)
        self._start_tunnel()
        log_path = os.path.join(self.profile, "vipiny-browser.log")
        try:
            with open(log_path, "wb") as log:
                self.browser = subprocess.Popen(self._args(), stdin=subprocess.DEVNULL,
                                                stdout=log, stderr=log,
                                                start_new_session=True)
        except OSError as e:
            _stop(self.tunnel)
            raise BrowserError(f"Gagal membuka {self.browser_name}: {e}") from None
        # No other browser runs on this profile (see above), so one that exits right
        # away did not open a window: say so instead of failing silently.
        try:
            code = self.browser.wait(3)
        except subprocess.TimeoutExpired:
            threading.Thread(target=self._watch, daemon=True).start()
            return
        _stop(self.tunnel)
        try:
            with open(log_path, errors="replace") as f:
                tail = [ln.strip() for ln in f if ln.strip()][-1:]
        except OSError:
            tail = []
        raise BrowserError(f"{self.browser_name} ({self.exe}) langsung tertutup "
                           f"(kode {code}){': ' + tail[0] if tail else ''}")

    def new_window(self):
        """Another window in the running browser (it hands off and exits at once)."""
        subprocess.Popen(self._args() + ["--new-window"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)

    def alive(self):
        return not self.closed and self.browser is not None and self.browser.poll() is None

    def _watch(self):
        while not self.closed and self.browser.poll() is None:
            if self.tunnel.poll() is not None:
                try:
                    self._start_tunnel()
                except BrowserError:
                    time.sleep(3)
                    continue
            time.sleep(1)
        self.close(browser=False)
        self.on_end(self)

    def close(self, browser=True):
        self.closed = True
        if browser:
            _stop(self.browser)
        _stop(self.tunnel)
