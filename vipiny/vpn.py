"""Connect through NetworkManager's OpenVPN plugin and read traffic counters."""

import glob
import json
import os
import shutil
import subprocess
import tempfile

from . import store

VPN_NET_PREFIX = "10.66.0."


class VpnError(Exception):
    pass


def conn_name(key):
    return f"vipiny-{key}"


def _nmcli(*args, timeout=120):
    try:
        r = subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise VpnError("nmcli tidak ditemukan. Install NetworkManager.") from None
    except subprocess.TimeoutExpired:
        raise VpnError("NetworkManager tidak merespons") from None
    if r.returncode != 0:
        raise VpnError((r.stderr or r.stdout).strip() or f"nmcli gagal ({r.returncode})")
    return r.stdout


def plugin_available():
    return any(os.path.exists(p) for p in (
        "/usr/lib/NetworkManager/VPN/nm-openvpn-service.name",
        "/etc/NetworkManager/VPN/nm-openvpn-service.name",
        "/usr/lib64/NetworkManager/VPN/nm-openvpn-service.name",
    ))


def _exists(name):
    out = _nmcli("-t", "-f", "NAME", "connection", "show")
    return name in out.splitlines()


def import_profile(key):
    """(Re)create the NetworkManager connection for this server's profile."""
    if not plugin_available():
        raise VpnError("Plugin OpenVPN NetworkManager belum terpasang "
                       "(sudo apt install network-manager-openvpn-gnome)")
    name = conn_name(key)
    if _exists(name):
        _nmcli("connection", "delete", "id", name)
    # The connection is named after the file, so copy it under that name.
    tmpdir = tempfile.mkdtemp(prefix="vipiny-")
    try:
        path = os.path.join(tmpdir, name + ".ovpn")
        shutil.copy(store.server_path(key, ".ovpn"), path)
        _nmcli("connection", "import", "type", "openvpn", "file", path)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    _nmcli("connection", "modify", "id", name, "connection.autoconnect", "no")


NM_CERT_DIR = os.path.expanduser("~/.local/share/networkmanagement/certificates/nm-openvpn")


def remove_profile(key):
    name = conn_name(key)
    try:
        if _exists(name):
            _nmcli("connection", "delete", "id", name)
    except VpnError:
        pass
    # Certificates NetworkManager extracted from the inline profile on import.
    for f in glob.glob(os.path.join(NM_CERT_DIR, glob.escape(name) + "-*.pem")):
        try:
            os.remove(f)
        except OSError:
            pass


def active_key():
    """Key of the Vipiny connection NetworkManager currently has up, or None."""
    try:
        out = _nmcli("-t", "-f", "NAME,TYPE,STATE", "connection", "show", "--active", timeout=10)
    except VpnError:
        return None
    for line in out.splitlines():
        parts = line.rsplit(":", 2)
        if len(parts) == 3 and parts[0].startswith("vipiny-") and parts[1] == "vpn" \
                and parts[2] == "activated":
            return parts[0][len("vipiny-"):]
    return None


def connect(key):
    other = active_key()
    if other and other != key:
        disconnect(other)
    if not _exists(conn_name(key)):
        import_profile(key)
    try:
        _nmcli("connection", "up", "id", conn_name(key), timeout=120)
    except VpnError:
        # Profile may be stale (e.g. server reinstalled): re-import once.
        import_profile(key)
        _nmcli("connection", "up", "id", conn_name(key), timeout=120)


def disconnect(key):
    try:
        _nmcli("connection", "down", "id", conn_name(key), timeout=30)
    except VpnError:
        pass


def tunnel_iface():
    """Interface holding a 10.66.0.x address (our VPN subnet)."""
    try:
        out = subprocess.run(["ip", "-j", "-4", "addr"], capture_output=True, text=True,
                             timeout=5).stdout
        for link in json.loads(out or "[]"):
            for a in link.get("addr_info", []):
                if a.get("local", "").startswith(VPN_NET_PREFIX):
                    return link["ifname"]
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


def counters(iface):
    """(rx_bytes, tx_bytes) for an interface, or None if it is gone."""
    base = f"/sys/class/net/{iface}/statistics/"
    try:
        with open(base + "rx_bytes") as rx, open(base + "tx_bytes") as tx:
            return int(rx.read()), int(tx.read())
    except (OSError, ValueError):
        return None
