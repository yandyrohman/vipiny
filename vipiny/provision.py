"""Create a server, wait for it to boot, install OpenVPN over SSH, save the profile."""

import os
import random
import socket
import subprocess
import time

from . import store
from .providers import ApiError

SCRIPT = os.path.join(os.path.dirname(__file__), "install-openvpn.sh")


class Cancelled(Exception):
    pass


NOUNS = (
    "mawar", "melati", "anggrek", "kenanga", "cempaka", "teratai", "kamboja", "dahlia",
    "elang", "rajawali", "merpati", "kenari", "cendrawasih", "kutilang", "camar", "jalak",
    "harimau", "macan", "kancil", "rusa", "banteng", "badak", "gajah", "lumba",
    "gunung", "bukit", "lembah", "samudra", "pantai", "danau", "sungai", "telaga",
    "bintang", "bulan", "mentari", "pelangi", "awan", "embun", "petir", "angin",
    "kopi", "kelapa", "mangga", "durian", "salak", "manggis", "nangka", "jeruk",
)
ADJECTIVES = (
    "merah", "biru", "hijau", "kuning", "ungu", "jingga", "putih", "hitam",
    "emas", "perak", "kelabu", "nila", "lembayung", "zamrud", "mutiara", "tembaga",
    "gagah", "lincah", "riang", "tenang", "sakti", "cerdik", "berani", "setia",
    "senja", "fajar", "malam", "pagi", "terang", "teduh", "sejuk", "hangat",
)


def new_name(taken=()):
    """A random two-word name like ``mawar-merah`` that isn't in ``taken``."""
    taken = set(taken)
    for _ in range(200):
        name = f"{random.choice(NOUNS)}-{random.choice(ADJECTIVES)}"
        if name not in taken:
            return name
    return f"{name}-{random.randint(2, 99)}"


def ssh_cmd(key, ip):
    return ["ssh", "-i", store.SSH_KEY,
            "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={store.server_path(key, '.known_hosts')}",
            "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15",
            f"root@{ip}"]


def create(provider, region_id, size_id, step, cancelled=lambda: False):
    """Create the server and return it once it is running and has a public IP."""
    step("Menyiapkan SSH key")
    key_id = provider.ensure_ssh_key(store.ssh_public_key(), f"vipiny-{socket.gethostname()}")
    step("Membuat VPS")
    try:
        taken = [s.name for s in provider.list_servers()]
    except ApiError:
        taken = []
    server = provider.create_server(new_name(taken), region_id, size_id, key_id)
    store.set_server_meta(server.key, created_by_app=True, region=region_id, size=size_id)
    step("Menunggu VPS menyala")
    deadline = time.time() + 600
    while time.time() < deadline:
        if cancelled():
            raise Cancelled()
        time.sleep(5)
        try:
            server = provider.get_server(server.id)
        except ApiError:
            continue
        if server.status == "active" and server.ip:
            return server
    raise ApiError("VPS tidak kunjung aktif setelah 10 menit")


def install(server, step, log, cancelled=lambda: False):
    """SSH into the server, run the installer, store the .ovpn profile."""
    key = server.key
    step("Menunggu SSH siap")
    try:
        os.remove(store.server_path(key, ".known_hosts"))
    except FileNotFoundError:
        pass
    deadline = time.time() + 300
    while True:
        if cancelled():
            raise Cancelled()
        r = subprocess.run(ssh_cmd(key, server.ip) + ["true"], capture_output=True, text=True)
        if r.returncode == 0:
            break
        if time.time() > deadline:
            raise ApiError(f"Tidak bisa SSH ke {server.ip}: {r.stderr.strip()}")
        time.sleep(5)

    with open(SCRIPT, "rb") as f:
        script = f.read()
    logpath = store.server_path(key, ".log")
    proc = subprocess.Popen(ssh_cmd(key, server.ip) + ["bash", "-s"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    proc.stdin.write(script)
    proc.stdin.close()
    profile, in_profile = [], False
    with open(logpath, "w") as logf:
        for raw in proc.stdout:
            line = raw.decode(errors="replace").rstrip("\n")
            if line == "-----BEGIN VIPINY PROFILE-----":
                in_profile = True
                continue
            if line == "-----END VIPINY PROFILE-----":
                in_profile = False
                continue
            if in_profile:
                profile.append(line)
                continue
            logf.write(line + "\n")
            if line.startswith("## "):
                step(line[3:])
            else:
                log(line)
            if cancelled():
                proc.kill()
                raise Cancelled()
    if proc.wait() != 0 or not profile:
        raise ApiError(f"Instalasi OpenVPN gagal (lihat log: {logpath})")
    store._write_private(store.server_path(key, ".ovpn"), "\n".join(profile).replace("@SERVER_IP@", server.ip) + "\n")
    store.set_server_meta(key, installed_at=time.time())
