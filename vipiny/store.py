"""Local state: API tokens (GNOME Keyring, file fallback), SSH key, per-server files."""

import json
import os
import shutil
import socket
import subprocess
import threading

CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                          "vipiny")
SERVERS_DIR = os.path.join(CONFIG_DIR, "servers")
STATE_FILE = os.path.join(CONFIG_DIR, "state.json")
TOKENS_FILE = os.path.join(CONFIG_DIR, "tokens.json")
SSH_KEY = os.path.join(CONFIG_DIR, "id_ed25519")

_lock = threading.Lock()


def _ensure_dirs():
    os.makedirs(SERVERS_DIR, mode=0o700, exist_ok=True)
    os.chmod(CONFIG_DIR, 0o700)


def _write_private(path, text):
    _ensure_dirs()
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


# ---- tokens ---------------------------------------------------------------

try:
    import gi
    gi.require_version("Secret", "1")
    from gi.repository import Secret

    _SCHEMA = Secret.Schema.new("io.github.yandyrohman.Vipiny", Secret.SchemaFlags.NONE,
                                {"provider": Secret.SchemaAttributeType.STRING})
except (ImportError, ValueError):
    Secret = None


def _file_tokens():
    try:
        with open(TOKENS_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def get_token(provider_id):
    if Secret is not None:
        try:
            tok = Secret.password_lookup_sync(_SCHEMA, {"provider": provider_id}, None)
            if tok:
                return tok
        except Exception:
            pass
    return _file_tokens().get(provider_id)


def set_token(provider_id, token):
    """Store in the keyring; fall back to a 0600 file if no keyring is running."""
    clear_token(provider_id)
    if Secret is not None:
        try:
            if Secret.password_store_sync(_SCHEMA, {"provider": provider_id},
                                          Secret.COLLECTION_DEFAULT,
                                          f"Vipiny {provider_id} API token", token, None):
                return
        except Exception:
            pass
    with _lock:
        toks = _file_tokens()
        toks[provider_id] = token
        _write_private(TOKENS_FILE, json.dumps(toks))


def clear_token(provider_id):
    if Secret is not None:
        try:
            Secret.password_clear_sync(_SCHEMA, {"provider": provider_id}, None)
        except Exception:
            pass
    with _lock:
        toks = _file_tokens()
        if toks.pop(provider_id, None) is not None:
            _write_private(TOKENS_FILE, json.dumps(toks))


# ---- state ----------------------------------------------------------------

def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def update_state(fn):
    with _lock:
        st = load_state()
        fn(st)
        _write_private(STATE_FILE, json.dumps(st, indent=1))
        return st


def server_meta(key):
    return load_state().get("servers", {}).get(key, {})


def set_server_meta(key, **values):
    update_state(lambda st: st.setdefault("servers", {}).setdefault(key, {}).update(values))


def drop_server(key):
    def fn(st):
        st.get("servers", {}).pop(key, None)
        if st.get("connection", {}).get("key") == key:
            st.pop("connection", None)
    update_state(fn)
    for suffix in (".ovpn", ".known_hosts", ".log"):
        try:
            os.remove(server_path(key, suffix))
        except FileNotFoundError:
            pass
    # Profile of the browser that went through this server (see browser.py).
    shutil.rmtree(os.path.join(CONFIG_DIR, "browser", key), ignore_errors=True)


def server_path(key, suffix):
    _ensure_dirs()
    return os.path.join(SERVERS_DIR, key + suffix)


def has_profile(key):
    return os.path.exists(server_path(key, ".ovpn"))


# ---- ssh key --------------------------------------------------------------

def ssh_public_key():
    _ensure_dirs()
    if not os.path.exists(SSH_KEY):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C",
                        f"vipiny@{socket.gethostname()}", "-f", SSH_KEY], check=True)
    with open(SSH_KEY + ".pub") as f:
        return f.read().strip()
