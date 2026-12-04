import os
import sys
import threading
import time
from datetime import datetime, timezone

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from . import browser, provision, store, vpn  # noqa: E402
from .providers import PROVIDERS, ApiError  # noqa: E402
from .tray import Tray  # noqa: E402

APP_ID = "io.github.yandyrohman.Vipiny"
VERSION = "0.1.0"
HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(os.path.dirname(HERE), "data")

TOKEN_HELP = {
    "digitalocean": ("https://cloud.digitalocean.com/account/api/tokens",
                     "Pakai Personal Access Token dengan akses tulis."),
    "vultr": ("https://my.vultr.com/settings/#settingsapi",
              "Pakai API Key, dan izinkan IP kamu di Access Control."),
}


# ---- helpers --------------------------------------------------------------

def run_async(fn, done=None, error=None):
    def work():
        try:
            res = fn()
        except Exception as e:  # noqa: BLE001 - surfaced to the UI
            if error:
                GLib.idle_add(error, e)
            else:
                GLib.idle_add(print, "vipiny:", repr(e), file=sys.stderr)
            return
        if done:
            GLib.idle_add(done, res)
    threading.Thread(target=work, daemon=True).start()


def flag(cc):
    if len(cc) != 2 or not cc.isalpha():
        return "🌐"
    return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in cc.upper())


def fmt_bytes(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def fmt_duration(sec, clock=False):
    sec = max(0, int(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if clock:
        return f"{h:02d}:{m:02d}:{s:02d}"
    if h >= 24:
        return f"{h // 24} hari {h % 24} jam"
    if h:
        return f"{h} jam {m} mnt"
    return f"{m} mnt"


def age_seconds(iso):
    try:
        t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return 0
    return (datetime.now(timezone.utc) - t).total_seconds()


def spinner(**kw):
    if hasattr(Adw, "Spinner"):  # libadwaita >= 1.6
        return Adw.Spinner(**kw)
    return Gtk.Spinner(spinning=True, **kw)


class Job:
    """A server being created / provisioned in the background."""

    def __init__(self, provider, region):
        self.provider = provider
        self.region = region
        self.key = None
        self.server = None
        self.step = "Memulai"
        self.steps = []
        self.log = []
        self.state = "running"  # running | done | failed | cancelled
        self.error = None
        self.cancel = False
        self.listeners = []

    def notify(self):
        for cb in list(self.listeners):
            cb(self)


# ---- application ----------------------------------------------------------

class VipinyApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.window = None
        self.tray = None
        self.providers = {}
        self.servers = []
        self.server_errors = {}
        self.jobs = []
        self.active = None          # key of active Vipiny connection
        self.busy = {}              # key -> "connecting" | "disconnecting" | "deleting"
        self.browsers = {}          # key -> browser.Session going through that server
        self.opening = set()        # keys whose browser is being opened
        self.iface = None
        self.last = None            # (time, rx, tx) for speed
        self.speed = (0, 0)
        self._polling = False

    def do_startup(self):
        Adw.Application.do_startup(self)
        css = Gtk.CssProvider()
        css.load_from_path(os.path.join(DATA, "style.css"))
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(
            os.path.join(DATA, "icons"))
        for name, cb in (("accounts", lambda *a: self.window.show_accounts()),
                         ("about", lambda *a: self.window.show_about()),
                         ("show", lambda *a: self.present_window()),
                         ("quit", lambda *a: self.quit_app())):
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", cb)
            self.add_action(act)
        self.set_accels_for_action("app.quit", ["<Ctrl>q"])
        self.load_providers()
        try:
            self.tray = Tray(os.path.join(DATA, "icons", "panel"), "vipiny-panel", "Vipiny")
            self.tray.start()
            self.hold()  # keep running in the top bar when the window closes
        except GLib.Error as e:
            print("vipiny: top bar icon unavailable:", e.message, file=sys.stderr)
            self.tray = None
        self.update_tray()
        GLib.timeout_add_seconds(1, self.tick)
        GLib.timeout_add_seconds(3, self.poll_active)
        GLib.timeout_add_seconds(60, self.auto_refresh)
        self.poll_active()

    def do_activate(self):
        self.present_window()

    def present_window(self):
        if not self.window:
            self.window = MainWindow(self)
            self.refresh_servers()
        self.window.present()

    def quit_app(self):
        if self.tray:
            self.tray.stop()
        for sess in list(self.browsers.values()):
            sess.close()
        self.quit()

    # ---- providers & servers ---------------------------------------------

    def load_providers(self):
        self.providers = {}
        for pid, cls in PROVIDERS.items():
            tok = store.get_token(pid)
            if tok:
                self.providers[pid] = cls(tok)

    def refresh_servers(self, done=None):
        provs = list(self.providers.values())

        def fetch():
            out, errors = [], {}
            for p in provs:
                try:
                    out.extend(p.list_servers())
                except ApiError as e:
                    errors[p.id] = str(e)
            return out, errors

        def finished(res):
            self.servers, self.server_errors = res
            known = {s.key for s in self.servers}
            # Forget local files of servers deleted outside the app.
            for key, meta in store.load_state().get("servers", {}).items():
                prov = key.split("-", 1)[0]
                if prov in self.providers and prov not in self.server_errors \
                        and key not in known and not any(j.key == key for j in self.jobs
                                                         if j.state == "running"):
                    self.close_browser(key)
                    vpn.remove_profile(key)
                    store.drop_server(key)
            self.changed()
            if done:
                done()

        if self.window:
            self.window.set_loading(True)
        run_async(fetch, finished)

    def auto_refresh(self):
        if self.window and self.window.get_visible():
            self.refresh_servers()
        return True

    def changed(self):
        if self.window:
            self.window.rebuild()
        self.update_tray()

    def server(self, key):
        return next((s for s in self.servers if s.key == key), None)

    # ---- create ------------------------------------------------------------

    def start_job(self, provider, region, size_id):
        job = Job(provider, region)
        self.jobs.append(job)

        def step(text):
            def ui():
                if job.steps:
                    job.steps[-1] = (job.steps[-1][0], True)
                job.steps.append((text, False))
                job.step = text
                job.notify()
                self.changed()
            GLib.idle_add(ui)

        def log(line):
            def ui():
                job.log.append(line)
                job.notify()
            GLib.idle_add(ui)

        def work():
            cancelled = lambda: job.cancel  # noqa: E731
            server = provision.create(provider, region.id, size_id, step, cancelled)
            job.key, job.server = server.key, server
            provision.install(server, step, log, cancelled)
            return server

        def done(server):
            if job.steps:
                job.steps[-1] = (job.steps[-1][0], True)
            job.state = "done"
            job.notify()
            self.refresh_servers()
            self.notify_desktop("VPN siap", f"Server di {region.city} sudah siap dipakai.")

        def failed(e):
            job.state = "cancelled" if isinstance(e, provision.Cancelled) else "failed"
            job.error = str(e)
            job.notify()
            self.refresh_servers()
            if job.state == "failed":
                self.notify_desktop("Gagal membuat VPN", str(e))

        run_async(work, done, failed)
        self.changed()
        return job

    def reinstall(self, key):
        server = self.server(key)
        if not server:
            return None
        job = Job(self.providers[server.provider], server.region)
        job.key, job.server = key, server
        self.jobs.append(job)

        def step(text):
            def ui():
                if job.steps:
                    job.steps[-1] = (job.steps[-1][0], True)
                job.steps.append((text, False))
                job.step = text
                job.notify()
                self.changed()
            GLib.idle_add(ui)

        def log(line):
            GLib.idle_add(lambda: (job.log.append(line), job.notify()))

        def done(_):
            job.state = "done"
            if job.steps:
                job.steps[-1] = (job.steps[-1][0], True)
            vpn.remove_profile(key)
            job.notify()
            self.changed()

        def failed(e):
            job.state, job.error = "failed", str(e)
            job.notify()
            self.changed()
            self.toast(str(e))

        run_async(lambda: provision.install(server, step, log, lambda: job.cancel), done, failed)
        self.changed()
        return job

    def job_for(self, key):
        return next((j for j in reversed(self.jobs) if j.key == key and j.state == "running"),
                    None)

    # ---- connect / delete ---------------------------------------------------

    def connect_vpn(self, key):
        self.busy[key] = "connecting"
        self.changed()

        def work():
            vpn.connect(key)
            iface = None
            for _ in range(20):
                iface = vpn.tunnel_iface()
                if iface:
                    break
                time.sleep(0.5)
            return iface

        def done(iface):
            self.busy.pop(key, None)
            self._set_connected(key, iface)
            s = self.server(key)
            self.notify_desktop("VPN terhubung", f"{s.name} · {s.region.city}" if s else key)

        def failed(e):
            self.busy.pop(key, None)
            self.changed()
            self.toast(f"Gagal terhubung: {e}")

        run_async(work, done, failed)

    def _set_connected(self, key, iface, since=None):
        self.active, self.iface = key, iface
        c = vpn.counters(iface) if iface else None
        self.last = (time.monotonic(), *c) if c else None
        self.speed = (0, 0)
        store.update_state(lambda st: st.__setitem__("connection", {
            "key": key, "connected_at": since or time.time(), "iface": iface}))
        self.changed()

    def _set_disconnected(self):
        key = self.active
        conn = store.load_state().get("connection", {})
        if key and self.last:
            meta = store.server_meta(key)
            store.set_server_meta(key, rx_total=meta.get("rx_total", 0) + self.last[1],
                                  tx_total=meta.get("tx_total", 0) + self.last[2])
        if conn:
            store.update_state(lambda st: st.pop("connection", None))
        self.active, self.iface, self.last = None, None, None
        self.changed()

    def disconnect_vpn(self, key=None):
        key = key or self.active
        if not key:
            return
        self.busy[key] = "disconnecting"
        self.changed()

        def done(_):
            self.busy.pop(key, None)
            if self.active == key:
                self._set_disconnected()
            else:
                self.changed()

        run_async(lambda: vpn.disconnect(key), done, lambda e: done(None))

    def delete_server(self, key):
        s = self.server(key)
        prov = self.providers.get(key.split("-", 1)[0])
        self.busy[key] = "deleting"
        for j in self.jobs:
            if j.key == key:
                j.cancel = True
        self.changed()

        sess = self.browsers.pop(key, None)

        def work():
            if sess:
                sess.close()
            if self.active == key:
                vpn.disconnect(key)
            vpn.remove_profile(key)
            if prov:
                prov.delete_server(key.split("-", 1)[1])
            store.drop_server(key)

        def done(_):
            self.busy.pop(key, None)
            if self.active == key:
                self.active, self.iface, self.last = None, None, None
            self.servers = [x for x in self.servers if x.key != key]
            self.jobs = [j for j in self.jobs if j.key != key]
            self.changed()
            self.toast(f"VPS {s.name if s else key} dihapus")
            self.refresh_servers()

        def failed(e):
            self.busy.pop(key, None)
            self.changed()
            self.toast(f"Gagal menghapus: {e}")

        run_async(work, done, failed)

    # ---- browser through one server -------------------------------------------

    def open_browser(self, key):
        """Chrome that alone goes through this server; the system connection is untouched."""
        sess = self.browsers.get(key)
        if sess and sess.alive():
            sess.new_window()
            return
        s = self.server(key)
        if not s or not s.ip or key in self.opening:
            return
        self.opening.add(key)
        self.changed()

        def ended(sess):
            def ui():
                if self.browsers.get(key) is sess:
                    del self.browsers[key]
                    self.changed()
            GLib.idle_add(ui)

        def work():
            sess = browser.Session(key, s.ip, ended)
            sess.start()
            return sess

        def done(sess):
            self.opening.discard(key)
            self.browsers[key] = sess
            self.changed()
            self.toast(f"{sess.browser_name} dibuka lewat {s.name}. "
                       "Hanya browser itu yang memakai VPN.")

        def failed(e):
            self.opening.discard(key)
            self.changed()
            self.toast(f"Gagal membuka browser VPN: {e}")

        run_async(work, done, failed)

    def close_browser(self, key):
        sess = self.browsers.pop(key, None)
        if sess:
            run_async(sess.close)  # waits for the browser to exit: keep it off the UI thread

    # ---- live status ---------------------------------------------------------

    def poll_active(self):
        if self._polling:
            return True
        self._polling = True

        def done(res):
            self._polling = False
            key, iface = res
            if key and key != self.active and key not in self.busy:
                conn = store.load_state().get("connection", {})
                since = conn.get("connected_at") if conn.get("key") == key else None
                self._set_connected(key, iface, since)
            elif not key and self.active and self.active not in self.busy:
                self._set_disconnected()
            elif key and key == self.active and iface and iface != self.iface:
                self.iface = iface

        def fail(_e):
            self._polling = False

        run_async(lambda: (lambda k: (k, vpn.tunnel_iface() if k else None))(vpn.active_key()),
                  done, fail)
        return True

    def tick(self):
        if self.active and self.iface:
            c = vpn.counters(self.iface)
            now = time.monotonic()
            if c:
                if self.last:
                    dt = max(now - self.last[0], 0.001)
                    self.speed = (max(0, (c[0] - self.last[1]) / dt),
                                  max(0, (c[1] - self.last[2]) / dt))
                self.last = (now, *c)
        if self.window:
            self.window.update_live()
        self.update_tray(menu=False)
        return True

    def connection_info(self):
        """(key, elapsed_sec, rx, tx, rx_speed, tx_speed) or None."""
        if not self.active:
            return None
        conn = store.load_state().get("connection", {})
        since = conn.get("connected_at", time.time())
        rx, tx = (self.last[1], self.last[2]) if self.last else (0, 0)
        return self.active, time.time() - since, rx, tx, self.speed[0], self.speed[1]

    # ---- top bar -------------------------------------------------------------

    def update_tray(self, menu=True):
        if not self.tray:
            return
        info = self.connection_info()
        if info:
            key, elapsed, rx, tx, *_ = info
            s = self.server(key)
            where = s.name if s else "VPN"
            self.tray.set_icon("vipiny-panel-connected")
            self.tray.set_tooltip(f"Terhubung ke {where} · {fmt_duration(elapsed, True)}"
                                  f" · ↓ {fmt_bytes(rx)} ↑ {fmt_bytes(tx)}")
        else:
            self.tray.set_icon("vipiny-panel")
            self.tray.set_tooltip("Tidak terhubung")
        if not menu:
            return
        items = [{"label": "Buka Vipiny", "callback": self.present_window}, None]
        if info:
            s = self.server(info[0])
            items.append({"label": f"Terhubung: {f'{s.name} ({s.region.city})' if s else info[0]}",
                          "enabled": False, "callback": lambda: None})
            items.append({"label": "Putuskan VPN", "callback": self.disconnect_vpn})
        else:
            ready = [s for s in self.servers if store.has_profile(s.key)
                     and s.status == "active"]
            if not ready:
                items.append({"label": "Belum ada VPN siap", "enabled": False,
                              "callback": lambda: None})
            for s in ready[:8]:
                items.append({"label": f"Hubungkan ke {s.name} ({s.region.city})",
                              "enabled": s.key not in self.busy,
                              "callback": lambda k=s.key: self.connect_vpn(k)})
        items += [None, {"label": "Keluar", "callback": self.quit_app}]
        self.tray.set_menu(items)

    # ---- misc ------------------------------------------------------------------

    def toast(self, text):
        if self.window:
            self.window.toast(text)

    def notify_desktop(self, title, body):
        n = Gio.Notification.new(title)
        n.set_body(body)
        self.send_notification(None, n)


# ---- main window ----------------------------------------------------------

class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Vipiny")
        self.app = app
        self.set_default_size(480, 720)
        self.set_size_request(360, 480)
        self.set_hide_on_close(app.tray is not None)

        self.toasts = Adw.ToastOverlay()
        self.nav = Adw.NavigationView()
        self.toasts.set_child(self.nav)
        self.set_content(self.toasts)

        view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        self.add_btn = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="Buat VPN baru")
        self.add_btn.connect("clicked", lambda *_: self.show_create())
        header.pack_start(self.add_btn)
        menu = Gio.Menu()
        menu.append("Akun API", "app.accounts")
        menu.append("Tentang Vipiny", "app.about")
        menu.append("Keluar", "app.quit")
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu,
                                       tooltip_text="Menu"))
        self.refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic",
                                      tooltip_text="Muat ulang")
        self.refresh_btn.connect("clicked", lambda *_: app.refresh_servers())
        header.pack_end(self.refresh_btn)
        self.spinner = spinner(visible=False)
        header.pack_end(self.spinner)
        view.add_top_bar(header)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        view.set_content(self.stack)

        onboarding = Adw.StatusPage(
            icon_name=APP_ID, title="Hubungkan akun cloud",
            description="Vipiny membuat VPS sendiri di DigitalOcean atau Vultr, memasang "
                        "OpenVPN otomatis, lalu menghubungkanmu. Masukkan token API dulu.")
        btn = Gtk.Button(label="Masukkan token API", halign=Gtk.Align.CENTER,
                         css_classes=["pill", "suggested-action"])
        btn.connect("clicked", lambda *_: self.show_accounts())
        onboarding.set_child(btn)
        self.stack.add_named(onboarding, "onboarding")

        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        clamp = Adw.Clamp(maximum_size=560, margin_top=12, margin_bottom=24,
                          margin_start=12, margin_end=12)
        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        clamp.set_child(self.body)
        scroll.set_child(clamp)
        self.stack.add_named(scroll, "main")

        self.card = self._build_card()
        self.body.append(self.card)
        self.list_group = Adw.PreferencesGroup(title="VPS VPN kamu")
        self.body.append(self.list_group)
        self.rows = []
        self.list_box = None

        self.nav.add(Adw.NavigationPage(title="Vipiny", tag="main", child=view))
        self.rebuild()

    # ---- connection card ---------------------------------------------------

    def _build_card(self):
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                       css_classes=["card", "vpn-card"])
        self.card_state = Gtk.Label(css_classes=["vpn-state"], xalign=0)
        self.card_where = Gtk.Label(css_classes=["title-2"], xalign=0, wrap=True)
        self.card_timer = Gtk.Label(css_classes=["vpn-timer", "numeric"], xalign=0)
        stats = Gtk.Box(spacing=24, margin_top=6)
        self.card_rx = self._stat(stats, "Download")
        self.card_tx = self._stat(stats, "Upload")
        self.card_btn = Gtk.Button(label="Putuskan", css_classes=["pill", "destructive-action"],
                                   halign=Gtk.Align.START, margin_top=12)
        self.card_btn.connect("clicked", lambda *_: self.app.disconnect_vpn())
        for w in (self.card_state, self.card_where, self.card_timer, stats, self.card_btn):
            card.append(w)
        return card

    def _stat(self, parent, title):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(Gtk.Label(label=title, xalign=0, css_classes=["caption", "dim-label"]))
        total = Gtk.Label(xalign=0, css_classes=["title-4", "numeric"])
        speed = Gtk.Label(xalign=0, css_classes=["caption", "numeric", "dim-label"])
        box.append(total)
        box.append(speed)
        parent.append(box)
        return total, speed

    def update_live(self):
        info = self.app.connection_info()
        self.card.set_visible(info is not None)
        if info:
            key, elapsed, rx, tx, rxs, txs = info
            s = self.app.server(key)
            busy = self.app.busy.get(key)
            self.card_state.set_label("MEMUTUSKAN…" if busy == "disconnecting" else "TERHUBUNG")
            self.card_where.set_label(f"{flag(s.region.country)} {s.name} · {s.region.city}" if s else key)
            self.card_timer.set_label(fmt_duration(elapsed, clock=True))
            self.card_rx[0].set_label(fmt_bytes(rx))
            self.card_rx[1].set_label(f"{fmt_bytes(rxs)}/s")
            self.card_tx[0].set_label(fmt_bytes(tx))
            self.card_tx[1].set_label(f"{fmt_bytes(txs)}/s")
            self.card_btn.set_sensitive(busy is None)
        for row, s in self.rows:
            row.set_subtitle(self._subtitle(s))

    # ---- server list ---------------------------------------------------------

    def set_loading(self, on):
        self.spinner.set_visible(on)
        self.refresh_btn.set_visible(not on)

    def _subtitle(self, s):
        parts = [s.region.city,
                 self.app.providers[s.provider].name if s.provider in self.app.providers
                 else s.provider, s.size]
        if s.ip:
            parts.append(s.ip)
        age = age_seconds(s.created_at)
        if age:
            cost = f" · ≈ ${age / 3600 * s.hourly:.2f}" if s.hourly else ""
            parts.append(f"jalan {fmt_duration(age)}{cost}")
        meta = store.server_meta(s.key)
        used = meta.get("rx_total", 0) + meta.get("tx_total", 0)
        if self.app.active == s.key and self.app.last:
            used += self.app.last[1] + self.app.last[2]
        if used:
            parts.append(f"terpakai {fmt_bytes(used)}")
        if s.key in self.app.browsers:
            parts.insert(0, "Browser VPN terbuka")
        return " · ".join(parts)

    def rebuild(self):
        self.set_loading(False)
        if not self.app.providers:
            self.stack.set_visible_child_name("onboarding")
            self.add_btn.set_visible(False)
            return
        self.add_btn.set_visible(True)
        self.stack.set_visible_child_name("main")

        if self.list_box:
            self.list_group.remove(self.list_box)
        self.list_box = Gtk.ListBox(css_classes=["boxed-list"],
                                    selection_mode=Gtk.SelectionMode.NONE)
        self.list_group.add(self.list_box)
        self.rows = []

        for pid, err in self.app.server_errors.items():
            row = Adw.ActionRow(title=f"Gagal memuat {PROVIDERS[pid].name}", subtitle=err,
                                subtitle_lines=3, css_classes=["error"])
            row.add_prefix(Gtk.Image(icon_name="dialog-warning-symbolic"))
            self.list_box.append(row)

        known = {s.key for s in self.app.servers}
        for job in self.app.jobs:
            if job.state == "running" and job.key not in known:
                row = Adw.ActionRow(title=f"{flag(job.region.country)} {job.region.city}",
                                    subtitle=f"{job.provider.name} · {job.step}…",
                                    activatable=True)
                row.add_suffix(spinner())
                row.connect("activated", lambda _r, j=job: self.show_progress(j))
                self.list_box.append(row)

        for s in self.app.servers:
            self.list_box.append(self._server_row(s))

        if not self.app.servers and not any(j.state == "running" for j in self.app.jobs) \
                and not self.app.server_errors:
            empty = Adw.ActionRow(title="Belum ada VPS VPN",
                                  subtitle="Tekan + untuk membuat server VPN pertamamu.")
            empty.add_prefix(Gtk.Image(icon_name="network-vpn-symbolic"))
            self.list_box.append(empty)
        self.update_live()

    def _server_row(self, s):
        row = Adw.ActionRow(title=f"{flag(s.region.country)} {s.name}",
                            subtitle_lines=3)
        self.rows.append((row, s))
        busy = self.app.busy.get(s.key)
        job = self.app.job_for(s.key)
        ready = store.has_profile(s.key)
        connected = self.app.active == s.key

        if connected:
            row.add_prefix(Gtk.Image(icon_name="network-vpn-symbolic", css_classes=["success"]))
        else:
            row.add_prefix(Gtk.Image(icon_name="network-server-symbolic"))

        if busy or job:
            text = {"connecting": "Menghubungkan", "disconnecting": "Memutuskan",
                    "deleting": "Menghapus"}.get(busy) or (job.step if job else "")
            row.add_suffix(Gtk.Label(label=f"{text}…", css_classes=["dim-label", "caption"]))
            row.add_suffix(spinner())
            if job:
                row.set_activatable(True)
                row.connect("activated", lambda *_: self.show_progress(job))
        elif connected:
            b = Gtk.Button(label="Putuskan", valign=Gtk.Align.CENTER,
                           css_classes=["destructive-action"])
            b.connect("clicked", lambda *_: self.app.disconnect_vpn(s.key))
            row.add_suffix(self._with_browser_button(b, s))
        elif s.status != "active":
            row.add_suffix(Gtk.Label(label=s.status, css_classes=["dim-label", "caption"]))
        elif ready:
            b = Gtk.Button(label="Hubungkan", valign=Gtk.Align.CENTER,
                           css_classes=["suggested-action"])
            b.connect("clicked", lambda *_: self.app.connect_vpn(s.key))
            row.add_suffix(self._with_browser_button(b, s))
        else:
            b = Gtk.Button(label="Pasang VPN", valign=Gtk.Align.CENTER,
                           tooltip_text="OpenVPN belum terpasang di VPS ini")
            b.connect("clicked", lambda *_: self._reinstall(s.key))
            row.add_suffix(b)

        if busy != "deleting":
            d = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER,
                           tooltip_text="Hapus VPS", css_classes=["flat"])
            d.connect("clicked", lambda *_: self.confirm_delete(s))
            row.add_suffix(d)
        return row

    def _with_browser_button(self, main_btn, s):
        """The row's main button with "Buka Browser VPN" under it, same width."""
        opening = s.key in self.app.opening
        b = Gtk.Button(label="Membuka…" if opening else "Buka Browser VPN",
                       sensitive=not opening,
                       tooltip_text="Buka Chrome yang lewat VPS ini. Hanya browser itu yang "
                                    "memakai VPN, aplikasi lain tetap pakai internet biasa.")
        b.connect("clicked", lambda *_: self.app.open_browser(s.key))
        main_btn.set_valign(Gtk.Align.FILL)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, homogeneous=True,
                      valign=Gtk.Align.CENTER, margin_top=8, margin_bottom=8)
        box.append(main_btn)
        box.append(b)
        return box

    def _reinstall(self, key):
        job = self.app.reinstall(key)
        if job:
            self.show_progress(job)

    def confirm_delete(self, s):
        dlg = Adw.AlertDialog(
            heading="Hapus VPS ini?",
            body=f"VPS {s.name} di {s.region.city} akan dihapus permanen dari akun "
                 f"{PROVIDERS[s.provider].name}. Tagihan berhenti setelah dihapus.")
        dlg.add_response("cancel", "Batal")
        dlg.add_response("delete", "Hapus")
        dlg.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_close_response("cancel")
        dlg.connect("response", lambda _d, r: r == "delete" and self.app.delete_server(s.key))
        dlg.present(self)

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=5))

    # ---- pages ---------------------------------------------------------------

    def show_create(self):
        self.nav.push(CreatePage(self))

    def show_progress(self, job):
        page = self.nav.get_visible_page()
        if isinstance(page, ProgressPage) and page.job is job:
            return
        self.nav.push(ProgressPage(self, job))

    def show_accounts(self):
        AccountsDialog(self).present(self)

    def show_about(self):
        about = Adw.AboutDialog(
            application_name="Vipiny", application_icon=APP_ID, version=VERSION,
            developer_name="Yandi Rohman", license_type=Gtk.License.MIT_X11,
            website="https://github.com/yandyrohman/vipiny",
            comments="VPN pribadi sekali klik: buat VPS, pasang OpenVPN, hubungkan.")
        about.present(self)


# ---- create page ----------------------------------------------------------

class CreatePage(Adw.NavigationPage):
    def __init__(self, win):
        super().__init__(title="VPN baru", tag="create")
        self.win = win
        self.app = win.app
        self.regions = []
        self.sizes = []
        self._req = 0

        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        page = Adw.PreferencesPage()
        view.set_content(page)
        self.set_child(view)

        group = Adw.PreferencesGroup(
            description="VPS baru dibuat di akunmu dan diberi tag \"vipiny\". "
                        "Biaya dihitung per jam oleh provider sampai VPS dihapus.")
        page.add(group)
        self.provider_ids = list(self.app.providers)
        self.provider_row = Adw.ComboRow(
            title="Provider",
            model=Gtk.StringList.new([self.app.providers[p].name for p in self.provider_ids]))
        self.provider_row.connect("notify::selected", lambda *_: self.load_regions())
        group.add(self.provider_row)

        self.region_row = Adw.ComboRow(title="Negara / kota", enable_search=True,
                                       model=Gtk.StringList.new([]))
        self.region_row.connect("notify::selected", lambda *_: self.load_sizes())
        group.add(self.region_row)

        self.size_row = Adw.ComboRow(title="Ukuran VPS", model=Gtk.StringList.new([]))
        self.size_row.connect("notify::selected", lambda *_: self.update_price())
        group.add(self.size_row)

        self.price_row = Adw.ActionRow(title="Perkiraan biaya", css_classes=["property"])
        group.add(self.price_row)

        self.create_btn = Gtk.Button(label="Buat & pasang VPN", halign=Gtk.Align.CENTER,
                                     css_classes=["pill", "suggested-action"], margin_top=12,
                                     sensitive=False)
        self.create_btn.connect("clicked", lambda *_: self.create())
        g2 = Adw.PreferencesGroup()
        g2.add(self.create_btn)
        page.add(g2)
        self.load_regions()

    def provider(self):
        i = self.provider_row.get_selected()
        return self.app.providers[self.provider_ids[i]] if i < len(self.provider_ids) else None

    def _busy(self, row, text):
        row.set_model(Gtk.StringList.new([text]))
        row.set_sensitive(False)
        self.create_btn.set_sensitive(False)

    def load_regions(self):
        prov = self.provider()
        if not prov:
            return
        self._req += 1
        req = self._req
        self._busy(self.region_row, "Memuat lokasi…")
        self._busy(self.size_row, "—")
        self.price_row.set_subtitle("")

        def done(regions):
            if req != self._req:
                return
            self.regions = regions
            self.region_row.set_model(Gtk.StringList.new(
                [f"{flag(r.country)} {r.city}" for r in regions]))
            self.region_row.set_sensitive(bool(regions))
            # Default to Singapore when available: closest to Indonesia.
            pick = next((i for i, r in enumerate(regions) if r.country == "SG"), 0)
            self.region_row.set_selected(pick)
            self.load_sizes()

        def failed(e):
            if req == self._req:
                self.region_row.set_model(Gtk.StringList.new(["Gagal memuat"]))
                self.win.toast(str(e))

        run_async(prov.regions, done, failed)

    def load_sizes(self):
        prov = self.provider()
        i = self.region_row.get_selected()
        if not prov or i >= len(self.regions):
            return
        self._req += 1
        req = self._req
        region = self.regions[i]
        self._busy(self.size_row, "Memuat ukuran…")

        def done(sizes):
            if req != self._req:
                return
            self.sizes = sizes
            if not sizes:
                self.size_row.set_model(Gtk.StringList.new(["Tidak ada ukuran tersedia"]))
                self.price_row.set_subtitle("")
                return
            self.size_row.set_model(Gtk.StringList.new(
                [f"${s.monthly:g}/bln · {s.short_label()}" for s in sizes]))
            self.size_row.set_sensitive(True)
            self.size_row.set_selected(0)
            self.update_price()
            self.create_btn.set_sensitive(True)

        def failed(e):
            if req == self._req:
                self.size_row.set_model(Gtk.StringList.new(["Gagal memuat"]))
                self.win.toast(str(e))

        run_async(lambda: prov.sizes(region.id), done, failed)

    def update_price(self):
        i = self.size_row.get_selected()
        if i < len(self.sizes):
            s = self.sizes[i]
            self.size_row.set_subtitle(s.label())
            self.price_row.set_subtitle(f"${s.hourly:.4f}/jam · maks ${s.monthly:g}/bulan")

    def create(self):
        prov = self.provider()
        r = self.regions[self.region_row.get_selected()]
        s = self.sizes[self.size_row.get_selected()]
        job = self.app.start_job(prov, r, s.id)
        self.win.nav.pop()
        self.win.show_progress(job)


# ---- progress page --------------------------------------------------------

class ProgressPage(Adw.NavigationPage):
    def __init__(self, win, job):
        super().__init__(title=f"{job.region.city}", tag="progress")
        self.win = win
        self.job = job
        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        page = Adw.PreferencesPage()
        view.set_content(page)
        self.set_child(view)

        self.status = Adw.StatusPage(icon_name=APP_ID, css_classes=["compact"])
        g0 = Adw.PreferencesGroup()
        g0.add(self.status)
        page.add(g0)
        self.steps_group = Adw.PreferencesGroup(title="Langkah")
        page.add(self.steps_group)
        self.steps_box = None

        log_group = Adw.PreferencesGroup()
        exp = Gtk.Expander(label="Log instalasi")
        self.log_view = Gtk.TextView(editable=False, monospace=True, cursor_visible=False,
                                     wrap_mode=Gtk.WrapMode.CHAR, css_classes=["log-view"])
        sw = Gtk.ScrolledWindow(min_content_height=200, child=self.log_view)
        exp.set_child(sw)
        log_group.add(exp)
        page.add(log_group)

        self.actions = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER, margin_top=12)
        g3 = Adw.PreferencesGroup()
        g3.add(self.actions)
        page.add(g3)

        self._log_len = 0
        self._cb = lambda _j: self.update()
        job.listeners.append(self._cb)
        self.connect("hidden", lambda *_: self._cb in job.listeners
                     and job.listeners.remove(self._cb))
        self.update()

    def update(self):
        job = self.job
        titles = {"running": "Menyiapkan VPN…", "done": "VPN siap dipakai",
                  "failed": "Gagal", "cancelled": "Dibatalkan"}
        self.status.set_title(titles[job.state])
        self.status.set_description(job.error if job.error else
                                    f"{job.provider.name} · {flag(job.region.country)} "
                                    f"{job.region.city}. Bisa ditinggal, proses jalan terus.")

        if self.steps_box:
            self.steps_group.remove(self.steps_box)
        self.steps_box = Gtk.ListBox(css_classes=["boxed-list"],
                                     selection_mode=Gtk.SelectionMode.NONE)
        for i, (text, ok) in enumerate(job.steps):
            row = Adw.ActionRow(title=text)
            last = i == len(job.steps) - 1
            if ok:
                row.add_prefix(Gtk.Image(icon_name="object-select-symbolic",
                                         css_classes=["success"]))
            elif last and job.state == "running":
                row.add_prefix(spinner())
            else:
                row.add_prefix(Gtk.Image(icon_name="dialog-error-symbolic",
                                         css_classes=["error"]))
            self.steps_box.append(row)
        self.steps_group.add(self.steps_box)

        buf = self.log_view.get_buffer()
        if len(job.log) > self._log_len:
            buf.insert(buf.get_end_iter(), "\n".join(job.log[self._log_len:]) + "\n")
            self._log_len = len(job.log)
            GLib.idle_add(lambda: self.log_view.scroll_to_iter(buf.get_end_iter(), 0, False,
                                                               0, 0) and False)

        child = self.actions.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            self.actions.remove(child)
            child = nxt
        if job.state == "done" and job.key:
            b = Gtk.Button(label="Hubungkan sekarang", css_classes=["pill", "suggested-action"])
            b.connect("clicked", lambda *_: (self.win.app.connect_vpn(job.key),
                                             self.win.nav.pop_to_tag("main")))
            self.actions.append(b)
        elif job.state == "failed" and job.key:
            b = Gtk.Button(label="Coba pasang lagi", css_classes=["pill"])
            b.connect("clicked", lambda *_: self._retry())
            self.actions.append(b)
        elif job.state == "running" and job.key:
            b = Gtk.Button(label="Batalkan & hapus VPS", css_classes=["pill", "destructive-action"])
            b.connect("clicked", lambda *_: (self.win.app.delete_server(job.key),
                                             self.win.nav.pop_to_tag("main")))
            self.actions.append(b)

    def _retry(self):
        job = self.win.app.reinstall(self.job.key)
        if job:
            self.win.nav.pop_to_tag("main")
            self.win.show_progress(job)


# ---- accounts dialog ------------------------------------------------------

TOKEN_GUIDE = {
    "digitalocean": [
        "Login ke cloud.digitalocean.com",
        "Di menu kiri paling bawah, klik <b>API</b>",
        "Di tab <b>Tokens</b>, klik <b>Generate New Token</b>",
        "Isi nama (misal <tt>vipiny</tt>) dan pilih masa berlaku",
        "Scopes: pilih <b>Full Access</b>, atau Custom dengan akses ke "
        "droplet, ssh_key, region, size, image, tag, account",
        "Klik <b>Generate Token</b>, lalu salin token <tt>dop_v1_…</tt> "
        "(cuma ditampilkan sekali)",
        "Tempel di kolom Token API di bawah, lalu tekan ✓",
    ],
    "vultr": [
        "Login ke my.vultr.com",
        "Buka <b>Account → API</b>",
        "Klik <b>Enable API</b> kalau belum aktif",
        "Di <b>Access Control</b>, tambahkan IP publik kamu (<tt>x.x.x.x/32</tt>) "
        "atau klik <b>Allow All IPv4</b>. Tanpa ini Vultr menolak request dari aplikasi",
        "Salin <b>API Key</b> yang tampil",
        "Tempel di kolom Token API di bawah, lalu tekan ✓",
    ],
}


class AccountsDialog(Adw.PreferencesDialog):
    def __init__(self, win):
        super().__init__(title="Akun API")
        self.win = win
        self.app = win.app
        page = Adw.PreferencesPage()
        self.add(page)
        self.groups = {}
        for pid, cls in PROVIDERS.items():
            url, hint = TOKEN_HELP[pid]
            group = Adw.PreferencesGroup(title=cls.name, description=hint)
            page.add(group)
            self.groups[pid] = (group, [])
            self._fill(pid, cls)

    def _guide(self, pid):
        url, _hint = TOKEN_HELP[pid]
        exp = Adw.ExpanderRow(title="Cara mendapatkan token",
                              subtitle="Langkah demi langkah",
                              expanded=pid not in self.app.providers)
        exp.add_prefix(Gtk.Image(icon_name="help-about-symbolic"))
        for i, text in enumerate(TOKEN_GUIDE[pid], 1):
            row = Adw.ActionRow(title=text, use_markup=True, title_lines=0)
            row.add_prefix(Gtk.Label(label=str(i), css_classes=["step-num", "numeric"],
                                     valign=Gtk.Align.CENTER))
            exp.add_row(row)
        link = Adw.ActionRow(title="Buka halaman token", subtitle=url, activatable=True)
        link.add_suffix(Gtk.Image(icon_name="adw-external-link-symbolic"))
        link.connect("activated", lambda *_: Gtk.UriLauncher.new(url).launch(
            self.win, None, None, None))
        exp.add_row(link)
        return exp

    def _fill(self, pid, cls):
        group, rows = self.groups[pid]
        for r in rows:
            group.remove(r)
        rows.clear()
        prov = self.app.providers.get(pid)
        if prov:
            row = Adw.ActionRow(title="Terhubung", subtitle="Memeriksa akun…")
            row.add_prefix(Gtk.Image(icon_name="object-select-symbolic",
                                     css_classes=["success"]))
            rm = Gtk.Button(label="Hapus token", valign=Gtk.Align.CENTER,
                            css_classes=["flat", "error"])
            rm.connect("clicked", lambda *_: self.remove(pid))
            row.add_suffix(rm)
            rows.append(row)
            run_async(prov.account, lambda acc: row.set_subtitle(acc or "OK"),
                      lambda e: row.set_subtitle(str(e)))
        rows.append(self._guide(pid))
        entry = Adw.PasswordEntryRow(title="Token API baru" if prov else "Token API",
                                     show_apply_button=True)
        entry.connect("apply", lambda e: self.save(pid, cls, e))
        rows.append(entry)
        for r in rows:
            group.add(r)

    def save(self, pid, cls, entry):
        token = entry.get_text().strip()
        if not token:
            return
        entry.set_sensitive(False)
        prov = cls(token)

        def done(acc):
            store.set_token(pid, token)
            self.app.providers[pid] = prov
            self.add_toast(Adw.Toast(title=GLib.markup_escape_text(
                f"{cls.name} terhubung: {acc}")))
            self._fill(pid, cls)
            self.app.refresh_servers()

        def failed(e):
            entry.set_sensitive(True)
            self.add_toast(Adw.Toast(title=GLib.markup_escape_text(str(e)), timeout=6))

        run_async(prov.account, done, failed)

    def remove(self, pid):
        store.clear_token(pid)
        self.app.providers.pop(pid, None)
        self.app.servers = [s for s in self.app.servers if s.provider != pid]
        self.app.server_errors.pop(pid, None)
        self._fill(pid, PROVIDERS[pid])
        self.app.changed()


def main():
    return VipinyApp().run(sys.argv)
