"""Top bar icon via StatusNotifierItem + com.canonical.dbusmenu, in pure Gio.

GTK4 can't load libappindicator (GTK3), so the protocol is spoken directly.
Ubuntu's "AppIndicator and KStatusNotifierItem" extension shows it.
"""

import os

from gi.repository import Gio, GLib

SNI_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <method name="Activate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="SecondaryActivate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="ContextMenu"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="Scroll"><arg name="delta" type="i" direction="in"/><arg name="orientation" type="s" direction="in"/></method>
    <signal name="NewIcon"/>
    <signal name="NewTitle"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus"><arg name="status" type="s"/></signal>
  </interface>
</node>
"""

MENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg type="i" name="parentId" direction="in"/>
      <arg type="i" name="recursionDepth" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="u" name="revision" direction="out"/>
      <arg type="(ia{sv}av)" name="layout" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" name="ids" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="a(ia{sv})" name="properties" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg type="i" name="id" direction="in"/>
      <arg type="s" name="name" direction="in"/>
      <arg type="v" name="value" direction="out"/>
    </method>
    <method name="Event">
      <arg type="i" name="id" direction="in"/>
      <arg type="s" name="eventId" direction="in"/>
      <arg type="v" name="data" direction="in"/>
      <arg type="u" name="timestamp" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg type="a(isvu)" name="events" direction="in"/>
      <arg type="ai" name="idErrors" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg type="i" name="id" direction="in"/>
      <arg type="b" name="needUpdate" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg type="ai" name="ids" direction="in"/>
      <arg type="ai" name="updatesNeeded" direction="out"/>
      <arg type="ai" name="idErrors" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated">
      <arg type="a(ia{sv})" name="updatedProps"/>
      <arg type="a(ias)" name="removedProps"/>
    </signal>
    <signal name="LayoutUpdated">
      <arg type="u" name="revision"/>
      <arg type="i" name="parent"/>
    </signal>
  </interface>
</node>
"""

SNI_PATH = "/StatusNotifierItem"
MENU_PATH = "/MenuBar"


class Tray:
    """items: list of dicts {label, enabled, callback} or None for a separator."""

    def __init__(self, icon_dir, icon_name, title):
        self.icon_dir = icon_dir
        self.icon_name = icon_name
        self.title = title
        self.tooltip = title
        self.items = []
        self.revision = 1
        self.bus = None
        self._ids = []
        self._name_id = 0
        self._watch_id = 0

    def start(self):
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        sni = Gio.DBusNodeInfo.new_for_xml(SNI_XML).interfaces[0]
        menu = Gio.DBusNodeInfo.new_for_xml(MENU_XML).interfaces[0]
        self._ids = [
            self.bus.register_object(SNI_PATH, sni, self._sni_call, self._sni_prop, None),
            self.bus.register_object(MENU_PATH, menu, self._menu_call, self._menu_prop, None),
        ]
        name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
        self._name_id = Gio.bus_own_name_on_connection(
            self.bus, name, Gio.BusNameOwnerFlags.NONE, None, None)
        self._service = name
        # Re-register whenever the watcher (gnome-shell extension) restarts.
        self._watch_id = Gio.bus_watch_name_on_connection(
            self.bus, "org.kde.StatusNotifierWatcher", Gio.BusNameWatcherFlags.NONE,
            self._on_watcher, None)

    def _on_watcher(self, conn, name, owner):
        conn.call("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher",
                  "org.kde.StatusNotifierWatcher", "RegisterStatusNotifierItem",
                  GLib.Variant("(s)", (self._service,)), None, Gio.DBusCallFlags.NONE,
                  -1, None, None)

    def stop(self):
        if not self.bus:
            return
        for i in self._ids:
            self.bus.unregister_object(i)
        if self._watch_id:
            Gio.bus_unwatch_name(self._watch_id)
        if self._name_id:
            Gio.bus_unown_name(self._name_id)
        self.bus = None

    # ---- public updates ----------------------------------------------------

    def set_icon(self, name):
        if name != self.icon_name:
            self.icon_name = name
            self._emit(SNI_PATH, "org.kde.StatusNotifierItem", "NewIcon")

    def set_tooltip(self, text):
        if text != self.tooltip:
            self.tooltip = text
            self._emit(SNI_PATH, "org.kde.StatusNotifierItem", "NewToolTip")

    def set_menu(self, items):
        self.items = items
        self.revision += 1
        self._emit(MENU_PATH, "com.canonical.dbusmenu", "LayoutUpdated",
                   GLib.Variant("(ui)", (self.revision, 0)))

    def _emit(self, path, iface, signal, params=None):
        if self.bus:
            self.bus.emit_signal(None, path, iface, signal, params)

    # ---- StatusNotifierItem ------------------------------------------------

    def _sni_prop(self, conn, sender, path, iface, prop):
        values = {
            "Category": GLib.Variant("s", "ApplicationStatus"),
            "Id": GLib.Variant("s", "vipiny"),
            "Title": GLib.Variant("s", self.title),
            "Status": GLib.Variant("s", "Active"),
            "WindowId": GLib.Variant("i", 0),
            "IconName": GLib.Variant("s", self.icon_name),
            "IconThemePath": GLib.Variant("s", self.icon_dir),
            "ItemIsMenu": GLib.Variant("b", True),
            "Menu": GLib.Variant("o", MENU_PATH),
            "ToolTip": GLib.Variant("(sa(iiay)ss)", (self.icon_name, [], self.title,
                                                    self.tooltip)),
        }
        return values.get(prop)

    def _sni_call(self, conn, sender, path, iface, method, params, invocation):
        if method in ("Activate", "SecondaryActivate", "ContextMenu"):
            first = next((i for i in self.items if i and i.get("enabled", True)), None)
            if method == "Activate" and first:
                GLib.idle_add(first["callback"])
        invocation.return_value(None)

    # ---- dbusmenu ----------------------------------------------------------

    def _item_props(self, idx):
        item = self.items[idx - 1]
        if item is None:
            return {"type": GLib.Variant("s", "separator")}
        return {"label": GLib.Variant("s", item["label"]),
                "enabled": GLib.Variant("b", item.get("enabled", True)),
                "visible": GLib.Variant("b", True)}

    def _layout(self):
        children = [GLib.Variant("(ia{sv}av)", (i, self._item_props(i), []))
                    for i in range(1, len(self.items) + 1)]
        root = {"children-display": GLib.Variant("s", "submenu")}
        return (0, root, children)

    def _menu_prop(self, conn, sender, path, iface, prop):
        return {
            "Version": GLib.Variant("u", 3),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
            "IconThemePath": GLib.Variant("as", [self.icon_dir]),
        }.get(prop)

    def _menu_call(self, conn, sender, path, iface, method, params, invocation):
        n = len(self.items)
        if method == "GetLayout":
            invocation.return_value(GLib.Variant("(u(ia{sv}av))",
                                                 (self.revision, self._layout())))
        elif method == "GetGroupProperties":
            ids = params.unpack()[0] or range(1, n + 1)
            out = [(i, self._item_props(i)) for i in ids if 1 <= i <= n]
            invocation.return_value(GLib.Variant("(a(ia{sv}))", (out,)))
        elif method == "GetProperty":
            i, name = params.unpack()
            props = self._item_props(i) if 1 <= i <= n else {}
            invocation.return_value(GLib.Variant("(v)", (props.get(name, GLib.Variant("s", "")),)))
        elif method == "Event":
            i, event, _data, _ts = params.unpack()
            if event == "clicked":
                self._activate(i)
            invocation.return_value(None)
        elif method == "EventGroup":
            for i, event, _data, _ts in params.unpack()[0]:
                if event == "clicked":
                    self._activate(i)
            invocation.return_value(GLib.Variant("(ai)", ([],)))
        elif method == "AboutToShow":
            invocation.return_value(GLib.Variant("(b)", (False,)))
        elif method == "AboutToShowGroup":
            invocation.return_value(GLib.Variant("(aiai)", ([], [])))
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)

    def _activate(self, i):
        if 1 <= i <= len(self.items) and self.items[i - 1]:
            GLib.idle_add(self.items[i - 1]["callback"])
