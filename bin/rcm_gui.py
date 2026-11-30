#!/usr/bin/env python3
"""GTK3 manager window for rcm: saved connections on the left, live sessions right."""
from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

import rcm  # noqa: E402
from rcm_help import help_topic as help_topic_gui  # noqa: E402

# VTE gives a real embedded terminal; when the system library is absent the
# terminal features fall back to launching an external terminal instead.
try:
    gi.require_version("Vte", "2.91")
    from gi.repository import Vte  # noqa: E402
    HAVE_VTE = True
except (ValueError, ImportError):
    HAVE_VTE = False

REFRESH_SECONDS = 4
STAGGER = 2  # seconds between launches when several are selected
CHIP_PRESS_MS = 180   # how long a clicked protocol chip stays pressed
# The icon view's machine: assets/machine.svg drawn at this size, and that
# drawing's screen (top edge, taskbar edge, drawing height) in its own units.
MACHINE_SIZE = (126, 105)
MACHINE_SCREEN = (7, 65, 100)
_machine_pixbuf = None

# background-image:none is needed or the theme's gradient paints over the colour.
CSS_TEMPLATE = """
button.{cls} {{ background-image: none; background-color: {bg};
                color: #ffffff; border-color: {edge}; }}
button.{cls}:hover {{ background-image: none; background-color: {hover}; }}
"""


def _shift(hex_colour: str, factor: float) -> str:
    try:
        r, g, b = (int(hex_colour[i:i + 2], 16) for i in (1, 3, 5))
    except (ValueError, IndexError):
        return hex_colour
    f = lambda v: max(0, min(255, int(v * factor)))
    return f"#{f(r):02x}{f(g):02x}{f(b):02x}"


_ACCENT = "#3584e4"   # replaced at startup by the theme's real accent


def resolve_colour(colour: str) -> str:
    """A protocol's colour as a literal hex, since Pango markup needs one."""
    colour = (colour or "").strip()
    return _ACCENT if not colour or colour == "accent" else colour


def protocol_badges(pids, registry, default_pid: str = "",
                    pressed: str = "") -> str:
    """Pango markup: one coloured chip per enabled protocol.

    The colour lives on the protocol, so the button and the chip are two views
    of the same setting rather than two settings to keep in sync. `pressed`
    draws that chip darker for a moment, the way a button sinks under a
    click -- colour only, so nothing beside it moves.
    """
    out = []
    for pid in pids:
        pr = registry.get(pid)
        if not pr:
            continue
        bg = resolve_colour(pr.color)
        fg = "#ffffff"
        if pid == pressed:
            bg, fg = _shift(bg, 0.62), "#e8e8e8"
        label = GLib.markup_escape_text(pr.label)
        if pid == default_pid:
            label = f"<u>{label}</u>"
        out.append(f'<span background="{bg}" foreground="{fg}"> {label} </span>')
    return " ".join(out)


def tile_chip_markup(proto, is_default: bool, pressed: bool = False) -> str:
    """One chip on an icon-view machine; `pressed` sinks it, colour only."""
    bg, fg = resolve_colour(proto.color), "#ffffff"
    if pressed:
        bg, fg = _shift(bg, 0.62), "#e8e8e8"
    name = GLib.markup_escape_text(proto.label)
    if is_default:
        name = f"<u>{name}</u>"
    return (f'<span background="{bg}" foreground="{fg}" size="small">'
            f' {name} </span>')


def machine_image() -> Gtk.Image:
    """The icon view's monitor, drawn once from assets/machine.svg.

    Falls back to the theme's computer icon if the SVG cannot be read, so a
    missing asset costs the picture, not the view.
    """
    global _machine_pixbuf
    if _machine_pixbuf is None:
        try:
            gi.require_version("GdkPixbuf", "2.0")
            from gi.repository import GdkPixbuf
            _machine_pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_size(
                str(rcm.BUNDLE / "assets" / "machine.svg"), *MACHINE_SIZE)
        except Exception:
            _machine_pixbuf = False
    if _machine_pixbuf:
        return Gtk.Image.new_from_pixbuf(_machine_pixbuf)
    image = Gtk.Image.new_from_icon_name("computer", Gtk.IconSize.DIALOG)
    image.set_pixel_size(MACHINE_SIZE[1])
    return image


def badge_ranges(pids, registry) -> list[tuple[int, int, str]]:
    """(first byte, end byte, pid) of each chip in protocol_badges' text."""
    ranges, pos = [], 0
    for pid in pids:
        pr = registry.get(pid)
        if not pr:
            continue
        if ranges:
            pos += 1                         # the space joining two chips
        size = len(f" {pr.label} ".encode())
        ranges.append((pos, pos + size, pid))
        pos += size
    return ranges


def protocol_css_class(pid: str) -> str:
    return "rcm-proto-" + re.sub(r"[^a-z0-9]+", "-", pid.lower()).strip("-")


def filter_css_class(pid: str) -> str:
    return protocol_css_class(pid).replace("rcm-proto-", "rcm-filter-", 1)


def build_protocol_css(protos, dark: bool = False) -> bytes:
    """One CSS rule per protocol that defines its own colour.

    Colours are config, so the stylesheet has to be generated rather than
    written: a user adding [protocol:anydesk] gets a coloured button with no
    code change. "accent" means fall through to the theme's suggested-action.
    """
    out = []
    for pr in protos.values():
        colour = (pr.color or "").strip()
        # Browse's filter chips: the protocol's colour as text, and filled
        # with it while on -- the same colour as its Connect button and its
        # chips, so a chip, a button and a filter read as one protocol.
        fill = colour if colour.startswith("#") else "@theme_selected_bg_color"
        # On a dark theme the deeper protocol colours (a grey, a purple)
        # sink into the button as text: lift them toward white, as text only.
        text = f"mix({fill}, #ffffff, 0.45)" if dark else fill
        out.append(f"button.{filter_css_class(pr.id)} label {{ color: {text}; "
                   f"font-weight: bold; }}\n"
                   f"button.{filter_css_class(pr.id)}:checked {{ "
                   f"background-image: none; background-color: {fill}; }}\n"
                   f"button.{filter_css_class(pr.id)}:checked label {{ "
                   f"color: #ffffff; }}\n")
        if not colour or colour == "accent" or not colour.startswith("#"):
            continue
        out.append(CSS_TEMPLATE.format(cls=protocol_css_class(pr.id), bg=colour,
                                       edge=_shift(colour, 0.8),
                                       hover=_shift(colour, 1.18)))
    # Pinned filter tabs sit flat: the theme's button padding would make a
    # second toolbar out of them. The slightly smaller font buys the last
    # few pixels -- the label is the floor of a button's height.
    # Tabs: flat and compact, but a readable size, and the ✕ has to look like
    # part of the tab rather than a stray icon floating beside it.
    out.append("button.rcm-tab { padding: 1px 8px; min-height: 0; "
               "font-size: 95%; }\n"
               "button.rcm-tab image { padding: 0; min-height: 0; }\n"
               "button.rcm-tabclose { padding: 1px 4px 1px 0px; min-height: 0; "
               "background-image: none; "
               "background-color: alpha(currentColor, 0.10); "
               "border-left-width: 0; }\n"
               "button.rcm-tabclose:hover { "
               "background-color: alpha(currentColor, 0.22); }\n"
               # The Connect row: 20% shorter than a stock button.
               "button.rcm-connect { padding-top: 1px; padding-bottom: 1px; "
               "padding-left: 0; padding-right: 0; min-height: 20px; }\n"
               # Live cards' Focus / Disconnect: just the icon, so the card
               # is one text line tall.
               "button.rcm-cardbtn { padding: 0 2px; min-height: 0; "
               "min-width: 0; }\n")
    # Group headings in the icon view read as bands, like the list's rows.
    out.append(".rcm-group-heading { background-color: alpha("
               "@theme_selected_bg_color, 0.16); padding: 2px 6px; }\n")
    return "".join(out).encode()


def pretty_key(binding: str) -> str:
    """'<Super><Alt>1' -> 'Super+Alt+1' (Win+Alt+1 on Windows). Empty stays empty."""
    return rcm.binding_label(binding)


_CSS_PROVIDER = None


def install_css(protos=None, widget=None) -> None:
    """Install the generated stylesheet, replacing the one installed before.

    Run again whenever the protocols or the theme change: the accent and
    whether the theme is dark are read from the theme each time.
    """
    # Pull the theme's real accent so "accent" protocols match their button.
    global _ACCENT, _CSS_PROVIDER
    dark = False
    if widget is not None:
        context = widget.get_style_context()
        ok, rgba = context.lookup_color("theme_selected_bg_color")
        if ok:
            _ACCENT = "#{:02x}{:02x}{:02x}".format(
                int(rgba.red * 255), int(rgba.green * 255), int(rgba.blue * 255))
        ok, bg = context.lookup_color("theme_bg_color")
        dark = ok and (0.299 * bg.red + 0.587 * bg.green + 0.114 * bg.blue) < 0.5
    prov = Gtk.CssProvider()
    prov.load_from_data(build_protocol_css(protos or {}, dark))
    screen = Gdk.Screen.get_default()
    if screen:
        if _CSS_PROVIDER is not None:
            Gtk.StyleContext.remove_provider_for_screen(screen, _CSS_PROVIDER)
        Gtk.StyleContext.add_provider_for_screen(
            screen, prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        _CSS_PROVIDER = prov


def set_dark(on: bool) -> None:
    """Ask the GTK theme for its dark variant, or for its usual self.

    Adwaita has both built into GTK itself, so the .exe needs no theme
    files; on Linux, `off` leaves a dark system theme dark.
    """
    settings = Gtk.Settings.get_default()
    if settings is not None:
        settings.set_property("gtk-application-prefer-dark-theme", bool(on))

# TreeStore columns. Checkboxes and selection are deliberately independent:
# the Connect buttons act on what is ticked, the context menu on what is
# highlighted, so you can queue up a set and still right-click something else.
(C_CHECK, C_MARK, C_NET, C_LABEL, C_HOST, C_USER, C_PROTOS, C_KEY, C_SEL,
 C_WEIGHT, C_STYLE) = range(11)

def protocols_safe() -> dict:
    """The protocol registry, or {} if the config is broken.

    The window must still open when protocols.conf is wrong -- otherwise the
    only tool for fixing it is unreachable.
    """
    try:
        return rcm.load_protocols()
    except rcm.ConfigError:
        return {}


def event_summary(record: dict) -> str:
    """One readable line for a log event; falls back to raw k=v pairs."""
    kind = record.get("kind", "")
    if kind == "script":
        base = record.get("script", "?")
        if "error" in record:
            return f"{base} — {record['error']}"
        code = record.get("exit_code")
        extra = f" ({record['transport']})" if record.get("transport") else ""
        return f"{base} — {'ok' if code == 0 else f'exit {code}'}{extra}"
    if kind == "send-script":
        return f"{record.get('script', '?')} typed into the terminal"
    if kind == "launch":
        text = f"{record.get('protocol', '?')} via {record.get('launcher', '?')}"
        if record.get("via"):
            text += f" (through {record['via']})"
        return text
    if kind == "terminal":
        return f"terminal opened ({record.get('transport', 'ssh')})"
    if kind == "probe":
        return "came up" if record.get("state") == "up" else "went down"
    if kind == "wake":
        return f"magic packet → {record.get('mac', '?')}"
    if kind == "via":
        return (f"tunnel 127.0.0.1:{record.get('local_port')} → "
                f"port {record.get('port')} (exit {record.get('exit_code')})")
    if kind == "pre-hook":
        return f"exit {record.get('exit_code')}: {record.get('command', '')}"
    if kind == "workspace":
        return f"{record.get('name')} — {record.get('members')} member(s)"
    return " ".join(f"{k}={v}" for k, v in record.items()
                    if k not in ("ts", "kind", "sel"))


def proto_label(pid: str) -> str:
    pr = protocols_safe().get(pid)
    return pr.label if pr else pid


class ShortcutButton(Gtk.Button):
    """Click, then press the combo. Gtk.accelerator_name emits exactly the
    "<Super><Alt>1" syntax Cinnamon's keybinding settings expect.

    A combination the desktop already acts on never arrives here: Cinnamon's
    own bindings, and on Windows the shell's Win+letter and Win+digit (Win+R
    opens Run instead). The button then just keeps waiting."""

    def __init__(self, binding: str = ""):
        super().__init__()
        self.binding = binding
        self.capturing = False
        self.super_down = False     # Windows: see PLATFORM.super_keycodes
        self.set_size_request(160, -1)
        self.refresh()
        self.connect("clicked", self.start)
        self.connect("key-press-event", self.on_key)
        self.connect("key-release-event", self.on_key_up)
        self.connect("focus-out-event", self.on_key_up)

    def refresh(self) -> None:
        if self.capturing:
            self.set_label("press keys…")
        else:
            self.set_label(pretty_key(self.binding) or "unset")

    def start(self, *_a) -> None:
        self.capturing = True
        self.super_down = False
        self.refresh()
        self.grab_focus()

    def on_key_up(self, _w, ev) -> bool:
        """The Windows key came up, or focus left with it possibly down
        (its release then goes to whatever took the focus)."""
        if (ev.type == Gdk.EventType.FOCUS_CHANGE
                or ev.hardware_keycode in rcm.PLATFORM.super_keycodes):
            self.super_down = False
        return False

    def on_key(self, _w, ev) -> bool:
        if not self.capturing:
            return False
        if ev.hardware_keycode in rcm.PLATFORM.super_keycodes:
            self.super_down = True
            return True
        name = Gdk.keyval_name(ev.keyval) or ""
        if name == "Escape":
            self.capturing = False
            self.refresh()
            return True
        if name in ("BackSpace", "Delete"):
            self.binding = ""
            self.capturing = False
            self.refresh()
            return True
        # Ignore bare modifiers -- wait for a real key to go with them.
        if name.startswith(("Shift", "Control", "Alt", "Super", "Meta", "Hyper", "ISO_")):
            return True
        mods = ev.state & Gtk.accelerator_get_default_mod_mask()
        keyval = ev.keyval
        # On Windows GDK names the key by what the modifiers make it type,
        # and leaves the Windows key out of the state: it was followed above.
        plain = rcm.PLATFORM.captured_key(ev.hardware_keycode)
        if plain:
            keyval = Gdk.unicode_to_keyval(ord(plain))
        if self.super_down:
            mods |= Gdk.ModifierType.SUPER_MASK
        if not Gtk.accelerator_valid(keyval, mods):
            return True
        self.binding = Gtk.accelerator_name(keyval, mods)
        self.capturing = False
        self.refresh()
        return True


class Win(Gtk.Window):
    def __init__(self):
        super().__init__(title="Remote Connections")
        self.set_default_size(1080, 600)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.add(outer)

        hb = Gtk.HeaderBar(title="Remote Connections", show_close_button=True)
        hb.set_subtitle(str(rcm.RDP_DIR))
        self.set_titlebar(hb)

        b = Gtk.Button.new_from_icon_name("list-add-symbolic", Gtk.IconSize.BUTTON)
        b.set_tooltip_text("New connection")
        b.connect("clicked", lambda *_: self.edit_dialog(None))
        hb.pack_start(b)

        b = Gtk.Button.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.BUTTON)
        b.set_tooltip_text("Refresh — re-read the files and re-probe the network")
        b.connect("clicked", lambda *_: (self.reload(), self.reprobe()))
        hb.pack_end(b)

        # Layout switcher (design 6c): a popover of radio rows, one per layout,
        # each with a one-line description. The choice persists as `layout =`
        # in ui.conf. Layouts not yet built in this branch are insensitive.
        self.ui_state = rcm.load_ui_state()
        set_dark(self.ui_state["dark"])     # before anything is drawn light
        # Copy/paste holds real objects, not text: it survives a reload and
        # knows the difference between a group and its members.
        self.clipboard = {"conns": [], "groups": []}
        # Groups the operator folded away, by full path; survives reloads.
        self.collapsed_groups: set[str] = set()
        self.layout_button = Gtk.MenuButton()
        self.layout_button.set_tooltip_text("Window layout — saved in ui.conf")
        self.layout_label = Gtk.Label(label=f"Layout: {self.ui_state['layout'].title()} ▾")
        self.layout_button.add(self.layout_label)
        self.layout_button.set_popover(self.build_layout_popover())
        hb.pack_end(self.layout_button)


        # Tab strip (design 7a): pinned filter queries shared by every layout.
        # "All" is permanent; Ctrl+T (or ＋) pins the current filter; ✕ closes.
        self.query_group = ""
        self.query_text = ""
        self.tab_strip = Gtk.Box(spacing=2)
        self.tab_strip.set_border_width(2)
        outer.pack_start(self.tab_strip, False, False, 0)
        self.rebuild_tab_strip()

        # The window body is owned by the active layout; switching layouts
        # rebuilds this container and nothing else (headerbar, tab strip and
        # status bar are the shared shell).
        self.layout_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.pack_start(self.layout_container, True, True, 0)
        self.current_layout = None

        # Status bar: transient messages left, standing config-health warnings
        # right (fed by rcm.config_health(), same source as the Setup badge).
        status_row = Gtk.Box(spacing=10)
        status_row.set_margin_start(10)
        status_row.set_margin_end(10)
        status_row.set_margin_bottom(6)
        self.status = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        status_row.pack_start(self.status, True, True, 0)
        self.health_label = Gtk.Label(xalign=1, ellipsize=Pango.EllipsizeMode.END)
        status_row.pack_end(self.health_label, False, False, 0)
        outer.pack_start(status_row, False, False, 0)

        self.connect("key-press-event", self.on_window_key)

        self.apply_layout(self.ui_state["layout"])
        self.start_prober()
        GLib.timeout_add_seconds(REFRESH_SECONDS, self._tick)

    LAYOUT_DESCRIPTIONS = {
        "browse": "filter, list, sidebar toggle · live sessions as cards",
        "inspector": "read-only audit of credentials and config",
        "classic": "the original window",
    }
    IMPLEMENTED_LAYOUTS = rcm.LAYOUTS

    def build_layout_popover(self) -> Gtk.Popover:
        popover = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_border_width(8)
        group_button = None
        for layout_id in rcm.LAYOUTS:
            row = Gtk.RadioButton.new_from_widget(group_button)
            group_button = group_button or row
            label = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            title = Gtk.Label(xalign=0, label=layout_id.title())
            desc = Gtk.Label(xalign=0)
            desc.set_markup(f"<small>{self.LAYOUT_DESCRIPTIONS[layout_id]}</small>")
            desc.get_style_context().add_class("dim-label")
            label.pack_start(title, False, False, 0)
            label.pack_start(desc, False, False, 0)
            row.add(label)
            row.set_active(layout_id == self.ui_state["layout"])
            row.set_sensitive(layout_id in self.IMPLEMENTED_LAYOUTS)
            row.connect("toggled", self.on_layout_chosen, layout_id)
            box.pack_start(row, False, False, 2)
        box.pack_start(Gtk.Separator(), False, False, 4)
        dark_row = Gtk.Box(spacing=12)
        dark_label = Gtk.Label(xalign=0, label="Dark mode")
        dark_row.pack_start(dark_label, True, True, 0)
        self.dark_switch = Gtk.Switch()
        self.dark_switch.set_active(self.ui_state["dark"])
        self.dark_switch.set_tooltip_text("The theme's dark variant — saved as "
                                          "dark = in ui.conf")
        self.dark_switch.connect("notify::active", self.on_dark_toggled)
        dark_row.pack_start(self.dark_switch, False, False, 0)
        box.pack_start(dark_row, False, False, 2)
        logs_row = Gtk.ModelButton(label="Logs…")
        logs_row.connect("clicked", lambda *_: (popover.popdown(), self.show_logs()))
        setup_row = Gtk.ModelButton(label="Setup…")
        setup_row.connect("clicked", lambda *_: (popover.popdown(), self.on_setup()))
        box.pack_start(Gtk.Separator(), False, False, 4)
        box.pack_start(logs_row, False, False, 0)
        box.pack_start(setup_row, False, False, 0)
        foot = Gtk.Label(xalign=0)
        foot.set_markup("<small>saved as <tt>layout =</tt> and <tt>dark =</tt> "
                        "in ui.conf</small>")
        foot.get_style_context().add_class("dim-label")
        foot.set_margin_top(6)
        box.pack_start(foot, False, False, 0)
        box.show_all()
        popover.add(box)
        return popover

    @help_topic_gui("dark-mode", "Dark mode", ("dark", "theme", "night"),
                    section="The window")
    def on_dark_toggled(self, switch, _param) -> None:
        """Layout ▸ Dark mode switches the window to its theme's dark variant.

        It is GTK's own dark Adwaita, so every dialog follows, and it is
        saved as `dark = on` in ui.conf for the next start. Off leaves the
        theme as it is: on Linux a dark system theme stays dark either way.
        The colours the manager adds itself — the accent, the group bands,
        the filter chips' text — are rebuilt for the new background.
        """
        on = switch.get_active()
        if on == self.ui_state["dark"]:
            return
        self.ui_state["dark"] = on
        rcm.save_ui_state(self.ui_state)
        set_dark(on)
        install_css(protocols_safe(), self)
        self.apply_layout(self.ui_state["layout"])
        self.say(f"dark mode {'on' if on else 'off'} — saved in ui.conf")

    def on_layout_chosen(self, radio, layout_id: str) -> None:
        if not radio.get_active() or layout_id == self.ui_state["layout"]:
            return
        self.ui_state["layout"] = layout_id
        rcm.save_ui_state(self.ui_state)
        self.layout_label.set_text(f"Layout: {layout_id.title()} ▾")
        self.apply_layout(layout_id)
        self.say(f"layout switched to {layout_id} — saved in ui.conf")

    def rebuild_tab_strip(self) -> None:
        for child in self.tab_strip.get_children():
            child.destroy()

        def add_tab(label: str, group: str, text: str, closable: bool):
            active = (group, text) == (self.query_group, self.query_text)
            shown = label if len(label) <= 16 else label[:16] + ".."
            button = Gtk.ToggleButton(label=shown)
            button.rcm_tab_key = (group, text)
            button.get_style_context().add_class("rcm-tab")
            if closable:
                button.set_tooltip_text(f"{label}\ndouble-click renames · "
                                        "middle-click closes")
            button.set_active(active)
            button.connect("toggled", self.on_tab_toggled, group, text)
            button.connect("button-press-event", self.on_tab_pressed,
                           label, closable)
            if not closable:
                self.tab_strip.pack_start(button, False, False, 0)
                return
            # The ✕ is a SIBLING: a button nested inside a button never
            # receives the click — the outer toggle eats it (seen in the
            # wild as "tabs can't be closed").
            close = Gtk.Button.new_from_icon_name("window-close-symbolic",
                                                  Gtk.IconSize.MENU)
            close.get_style_context().add_class("rcm-tab")
            close.get_style_context().add_class("rcm-tabclose")
            close.set_tooltip_text(f"Close tab {label!r}")
            close.connect("clicked", self.on_tab_closed, label)
            pair = Gtk.Box()
            pair.get_style_context().add_class("linked")
            pair.pack_start(button, False, False, 0)
            pair.pack_start(close, False, False, 0)
            self.tab_strip.pack_start(pair, False, False, 0)

        add_tab("All", "", "", closable=False)
        for label, group, text in self.ui_state.get("tabs", []):
            add_tab(label, group, text, closable=True)
        pin = Gtk.Button.new_from_icon_name("list-add-symbolic", Gtk.IconSize.MENU)
        pin.set_relief(Gtk.ReliefStyle.NONE)
        pin.get_style_context().add_class("rcm-tab")
        pin.set_tooltip_text("Pin the current filter as a tab (Ctrl+T)")
        pin.connect("clicked", lambda *_: self.pin_current_query())
        self.tab_strip.pack_start(pin, False, False, 0)
        self.tab_strip.show_all()

    def on_tab_pressed(self, button, event, label: str, closable: bool):
        if not closable:
            return False
        if event.button == 2:                          # middle-click closes
            self.on_tab_closed(button, label)
            return True
        if event.button == 1 and event.type == Gdk.EventType._2BUTTON_PRESS:
            new_label = self._ask_text("Rename tab", "Tab name", label)
            if new_label and new_label != label:
                if any(t[0] == new_label for t in self.ui_state["tabs"]):
                    self.say(f"tab {new_label!r} already exists")
                    return True
                self.ui_state["tabs"] = [
                    (new_label if l == label else l, g, x)
                    for l, g, x in self.ui_state["tabs"]]
                rcm.save_ui_state(self.ui_state)
                self.rebuild_tab_strip()
            return True
        return False

    def on_tab_toggled(self, button, group: str, text: str) -> None:
        if getattr(self, "_tab_syncing", False):
            return
        if not button.get_active():
            # Re-activate: the strip behaves like radio tabs, one always active.
            if (group, text) == (self.query_group, self.query_text):
                self._tab_syncing = True
                button.set_active(True)
                self._tab_syncing = False
            return
        self.query_group, self.query_text = group, text
        self.sync_tab_states()
        self.reload()

    def sync_tab_states(self) -> None:
        """Reflect the filter in the toggles without recreating them.

        Rebuilding the strip on activation destroyed the button between the
        two presses of a double-click, so the rename gesture could never
        pair up. Structure changes (pin, close, rename) still rebuild.
        """
        if getattr(self, "tab_strip", None) is None:
            return
        self._tab_syncing = True
        try:
            todo = list(self.tab_strip.get_children())
            while todo:
                wdg = todo.pop()
                if isinstance(wdg, Gtk.ToggleButton):
                    wdg.set_active(getattr(wdg, "rcm_tab_key", None)
                                   == (self.query_group, self.query_text))
                elif isinstance(wdg, Gtk.Box):
                    todo += wdg.get_children()
        finally:
            self._tab_syncing = False

    def on_tab_closed(self, _button, label: str) -> None:
        self.ui_state["tabs"] = [t for t in self.ui_state["tabs"] if t[0] != label]
        rcm.save_ui_state(self.ui_state)
        if not any((g, x) == (self.query_group, self.query_text)
                   for _l, g, x in self.ui_state["tabs"]):
            self.query_group = self.query_text = ""
        self.rebuild_tab_strip()
        self.reload()

    def pin_current_query(self) -> None:
        """Ctrl+T: the current group/text filter becomes a persistent tab.

        Tabs rename on double-click, close on their ✕ or a middle-click, and
        show at most 16 characters — the tooltip carries the full name.
        """
        if not (self.query_group or self.query_text):
            self.say("nothing to pin — the All tab is already permanent")
            return
        label = self.query_text or self.query_group.rsplit("/", 1)[-1]
        if any(t[0] == label for t in self.ui_state["tabs"]):
            self.say(f"tab {label!r} already exists")
            return
        self.ui_state["tabs"].append((label, self.query_group, self.query_text))
        rcm.save_ui_state(self.ui_state)
        self.rebuild_tab_strip()
        self.say(f"pinned {label!r} — tabs live in ui.conf")

    def on_window_key(self, _widget, event) -> bool:
        key_name = Gdk.keyval_name(event.keyval)
        if key_name == "F1":
            focused = self.get_focus()
            self.show_help(getattr(focused, "rcm_help_topic", "") if focused
                           else "")
            return True
        if (event.state & Gdk.ModifierType.CONTROL_MASK) and \
                key_name in ("t", "T"):
            self.pin_current_query()
            return True
        if event.state & Gdk.ModifierType.CONTROL_MASK:
            if key_name in ("c", "C"):
                self.copy_selection()
                return True
            if key_name in ("v", "V"):
                self.paste_clipboard_here()
                return True
            if key_name in ("d", "D"):
                self.duplicate_selection()
                return True
            if key_name in ("e", "E"):
                self.on_edit()
                return True
        if key_name == "Delete" and not isinstance(self.get_focus(),
                                                   (Gtk.Entry, Gtk.TextView)):
            # The window sees the key before the focused widget does, so the
            # sidebar's own handler never ran: ask who has focus first.
            if self.get_focus() is getattr(self, "sidebar", None):
                return self.delete_selected_group()
            self.on_delete()
            return True
        return False

    def delete_selected_group(self) -> bool:
        """Delete whichever group the sidebar has highlighted, if any."""
        if getattr(self, "sidebar", None) is None:
            return False
        model, it = self.sidebar.get_selection().get_selected()
        if not it:
            return False
        key = model[it][1]
        if not key or key.startswith(("tag:", "workspace:",
                                      self.SIDEBAR_HEADER)):
            return False
        self.delete_group(key)
        return True

    def duplicate_selection(self) -> None:
        """Ctrl+D: a copy beside each selected connection or group."""
        rows = self.selected_rows_for_copy()
        if not rows["conns"] and not rows["groups"]:
            self.say("select something to duplicate")
            return
        made: list[str] = []
        try:
            for c in rows["conns"]:
                made += rcm.paste_into(c.group, [c], [])
            for group in rows["groups"]:
                parent = group.rsplit("/", 1)[0] if "/" in group else ""
                made += rcm.paste_into(parent, [], [group])
        except (OSError, ValueError) as problem:
            self._dialog(Gtk.MessageType.ERROR, "Cannot duplicate",
                         str(problem))
            return
        rcm.gen_launcher()
        self.reload()
        self.select_after_paste(made)
        self.say(f"duplicated {len(made)} item(s) — "
                 + ", ".join(name.rsplit("/", 1)[-1] for name in made[:3])
                 + ("…" if len(made) > 3 else ""))

    @help_topic_gui("copy-paste-keys", "Copy and paste in the list",
                    ("ctrl+c", "ctrl+v", "copy", "paste", "duplicate"),
                    section="Connections")
    def copy_selection(self) -> None:
        """Ctrl+C copies the highlighted rows; Ctrl+V pastes into where you are.

        Whole groups copy with everything under them. Paste always means
        "inside the target": the group selected in the sidebar, else the
        group of the highlighted row, else the top level — the same rule
        whether you copied a connection or a group, and whether the target is
        the place you copied from or another one. Nothing is ever
        overwritten; a name already in use becomes "(copy)", then "(copy 2)".

        **Ctrl+D** is the neighbour gesture: it duplicates the selection
        beside itself without touching the clipboard. **Delete** removes the
        selection, **Ctrl+E** edits the highlighted connection.

        The selection also lands on the system clipboard as plain text, which
        is handy for pasting a host list into a ticket.
        """
        rows = self.selected_rows_for_copy()
        if not rows["conns"] and not rows["groups"]:
            self.say("nothing selected to copy")
            return
        self.clipboard = rows
        text = "\n".join([g for g in rows["groups"]]
                         + [c.sel for c in rows["conns"]])
        Gtk.Clipboard.get_default(Gdk.Display.get_default()).set_text(text, -1)
        parts = []
        if rows["conns"]:
            parts.append(f"{len(rows['conns'])} connection(s)")
        if rows["groups"]:
            parts.append(f"{len(rows['groups'])} group(s)")
        self.say("copied " + " and ".join(parts) + " — Ctrl+V pastes into "
                 "the selected group")

    def selected_rows_for_copy(self) -> dict:
        """Highlighted rows split into whole groups and loose connections.

        A group row copies as a group (its subtree comes along), so its
        members are not also listed individually.
        """
        out = {"conns": [], "groups": []}
        if self.tree is None:
            # Icon view: tiles are connections; whole groups are copied from
            # the sidebar's right-click menu instead.
            out["conns"] = self.selected_tiles()
            return out
        model, paths = self.tree.get_selection().get_selected_rows()
        picked_groups: list[str] = []
        for path in paths:
            it = model.get_iter(path)
            if not model[it][C_SEL]:
                group = self.group_of_row(model, it)
                if group:
                    picked_groups.append(group)
        for path in paths:
            it = model.get_iter(path)
            sel = model[it][C_SEL]
            if not sel:
                continue
            c = rcm.find(sel)
            if c and not any(c.group == g or c.group.startswith(g + "/")
                             for g in picked_groups):
                out["conns"].append(c)
        out["groups"] = picked_groups
        return out

    def group_of_row(self, model, it) -> str:
        """Full group path of a heading row, rebuilt from its ancestors."""
        parts = []
        node = it
        while node is not None:
            if not model[node][C_SEL]:
                label = model[node][C_LABEL]
                parts.append(re.sub(r"<[^>]+>", "", label).strip())
            node = model.iter_parent(node)
        return "/".join(reversed([p for p in parts if p]))

    def paste_target_group(self) -> str:
        """Where a paste lands: sidebar group, else the highlighted row's."""
        query = getattr(self, "query_group", "")
        if query and not query.startswith(("tag:", "workspace:",
                                           self.SIDEBAR_HEADER)):
            return query
        if self.tree is not None:
            model, paths = self.tree.get_selection().get_selected_rows()
            if paths:
                it = model.get_iter(paths[0])
                sel = model[it][C_SEL]
                if sel:
                    c = rcm.find(sel)
                    return c.group if c else ""
                return self.group_of_row(model, it)
        return ""

    def paste_clipboard_here(self) -> None:
        board = getattr(self, "clipboard", None)
        if not board or (not board["conns"] and not board["groups"]):
            self.say("clipboard is empty — Ctrl+C copies the selection first")
            return
        target = self.paste_target_group()
        # One rule, whatever is on the clipboard and wherever you are: paste
        # puts things INSIDE the selected group. "Beside this one" is Ctrl+D.
        try:
            made = rcm.paste_into(target, board["conns"], board["groups"])
        except (OSError, ValueError) as problem:
            self._dialog(Gtk.MessageType.ERROR, "Cannot paste", str(problem))
            return
        rcm.gen_launcher()
        self.reload()
        # Land the selection on what was just created: it shows the result,
        # and it keeps the paste target put for a second Ctrl+V (reload
        # clears the selection, which would silently retarget the top level).
        self.select_after_paste(made)
        where = target or "the top level"
        self.say(f"pasted {len(made)} item(s) into {where}"
                 + (f" — {made[0].rsplit('/', 1)[-1]}" if len(made) == 1
                    else ""))

    def select_after_paste(self, made: list[str]) -> None:
        wanted = set(made)
        if getattr(self, "icon_box", None) is not None:
            for flow in getattr(self, "icon_flows", []) or []:
                flow.unselect_all()
                for child in flow.get_children():
                    if getattr(child, "rcm_sel", "") in wanted:
                        flow.select_child(child)
            return
        if self.tree is None:
            return
        selection = self.tree.get_selection()
        selection.unselect_all()
        self.tree.expand_all()

        def walk(it):
            while it is not None:
                sel = self.store[it][C_SEL]
                if sel in wanted or (not sel and
                                     self.group_of_row(self.store, it) in wanted):
                    selection.select_iter(it)
                walk(self.store.iter_children(it))
                it = self.store.iter_next(it)
        walk(self.store.get_iter_first())

    def connection_matches_query(self, c) -> bool:
        query = self.query_group
        if query.startswith("tag:"):
            if query[len("tag:"):] not in c.tags:
                return False
        elif query.startswith("workspace:"):
            if c.sel not in getattr(self, "workspace_filter_members", ()):
                return False
        elif query and not (c.group == query or
                            c.group.startswith(query + "/")):
            return False
        return self.parsed_query().matches(c)

    def parsed_query(self) -> "rcm.Query":
        """The filter box's text as a query, parsed once per text."""
        if getattr(self, "_query_source", None) != self.query_text:
            self._query = rcm.parse_query(self.query_text)
            self._query_source = self.query_text
        return self._query

    def refresh_health(self) -> None:
        problems = rcm.config_health()
        if not problems:
            self.health_label.set_text("")
            return
        worst = problems[0]
        colour = "#c04040" if worst.severity == "error" else "#b5890a"
        extra = f"  (+{len(problems) - 1} more)" if len(problems) > 1 else ""
        self.health_label.set_markup(
            f'<span foreground="{colour}">⚠ {GLib.markup_escape_text(worst.message)}'
            f'{extra}</span>')
        self.health_label.set_tooltip_text("\n".join(w.message for w in problems))


    # ------------------------------------------------------------------ #
    # layout engine: five window arrangements over the same shell
    # ------------------------------------------------------------------ #
    def reset_body_references(self) -> None:
        """Destroy the body and forget every widget reference into it.

        The 4s live timer keeps firing while Setup or the first-run checklist
        is showing; anything still pointing at a destroyed widget is a crash
        waiting for the next tick.
        """
        for child in self.layout_container.get_children():
            child.destroy()
        for name in ("tree", "store", "slist", "sstore", "button_box", "sidebar",
                     "setup_badge", "filter_entry", "inspector_store",
                     "cockpit_cards", "cards_revealer", "select_all_check",
                     "icon_box", "details_grid", "details_title",
                     "details_edit"):
            setattr(self, name, None)

    def apply_layout(self, layout_id: str) -> None:
        """Tear down the body and rebuild it as the chosen layout."""
        if layout_id not in rcm.LAYOUTS:
            layout_id = "classic"
        self.reset_body_references()
        self.tree = None
        self.store = None
        self.slist = None
        self.sstore = None
        self.button_box = None
        self.sidebar = None
        self.setup_badge = None
        self.filter_entry = None
        self.inspector_store = None
        self.cockpit_cards = None
        self.flat_list = layout_id == "browse"
        self.highlight_matches = layout_id == "browse"
        self.current_layout = layout_id
        if not rcm.conns_cached(refresh=True) and \
                not getattr(self, "first_run_skipped", False):
            self.show_tab_strip(False)
            self.layout_container.pack_start(self.build_first_run(), True, True, 0)
            self.layout_container.show_all()
            return
        builder = getattr(self, f"build_{layout_id}_layout")
        self.show_tab_strip(True)
        self.layout_container.pack_start(builder(), True, True, 0)
        self.layout_container.show_all()
        self.reload()

    def show_tab_strip(self, visible: bool) -> None:
        """Pinned filters belong to the connection list, so they go with it.

        Setup, Logs and the first-run checklist are not filtered views; a tab
        row floating above them looked like window furniture rather than part
        of the list it filters.
        """
        if getattr(self, "tab_strip", None) is None:
            return
        self.tab_strip.set_no_show_all(not visible)
        self.tab_strip.set_visible(visible)

    @help_topic_gui("first-run", "The first-run checklist",
                    ("first run", "setup", "empty", "checklist"),
                    section="The window")
    def build_first_run(self):
        """With zero connections the window opens as a setup checklist.

        Each step reports its real state — detected clients by name,
        shortcuts installed or not, a DEFAULT credential present or missing —
        and its button does the actual work: Detect scans for the configured
        protocols' programs (recording an exe it finds, like `rcm detect
        --write`), the others open the matching dialog. Create a connection
        or import a CSV and the checklist gives way to the list; Skip shows
        the empty list without nagging again this run. Everything here is
        also a plain config file.
        """
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        outer.set_border_width(28)
        title = Gtk.Label()
        title.set_markup("<big><b>Set up your hub</b></big>")
        outer.pack_start(title, False, False, 0)
        progress = Gtk.Label()
        progress.get_style_context().add_class("dim-label")
        outer.pack_start(progress, False, False, 0)

        detected = self.detect_installed_clients(scan=False)
        shortcuts_in = rcm.shortcuts_installed()
        general_keys = ", ".join(pretty_key(binding) for binding
                                 in rcm.load_shortcuts()[0].values() if binding)
        have_default = bool(rcm.secret_get("DEFAULT"))
        have_conns = bool(rcm.conns_cached())

        steps = (
            (bool(detected),
             "Detect installed clients"
             + (f" — found {', '.join(detected)}" if detected else ""),
             "Detect…", self.on_first_run_detect),
            (shortcuts_in, "Install keyboard shortcuts"
             + (f" — {general_keys}" if general_keys else ""),
             "Install…", self.on_first_run_shortcuts),
            (have_default, "Set default credentials — stored in the keyring",
             "Set…", lambda: (self.on_credentials(),
                              self.apply_layout(self.ui_state["layout"]))),
            (have_conns, "Create your first connection",
             "New…", lambda: (self.edit_dialog(None),
                              self.apply_layout(self.ui_state["layout"]))),
            (have_conns, "…or import a CSV — group,name,host,user,port",
             "Import…", lambda: (self.on_import(),
                                 self.apply_layout(self.ui_state["layout"]))),
        )
        done = sum(1 for state, *_ in steps if state)
        progress.set_markup(f"<small>{done} of {len(steps)} done — everything "
                            "here is also a plain config file</small>")
        for state, text, button_label, action in steps:
            row = Gtk.Box(spacing=10)
            mark = Gtk.Label(label="✓" if state else "○")
            row.pack_start(mark, False, False, 0)
            label = Gtk.Label(xalign=0, label=text)
            label.set_line_wrap(True)
            row.pack_start(label, True, True, 0)
            button = Gtk.Button(label=button_label)
            button.connect("clicked", lambda _b, act=action: act())
            row.pack_start(button, False, False, 0)
            outer.pack_start(row, False, False, 0)

        skip = Gtk.Button(label="Skip — show me the empty list")
        skip.set_relief(Gtk.ReliefStyle.NONE)

        def on_skip(*_a):
            self.first_run_skipped = True
            self.apply_layout(self.ui_state["layout"])
        skip.connect("clicked", on_skip)
        outer.pack_start(skip, False, False, 8)
        outer.set_halign(Gtk.Align.CENTER)
        outer.set_valign(Gtk.Align.CENTER)
        return outer

    def detect_installed_clients(self, scan: bool) -> list[str]:
        """Client names that resolve; scan=True also walks detect paths."""
        found: list[str] = []
        for proto in protocols_safe().values():
            for tmpl in proto.launchers.values():
                exe = rcm.launcher_exe(proto, tmpl)
                if exe and (shutil.which(exe) or Path(exe).is_file()):
                    name = Path(exe).name
                    if name not in found:
                        found.append(name)
            if scan and not proto.exe:
                candidates = rcm.protocol_detect(proto)
                if candidates and Path(candidates[0]).name not in found:
                    found.append(Path(candidates[0]).name)
        return found

    def on_first_run_detect(self) -> None:
        """Scan for clients; record a found exe like `rcm detect --write`."""
        self.say("detecting installed clients…")

        def worker():
            wrote = []
            protos = rcm.load_protocols()
            for proto in protos.values():
                if proto.exe:
                    continue
                candidates = rcm.protocol_detect(proto)
                if candidates:
                    proto.exe = str(candidates[0])
                    parts = candidates[0].parts
                    if "drive_c" in parts:
                        proto.env["WINEPREFIX"] = str(
                            Path(*parts[:parts.index("drive_c")]))
                    wrote.append(f"{proto.id}: {candidates[0]}")
            if wrote:
                rcm.save_protocols(protos)
            names = self.detect_installed_clients(scan=False)
            message = (f"found {', '.join(names)}" if names
                       else "no configured clients found")
            if wrote:
                message += " · recorded " + "; ".join(wrote)

            def apply():
                self.say(message)
                self.apply_layout(self.ui_state["layout"])
            GLib.idle_add(apply)
        threading.Thread(target=worker, daemon=True).start()

    def install_shortcuts(self) -> tuple[int, list[str]]:
        """shortcuts_install with the platform's answer surfaced, not raised."""
        try:
            return rcm.shortcuts_install()
        except rcm.PlatformError as sorry:
            self.say(str(sorry))
            return 0, [str(sorry)]

    def install_shortcuts_and_say(self, done: str = "installed") -> None:
        count, warnings = self.install_shortcuts()
        self.say(f"{count} shortcut(s) {done}"
                 + (f" — {warnings[0]}" if warnings else ""))

    def on_first_run_shortcuts(self) -> None:
        self.install_shortcuts_and_say()
        self.apply_layout(self.ui_state["layout"])

    def build_classic_layout(self):
        """The pre-redesign window, kept selectable for continuity."""
        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        paned.set_position(660)

        # ---- left: saved connections ---------------------------------------- #
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        left.set_border_width(8)
        paned.pack1(left, True, False)

        head = Gtk.Box(spacing=6)
        lbl = Gtk.Label(xalign=0)
        lbl.set_markup("<b>Saved sessions</b>")
        head.pack_start(lbl, False, False, 0)
        self.count_lbl = Gtk.Label(xalign=0)
        self.count_lbl.get_style_context().add_class("dim-label")
        head.pack_start(self.count_lbl, False, False, 0)
        left.pack_start(head, False, False, 0)

        self.store = Gtk.TreeStore(bool, str, str, str, str, str, str, str, str,
                                   int, int)
        self.tree = Gtk.TreeView(model=self.store)
        # Ctrl and Shift range-select come free with MULTIPLE.
        self.tree.get_selection().set_mode(Gtk.SelectionMode.MULTIPLE)
        self.tree.set_rubber_banding(True)

        toggle = Gtk.CellRendererToggle()
        toggle.set_activatable(True)
        toggle.connect("toggled", self.on_check_toggled)
        col = Gtk.TreeViewColumn("", toggle, active=C_CHECK)
        col.set_min_width(30)
        self.attach_select_all_header(col)
        self.tree.append_column(col)

        r = Gtk.CellRendererText()
        col = Gtk.TreeViewColumn("Live", r, text=C_MARK)
        col.set_min_width(36)
        self.tree.append_column(col)
        r = Gtk.CellRendererText()
        col = Gtk.TreeViewColumn("Net", r, markup=C_NET)
        col.set_min_width(36)
        self.tree.append_column(col)

        for idx, title, minw in ((C_LABEL, "Connection", 130),
                                 (C_PROTOS, "Protocols", 168),
                                 (C_HOST, "Host", 118), (C_USER, "User", 78),
                                 (C_KEY, "Key", 86)):
            r = Gtk.CellRendererText(
                ellipsize=Pango.EllipsizeMode.NONE if idx == C_PROTOS
                else Pango.EllipsizeMode.END)
            if idx in (C_PROTOS, C_LABEL, C_HOST):
                col = Gtk.TreeViewColumn(title, r, markup=idx)
            else:
                col = Gtk.TreeViewColumn(title, r, text=idx)
            col.add_attribute(r, "weight", C_WEIGHT)   # bold = a session is live
            col.add_attribute(r, "style", C_STYLE)     # italic = a group header
            col.set_resizable(True)
            col.set_min_width(minw)
            col.set_expand(idx == C_LABEL)
            if idx == C_PROTOS:
                col.set_sizing(Gtk.TreeViewColumnSizing.AUTOSIZE)
            self.attach_cell_editing(r, idx)
            self.tree.append_column(col)
            if idx == C_PROTOS:
                self.protocols_column = col

        self.paint_group_headings()
        self.tree.connect("row-expanded", self.on_group_expansion_changed, True)
        self.tree.connect("row-collapsed", self.on_group_expansion_changed,
                          False)
        self.tree.connect("row-activated", self.on_row_activated)
        self.tree.connect("button-press-event", self.on_tree_click)
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        sw.add(self.tree)
        sw.set_shadow_type(Gtk.ShadowType.IN)
        left.pack_start(sw, True, True, 0)

        # Edit / Duplicate / Delete live in the right-click menu, not here.
        # One button per configured protocol; a FlowBox so ten of them wrap
        # instead of squeezing into an unreadable row, framed against the
        # list they act on.
        left.pack_start(self.build_connect_button_box(), False, False, 0)

        # ---- right: active sessions ----------------------------------------- #
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        right.set_border_width(8)
        paned.pack2(right, False, False)

        lbl = Gtk.Label(xalign=0)
        lbl.set_markup("<b>Active sessions</b>")
        right.pack_start(lbl, False, False, 0)

        # proto, label, host, key, pid, window
        self.sstore = Gtk.ListStore(str, str, str, str, int, str)
        self.slist = Gtk.TreeView(model=self.sstore)
        self.slist.get_selection().set_mode(Gtk.SelectionMode.MULTIPLE)
        for i, (title, minw) in enumerate((("", 58), ("Session", 125),
                                           ("Host", 125), ("Key", 95))):
            r = Gtk.CellRendererText(ellipsize=Pango.EllipsizeMode.END)
            col = Gtk.TreeViewColumn(title, r, text=i)
            col.set_resizable(True)
            col.set_min_width(minw)
            self.slist.append_column(col)
        self.slist.connect("row-activated", lambda *_: self.on_focus())
        sw2 = Gtk.ScrolledWindow()
        sw2.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        sw2.add(self.slist)
        sw2.set_shadow_type(Gtk.ShadowType.IN)
        right.pack_start(sw2, True, True, 0)

        row3 = Gtk.Box(spacing=6, homogeneous=True)
        right.pack_start(row3, False, False, 0)
        b = Gtk.Button(label="Focus")
        b.connect("clicked", lambda *_: self.on_focus())
        row3.pack_start(b, True, True, 0)
        b = Gtk.Button(label="Disconnect")
        b.get_style_context().add_class("destructive-action")
        b.connect("clicked", lambda *_: self.on_disconnect())
        row3.pack_start(b, True, True, 0)

        return paned

    # ---- shared pieces the new layouts compose ------------------------- #
    def build_connection_list(self):
        """The connection list used by Rail/Spotlight/Cockpit: same columns as
        Classic, but flat — group changes render as italic heading rows rather
        than expander nesting, and Spotlight highlights filter matches."""
        self.store = Gtk.TreeStore(bool, str, str, str, str, str, str, str, str,
                                   int, int)
        self.tree = Gtk.TreeView(model=self.store)
        self.tree.get_selection().set_mode(Gtk.SelectionMode.MULTIPLE)
        self.tree.set_rubber_banding(True)
        toggle = Gtk.CellRendererToggle()
        toggle.set_activatable(True)
        toggle.connect("toggled", self.on_check_toggled)
        col = Gtk.TreeViewColumn("", toggle, active=C_CHECK)
        col.set_min_width(30)
        self.attach_select_all_header(col)
        self.tree.append_column(col)
        live_renderer = Gtk.CellRendererText()
        col = Gtk.TreeViewColumn("Live", live_renderer, text=C_MARK)
        col.set_min_width(36)
        self.tree.append_column(col)
        net_renderer = Gtk.CellRendererText()
        col = Gtk.TreeViewColumn("Net", net_renderer, markup=C_NET)
        col.set_min_width(36)
        self.tree.append_column(col)
        for idx, title, minw in ((C_LABEL, "Connection", 150),
                                 (C_PROTOS, "Protocols", 168),
                                 (C_HOST, "Host", 118), (C_USER, "User", 78),
                                 (C_KEY, "Key", 86)):
            # Protocols never ellipsises: a half-drawn chip row reads as a
            # missing protocol, so that column sizes to its content and the
            # list scrolls sideways instead of lying.
            renderer = Gtk.CellRendererText(
                ellipsize=Pango.EllipsizeMode.NONE if idx == C_PROTOS
                else Pango.EllipsizeMode.END)
            if idx in (C_LABEL, C_HOST, C_PROTOS):
                col = Gtk.TreeViewColumn(title, renderer, markup=idx)
            else:
                col = Gtk.TreeViewColumn(title, renderer, text=idx)
            col.add_attribute(renderer, "weight", C_WEIGHT)
            col.add_attribute(renderer, "style", C_STYLE)
            col.set_resizable(True)
            col.set_min_width(minw)
            col.set_expand(idx == C_LABEL)
            if idx == C_PROTOS:
                col.set_sizing(Gtk.TreeViewColumnSizing.AUTOSIZE)
            self.attach_cell_editing(renderer, idx)
            self.tree.append_column(col)
            if idx == C_PROTOS:
                self.protocols_column = col
        self.paint_group_headings()
        self.tree.connect("row-expanded", self.on_group_expansion_changed, True)
        self.tree.connect("row-collapsed", self.on_group_expansion_changed,
                          False)
        self.tree.connect("row-activated", self.on_row_activated)
        self.tree.connect("button-press-event", self.on_tree_click)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroller.add(self.tree)
        scroller.set_shadow_type(Gtk.ShadowType.IN)
        return scroller

    def on_filter_changed(self, entry) -> None:
        self.query_text = entry.get_text().strip()
        problems = self.parsed_query().problems
        if problems:
            self.say("filter: " + problems[0])
        self.reload()

    def build_active_pane(self):
        """Active-sessions pane (right side of Classic and Rail)."""
        pane = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        pane.set_border_width(8)
        label = Gtk.Label(xalign=0)
        label.set_markup("<b>Active sessions</b>")
        pane.pack_start(label, False, False, 0)
        self.sstore = Gtk.ListStore(str, str, str, str, int, str)
        self.slist = Gtk.TreeView(model=self.sstore)
        self.slist.get_selection().set_mode(Gtk.SelectionMode.MULTIPLE)
        for i, (title, minw) in enumerate((("", 58), ("Session", 125),
                                           ("Host", 125), ("Key", 95))):
            renderer = Gtk.CellRendererText(ellipsize=Pango.EllipsizeMode.END)
            col = Gtk.TreeViewColumn(title, renderer, text=i)
            col.set_resizable(True)
            col.set_min_width(minw)
            self.slist.append_column(col)
        self.slist.connect("row-activated", lambda *_: self.on_focus())
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroller.add(self.slist)
        scroller.set_shadow_type(Gtk.ShadowType.IN)
        pane.pack_start(scroller, True, True, 0)
        buttons = Gtk.Box(spacing=6, homogeneous=True)
        pane.pack_start(buttons, False, False, 0)
        focus = Gtk.Button(label="Focus")
        focus.connect("clicked", lambda *_: self.on_focus())
        buttons.pack_start(focus, True, True, 0)
        disconnect = Gtk.Button(label="Disconnect")
        disconnect.get_style_context().add_class("destructive-action")
        disconnect.connect("clicked", lambda *_: self.on_disconnect())
        buttons.pack_start(disconnect, True, True, 0)
        return pane

    def build_connect_button_box(self):
        """The Connect row, framed against the list it acts on."""
        self.button_box = Gtk.FlowBox()
        self.button_box.set_selection_mode(Gtk.SelectionMode.NONE)
        # Homogeneous: every button as wide as the widest. START, not FILL:
        # the row is only as wide as its buttons, so they are not stretched
        # to share the window's width; they wrap only when it runs out.
        self.button_box.set_max_children_per_line(16)
        self.button_box.set_row_spacing(4)
        self.button_box.set_column_spacing(4)
        self.button_box.set_homogeneous(True)
        self.button_box.set_halign(Gtk.Align.START)
        self.button_box.set_border_width(4)
        self.rebuild_buttons()
        # A frame tied to the list above it: these buttons act on that list,
        # not on the window at large.
        frame = Gtk.Frame()
        frame.add(self.button_box)
        return frame

    # ---- Browse --------------------------------------------------------- #
    @help_topic_gui("browse-layout", "The Browse layout",
                    ("browse", "sidebar", "filter", "cards", "live"),
                    section="The window")
    def build_browse_layout(self):
        """Browse is the everyday view; its variants are toggles, not modes.

        The filter is always front and centre, and matches highlight while you
        type. The group sidebar collapses with the ⊞ button (remembered in
        ui.conf), turning the same layout from sidebar-navigation into a pure
        filter view. Live sessions appear as a strip of one-line cards —
        protocol chip and name, with 👁 to focus and the unplugged-cable icon
        to disconnect — only while any exist, so an idle window gives every
        pixel to the list. The Live and per-protocol chips beside the filter
        narrow the list to matching rows.
        """
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        outer.set_border_width(8)

        # Live sessions: present only when there is something to show.
        self.cards_revealer = Gtk.Revealer()
        # Wrapping, not scrolling: the strip changes how much each card says
        # so the whole set stays visible (see refresh_cockpit_cards).
        self.cockpit_cards = Gtk.FlowBox()
        self.cockpit_cards.set_selection_mode(Gtk.SelectionMode.NONE)
        # Equal cards in a grid, packed from the left: a filling FlowBox
        # hands each card an equal share of the row, so two cards sat half a
        # window apart. A START FlowBox asks for one card's width, so
        # pack_cards fixes how many a row holds.
        self.cockpit_cards.set_homogeneous(True)
        self.cockpit_cards.set_halign(Gtk.Align.START)
        self.cockpit_cards.set_row_spacing(3)
        self.cockpit_cards.set_column_spacing(4)
        self.cards_revealer.add(self.cockpit_cards)
        self.cards_revealer.connect(
            "size-allocate", lambda *_: self.reflow_cards_if_needed())
        outer.pack_start(self.cards_revealer, False, False, 0)

        row = Gtk.Box(spacing=6)
        sidebar_toggle = Gtk.ToggleButton(label="⊞")
        sidebar_toggle.set_tooltip_text("Show or hide the group sidebar")
        sidebar_toggle.set_active(self.ui_state.get("sidebar", True))
        row.pack_start(sidebar_toggle, False, False, 0)
        icons_on = self.ui_state.get("browse_view", "list") == "icons"
        view_toggle = Gtk.ToggleButton()
        view_toggle.add(Gtk.Image.new_from_icon_name(
            "view-list-symbolic" if icons_on else "view-grid-symbolic",
            Gtk.IconSize.MENU))
        view_toggle.set_active(icons_on)
        view_toggle.set_tooltip_text("Switch between the row list and the "
                                     "machine icons")

        def on_view_toggled(button):
            self.ui_state["browse_view"] = ("icons" if button.get_active()
                                            else "list")
            rcm.save_ui_state(self.ui_state)
            self.apply_layout("browse")
        view_toggle.connect("toggled", on_view_toggled)
        row.pack_start(view_toggle, False, False, 0)
        self.filter_entry = Gtk.SearchEntry()
        self.filter_entry.set_placeholder_text(
            "text, or #name #host #group #user #tag + regex · #and #or #not")
        self.filter_entry.set_tooltip_markup(
            "<b>Text</b> is a regex over every field; ignores case.\n"
            "<b>#name #host #group #user #tag</b> pick a field — the regex "
            "after a key runs to the next <tt>' #'</tt>.\n"
            "Side by side = all must hold · <b>#or</b> = alternatives · "
            "<b>#not</b> negates the next term.\n"
            "<tt>#group trib #name sorter #not maint</tt>\n"
            "Ctrl+T pins the filter as a tab · F1 ▸ Filter syntax")
        self.filter_entry.set_text(self.query_text)
        self.filter_entry.connect("search-changed", self.on_filter_changed)
        row.pack_start(self.filter_entry, True, True, 0)
        self.live_chip = Gtk.ToggleButton(label="Live")
        self.live_chip.set_tooltip_text("Only rows with a live session")
        self.live_chip.connect("toggled", lambda *_: self.reload())
        row.pack_start(self.live_chip, False, False, 0)
        self.proto_chips = {}
        for proto in protocols_safe().values():
            chip = Gtk.ToggleButton(label=proto.label)
            chip.get_style_context().add_class(filter_css_class(proto.id))
            chip.set_tooltip_text(f"Only rows that offer {proto.label}")
            chip.connect("toggled", lambda *_: self.reload())
            self.proto_chips[proto.id] = chip
            row.pack_start(chip, False, False, 0)
        outer.pack_start(row, False, False, 0)

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        side.set_border_width(2)
        self.sidebar = Gtk.TreeView(headers_visible=False)
        self.sidebar.get_style_context().add_class("sidebar")
        self.sidebar_store = Gtk.TreeStore(str, str)
        self.sidebar.set_model(self.sidebar_store)
        self.sidebar.append_column(Gtk.TreeViewColumn(
            "", Gtk.CellRendererText(), markup=0))
        self.sidebar.get_selection().connect("changed", self.on_sidebar_selected)
        # Section headers (TAGS, WORKSPACES) are labels, not filters.
        self.sidebar.get_selection().set_select_function(
            lambda _sel, model, path, _cur: model[path][1] != self.SIDEBAR_HEADER)
        self.sidebar.connect("row-activated", self.on_sidebar_activated)
        self.sidebar.connect("button-press-event", self.on_sidebar_click)
        self.sidebar.connect("key-press-event", self.on_sidebar_key)
        side_scroller = Gtk.ScrolledWindow()
        side_scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        side_scroller.add(self.sidebar)
        side.pack_start(side_scroller, True, True, 0)
        side.pack_start(Gtk.Separator(), False, False, 0)
        logs_button = Gtk.Button(label="▤ Logs")
        logs_button.set_relief(Gtk.ReliefStyle.NONE)
        logs_button.connect("clicked", lambda *_: self.show_logs())
        side.pack_start(logs_button, False, False, 0)
        self.setup_badge = Gtk.Button()
        self.setup_badge.set_relief(Gtk.ReliefStyle.NONE)
        self.setup_badge.connect("clicked", lambda *_: self.on_setup())
        side.pack_start(self.setup_badge, False, False, 0)
        paned.pack1(side, False, False)
        # The Connect row rides with the list inside the pane, so it sits
        # under the table it acts on instead of spanning the sidebar too.
        list_side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        list_side.pack_start(self.build_icon_view() if icons_on
                             else self.build_connection_list(), True, True, 0)
        list_side.pack_start(self.build_connect_button_box(), False, False, 0)
        paned.pack2(list_side, True, False)
        paned.set_position(190 if sidebar_toggle.get_active() else 0)
        outer.pack_start(paned, True, True, 0)

        def on_sidebar_toggled(button):
            visible = button.get_active()
            paned.set_position(190 if visible else 0)
            side.set_visible(visible)
            if not visible:
                self.query_group = ""
                self.reload()
            self.ui_state["sidebar"] = visible
            rcm.save_ui_state(self.ui_state)
        sidebar_toggle.connect("toggled", on_sidebar_toggled)
        self._browse_side_box = side

        return outer

    # \x01 survives GTK's C strings (\x00 truncated to "", which reads as
    # the All row) and no real directory will ever be named this.
    SIDEBAR_HEADER = "\x01header"

    @help_topic_gui("icon-view", "The icon view", ("icons", "grid", "tiles",
                    "details pane", "machines"), section="The window")
    def build_icon_view(self):
        """Browse can show machines instead of rows — the ⊞/▦ button switches.

        Each connection is one machine: a computer with its protocol chips
        across its screen — wrapping onto as many rows as they need, spilling
        past the case when there are many — the default protocol underlined,
        and its name and host underneath. Double-click a chip to connect over
        that protocol; double-click anywhere else on the tile for its default
        one. A single click only selects: it fills the details pane on the
        right, which is the whole record — host, user, protocols, shortcut,
        tags, gateway, hooks, where its password comes from — so the grid
        stays uncluttered without hiding anything.

        Groups and tickboxes work as they do in the list: machines sit under
        their group heading, the heading's tickbox takes the whole group, and
        the Connect buttons act on what is ticked. The choice of view is
        saved as `browse_view` in ui.conf.
        """
        split = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        # A column of group sections, each with its own tile grid: the icon
        # view keeps the list's grouping and its tickboxes.
        self.icon_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.icon_box.set_border_width(6)
        self.icon_flows: list = []
        self.icon_checked: set[str] = getattr(self, "icon_checked", set())
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.add(self.icon_box)
        scroller.set_shadow_type(Gtk.ShadowType.IN)
        split.pack1(scroller, True, False)

        details = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        details.set_border_width(10)
        self.details_title = Gtk.Label(xalign=0)
        self.details_title.set_line_wrap(True)
        details.pack_start(self.details_title, False, False, 0)
        self.details_grid = Gtk.Grid(column_spacing=10, row_spacing=4)
        details.pack_start(self.details_grid, False, False, 0)
        self.details_edit = Gtk.Button(label="Edit…")
        self.details_edit.connect("clicked", lambda *_: self.on_edit())
        self.details_edit.set_halign(Gtk.Align.START)
        details.pack_end(self.details_edit, False, False, 0)
        details_scroller = Gtk.ScrolledWindow()
        details_scroller.set_policy(Gtk.PolicyType.NEVER,
                                    Gtk.PolicyType.AUTOMATIC)
        details_scroller.set_min_content_width(280)
        details_scroller.add(details)
        split.pack2(details_scroller, False, True)
        split.set_position(640)
        self.refresh_details_pane()
        return split

    def refresh_icon_view(self) -> None:
        """Rebuild the group sections and their tiles from the current filter."""
        if getattr(self, "icon_box", None) is None:
            return
        for child in self.icon_box.get_children():
            child.destroy()
        self.icon_flows = []
        registry = protocols_safe()
        live = rcm.active_sels()
        by_group: dict[str, list] = {}
        for c in rcm.conns_cached():
            if not (self.connection_matches_query(c)
                    and self.chip_filters_allow(c)):
                continue
            by_group.setdefault(c.group, []).append(c)
        # A parent with only sub-groups still needs its heading, or its
        # children would sit at the top level with nothing to fold them.
        for group in list(by_group):
            parent = group
            while "/" in parent:
                parent = parent.rsplit("/", 1)[0]
                by_group.setdefault(parent, [])
        shown = sum(len(v) for v in by_group.values())

        # Sections nest like the list's rows: a sub-group is indented under
        # its parent, and folding the parent takes its children with it.
        for group in sorted(by_group):
            depth = group.count("/") if group else 0
            hidden_by_parent = any(
                group.startswith(parent + "/")
                for parent in self.collapsed_groups if parent)
            heading = Gtk.Box(spacing=6)
            heading.set_margin_start(depth * 18)
            folded = group in self.collapsed_groups
            fold = Gtk.Button.new_from_icon_name(
                "pan-end-symbolic" if folded else "pan-down-symbolic",
                Gtk.IconSize.MENU)
            fold.set_relief(Gtk.ReliefStyle.NONE)
            fold.get_style_context().add_class("rcm-tab")
            fold.set_tooltip_text("Fold this group away")
            fold.connect("clicked", self.on_icon_group_folded, group)
            heading.pack_start(fold, False, False, 0)
            group_check = Gtk.CheckButton()
            group_check.set_tooltip_text("tick every machine in this group")
            members = [c.sel for c in by_group[group]]
            ticked_here = [s for s in members if s in self.icon_checked]
            group_check.set_inconsistent(0 < len(ticked_here) < len(members))
            group_check.set_active(len(ticked_here) == len(members))
            group_check.connect("toggled", self.on_icon_group_toggled, members)
            heading.pack_start(group_check, False, False, 0)
            title = Gtk.Label(xalign=0)
            leaf = group.rsplit("/", 1)[-1] if group else "(top level)"
            title.set_markup(f"<b>{GLib.markup_escape_text(leaf)}</b>"
                             f"  <small>({len(members)})</small>")
            heading.pack_start(title, False, False, 0)
            heading.get_style_context().add_class("rcm-group-heading")
            self.icon_box.pack_start(heading, False, False, 0)
            if hidden_by_parent:
                heading.set_no_show_all(True)
                heading.hide()

            flow = Gtk.FlowBox()
            flow.set_margin_start(depth * 18)
            flow.set_valign(Gtk.Align.START)
            flow.set_max_children_per_line(12)
            flow.set_min_children_per_line(1)
            flow.set_row_spacing(6)
            flow.set_column_spacing(6)
            flow.set_selection_mode(Gtk.SelectionMode.MULTIPLE)
            # Single click selects and fills the details pane; connecting is
            # a double-click, like the list's rows.
            flow.set_activate_on_single_click(False)
            flow.connect("selected-children-changed",
                         lambda *_: self.refresh_details_pane())
            flow.connect("child-activated", self.on_tile_activated)
            self.icon_flows.append(flow)
            self.icon_box.pack_start(flow, False, False, 0)

            for c in by_group[group]:
                flow.add(self.build_tile(c, registry, live))
            if folded or hidden_by_parent:
                flow.set_no_show_all(True)
                flow.hide()
        self.icon_box.show_all()
        if getattr(self, "count_lbl", None):
            total = len(rcm.conns_cached())
            self.count_lbl.set_text(f"({shown})" if shown == total
                                    else f"({shown} of {total})")

    def build_tile(self, c, registry, live):
        """One machine: tickbox, computer with its protocols on the screen."""
        tile = Gtk.FlowBoxChild()
        tile.rcm_sel = c.sel
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_border_width(4)
        box.set_size_request(MACHINE_SIZE[0] + 8, -1)

        top = Gtk.Box()
        check = Gtk.CheckButton()
        check.set_active(c.sel in self.icon_checked)
        check.set_tooltip_text(f"tick {c.sel} for the Connect buttons")
        check.connect("toggled", self.on_icon_tile_toggled, c.sel)
        top.pack_start(check, False, False, 0)
        box.pack_start(top, False, False, 0)

        overlay = Gtk.Overlay()
        # FILL, not the image's own width: the overlay child may then use the
        # whole tile, so a machine with many protocols spills its chips into
        # the space either side of the case instead of stacking one per row.
        overlay.set_halign(Gtk.Align.FILL)
        machine = machine_image()
        machine.set_halign(Gtk.Align.CENTER)
        overlay.add(machine)
        # The chips ride on the screen of the machine: two per row, wrapping
        # downward, and free to overhang the case when there are several.
        chip_grid = Gtk.FlowBox()
        chip_grid.set_selection_mode(Gtk.SelectionMode.NONE)
        chip_grid.set_max_children_per_line(2)
        chip_grid.set_min_children_per_line(2)
        chip_grid.set_row_spacing(1)
        chip_grid.set_column_spacing(1)
        chip_grid.set_halign(Gtk.Align.CENTER)
        chip_grid.set_valign(Gtk.Align.CENTER)
        # Centred on the screen above the taskbar, not on the whole drawing:
        # a bottom margin twice the distance between the two centres.
        top, bottom, height = MACHINE_SCREEN
        chip_grid.set_margin_bottom(
            round((height - top - bottom) * MACHINE_SIZE[1] / height))
        for pid in c.protocols:
            proto = registry.get(pid)
            if not proto:
                continue
            chip = Gtk.EventBox()
            chip.rcm_pid = pid
            label = Gtk.Label()
            label.set_markup(tile_chip_markup(proto, pid == c.default_protocol))
            chip.rcm_markup = (proto, pid == c.default_protocol)
            chip.add(label)
            chip.set_tooltip_text(
                f"double-click: connect {c.sel} over {proto.label}"
                + ("  (default)" if pid == c.default_protocol else ""))
            chip.connect("button-press-event", self.on_tile_chip_press,
                         c.sel, pid)
            chip_grid.add(chip)
        overlay.add_overlay(chip_grid)
        box.pack_start(overlay, False, False, 0)

        name_label = Gtk.Label()
        marker = "● " if c.sel in live else ""
        name_label.set_markup(f"<b>{marker}"
                              f"{GLib.markup_escape_text(c.name)}</b>")
        name_label.set_ellipsize(Pango.EllipsizeMode.END)
        name_label.set_max_width_chars(18)
        box.pack_start(name_label, False, False, 0)
        host = Gtk.Label()
        host.set_markup(f"<small>{GLib.markup_escape_text(c.host)}</small>")
        host.get_style_context().add_class("dim-label")
        host.set_ellipsize(Pango.EllipsizeMode.END)
        host.set_max_width_chars(18)
        box.pack_start(host, False, False, 0)
        tile.add(box)
        tile.set_tooltip_text(f"{c.sel} — double-click connects "
                              f"{proto_label(c.default_protocol)}")
        return tile

    def on_icon_group_folded(self, _button, group: str) -> None:
        """Fold a group's tiles away; the list's memory of it is shared."""
        if group in self.collapsed_groups:
            self.collapsed_groups.discard(group)
        else:
            self.collapsed_groups.add(group)
        self.refresh_icon_view()

    def on_icon_tile_toggled(self, check, sel: str) -> None:
        if check.get_active():
            self.icon_checked.add(sel)
        else:
            self.icon_checked.discard(sel)
        count = len(self.icon_checked)
        self.say(f"{count} connection(s) ticked" if count else "nothing ticked")

    def on_icon_group_toggled(self, check, members: list) -> None:
        if getattr(self, "_icon_group_syncing", False):
            return
        if check.get_active():
            self.icon_checked.update(members)
        else:
            self.icon_checked.difference_update(members)
        self._icon_group_syncing = True
        try:
            self.refresh_icon_view()
        finally:
            self._icon_group_syncing = False
        count = len(self.icon_checked)
        self.say(f"{count} connection(s) ticked" if count else "nothing ticked")

    def on_tile_chip_press(self, widget, event, sel: str, pid: str):
        """A chip owns every click that lands on it.

        Swallowing the singles too is what makes the double reliable: the
        FlowBox activates the tile from the second button-press, which
        arrives before the double-click event does, so a chip that let
        presses through would connect twice — once over its own protocol and
        once over the default.
        """
        if event.type == Gdk.EventType._2BUTTON_PRESS:
            c = rcm.find(sel)
            if c:
                self.connect_selected(pid, "", [c])
            return True
        if event.type == Gdk.EventType.BUTTON_PRESS:
            # Sink the chip for a moment, as a button does under a click.
            label = widget.get_child()
            proto, is_default = getattr(widget, "rcm_markup", (None, False))
            if proto is not None and isinstance(label, Gtk.Label):
                label.set_markup(tile_chip_markup(proto, is_default, True))
                GLib.timeout_add(CHIP_PRESS_MS, lambda: (
                    label.set_markup(tile_chip_markup(proto, is_default)),
                    False)[1])
            # Not get_ancestor(FlowBoxChild): the chips sit in a FlowBox of
            # their own, so each is wrapped in one too. The tile is the
            # ancestor that carries the connection.
            tile = widget
            while tile is not None and not hasattr(tile, "rcm_sel"):
                tile = tile.get_parent()
            if tile is not None:
                for flow in getattr(self, "icon_flows", []) or []:
                    flow.unselect_all()
                parent = tile.get_parent()
                if isinstance(parent, Gtk.FlowBox):
                    parent.select_child(tile)
        return True

    def on_tile_activated(self, _box, child) -> None:
        c = rcm.find(getattr(child, "rcm_sel", ""))
        if c:
            self.connect_selected(c.default_protocol, "", [c])

    def selected_tiles(self) -> list:
        out = []
        for flow in getattr(self, "icon_flows", []) or []:
            for child in flow.get_selected_children():
                c = rcm.find(getattr(child, "rcm_sel", ""))
                if c:
                    out.append(c)
        return out

    def refresh_details_pane(self) -> None:
        """The whole record of the selected tile, or a hint when none is."""
        if getattr(self, "details_grid", None) is None:
            return
        for child in self.details_grid.get_children():
            child.destroy()
        picked = self.selected_tiles()
        self.details_edit.set_sensitive(len(picked) == 1)
        if len(picked) != 1:
            self.details_title.set_markup(
                "<b>{}</b>".format("select a machine for its details"
                                   if not picked
                                   else f"{len(picked)} machines selected"))
            self.details_grid.show_all()
            return
        c = picked[0]
        state, scope = rcm.connection_password_state(c)
        password = {"own": "its own (keyring)",
                    "inherited": f"inherits {scope}",
                    "none": "none — will prompt"}.get(state, state)
        binding = rcm.session_bindings().get(c.sel, "")
        net = getattr(self, "net_state", {}).get(c.sel)
        rows = [("Group", c.group or "(top level)"),
                ("Host", c.host),
                ("User", c.username or "(none)"),
                ("Protocols", ", ".join(proto_label(p) for p in c.protocols)),
                ("Default", proto_label(c.default_protocol)),
                ("Password", password),
                ("Shortcut", pretty_key(binding) or "—"),
                ("Tags", ", ".join(c.tags) or "—"),
                ("Gateway", c.extra.get("rcm-via", "") or "direct"),
                ("Pre hook", c.extra.get("rcm-pre", "") or "—"),
                ("Post hook", c.extra.get("rcm-post", "") or "—"),
                ("MAC", c.extra.get("rcm-mac", "") or "not learned yet"),
                ("Net", {True: "reachable", False: "offline"}.get(
                    net, "not probed yet")),
                ("Live", "yes" if c.sel in rcm.active_sels() else "no"),
                ("File", str(c.path))]
        self.details_title.set_markup(
            f"<b>{GLib.markup_escape_text(c.name)}</b>")
        for row, (label, value) in enumerate(rows):
            key_label = Gtk.Label(xalign=0)
            key_label.set_markup(f"<small>{label}</small>")
            key_label.get_style_context().add_class("dim-label")
            key_label.set_valign(Gtk.Align.START)
            self.details_grid.attach(key_label, 0, row, 1, 1)
            value_label = Gtk.Label(xalign=0, label=str(value))
            value_label.set_line_wrap(True)
            value_label.set_max_width_chars(28)
            value_label.set_selectable(True)
            self.details_grid.attach(value_label, 1, row, 1, 1)
        self.details_grid.show_all()

    def on_sidebar_selected(self, selection) -> None:
        if getattr(self, "_sidebar_rebuilding", False):
            return
        model, it = selection.get_selected()
        if not it:
            return
        key = model[it][1]
        if key == self.SIDEBAR_HEADER:
            return
        if key.startswith("workspace:"):
            members = rcm.load_workspaces().get(key[len("workspace:"):], [])
            self.workspace_filter_members = frozenset(m["sel"] for m in members)
        self.query_group = key
        # A real click is still inside GTK's button/selection machinery when
        # this fires; reload() rebuilds the sidebar model under that machinery
        # and segfaults libgtk (seen in the wild). Let the click finish first.
        GLib.idle_add(self.reload)

    def on_sidebar_click(self, _tv, event):
        if event.button != 3:
            return False
        info = self.sidebar.get_path_at_pos(int(event.x), int(event.y))
        if not info:
            return False
        path = info[0]
        key = self.sidebar_store[path][1]
        if key.startswith("workspace:"):
            name = key[len("workspace:"):]
            menu = Gtk.Menu()
            connect_item = Gtk.MenuItem(label=f"Connect workspace {name!r}")
            connect_item.connect(
                "activate",
                lambda *_: self.on_sidebar_activated(None, path, None))
            menu.append(connect_item)
            edit_item = Gtk.MenuItem(label="Edit workspaces…")
            edit_item.connect("activate",
                              lambda *_: self.on_workspaces(select=name))
            menu.append(edit_item)
            menu.show_all()
            menu.popup_at_pointer(event)
            return True
        if key == self.SIDEBAR_HEADER or key.startswith("tag:"):
            return False
        return self.popup_sidebar_group(key, event)

    @help_topic_gui("sidebar-groups", "Working on groups in the sidebar",
                    ("sidebar", "group", "copy", "paste", "delete", "rename"),
                    section="Connections")
    def popup_sidebar_group(self, group: str, event) -> bool:
        """Right-click a group in the sidebar to act on the whole group.

        Copy takes the group with everything under it; Paste puts whatever is
        on the clipboard inside this group; Delete removes the group and its
        connections after asking, naming exactly how many. "All" is the whole
        collection: it accepts a paste at the top level and refuses to be
        copied or deleted.
        """
        menu = Gtk.Menu()
        label = group or "All"
        copy_item = Gtk.MenuItem(label=f"Copy group {label!r}")
        copy_item.set_sensitive(bool(group))
        copy_item.connect("activate", lambda *_: self.copy_group(group))
        menu.append(copy_item)

        board = self.clipboard
        held = len(board["conns"]) + len(board["groups"])
        paste_item = Gtk.MenuItem(
            label=f"Paste {held} item(s) into {label!r}" if held
            else "Paste")
        paste_item.set_sensitive(bool(held))
        paste_item.connect("activate",
                           lambda *_: self.paste_into_group(group))
        menu.append(paste_item)

        rename_item = Gtk.MenuItem(label=f"Rename group {label!r}…")
        rename_item.set_sensitive(bool(group))
        rename_item.connect("activate", lambda *_: self.rename_group(group))
        menu.append(rename_item)

        menu.append(Gtk.SeparatorMenuItem())
        delete_item = Gtk.MenuItem(label=f"Delete group {label!r}…")
        delete_item.set_sensitive(bool(group))
        delete_item.connect("activate", lambda *_: self.delete_group(group))
        menu.append(delete_item)
        menu.show_all()
        menu.popup_at_pointer(event)
        return True

    def copy_group(self, group: str) -> None:
        if not group:
            return
        self.clipboard = {"conns": [], "groups": [group]}
        Gtk.Clipboard.get_default(Gdk.Display.get_default()).set_text(group, -1)
        self.say(f"copied group {group!r} with "
                 f"{len(rcm.group_members(group))} connection(s)")

    def paste_into_group(self, group: str) -> None:
        board = self.clipboard
        if not (board["conns"] or board["groups"]):
            self.say("clipboard is empty")
            return
        try:
            made = rcm.paste_into(group, board["conns"], board["groups"])
        except (OSError, ValueError) as problem:
            self._dialog(Gtk.MessageType.ERROR, "Cannot paste", str(problem))
            return
        rcm.gen_launcher()
        self.reload()
        self.select_after_paste(made)
        self.say(f"pasted {len(made)} item(s) into {group or 'the top level'}")

    def rename_group(self, group: str) -> None:
        if not group:
            return
        leaf = group.rsplit("/", 1)[-1]
        wanted = self._ask_text("Rename group", "Group name", leaf)
        if not wanted or wanted == leaf:
            return
        try:
            renamed = rcm.rename_group(group, wanted)
        except (OSError, ValueError) as problem:
            self._dialog(Gtk.MessageType.ERROR, "Cannot rename", str(problem))
            return
        if self.query_group == group or self.query_group.startswith(group + "/"):
            self.query_group = renamed + self.query_group[len(group):]
        rcm.gen_launcher()
        self.reload()
        self.say(f"renamed group {group!r} → {renamed!r}")

    def delete_group(self, group: str) -> None:
        if not group:
            return
        members = rcm.group_members(group)
        answer = self._dialog(
            Gtk.MessageType.QUESTION, f"Delete group {group!r}?",
            f"{len(members)} connection(s) and every sub-group go with it. "
            "Their keyring passwords are left alone.",
            buttons=Gtk.ButtonsType.YES_NO)
        if answer != Gtk.ResponseType.YES:
            return
        try:
            removed = rcm.delete_group(group)
        except OSError as problem:
            self._dialog(Gtk.MessageType.ERROR, "Cannot delete", str(problem))
            return
        rcm.gen_launcher()
        self.query_group = "" if self.query_group.startswith(group) \
            else self.query_group
        self.reload()
        self.say(f"deleted group {group!r} — {removed} connection(s) removed")

    def on_sidebar_key(self, _widget, event):
        """Delete on a highlighted sidebar group removes that group."""
        if Gdk.keyval_name(event.keyval) != "Delete":
            return False
        return self.delete_selected_group()

    def on_sidebar_activated(self, _tv, path, _col) -> None:
        """Double-click / Enter on a workspace row connects the whole set."""
        key = self.sidebar_store[path][1]
        if not key.startswith("workspace:"):
            return
        name = key[len("workspace:"):]
        self.say(f"connecting workspace {name}…")

        def worker():
            try:
                lines = rcm.connect_workspace(name)
            except (rcm.ConfigError, RuntimeError) as problem:
                lines = [str(problem)]
            GLib.idle_add(self.say, f"workspace {name}: " + "; ".join(lines))
        threading.Thread(target=worker, daemon=True).start()

    def refresh_sidebar(self) -> None:
        if getattr(self, "sidebar", None) is None:
            return
        self._sidebar_rebuilding = True
        try:
            self._refresh_sidebar_rows()
        finally:
            self._sidebar_rebuilding = False

    def _refresh_sidebar_rows(self) -> None:
        # Which sections were open, so a rebuild does not re-open what the
        # operator folded away. First build has none: everything opens.
        was_open: set[str] = set()
        first_build = not hasattr(self, "_sidebar_built")
        if not first_build:
            self.sidebar.map_expanded_rows(
                lambda _tv, path: was_open.add(self.sidebar_store[path][1]))
        self._sidebar_built = True
        self.sidebar_store.clear()
        total = len(rcm.conns_cached())
        all_row = self.sidebar_store.append(
            None, [f"All  <small>({total})</small>", ""])
        nodes = {"": all_row}
        for group in rcm.groups():
            parent = nodes.get(group.rsplit("/", 1)[0] if "/" in group else "")
            count = len(rcm.group_members(group))
            nodes[group] = self.sidebar_store.append(
                parent, [f"{GLib.markup_escape_text(group.rsplit('/', 1)[-1])}"
                         f"  <small>({count})</small>", group])
        tag_counts: dict[str, int] = {}
        for c in rcm.conns_cached():
            for tag in c.tags:
                tag_counts[tag] = tag_counts.get(tag, 0) + 1
        if tag_counts:
            header = self.sidebar_store.append(
                None, ["<small><b>TAGS</b></small>", self.SIDEBAR_HEADER])
            for tag in sorted(tag_counts):
                self.sidebar_store.append(header, [
                    f"#{GLib.markup_escape_text(tag)}"
                    f"  <small>({tag_counts[tag]})</small>", f"tag:{tag}"])
        try:
            workspaces = rcm.load_workspaces()
        except Exception:      # noqa: BLE001 -- sidebar must not die on a typo
            workspaces = {}
        if workspaces:
            header = self.sidebar_store.append(
                None, ["<small><b>WORKSPACES</b></small>", self.SIDEBAR_HEADER])
            for name, members in workspaces.items():
                self.sidebar_store.append(header, [
                    f"▶ {GLib.markup_escape_text(name)}"
                    f"  <small>({len(members)})</small>", f"workspace:{name}"])
        if first_build:
            self.sidebar.expand_all()
        else:
            def reopen(it):
                while it is not None:
                    if self.sidebar_store[it][1] in was_open:
                        self.sidebar.expand_row(
                            self.sidebar_store.get_path(it), False)
                    reopen(self.sidebar_store.iter_children(it))
                    it = self.sidebar_store.iter_next(it)
            reopen(self.sidebar_store.get_iter_first())
        # Rebuilding lost the highlight; put it back on the active filter.
        wanted = self.query_group

        def restore(it):
            while it is not None:
                if self.sidebar_store[it][1] == wanted:
                    self.sidebar.get_selection().select_iter(it)
                    return True
                if restore(self.sidebar_store.iter_children(it)):
                    return True
                it = self.sidebar_store.iter_next(it)
            return False
        restore(self.sidebar_store.get_iter_first())
        problems = len(rcm.config_health())
        self.setup_badge.set_label(
            f"⚙ Setup{f'  ({problems}⚠)' if problems else ''}")
        # Hidden sidebar stays hidden across reloads.
        if not self.ui_state.get("sidebar", True) and \
                getattr(self, "_browse_side_box", None) is not None:
            self._browse_side_box.hide()

    # Card widths per density until cards at that density have been built
    # and measured; each density may fill 2 + level rows before the strip
    # gives up detail rather than height.
    CARD_WIDTHS = (330, 170, 120)

    def cards_per_row(self, width: int, card_width: int) -> int:
        """How many cards of card_width the strip fits on one row -- the
        FlowBox's own arithmetic, so the guess and the wrap agree."""
        gap = self.cockpit_cards.get_column_spacing()
        return max(1, (width + gap) // (card_width + gap))

    def cards_fit(self, count: int, level: int, card_width: int) -> bool:
        width = self.cards_revealer.get_allocated_width()
        return width < 50 or \
            count <= self.cards_per_row(width, card_width) * (2 + level)

    def card_density(self, count: int) -> int:
        """How much each live card may say, given the room and the crowd.

        Three steps: the full card (chip, path, host and shortcut, action
        buttons, one line), then the leaf name and the buttons when that
        would spill past two rows, then chip and name with the actions on
        the right-click menu. The strip never scrolls and never eats the
        list's height.
        """
        if getattr(self, "cards_revealer", None) is None:
            return 0
        measured = getattr(self, "_card_widths", {})
        for level, guess in enumerate(self.CARD_WIDTHS):
            if self.cards_fit(count, level, measured.get(level, guess)):
                return level
        return len(self.CARD_WIDTHS) - 1

    def on_card_click(self, _widget, event, session):
        """Right-click a live card: Focus / Disconnect, at any density."""
        if event.button == 1 and event.type == Gdk.EventType._2BUTTON_PRESS:
            rcm.focus_session(session)
            return True
        if event.button != 3:
            return False
        menu = Gtk.Menu()
        focus_item = Gtk.MenuItem(label=f"Focus {session.label}")
        focus_item.connect("activate",
                           lambda *_: rcm.focus_session(session))
        focus_item.set_sensitive(bool(session.window))
        menu.append(focus_item)
        end_item = Gtk.MenuItem(label=f"Disconnect {session.label}")
        end_item.connect("activate", lambda *_: (rcm.kill_session(session),
                                                 self.refresh_live()))
        menu.append(end_item)
        menu.show_all()
        menu.popup_at_pointer(event)
        return True

    def reflow_cards_if_needed(self) -> None:
        """Re-densify or re-pack when the window resizes, but only on a real
        change."""
        if getattr(self, "cockpit_cards", None) is None:
            return
        count = len(getattr(self, "_card_sessions", []))
        if not count:
            return
        if self.card_density(count) != getattr(self, "_card_density", None):
            GLib.idle_add(self.refresh_cockpit_cards)
        elif self.cards_on_a_row() != \
                self.cockpit_cards.get_min_children_per_line():
            GLib.idle_add(self.pack_cards)

    def cards_on_a_row(self) -> int:
        """Cards per row for the strip's width at the current density."""
        return min(max(1, len(self._card_sessions)), self.cards_per_row(
            self.cards_revealer.get_allocated_width(),
            self._card_widths.get(self._card_density, 0)))

    def pack_cards(self) -> bool:
        per_row = self.cards_on_a_row()
        self.cockpit_cards.set_min_children_per_line(per_row)
        self.cockpit_cards.set_max_children_per_line(per_row)
        return False

    def live_card(self, session, density: int, registry, keys) -> Gtk.Widget:
        """One live session as a one-line card, saying as much as density
        allows (see card_density)."""
        inner = Gtk.Box(spacing=4)
        inner.set_border_width(2)
        proto = next((q for q in registry.values()
                      if q.label == session.proto), None)
        chip = (f'<span background="{resolve_colour(proto.color)}" '
                f'foreground="#ffffff"> '
                f'{GLib.markup_escape_text(session.proto)} </span> '
                ) if proto else ""
        # Level 0 shows the full path; tighter levels show the leaf name,
        # which is what tells two live sessions apart at a glance.
        shown = session.label if density == 0 \
            else session.label.rsplit("/", 1)[-1]
        head = Gtk.Label(xalign=0)
        head.set_markup(chip + f"<b>{GLib.markup_escape_text(shown)}</b>")
        head.set_ellipsize(Pango.EllipsizeMode.END)
        inner.pack_start(head, True, True, 0)
        if density == 0:
            detail = session.host
            key = pretty_key(keys.get(session.label, ""))
            if key:
                detail += f" · {key}"
            sub = Gtk.Label(xalign=0)
            sub.set_markup(f"<small>{GLib.markup_escape_text(detail)}</small>")
            sub.get_style_context().add_class("dim-label")
            sub.set_ellipsize(Pango.EllipsizeMode.END)
            inner.pack_start(sub, False, False, 0)

        if density < 2:
            focus = Gtk.Button.new_from_icon_name("view-reveal-symbolic",
                                                  Gtk.IconSize.MENU)
            focus.set_relief(Gtk.ReliefStyle.NONE)
            focus.set_tooltip_text(f"Focus {session.label}" if session.window
                                   else f"no window found for {session.label}")
            focus.set_sensitive(bool(session.window))
            focus.get_style_context().add_class("rcm-cardbtn")
            focus.connect("clicked",
                          lambda _b, sess=session: rcm.focus_session(sess))
            inner.pack_start(focus, False, False, 0)
            end = Gtk.Button.new_from_icon_name(
                "network-wired-disconnected-symbolic", Gtk.IconSize.MENU)
            end.set_relief(Gtk.ReliefStyle.NONE)
            end.set_tooltip_text(f"Disconnect {session.label}")
            end.get_style_context().add_class("rcm-cardbtn")
            end.connect("clicked",
                        lambda _b, sess=session: (rcm.kill_session(sess),
                                                  self.refresh_live()))
            inner.pack_start(end, False, False, 0)
        # At the tightest density the buttons would crowd out the name,
        # so Focus and Disconnect move to the right-click menu.
        card_event = Gtk.EventBox()
        card_event.add(inner)
        card_event.connect("button-press-event", self.on_card_click, session)
        card_event.set_tooltip_text(
            f"{session.label} — {session.host}"
            + ("  ·  right-click for Focus and Disconnect"
               if density == 2 else ""))
        card = Gtk.Frame()
        card.add(card_event)
        return card

    def refresh_cockpit_cards(self) -> None:
        """Paint the live-session card strip; hidden entirely when idle."""
        if getattr(self, "cockpit_cards", None) is None:
            return
        for child in self.cockpit_cards.get_children():
            child.destroy()
        registry = protocols_safe()
        keys = rcm.session_bindings()
        sessions = rcm.sessions()
        self._card_sessions = sessions
        self.cards_revealer.set_reveal_child(bool(sessions))
        # Cards are as wide as what they say, so each density is built and
        # measured, starting from the fullest, until the crowd fits; the
        # widths are kept for card_density to judge resizes by.
        self._card_widths = {}
        for density in range(len(self.CARD_WIDTHS)):
            for session in sessions:
                self.cockpit_cards.add(
                    self.live_card(session, density, registry, keys))
            self.cockpit_cards.show_all()
            widest = max((child.get_preferred_width()[1] for child
                          in self.cockpit_cards.get_children()), default=0)
            self._card_widths[density] = widest
            if density == len(self.CARD_WIDTHS) - 1 or \
                    self.cards_fit(len(sessions), density, widest):
                break
            for child in self.cockpit_cards.get_children():
                child.destroy()
        self._card_density = density
        self.pack_cards()

    def chip_filters_allow(self, c) -> bool:
        """Chip filters beside the Browse filter box (Live / per-protocol)."""
        if getattr(self, "live_chip", None) and self.live_chip.get_active():
            if c.sel not in rcm.active_sels():
                return False
        chips = getattr(self, "proto_chips", None) or {}
        wanted = [pid for pid, chip in chips.items() if chip.get_active()]
        if wanted and not any(pid in c.protocols for pid in wanted):
            return False
        return True

    # ---- Inspector ------------------------------------------------------ #
    def build_inspector_layout(self):
        """Design 8b: read-only audit — where each connection's password comes
        from (its rung on the credential chain), its shortcut, and whether its
        protocols are healthy. Warnings point at Setup."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_border_width(8)
        self.inspector_store = Gtk.ListStore(str, str, str, str, str)
        view = Gtk.TreeView(model=self.inspector_store)
        for i, (title, minw, expand) in enumerate(
                (("Connection", 170, True), ("Host", 110, False),
                 ("Password", 210, False), ("Shortcut", 100, False),
                 ("Protocol health", 220, False))):
            renderer = Gtk.CellRendererText(ellipsize=Pango.EllipsizeMode.END)
            col = Gtk.TreeViewColumn(title, renderer, markup=i)
            col.set_resizable(True)
            col.set_min_width(minw)
            col.set_expand(expand)
            view.append_column(col)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroller.add(view)
        scroller.set_shadow_type(Gtk.ShadowType.IN)
        box.pack_start(scroller, True, True, 0)
        return box

    def reload_inspector(self) -> None:
        self.inspector_store.clear()
        registry = protocols_safe()
        proto_problems = {w.warning_id: w for w in rcm.config_health()}
        keys = rcm.session_bindings()
        warn = '<span foreground="#b5890a">%s</span>'
        error = '<span foreground="#c04040">%s</span>'
        ok = '<span foreground="#26a269">%s</span>'
        for c in rcm.conns_cached():
            if not self.connection_matches_query(c):
                continue
            state, scope = rcm.connection_password_state(c)
            table = rcm.creds_conf_table()
            if state == "own":
                password = ok % "own ✓ (keyring)"
            elif state == "inherited":
                user = (table.get(scope, ("", ""))[0] or c.username or "?")
                password = (f"inherits {GLib.markup_escape_text(scope)} "
                            f"<small>({GLib.markup_escape_text(user)})</small>")
            else:
                password = error % "none — will prompt ⚠"
            health_bits = []
            for pid in c.protocols:
                for wid in (f"exe-missing-{pid}", f"no-detect-{pid}",
                            f"no-launchers-{pid}"):
                    if wid in proto_problems:
                        health_bits.append(warn % GLib.markup_escape_text(
                            proto_problems[wid].message))
            health = " · ".join(health_bits) if health_bits else ok % "ok"
            self.inspector_store.append([
                GLib.markup_escape_text(c.sel),
                GLib.markup_escape_text(c.host),
                password,
                GLib.markup_escape_text(pretty_key(keys.get(c.sel, ""))) or "—",
                health])

    @help_topic_gui("net-probe", "Online probing and Wake-on-LAN",
                    ("net", "online", "offline", "probe", "wake"),
                    section="Connections")
    def start_prober(self) -> None:
        """The Net column shows whether a machine answers at all.

        ● reachable, ○ offline, ◌ not probed. Each sweep first pings every
        host at once — 16 in flight, a second each — which answers for nearly
        every machine. Only hosts that ignore ping then get a TCP connect to
        each of their protocols' ports, default first. A port that also
        "connects" to 192.0.2.1, an address no machine has, is being answered
        by the network itself (a proxy that takes every web connection) and is
        skipped: it would call any host reachable. Connections behind a via
        gateway stay ◌, since only the gateway can reach them.

        Visible rows go first, a sweep runs every minute, ⟳ Refresh in the
        title bar starts one now, and probing pauses while the window is
        hidden. Offline rows offer ⚡ Wake when a MAC has been learned.
        """
        import threading
        self.net_state: dict = {}
        self.prober_generation = 0

        def worker():
            while True:
                if not self.get_visible():
                    time.sleep(3)
                    continue
                generation = self.prober_generation
                order = [c for c in rcm.conns_cached()
                         if self.connection_matches_query(c)]
                order += [c for c in rcm.conns_cached() if c not in order]
                sels_of: dict[str, list[str]] = {}
                for c in order:
                    sels_of.setdefault(c.host, []).append(c.sel)

                def report(host, reachable, how):
                    for sel in sels_of.get(host, []):
                        previous = self.net_state.get(sel)
                        self.net_state[sel] = reachable
                        if previous is not None and previous != reachable:
                            rcm.log_event("probe", sel=sel,
                                          state="up" if reachable else "down",
                                          **({"by": how} if how else {}))
                    GLib.idle_add(self.paint_net_cells)

                try:
                    rcm.sweep_reachability(
                        order, report,
                        stop=lambda: (generation != self.prober_generation
                                      or not self.get_visible()))
                except Exception as e:     # a broken protocols.conf, say
                    GLib.idle_add(self.say, f"network probe stopped: {e}")
                for _ in range(60):        # rest between sweeps, unless ⟳
                    if generation != self.prober_generation:
                        break
                    time.sleep(1)

        threading.Thread(target=worker, daemon=True).start()

    def reprobe(self) -> None:
        """⟳ Refresh: forget every result and sweep again now."""
        if not hasattr(self, "net_state"):
            return
        self.net_state.clear()
        self.prober_generation += 1
        self.paint_net_cells()

    def net_cell(self, c) -> str:
        state = getattr(self, "net_state", {}).get(c.sel)
        if state is True:
            return '<span foreground="#26a269">●</span>'
        if state is False:
            return '<span foreground="#c04040">○</span>'
        return '<span foreground="#8f9192">◌</span>'

    def paint_net_cells(self) -> bool:
        if getattr(self, "_editing_cell", False):
            return True          # never redraw a row being typed into
        if self.store is None:
            return False
        def walk(it):
            while it:
                sel = self.store[it][C_SEL]
                if sel:
                    c = rcm.find(sel)
                    if c:
                        self.store[it][C_NET] = self.net_cell(c)
                child = self.store.iter_children(it)
                if child:
                    walk(child)
                it = self.store.iter_next(it)
        walk(self.store.get_iter_first())
        return False

    @help_topic_gui("terminals", "Terminals and scripts",
                    ("terminal", "vte", "ssh", "script", "run"),
                    section="Terminals")
    def open_terminal_tab(self, c, transport: str = "ssh") -> None:
        """Right-click ▸ Open terminal gives any host a shell, embedded.

        With the VTE library present the terminal opens in a tab in the bottom
        pane and shows exact live state — the shell is a child of this process.
        Without VTE it falls back to launching your external terminal. Multiple
        hosts open one tab each. Right-click the terminal for Send script — it
        types a file from scripts/ into the live session, substituting the
        known {placeholders} ({host} {port} {user} {name} {file} {via}) and
        leaving every other brace alone, since shell scripts have plenty of
        their own. {password} is deliberately not substituted: a terminal is
        scrollback, and scrollback is where passwords go to be found.
        """
        if not HAVE_VTE:
            rcm.spawn_detached(["x-terminal-emulator", "-e",
                                f"ssh {c.username}@{c.host}"])
            self.say(f"opened external terminal to {c.sel} (install "
                     "gir1.2-vte-2.91 for embedded tabs)")
            return
        self.ensure_terminal_pane()
        terminal = Vte.Terminal()
        terminal.rcm_conn = c
        terminal.connect("button-press-event", self.on_terminal_click)
        terminal.spawn_async(
            Vte.PtyFlags.DEFAULT, None,
            ["/usr/bin/ssh", f"{c.username}@{c.host}"], None,
            GLib.SpawnFlags.DEFAULT, None, None, -1, None, None, None)
        # VTE inside a scroller: unscrolled it is allocated whatever height is
        # left over and the top of the buffer — the prompt and cursor — is cut
        # off the moment output arrives.
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroller.set_min_content_height(220)
        scroller.add(terminal)
        scroller.rcm_terminal = terminal
        scroller.rcm_sel = c.sel

        label = Gtk.Box(spacing=4)
        label_event = Gtk.EventBox()
        label_event.add(Gtk.Label(label=c.sel))
        label_event.connect("button-press-event", self.on_terminal_tab_click,
                            scroller)
        label.pack_start(label_event, False, False, 0)
        close = Gtk.Button.new_from_icon_name("window-close-symbolic",
                                              Gtk.IconSize.MENU)
        close.set_relief(Gtk.ReliefStyle.NONE)
        label.pack_start(close, False, False, 0)
        label.show_all()
        page = self.terminal_notebook.append_page(scroller, label)
        close.connect("clicked", lambda *_:
                      self.terminal_notebook.remove_page(
                          self.terminal_notebook.page_num(scroller)))
        scroller.show_all()
        self.terminal_notebook.set_current_page(page)
        self.terminal_pane.set_reveal_child(True)
        rcm.log_event("terminal", sel=c.sel, transport=transport)

    def on_terminal_tab_click(self, _widget, event, scroller):
        """Right-click a terminal tab: pop it out into its own window."""
        if event.button != 3:
            return False
        menu = Gtk.Menu()
        pop = Gtk.MenuItem(label="Pop out into its own window")
        pop.connect("activate", lambda *_: self.pop_out_terminal(scroller))
        menu.append(pop)
        close = Gtk.MenuItem(label="Close this terminal")
        close.connect("activate", lambda *_:
                      self.terminal_notebook.remove_page(
                          self.terminal_notebook.page_num(scroller)))
        menu.append(close)
        menu.show_all()
        menu.popup_at_pointer(event)
        return True

    @help_topic_gui("terminal-popout", "Popping a terminal out",
                    ("terminal", "pop out", "window", "detach"),
                    section="Terminals")
    def pop_out_terminal(self, scroller) -> None:
        """A terminal tab can become its own window, and stays connected.

        Right-click the tab and pop it out when a session deserves a whole
        screen — the shell keeps running, because the widget moves rather
        than being rebuilt. Closing that window ends the session, as closing
        the tab would. The bottom pane hides itself once its last tab leaves.
        """
        sel = getattr(scroller, "rcm_sel", "terminal")
        page = self.terminal_notebook.page_num(scroller)
        if page >= 0:
            self.terminal_notebook.remove_page(page)
        window = Gtk.Window(title=f"{sel} — terminal")
        window.set_default_size(900, 520)
        window.add(scroller)
        window.show_all()
        if self.terminal_notebook.get_n_pages() == 0:
            self.terminal_pane.set_reveal_child(False)
        self.say(f"{sel}: terminal popped out — closing that window ends it")

    def on_terminal_click(self, terminal, event):
        if event.button != 3:
            return False
        menu = Gtk.Menu()
        send = Gtk.MenuItem(label="Send script")
        scripts_dir = rcm.APP / "scripts"
        scripts = sorted(f for f in scripts_dir.glob("*") if f.is_file()) \
            if scripts_dir.is_dir() else []
        if scripts:
            sub = Gtk.Menu()
            for script in scripts:
                mi = Gtk.MenuItem(label=script.name)
                mi.connect("activate",
                           lambda _m, path=script:
                           self.send_script_to_terminal(terminal, path))
                sub.append(mi)
            send.set_submenu(sub)
        else:
            send.set_sensitive(False)
        menu.append(send)
        menu.append(Gtk.SeparatorMenuItem())
        copy_item = Gtk.MenuItem(label="Copy")
        copy_item.connect(
            "activate",
            lambda *_: terminal.copy_clipboard_format(Vte.Format.TEXT)
            if hasattr(Vte, "Format") else terminal.copy_clipboard())
        menu.append(copy_item)
        paste_item = Gtk.MenuItem(label="Paste")
        paste_item.connect("activate", lambda *_: terminal.paste_clipboard())
        menu.append(paste_item)
        menu.show_all()
        menu.popup_at_pointer(event)
        return True

    def send_script_to_terminal(self, terminal, script_path) -> None:
        c = terminal.rcm_conn
        try:
            p = rcm.protocol("ssh")
        except rcm.ConfigError:
            p = rcm.protocol(c.default_protocol)
        vals = rcm.launch_placeholder_values(
            c, p, via=(c.extra.get("rcm-via") or "").strip())
        del vals["password"]     # never into scrollback; {password} stays put
        text = script_path.read_text(encoding="utf-8", errors="replace")
        rendered = re.sub(r"\{(%s)\}" % "|".join(vals),
                          lambda mo: str(vals[mo.group(1)]), text)
        if not rendered.endswith("\n"):
            rendered += "\n"
        self.feed_terminal(terminal, rendered)
        rcm.log_event("send-script", sel=c.sel, script=script_path.name)
        self.say(f"sent {script_path.name} into the {c.sel} terminal")

    @staticmethod
    def feed_terminal(terminal, text: str) -> None:
        data = text.encode()
        try:
            terminal.feed_child(data)
        except TypeError:    # older VTE introspection wants (text, length)
            terminal.feed_child(text, len(data))

    def ensure_terminal_pane(self) -> None:
        if getattr(self, "terminal_pane", None) is not None:
            return
        self.terminal_notebook = Gtk.Notebook()
        self.terminal_notebook.set_scrollable(True)
        self.terminal_pane = Gtk.Revealer()
        self.terminal_pane.add(self.terminal_notebook)
        # The pane lives below the layout body, shared by every layout.
        self.layout_container.get_parent().pack_start(
            self.terminal_pane, False, False, 0)
        self.terminal_pane.show_all()

    @help_topic_gui("script-runner", "Running scripts across hosts",
                    ("script", "run", "ssh", "winrm", "batch"),
                    section="Terminals")
    def run_script_dialog(self, conns: list) -> None:
        """Right-click ▸ Run script sends one script to every selected host.

        Scripts are plain files in scripts/ — hand-editable and git-friendly,
        sent verbatim (no placeholder substitution; that is Send script's
        job). Transport per host: SSH when port 22 answers (key auth — there
        is no terminal to type a password into), else PowerShell over WinRM
        (5985/5986, credentials from the chain; pywinrm installs itself on
        first use). Each host's verdict stays in the dialog — ✓ ok,
        ⟳ running, ✗ with its exit code — and double-clicking a finished row
        opens its captured output under logs/output/. "Stop on first
        failure" skips the rest after a ✗; Abort stops between hosts.
        """
        scripts_dir = rcm.APP / "scripts"
        scripts = sorted(f for f in scripts_dir.glob("*") if f.is_file()) \
            if scripts_dir.is_dir() else []
        if not scripts:
            self._dialog(Gtk.MessageType.INFO, "No scripts",
                         f"Put runnable files in {scripts_dir} first.")
            return
        d = Gtk.Dialog(title=f"Run script on {len(conns)} host(s)",
                       transient_for=self, modal=False)
        close_btn = d.add_button(Gtk.STOCK_CLOSE, Gtk.ResponseType.CLOSE)
        abort_btn = d.add_button("Abort", 1)
        run_btn = d.add_button("Run", Gtk.ResponseType.OK)
        abort_btn.set_sensitive(False)
        d.set_default_response(Gtk.ResponseType.OK)
        box = d.get_content_area()
        box.set_border_width(10)
        box.set_spacing(6)
        chooser = Gtk.ComboBoxText()
        for script in scripts:
            chooser.append_text(script.name)
        chooser.set_active(0)
        box.add(chooser)
        transport_note = Gtk.Label(xalign=0)
        transport_note.set_markup(
            "<small>transport: SSH if 22 answers, else PowerShell (WinRM) · "
            "sent, run, exit code collected</small>")
        transport_note.get_style_context().add_class("dim-label")
        box.add(transport_note)
        stop_toggle = Gtk.CheckButton(label="Stop on first failure")
        stop_toggle.set_active(True)
        box.add(stop_toggle)
        results = Gtk.ListStore(str, str, str)   # sel, verdict, output path
        view = Gtk.TreeView(model=results)
        for i, title in enumerate(("Host", "Result")):
            view.append_column(Gtk.TreeViewColumn(
                title, Gtk.CellRendererText(), text=i))
        view.set_tooltip_text("double-click a finished row to open its output")
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_min_content_height(160)
        scroller.add(view)
        box.pack_start(scroller, True, True, 0)
        for c in conns:
            results.append([c.sel, "queued", ""])
        view.connect("row-activated",
                     lambda _tv, path, _col:
                     results[path][2] and rcm.open_path(results[path][2]))

        abort = threading.Event()

        def on_response(_d, response):
            if response == Gtk.ResponseType.OK:
                script_name = chooser.get_active_text()
                if not script_name:
                    return
                run_btn.set_sensitive(False)
                chooser.set_sensitive(False)
                stop_toggle.set_sensitive(False)
                abort_btn.set_sensitive(True)
                self._script_batch(scripts_dir / script_name, conns,
                                   stop_toggle.get_active(), abort, results,
                                   done=lambda: (abort_btn.set_sensitive(False),
                                                 close_btn.grab_focus()))
                return
            if response == 1:            # Abort: between hosts, not mid-host
                abort.set()
                abort_btn.set_sensitive(False)
                return
            abort.set()
            d.destroy()

        d.connect("response", on_response)
        d.show_all()

    def _script_batch(self, script_path, conns: list, stop_on_fail: bool,
                      abort: threading.Event, results, done) -> None:
        """Worker thread: one host after another, verdicts into `results`."""
        output_dir = rcm.LOGS_DIR / "output"
        output_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")

        def set_row(i, verdict, out_path=""):
            def apply():
                results[i][1] = verdict
                if out_path:
                    results[i][2] = out_path
            GLib.idle_add(apply)

        def worker():
            counts = {"ok": 0, "fail": 0}
            for i, c in enumerate(conns):
                if abort.is_set():
                    set_row(i, "— aborted")
                    continue
                if counts["fail"] and stop_on_fail:
                    set_row(i, "— skipped")
                    continue
                set_row(i, "⟳ running…")
                out_file = output_dir / f"{rcm.slugify(c.sel)}-{stamp}.log"
                try:
                    code, output, transport = self._script_one_host(
                        c, script_path)
                    out_file.write_text(output, encoding="utf-8")
                    rcm.log_event("script", sel=c.sel, script=script_path.name,
                                  transport=transport, exit_code=code,
                                  output=str(out_file))
                    if code == 0:
                        counts["ok"] += 1
                        set_row(i, f"✓ ok ({transport})", str(out_file))
                    else:
                        counts["fail"] += 1
                        set_row(i, f"✗ exit {code} — double-click for log",
                                str(out_file))
                except Exception as problem:   # noqa: BLE001 -- verdict, not crash
                    counts["fail"] += 1
                    rcm.log_event("script", sel=c.sel, script=script_path.name,
                                  error=str(problem))
                    set_row(i, f"✗ {problem}")
            GLib.idle_add(done)
            GLib.idle_add(self.say,
                          f"{script_path.name}: {counts['ok']} ✓, "
                          f"{counts['fail']} ✗ on {len(conns)} host(s)")

        threading.Thread(target=worker, daemon=True).start()

    def backup_dialog(self, conns: list) -> None:
        """Right-click ▸ Back up… archives each PC's folders on the PC itself.

        What and how come from backups.conf (see the Backups topic). Each
        row shows its step live — listing, compressing with the size so far,
        fetching — then ✓ with the archive's size or ✗ with the reason;
        double-clicking a finished row opens its archive's folder. "Dry run"
        lists what would go in and archives nothing. Abort stops between
        PCs, or stops waiting on the current one.
        """
        try:
            settings = rcm.load_backup_settings()
        except rcm.ConfigError as problem:
            self._dialog(Gtk.MessageType.ERROR, "Backups are not set up",
                         str(problem))
            return
        d = Gtk.Dialog(title=f"Back up {len(conns)} host(s)",
                       transient_for=self, modal=False)
        d.set_default_size(620, -1)
        close_btn = d.add_button(Gtk.STOCK_CLOSE, Gtk.ResponseType.CLOSE)
        abort_btn = d.add_button("Abort", 1)
        run_btn = d.add_button("Back up", Gtk.ResponseType.OK)
        abort_btn.set_sensitive(False)
        d.set_default_response(Gtk.ResponseType.OK)
        box = d.get_content_area()
        box.set_border_width(10)
        box.set_spacing(6)
        archiver = Path(shlex.split(settings.archiver, posix=False)[0]
                        .strip('"')).name
        note = Gtk.Label(xalign=0)
        note.set_markup(GLib.markup_escape_text(
            f"{archiver} on each PC · into its [dest] folder, one per day · "
            f"kept {settings.keep_days} days · Setup ▸ Backups to change"))
        note.get_style_context().add_class("dim-label")
        note.set_line_wrap(True)
        box.add(note)
        dry_toggle = Gtk.CheckButton(
            label="Dry run — list what would go in, archive nothing")
        box.add(dry_toggle)
        results = Gtk.ListStore(str, str, str)   # sel, verdict, folder to open
        view = Gtk.TreeView(model=results)
        for i, title in enumerate(("Host", "Result")):
            cell = Gtk.CellRendererText(ellipsize=Pango.EllipsizeMode.END)
            column = Gtk.TreeViewColumn(title, cell, text=i)
            if i == 0:
                # An ellipsizing column is only ever given its header's width,
                # which hid every name behind "…": measure the longest name
                # as drawn, and stop at a sane cap past which it ellipsizes.
                widest = max((view.create_pango_layout(c.sel).get_pixel_size()[0]
                              for c in conns), default=0)
                column.set_min_width(min(widest + 2 * cell.get_padding()[0] + 12,
                                         420))
            column.set_resizable(True)
            column.set_expand(i == 1)
            view.append_column(column)
        view.set_tooltip_text("double-click a finished row to open its folder")
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_min_content_height(160)
        scroller.add(view)
        box.pack_start(scroller, True, True, 0)
        for c in conns:
            results.append([c.sel, "queued", ""])
        view.connect("row-activated",
                     lambda _tv, path, _col:
                     results[path][2] and rcm.open_path(results[path][2]))
        abort = threading.Event()

        def on_response(_d, response):
            if response == Gtk.ResponseType.OK:
                run_btn.set_sensitive(False)
                dry_toggle.set_sensitive(False)
                abort_btn.set_sensitive(True)
                self._backup_batch(conns, settings, dry_toggle.get_active(),
                                   abort, results,
                                   done=lambda: (abort_btn.set_sensitive(False),
                                                 close_btn.grab_focus()))
                return
            if response == 1:
                abort.set()
                abort_btn.set_sensitive(False)
                return
            abort.set()
            d.destroy()

        d.connect("response", on_response)
        d.show_all()

    def _backup_batch(self, conns: list, settings, dry_run: bool,
                      abort: threading.Event, results, done) -> None:
        """Worker thread: one PC after another, live steps into `results`."""
        stamp = time.strftime(rcm.BACKUP_STAMP)

        def set_row(i, verdict, folder=""):
            def apply():
                results[i][1] = verdict
                if folder:
                    results[i][2] = folder
            GLib.idle_add(apply)

        def worker():
            counts = {"ok": 0, "fail": 0}
            for i, c in enumerate(conns):
                if abort.is_set():
                    set_row(i, "— aborted")
                    continue
                set_row(i, "⟳ starting…")
                try:
                    r = rcm.backup_one(
                        c, settings, stamp, dry_run=dry_run, abort=abort,
                        progress=lambda text, i=i: set_row(i, f"⟳ {text}"))
                except rcm.ConfigError as problem:
                    r = rcm.BackupResult(c.sel, False, str(problem))
                where = str((r.archive or r.log).parent) if (r.archive or r.log) else ""
                if not r.idle:
                    counts["ok" if r.ok else "fail"] += 1
                mark = "–" if r.idle else "✓" if r.ok else "✗"
                set_row(i, f"{mark} {r.message}", where)
            removed = [] if dry_run else rcm.prune_backups(settings)
            GLib.idle_add(done)
            GLib.idle_add(self.say,
                          f"backup{' dry run' if dry_run else ''}: "
                          f"{counts['ok']} ✓, {counts['fail']} ✗ on "
                          f"{len(conns)} host(s)"
                          + (f"; removed {len(removed)} run(s) older than "
                             f"{settings.keep_days} days" if removed else ""))

        threading.Thread(target=worker, daemon=True).start()

    def _script_one_host(self, c, script_path) -> tuple[int, str, str]:
        """(exit code, output, transport) for one host: SSH else WinRM."""
        if rcm.probe_host(c.host, 22, timeout=2.0):
            target = f"{c.username}@{c.host}" if c.username else c.host
            with open(script_path) as script:
                completed = rcm.run_child(
                    ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                     target, "bash -s"], stdin=script,
                    capture_output=True, text=True, timeout=300)
            return (completed.returncode,
                    completed.stdout + completed.stderr, "ssh")
        winrm_port = next((p for p in (5985, 5986)
                           if rcm.probe_host(c.host, p, timeout=2.0)), 0)
        if not winrm_port:
            raise RuntimeError("no transport — nothing on 22 (ssh) "
                               "or 5985/5986 (winrm)")
        winrm = self._ensure_pywinrm()
        user, pw = rcm.creds_lookup(c.sel, c.username)
        if not pw or pw == "CHANGEME":
            raise RuntimeError("winrm needs a password on the credential chain")
        scheme = "https" if winrm_port == 5986 else "http"
        session = winrm.Session(
            f"{scheme}://{c.host}:{winrm_port}/wsman", auth=(user, pw),
            transport="ntlm", server_cert_validation="ignore")
        if script_path.suffix.lower() == ".ps1":
            reply = session.run_ps(script_path.read_text(encoding="utf-8", errors="replace"))
        else:
            # Send-then-run, same shape as the sftp path: the bytes land in
            # %TEMP% and cmd runs them, so .bat files behave exactly as if
            # double-clicked on the machine.
            import base64
            b64 = base64.b64encode(script_path.read_bytes()).decode()
            reply = session.run_ps(
                f"$p = Join-Path $env:TEMP 'rcm-{script_path.name}'; "
                f"[IO.File]::WriteAllBytes($p, "
                f"[Convert]::FromBase64String('{b64}')); "
                "& cmd.exe /c $p; exit $LASTEXITCODE")
        output = (reply.std_out + reply.std_err).decode(errors="replace")
        return reply.status_code, output, f"winrm:{winrm_port}"

    def _ensure_pywinrm(self):
        """Import pywinrm, pip-installing --user on first WinRM use."""
        try:
            import winrm
            return winrm
        except ImportError:
            pass
        if rcm.FROZEN:
            # sys.executable is the .exe itself, not a Python pip can run in.
            raise RuntimeError("WinRM needs pywinrm, which the Windows .exe "
                               "does not include — run this script from the "
                               "manager started with Python (see README)")
        GLib.idle_add(self.say, "installing pywinrm (first WinRM use)…")
        import sys
        done = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--user", "pywinrm"],
            capture_output=True, text=True, timeout=300)
        if done.returncode != 0:
            tail = (done.stderr.strip() or "?").splitlines()[-1]
            raise RuntimeError(f"pip install --user pywinrm failed: {tail}")
        import importlib
        import site
        importlib.invalidate_caches()
        if site.getusersitepackages() not in sys.path:
            sys.path.append(site.getusersitepackages())
        import winrm
        return winrm

    @help_topic_gui("logs-page", "The Logs page", ("logs", "history", "audit"),
                    section="Logs")
    def show_logs(self, sel: str = "") -> None:
        """Every session, script run, probe change and wake is on the Logs page.

        Reached from the Layout menu (Logs…), ▤ Logs under the Browse
        sidebar, or right-click ▸ History — the same page pre-filtered to one
        connection. The chips narrow to sessions / scripts / probes, the text
        box matches any field, and the range reaches back up to 90 days.
        Selecting a row shows every field the event carries, plus the
        captured output for script runs (one file per host per run under
        logs/output/). Export… writes exactly what the filters show, as CSV.
        """
        self.reset_body_references()
        self.show_tab_strip(False)
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        page.set_border_width(12)
        holder = {"records": [], "filtered": [], "sel": sel}

        bar = Gtk.Box(spacing=8)
        back = Gtk.Button(label="‹ Back")
        back.connect("clicked",
                     lambda *_: self.apply_layout(self.ui_state["layout"]))
        bar.pack_start(back, False, False, 0)
        heading = Gtk.Label()
        heading.set_markup("<b>Logs</b>")
        bar.pack_start(heading, False, False, 0)

        chip_groups = (("All", None), ("Sessions", {"launch", "terminal"}),
                       ("Scripts", {"script", "send-script"}),
                       ("Probes", {"probe", "wake"}), ("Other", "other"))
        named_union = {k for _t, kinds in chip_groups
                       if isinstance(kinds, set) for k in kinds}
        holder["kinds"] = None
        chip_anchor = None
        for title, kinds in chip_groups:
            chip = Gtk.RadioButton.new_with_label_from_widget(chip_anchor, title)
            chip.set_mode(False)     # draw as a toggle, not a dot
            chip_anchor = chip_anchor or chip

            def on_chip(button, kinds=kinds):
                if button.get_active():
                    holder["kinds"] = kinds
                    refilter()
            chip.connect("toggled", on_chip)
            bar.pack_start(chip, False, False, 0)

        entry = Gtk.SearchEntry()
        entry.set_placeholder_text("filter connection, host, text…")
        entry.connect("search-changed", lambda *_: refilter())
        bar.pack_start(entry, True, True, 0)

        days_combo = Gtk.ComboBoxText()
        for label in ("Today", "7 days", "14 days", "30 days", "90 days"):
            days_combo.append_text(label)
        days_combo.set_active(2)

        def on_days(_combo):
            days = {0: 1, 1: 7, 2: 14, 3: 30, 4: 90}[days_combo.get_active()]
            holder["records"] = rcm.read_log_events(days=days)
            refilter()
        days_combo.connect("changed", on_days)
        bar.pack_start(days_combo, False, False, 0)

        export_btn = Gtk.Button(label="Export…")
        bar.pack_start(export_btn, False, False, 0)
        page.pack_start(bar, False, False, 0)

        history_row = Gtk.Box(spacing=6)
        history_chip = Gtk.Button()
        history_chip.set_relief(Gtk.ReliefStyle.NONE)

        def sync_history_chip():
            if holder["sel"]:
                history_chip.set_label(f"history: {holder['sel']}  ✕")
                history_row.show_all()
            else:
                history_row.hide()

        def clear_history(*_a):
            holder["sel"] = ""
            sync_history_chip()
            refilter()
        history_chip.connect("clicked", clear_history)
        history_row.pack_start(history_chip, False, False, 0)
        page.pack_start(history_row, False, False, 0)

        store = Gtk.ListStore(str, str, str, str, int)
        view = Gtk.TreeView(model=store)
        for i, (title, expand) in enumerate((("Time", False), ("Kind", False),
                                             ("Connection", False),
                                             ("Event", True))):
            # Only Event ellipsizes; the narrow columns show whole values.
            renderer = Gtk.CellRendererText(
                ellipsize=Pango.EllipsizeMode.END if expand
                else Pango.EllipsizeMode.NONE)
            col = Gtk.TreeViewColumn(title, renderer, text=i)
            col.set_resizable(True)
            col.set_expand(expand)
            view.append_column(col)
        scroller = Gtk.ScrolledWindow()
        scroller.add(view)
        scroller.set_shadow_type(Gtk.ShadowType.IN)

        detail_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        detail_head = Gtk.Box(spacing=8)
        detail_title = Gtk.Label(xalign=0)
        detail_title.set_markup("<small>select an event for its detail</small>")
        detail_title.get_style_context().add_class("dim-label")
        detail_head.pack_start(detail_title, True, True, 0)
        copy_btn = Gtk.Button(label="Copy")
        copy_btn.set_sensitive(False)
        detail_head.pack_end(copy_btn, False, False, 0)
        detail_box.pack_start(detail_head, False, False, 0)
        detail_view = Gtk.TextView(editable=False, monospace=True)
        detail_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        detail_scroller = Gtk.ScrolledWindow()
        detail_scroller.add(detail_view)
        detail_scroller.set_shadow_type(Gtk.ShadowType.IN)
        detail_box.pack_start(detail_scroller, True, True, 0)

        split = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL)
        split.pack1(scroller, True, False)
        split.pack2(detail_box, False, True)
        split.set_position(320)
        page.pack_start(split, True, True, 0)

        foot = Gtk.Label(xalign=0)
        foot.set_markup(f"<small>{GLib.markup_escape_text(str(rcm.LOGS_DIR))}"
                        "/YYYY-MM-DD.jsonl · one line per event, plain files, "
                        "rotated daily · script output under logs/output/"
                        "</small>")
        foot.get_style_context().add_class("dim-label")
        page.pack_start(foot, False, False, 0)

        def when(ts: str) -> str:
            from datetime import datetime
            try:
                t = datetime.fromisoformat(ts).astimezone()
            except ValueError:
                return ts
            now = datetime.now().astimezone()
            return (t.strftime("%H:%M:%S") if t.date() == now.date()
                    else t.strftime("%b %d %H:%M"))

        def refilter(*_a):
            text = entry.get_text().strip().lower()
            store.clear()
            holder["filtered"] = []
            for record in holder["records"]:
                if holder["sel"] and record.get("sel") != holder["sel"]:
                    continue
                kind = record.get("kind", "")
                wanted = holder["kinds"]
                if wanted == "other":
                    if kind in named_union:
                        continue
                elif wanted and kind not in wanted:
                    continue
                if text and text not in " ".join(
                        str(v).lower() for v in record.values()):
                    continue
                holder["filtered"].append(record)
                store.append([when(record.get("ts", "")), kind,
                              record.get("sel", ""), event_summary(record),
                              len(holder["filtered"]) - 1])

        def on_row_selected(selection):
            model, it = selection.get_selected()
            if not it:
                return
            record = holder["filtered"][model[it][4]]
            detail_title.set_markup("<b>{}</b>  <small>{}</small>".format(
                GLib.markup_escape_text(
                    record.get("sel", "") or record.get("kind", "")),
                GLib.markup_escape_text(record.get("ts", ""))))
            lines = [f"{k} = {v}" for k, v in record.items()]
            out_path = record.get("output", "")
            if not out_path and record.get("kind") == "script" \
                    and record.get("sel"):
                legacy = (rcm.LOGS_DIR / "output"
                          / f"{rcm.slugify(record['sel'])}.log")
                if legacy.is_file():
                    out_path = str(legacy)
            if out_path and Path(out_path).is_file():
                captured = Path(out_path).read_text(encoding="utf-8", errors="replace")
                lines += ["", f"--- captured output ({out_path}) ---",
                          captured[-20000:]]
            detail_view.get_buffer().set_text("\n".join(lines))
            copy_btn.set_sensitive(True)
        view.get_selection().connect("changed", on_row_selected)

        def do_copy(*_a):
            buffer = detail_view.get_buffer()
            text = buffer.get_text(buffer.get_start_iter(),
                                   buffer.get_end_iter(), False)
            Gtk.Clipboard.get_default(Gdk.Display.get_default()).set_text(
                text, -1)
            self.say("event detail copied")
        copy_btn.connect("clicked", do_copy)

        def do_export(*_a):
            dest = self._file_dialog("Export filtered log",
                                     Gtk.FileChooserAction.SAVE,
                                     name="rcm-log.csv")
            if not dest:
                return
            import csv
            import json
            with open(dest, "w", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                writer.writerow(["ts", "kind", "connection", "event", "raw"])
                for record in holder["filtered"]:
                    writer.writerow([record.get("ts", ""),
                                     record.get("kind", ""),
                                     record.get("sel", ""),
                                     event_summary(record),
                                     json.dumps(record, ensure_ascii=False)])
            self.say(f"exported {len(holder['filtered'])} event(s) → {dest}")
        export_btn.connect("clicked", do_export)

        holder["records"] = rcm.read_log_events(days=14)
        refilter()
        self.layout_container.pack_start(page, True, True, 0)
        self.layout_container.show_all()
        sync_history_chip()

    def show_connection_history(self, c) -> None:
        """Right-click ▸ History: the Logs page pre-filtered to one host."""
        self.show_logs(sel=c.sel)

    @help_topic_gui("setup-page", "The Setup page",
                    ("setup", "cards", "config files", "warnings"),
                    section="The window")
    def on_setup(self) -> None:
        """Everything that used to hide in the menu lives on the Setup page.

        Six cards — Protocols, Credentials, Keyboard shortcuts,
        Import/Export, Workspaces, Backups — each fronting the same plain
        files you can edit by hand. Warnings from the health check appear as a banner
        with a one-click action, and the badge on the Setup entry counts
        them.
        """
        self.reset_body_references()
        self.show_tab_strip(False)
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        page.set_border_width(12)
        bar = Gtk.Box(spacing=8)
        back = Gtk.Button(label="‹ Back")
        back.connect("clicked",
                     lambda *_: self.apply_layout(self.ui_state["layout"]))
        bar.pack_start(back, False, False, 0)
        heading = Gtk.Label()
        heading.set_markup("<b>Setup</b>")
        bar.pack_start(heading, False, False, 0)
        page.pack_start(bar, False, False, 0)

        openers = {"protocols": self.on_protocols,
                   "credentials": self.on_credentials,
                   "shortcuts": self.on_shortcuts}
        for warning in rcm.config_health():
            banner = Gtk.Box(spacing=8)
            mark = Gtk.Label()
            colour = "#c04040" if warning.severity == "error" else "#b5890a"
            mark.set_markup(f'<span foreground="{colour}">⚠ '
                            f'{GLib.markup_escape_text(warning.message)}</span>')
            mark.set_line_wrap(True)
            mark.set_xalign(0)
            banner.pack_start(mark, True, True, 0)
            action = openers.get(warning.setup_section)
            if action:
                fix = Gtk.Button(label="Open…")
                fix.connect("clicked", lambda _b, a=action: a())
                banner.pack_end(fix, False, False, 0)
            page.pack_start(banner, False, False, 0)

        grid = Gtk.Grid(column_spacing=12, row_spacing=12,
                        column_homogeneous=True)
        page.pack_start(grid, False, False, 0)

        def card(col, row, title, blurb, buttons, summary_markup="",
                 warn=False):
            frame = Gtk.Frame()
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            box.set_border_width(12)
            frame.add(box)
            head = Gtk.Label(xalign=0)
            head.set_markup(f"<b>{title}</b>" + ("  ⚠" if warn else ""))
            box.pack_start(head, False, False, 0)
            if summary_markup:
                # The card states what is configured right now; the dim line
                # under it names the file that says so.
                summary = Gtk.Label(xalign=0)
                summary.set_markup(summary_markup)
                summary.set_line_wrap(True)
                box.pack_start(summary, False, False, 0)
            sub = Gtk.Label(xalign=0)
            sub.set_markup(f"<small>{GLib.markup_escape_text(blurb)}</small>")
            sub.get_style_context().add_class("dim-label")
            sub.set_line_wrap(True)
            box.pack_start(sub, False, False, 0)
            row_box = Gtk.Box(spacing=6)
            for label, handler in buttons:
                b = Gtk.Button(label=label)
                b.connect("clicked", lambda _b, h=handler: h())
                row_box.pack_start(b, False, False, 0)
            box.pack_start(row_box, False, False, 2)
            grid.attach(frame, col, row, 1, 1)

        registry = protocols_safe()
        chips = protocol_badges(list(registry), registry) if registry else \
            "<small>none configured</small>"
        card(0, 0, "Protocols", "protocols.conf — launchers, colours, "
             "detection, credential typing, via-gateways",
             [("Edit…", self.on_protocols),
              ("Add protocol", lambda: self.on_protocols(add=True))],
             summary_markup=chips, warn=not registry)

        scopes = rcm.creds_scopes()
        have_default = rcm.creds_status("DEFAULT")[1]
        scope_line = "  ·  ".join(
            GLib.markup_escape_text(s) for s in scopes[:6]) or "none yet"
        if len(scopes) > 6:
            scope_line += f"  <small>+{len(scopes) - 6} more</small>"
        card(1, 0, "Credentials", "usernames in creds.conf, passwords in the "
             "OS keyring — never on disk",
             ([("Set default…", self.on_credentials)] if not have_default
              else []) + [("Manage…", self.on_credentials)],
             summary_markup=scope_line
             + ("" if have_default else
                "\n<small>no DEFAULT password set — unmatched connections "
                "will prompt</small>"),
             warn=not have_default)

        global_keys, per_session = rcm.load_shortcuts()
        key_bits = []
        if global_keys.get("focus"):
            key_bits.append(f"{pretty_key(global_keys['focus'])} raise")
        if global_keys.get("next"):
            switcher = pretty_key(global_keys["next"])
            if global_keys.get("prev"):
                switcher += "/" + pretty_key(global_keys["prev"]).split("+")[-1]
            key_bits.append(f"{switcher} switcher")
        workspace_keys = sum(1 for k in per_session if k.startswith("workspace:"))
        connection_keys = len(per_session) - workspace_keys
        summary = "  ·  ".join(key_bits + [f"{connection_keys} connection keys"]
                               + ([f"{workspace_keys} workspace keys"]
                                  if workspace_keys else []))
        card(0, 1, "Keyboard shortcuts", "shortcuts.conf — global keys, "
             "per-connection jumps, workspace:<name> bindings",
             [("Edit…", self.on_shortcuts),
              ("Reinstall", lambda: self.install_shortcuts_and_say("reinstalled"))],
             summary_markup=GLib.markup_escape_text(summary))

        card(1, 1, "Import / Export",
             "CSV round-trip, .rdp files, Radmin phonebook (.rpb)",
             [("Import CSV…", self.on_import), ("Export…", self.on_export),
              ("Phonebook…", self.on_phonebook)],
             summary_markup="<small>{} connection(s) in {} group(s)</small>"
             .format(len(rcm.conns_cached()), len(rcm.groups())))

        try:
            spaces = rcm.load_workspaces()
        except Exception:      # noqa: BLE001 -- a typo here must not blank Setup
            spaces = {}
        space_line = "  ·  ".join(
            f"{GLib.markup_escape_text(name)} <small>({len(members)})</small>"
            for name, members in list(spaces.items())[:4]) or "none yet"
        card(0, 2, "Workspaces",
             "workspaces.conf — named sets opened together, with per-member "
             "protocol and monitor and a shortcut per set",
             [("Edit…", self.on_workspaces)], summary_markup=space_line)

        try:
            backups = rcm.load_backup_settings()
            covered = [c for c in rcm.conns_cached()
                       if rcm.backup_folders(c.sel, backups)]
            backup_line = (f"{len(covered)} PC(s) with folders · "
                           f"{len(backups.dest)} destination(s) · "
                           f"{len(backups.skip)} skip rule(s)")
        except rcm.ConfigError as problem:
            backup_line = f"⚠ {problem}"
        card(1, 2, "Backups",
             "backups.conf — per project: where archives go, the folders on "
             "each PC, the skip regex; with a preview against a PC",
             [("Edit…", self.on_backups)],
             summary_markup=GLib.markup_escape_text(backup_line))

        foot = Gtk.Label(xalign=0)
        foot.set_markup(f"<small>all of it plain files in "
                        f"{GLib.markup_escape_text(str(rcm.APP))} — edit by "
                        "hand whenever you prefer; the window notices on the "
                        "next refresh</small>")
        foot.get_style_context().add_class("dim-label")
        page.pack_start(foot, False, False, 0)
        self.layout_container.pack_start(page, True, True, 0)
        self.layout_container.show_all()

    @help_topic_gui("workspace-editor", "Editing workspaces",
                    ("workspace", "editor", "members", "monitor", "set"),
                    section="Connections")
    def on_workspaces(self, select: str = "") -> None:
        """Setup ▸ Workspaces edits the named sets without leaving the window.

        Pick or create a workspace, then shape its member list: add
        connections, drag rows to set the launch order, and edit the
        Protocol and Monitor cells in place (blank means the connection's
        default and no placement; monitors are 1-based in xrandr order).
        Each workspace can take a keyboard shortcut here too — stored as
        `workspace:<name>` in shortcuts.conf. The quickest start is
        right-click on a selection ▸ "Save as workspace…", then open this
        editor for monitors and keys. Save rewrites workspaces.conf;
        members that no longer exist are flagged, not silently dropped.
        """
        spaces = {name: [dict(m) for m in members]
                  for name, members in rcm.load_workspaces().items()}
        ws_bindings = {k[len("workspace:"):]: v
                       for k, v in rcm.load_shortcuts()[1].items()
                       if k.startswith("workspace:")}
        d = Gtk.Dialog(title="Workspaces", transient_for=self, modal=True)
        d.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                      Gtk.STOCK_SAVE, Gtk.ResponseType.OK)
        d.set_default_size(560, 420)
        box = d.get_content_area()
        box.set_border_width(10)
        box.set_spacing(6)

        picker_row = Gtk.Box(spacing=6)
        picker = Gtk.ComboBoxText()
        picker_row.pack_start(picker, True, True, 0)
        new_btn = Gtk.Button(label="New…")
        rename_btn = Gtk.Button(label="Rename…")
        delete_btn = Gtk.Button(label="Delete")
        for b in (new_btn, rename_btn, delete_btn):
            picker_row.pack_start(b, False, False, 0)
        box.pack_start(picker_row, False, False, 0)

        store = Gtk.ListStore(str, str, str, str)   # sel, proto, monitor, mark
        view = Gtk.TreeView(model=store)
        view.set_reorderable(True)   # drag rows: member order is launch order
        sel_col = Gtk.TreeViewColumn("Member", Gtk.CellRendererText(), text=0)
        sel_col.set_expand(True)
        view.append_column(sel_col)
        proto_renderer = Gtk.CellRendererCombo(editable=True, has_entry=False)
        proto_model = Gtk.ListStore(str)
        proto_model.append(["(default)"])
        for pid in rcm.protocol_ids():
            proto_model.append([pid])
        proto_renderer.set_property("model", proto_model)
        proto_renderer.set_property("text-column", 0)

        def on_proto_edited(_r, path, text):
            store[path][1] = "" if text == "(default)" else text
        proto_renderer.connect("edited", on_proto_edited)
        proto_col = Gtk.TreeViewColumn("Protocol", proto_renderer)
        proto_col.set_cell_data_func(
            proto_renderer,
            lambda _c, cell, model, it, _d:
            cell.set_property("text", model[it][1] or "(default)"))
        view.append_column(proto_col)
        monitor_renderer = Gtk.CellRendererText(editable=True)

        def on_monitor_edited(_r, path, text):
            text = text.strip()
            if text and not text.isdigit():
                self.say(f"monitor must be a number (1-based), not {text!r}")
                return
            store[path][2] = text
        monitor_renderer.connect("edited", on_monitor_edited)
        monitor_col = Gtk.TreeViewColumn("Monitor", monitor_renderer)
        monitor_col.set_cell_data_func(
            monitor_renderer,
            lambda _c, cell, model, it, _d:
            cell.set_property("text", model[it][2] or "—"))
        view.append_column(monitor_col)
        view.append_column(Gtk.TreeViewColumn("", Gtk.CellRendererText(),
                                              text=3))
        scroller = Gtk.ScrolledWindow()
        scroller.set_shadow_type(Gtk.ShadowType.IN)
        scroller.add(view)
        box.pack_start(scroller, True, True, 0)

        add_row = Gtk.Box(spacing=6)
        add_combo = Gtk.ComboBoxText()
        add_row.pack_start(add_combo, True, True, 0)
        add_btn = Gtk.Button(label="Add member")
        add_row.pack_start(add_btn, False, False, 0)
        remove_btn = Gtk.Button(label="Remove")
        add_row.pack_start(remove_btn, False, False, 0)
        box.pack_start(add_row, False, False, 0)

        shortcut_row = Gtk.Box(spacing=8)
        shortcut_row.pack_start(Gtk.Label(label="Shortcut", xalign=0),
                                False, False, 0)
        shortcut_btn = ShortcutButton("")
        shortcut_row.pack_start(shortcut_btn, False, False, 0)
        shortcut_hint = Gtk.Label(xalign=0)
        shortcut_hint.set_markup("<small>opens the whole set — saved as "
                                 "workspace:&lt;name&gt; in shortcuts.conf"
                                 "</small>")
        shortcut_hint.get_style_context().add_class("dim-label")
        shortcut_row.pack_start(shortcut_hint, False, False, 0)
        box.pack_start(shortcut_row, False, False, 0)

        status = Gtk.Label(xalign=0)
        status.get_style_context().add_class("dim-label")
        box.pack_start(status, False, False, 0)

        current = {"name": ""}

        def refresh_add_choices():
            add_combo.remove_all()
            members = {row[0] for row in store}
            for c in rcm.conns_cached():
                if c.sel not in members:
                    add_combo.append_text(c.sel)
            add_combo.set_active(0)

        def stash():
            if current["name"]:
                spaces[current["name"]] = [
                    {"sel": row[0], "protocol": row[1], "monitor": row[2]}
                    for row in store]
                ws_bindings[current["name"]] = shortcut_btn.binding

        def load_space(name):
            current["name"] = name
            store.clear()
            missing = []
            for member in spaces.get(name, []):
                known = rcm.find(member["sel"]) is not None
                if not known:
                    missing.append(member["sel"])
                store.append([member["sel"], member.get("protocol", ""),
                              member.get("monitor", ""),
                              "" if known else "⚠ not found"])
            shortcut_btn.binding = ws_bindings.get(name, "")
            shortcut_btn.refresh()
            status.set_markup("<small>{}</small>".format(GLib.markup_escape_text(
                f"⚠ unknown members kept as written: {', '.join(missing)}"
                if missing else
                "drag rows to reorder — members launch top to bottom, 2s apart")))
            refresh_add_choices()
            editable = bool(name)
            for widget in (view, add_combo, add_btn, remove_btn, shortcut_btn,
                           rename_btn, delete_btn):
                widget.set_sensitive(editable)

        def refresh_picker(select_name=""):
            picker.remove_all()
            for name in spaces:
                picker.append_text(name)
            names = list(spaces)
            if select_name and select_name in names:
                picker.set_active(names.index(select_name))
            elif names:
                picker.set_active(0)
            else:
                load_space("")

        def on_picked(_c):
            name = picker.get_active_text()
            if name is not None and name != current["name"]:
                stash()
                load_space(name)
        picker.connect("changed", on_picked)

        def on_new(_b):
            name = self._ask_text("New workspace", "Workspace name")
            if not name:
                return
            if name in spaces:
                self.say(f"workspace {name!r} already exists")
                return
            stash()
            spaces[name] = []
            refresh_picker(select_name=name)
        new_btn.connect("clicked", on_new)

        def on_rename(_b):
            old = current["name"]
            if not old:
                return
            name = self._ask_text("Rename workspace", "Workspace name", old)
            if not name or name == old:
                return
            if name in spaces:
                self.say(f"workspace {name!r} already exists")
                return
            stash()
            spaces[name] = spaces.pop(old)
            ws_bindings[name] = ws_bindings.pop(old, "")
            current["name"] = ""
            refresh_picker(select_name=name)
        rename_btn.connect("clicked", on_rename)

        def on_delete(_b):
            name = current["name"]
            if not name:
                return
            spaces.pop(name, None)
            ws_bindings.pop(name, None)
            current["name"] = ""
            refresh_picker()
        delete_btn.connect("clicked", on_delete)

        def on_add(_b):
            sel = add_combo.get_active_text()
            if sel:
                store.append([sel, "", "", ""])
                refresh_add_choices()
        add_btn.connect("clicked", on_add)

        def on_remove(_b):
            model, it = view.get_selection().get_selected()
            if it:
                model.remove(it)
                refresh_add_choices()
        remove_btn.connect("clicked", on_remove)

        d.show_all()
        refresh_picker(select_name=select)
        response = d.run()
        stash()
        d.destroy()
        if response != Gtk.ResponseType.OK:
            return
        rcm.save_workspaces(spaces)
        globals_, per_session = rcm.load_shortcuts()
        per_session = {k: v for k, v in per_session.items()
                       if not k.startswith("workspace:")}
        for name, binding in ws_bindings.items():
            if name in spaces and binding:
                per_session[f"workspace:{name}"] = binding
        rcm.save_shortcuts(globals_, per_session)
        _count, key_warnings = self.install_shortcuts()
        self.refresh_sidebar()
        self.say(f"{len(spaces)} workspace(s) saved to workspaces.conf"
                 + (f" — {key_warnings[0]}" if key_warnings else ""))

    def on_backups(self) -> None:
        """Setup ▸ Backups edits backups.conf: where each project's archives
        go, what each PC keeps, and what the skip regex leaves out.

        Each row is a scope — DEFAULT, a group (a project), or one connection
        — and each column is looked up on its own, most specific row first,
        like credentials: a blank cell inherits from the broader rows. In
        Folders and Skip a single "-" means "none here" and stops inheriting
        (a PLC inside a group that backs up C:\\PRODUCTION, say). A regex
        that does not compile marks its row and holds Save. Under Check, pick
        a connection to see what its chain resolves to and which row said
        so; Preview lists that PC's folders over C$ with the regex as edited
        — what would be left out, largest first, and the largest files kept
        — and archives nothing. Archiver, retention, scratch folder and
        timeout sit under Advanced. Save rewrites backups.conf, comments
        included.
        """
        try:
            current = rcm.load_backup_settings()
        except rcm.ConfigError as problem:
            self._dialog(Gtk.MessageType.ERROR, "backups.conf has a problem",
                         str(problem))
            return
        d = Gtk.Dialog(title="Backups", transient_for=self, modal=True)
        d.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                      Gtk.STOCK_SAVE, Gtk.ResponseType.OK)
        d.set_default_size(900, 660)
        box = d.get_content_area()
        box.set_border_width(10)
        box.set_spacing(6)

        intro = Gtk.Label(xalign=0)
        intro.set_markup(
            "<small>Most specific row wins, per column. Blank inherits; "
            "<b>-</b> in Folders or Skip means none here. Skip is a regex on "
            "each file's full path on the PC (C:\\PRODUCTION\\Logs\\a.dmp), "
            "case ignored; a folder it matches, tested with a trailing \\, "
            "is left out whole.</small>")
        intro.set_line_wrap(True)
        intro.get_style_context().add_class("dim-label")
        box.pack_start(intro, False, False, 0)

        # scope, destination, folders, skip, problem
        store = Gtk.ListStore(str, str, str, str, str)
        scopes = list(dict.fromkeys(
            ["DEFAULT"] + list(current.dest) + list(current.folders)
            + list(current.skip)))

        def cell_value(table, scope):
            if scope not in table:
                return ""
            return table[scope] or "-"

        for scope in scopes:
            store.append([scope, current.dest.get(scope, ""),
                          cell_value(current.folders, scope),
                          cell_value(current.skip, scope), ""])

        def problem_of(row) -> str:
            folders, skip = row[2].strip(), row[3].strip()
            if skip and skip != "-":
                try:
                    re.compile(skip)
                except re.error as e:
                    return f"regex: {e}"
            if folders and folders != "-":
                for folder in folders.split(";"):
                    if folder.strip() and not re.match(
                            r"^[A-Za-z]:\\", folder.strip().rstrip("\\") + "\\"):
                        return f"not a full path: {folder.strip()}"
            return ""

        view = Gtk.TreeView(model=store)
        view.append_column(Gtk.TreeViewColumn("Scope", Gtk.CellRendererText(),
                                              text=0))
        for index, title, tip in (
                (1, "Destination", "folder on this computer; a day folder "
                                   "is made inside"),
                (2, "Folders", "on the PC, ; between several — - for none"),
                (3, "Skip regex", "paths to leave out — - for none")):
            renderer = Gtk.CellRendererText(editable=True,
                                            ellipsize=Pango.EllipsizeMode.END)

            def on_edited(_r, path, text, column=index):
                store[path][column] = text.strip()
                store[path][4] = problem_of(store[path])
                refresh_check()
            renderer.connect("edited", on_edited)
            column = Gtk.TreeViewColumn(title, renderer, text=index)
            column.set_resizable(True)
            column.set_expand(True)
            header = Gtk.Label(label=title)
            header.set_tooltip_text(tip)
            header.show()
            column.set_widget(header)
            view.append_column(column)
        problem_renderer = Gtk.CellRendererText(foreground="#c04040")
        view.append_column(Gtk.TreeViewColumn("", problem_renderer, text=4))
        scroller = Gtk.ScrolledWindow()
        scroller.set_shadow_type(Gtk.ShadowType.IN)
        scroller.set_min_content_height(150)
        scroller.add(view)
        box.pack_start(scroller, True, True, 0)

        add_row = Gtk.Box(spacing=6)
        add_combo = Gtk.ComboBoxText()
        add_row.pack_start(add_combo, True, True, 0)
        add_btn = Gtk.Button(label="Add scope")
        remove_btn = Gtk.Button(label="Remove")
        add_row.pack_start(add_btn, False, False, 0)
        add_row.pack_start(remove_btn, False, False, 0)
        box.pack_start(add_row, False, False, 0)

        def refresh_add_choices():
            add_combo.remove_all()
            present = {row[0] for row in store}
            for scope in ["DEFAULT"] + rcm.groups() + [c.sel for c in rcm.conns_cached()]:
                if scope not in present:
                    add_combo.append_text(scope)
            add_combo.set_active(0)

        def on_add(_b):
            scope = add_combo.get_active_text()
            if scope:
                store.append([scope, "", "", "", ""])
                refresh_add_choices()
                refresh_check()
        add_btn.connect("clicked", on_add)

        def on_remove(_b):
            model, it = view.get_selection().get_selected()
            if it:
                model.remove(it)
                refresh_add_choices()
                refresh_check()
        remove_btn.connect("clicked", on_remove)

        advanced = Gtk.Expander(label="Advanced — archiver, retention, scratch "
                                      "folder, timeout")
        grid = Gtk.Grid(column_spacing=8, row_spacing=4, margin_top=4)
        keep_spin = Gtk.SpinButton.new_with_range(0, 3650, 1)
        keep_spin.set_value(current.keep_days)
        archiver_entry = Gtk.Entry(text=current.archiver, hexpand=True)
        extension_entry = Gtk.Entry(text=current.extension, width_chars=6)
        temp_entry = Gtk.Entry(text=current.remote_temp)
        timeout_spin = Gtk.SpinButton.new_with_range(1, 1440, 5)
        timeout_spin.set_value(current.timeout_minutes)
        for row_index, (label, widget) in enumerate((
                ("Keep day folders (days, 0 = forever)", keep_spin),
                ("Archiver on each PC ({archive} {list})", archiver_entry),
                ("Archive extension", extension_entry),
                ("Scratch folder on each PC", temp_entry),
                ("Give up after (minutes)", timeout_spin))):
            grid.attach(Gtk.Label(label=label, xalign=0), 0, row_index, 1, 1)
            grid.attach(widget, 1, row_index, 1, 1)
        advanced.add(grid)
        box.pack_start(advanced, False, False, 0)

        check_frame = Gtk.Frame(label=" Check and preview ")
        check_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        check_box.set_border_width(8)
        check_frame.add(check_box)
        pick_row = Gtk.Box(spacing=6)
        check_combo = Gtk.ComboBoxText()
        for c in rcm.conns_cached():
            check_combo.append_text(c.sel)
        pick_row.pack_start(check_combo, True, True, 0)
        preview_btn = Gtk.Button(label="Preview")
        preview_btn.set_tooltip_text("list the PC's folders over C$ with the "
                                     "regex as edited — archives nothing")
        pick_row.pack_start(preview_btn, False, False, 0)
        check_box.pack_start(pick_row, False, False, 0)
        resolved = Gtk.Label(xalign=0, selectable=True)
        resolved.set_line_wrap(True)
        check_box.pack_start(resolved, False, False, 0)
        summary = Gtk.Label(xalign=0)
        summary.set_line_wrap(True)
        check_box.pack_start(summary, False, False, 0)
        found = Gtk.ListStore(str, str, str)    # what, size, path
        found_view = Gtk.TreeView(model=found)
        for index, title in enumerate(("", "Size", "Path")):
            cell = Gtk.CellRendererText(xalign=1.0 if index == 1 else 0.0)
            found_view.append_column(Gtk.TreeViewColumn(title, cell, text=index))
        found_scroller = Gtk.ScrolledWindow()
        found_scroller.set_shadow_type(Gtk.ShadowType.IN)
        found_scroller.set_min_content_height(170)
        found_scroller.add(found_view)
        check_box.pack_start(found_scroller, True, True, 0)
        box.pack_start(check_frame, True, True, 0)

        status = Gtk.Label(xalign=0)
        box.pack_start(status, False, False, 0)

        def edited_settings() -> tuple[object, list[str]]:
            """The settings as the dialog shows them, and what is wrong."""
            tables: dict[str, dict[str, str]] = {"dest": {}, "folders": {},
                                                 "skip": {}}
            problems = []
            for row in store:
                if row[4]:
                    problems.append(f"{row[0]}: {row[4]}")
                if row[1].strip():
                    tables["dest"][row[0]] = row[1].strip()
                for index, name in ((2, "folders"), (3, "skip")):
                    value = row[index].strip()
                    if value:
                        tables[name][row[0]] = "" if value == "-" else value
            archiver = archiver_entry.get_text().strip()
            for placeholder in ("{archive}", "{list}"):
                if placeholder not in archiver:
                    problems.append(f"archiver has no {placeholder}")
            if not extension_entry.get_text().strip(" ."):
                problems.append("archive extension is empty")
            if not re.match(r"^[A-Za-z]:\\", temp_entry.get_text().strip() + "\\"):
                problems.append("scratch folder is not a full path on the PC")
            if "DEFAULT" not in tables["dest"]:
                problems.append("DEFAULT needs a destination")
            settings = rcm.BackupSettings(
                keep_days=keep_spin.get_value_as_int(), archiver=archiver,
                extension=extension_entry.get_text().strip(" ."),
                remote_temp=temp_entry.get_text().strip().rstrip("\\"),
                timeout_minutes=timeout_spin.get_value(), **tables)
            return settings, problems

        def source_of(table, sel):
            for scope in rcm.creds_chain(sel):
                if scope in table:
                    return scope, table[scope]
            return "", None

        def refresh_check(*_):
            sel = check_combo.get_active_text()
            settings, problems = edited_settings()
            status.set_markup('<span foreground="#c04040">{}</span>'.format(
                GLib.markup_escape_text("  ·  ".join(problems))) if problems else
                "<small>Save writes backups.conf; nothing runs until you "
                "back up.</small>")
            if not sel:
                resolved.set_text("")
                return
            lines = []
            for label, table, shown in (
                    ("into", settings.dest, lambda v: f"{v}\\<YYYYMMDD>"),
                    ("folders", settings.folders, lambda v: v or "none"),
                    ("skip", settings.skip, lambda v: v or "nothing")):
                scope, value = source_of(table, sel)
                lines.append(f"<b>{label}</b> "
                             + (f"{GLib.markup_escape_text(shown(value))}  "
                                f"<small>(from {GLib.markup_escape_text(scope)})"
                                f"</small>" if scope else "<i>not set</i>"))
            resolved.set_markup("   ".join(lines))

        check_combo.connect("changed", refresh_check)

        def on_preview(_b):
            sel = check_combo.get_active_text()
            c = rcm.find(sel) if sel else None
            if not c:
                return
            settings, problems = edited_settings()
            if problems:
                summary.set_text("fix the marked problems first")
                return
            preview_btn.set_sensitive(False)
            found.clear()
            summary.set_text(f"listing {c.host}…")

            def show(result):
                preview_btn.set_sensitive(True)
                summary.set_markup(GLib.markup_escape_text(result.message))
                for size, path in result.skipped_largest:
                    found.append(["left out", rcm.human_size(size), path])
                for size, path in result.largest:
                    found.append(["kept", rcm.human_size(size), path])

            def work():
                try:
                    result = rcm.backup_one(
                        c, settings, time.strftime(rcm.BACKUP_STAMP),
                        dry_run=True,
                        progress=lambda t: GLib.idle_add(summary.set_text, t))
                except rcm.ConfigError as problem:
                    result = rcm.BackupResult(c.sel, False, str(problem))
                GLib.idle_add(show, result)
            threading.Thread(target=work, daemon=True).start()
        preview_btn.connect("clicked", on_preview)

        for widget in (archiver_entry, extension_entry, temp_entry):
            widget.connect("changed", refresh_check)
        configured = [c.sel for c in rcm.conns_cached()
                      if source_of(current.folders, c.sel)[1]]
        if configured:
            check_combo.set_active(
                [c.sel for c in rcm.conns_cached()].index(configured[0]))
        refresh_add_choices()
        for row in store:
            row[4] = problem_of(row)
        d.show_all()
        refresh_check()
        while True:
            response = d.run()
            if response != Gtk.ResponseType.OK:
                d.destroy()
                return
            settings, problems = edited_settings()
            if not problems:
                break
            refresh_check()
        d.destroy()
        rcm.save_backup_settings(settings)
        self.say("backups.conf saved")

    @help_topic_gui("help-window", "The Help window (F1)",
                    ("help", "f1", "guide", "open code"), section="Help")
    def show_help(self, topic_id: str = "") -> None:
        """F1 opens the guide — anywhere, for the control under focus.

        Widgets carry their topic; with none, the index opens. Every topic is
        generated from the source docstring that implements the behaviour and
        ends with an Open-code link straight to that file and line, opened in
        the first goto-capable editor found (persisted once chosen).
        """
        import rcm_help
        d = Gtk.Dialog(title="Help — Remote Connections", transient_for=self)
        d.set_default_size(680, 460)
        box = d.get_content_area()
        pane = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        pane.set_position(210)
        box.pack_start(pane, True, True, 0)

        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        side.set_border_width(6)
        search = Gtk.SearchEntry()
        search.set_placeholder_text("search help…")
        side.pack_start(search, False, False, 0)
        topics_store = Gtk.TreeStore(str, str)   # title, topic_id
        topics_view = Gtk.TreeView(model=topics_store, headers_visible=False)
        topics_view.append_column(Gtk.TreeViewColumn(
            "", Gtk.CellRendererText(), text=0))
        side_scroller = Gtk.ScrolledWindow()
        side_scroller.add(topics_view)
        side.pack_start(side_scroller, True, True, 0)
        pane.pack1(side, False, False)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        content.set_border_width(10)
        title_label = Gtk.Label(xalign=0)
        body_label = Gtk.Label(xalign=0, yalign=0)
        body_label.set_line_wrap(True)
        body_label.set_selectable(True)
        body_scroller = Gtk.ScrolledWindow()
        body_scroller.add(body_label)
        source_button = Gtk.Button(label="")
        source_button.set_relief(Gtk.ReliefStyle.NONE)
        source_button.set_no_show_all(True)   # shown per topic, when it has one
        content.pack_start(title_label, False, False, 0)
        content.pack_start(body_scroller, True, True, 0)
        content.pack_start(source_button, False, False, 0)
        pane.pack2(content, True, False)

        current = {"topic": None}

        def show_topic(topic):
            current["topic"] = topic
            title_label.set_markup(f"<big><b>{GLib.markup_escape_text(topic.title)}"
                                   "</b></big>")
            body_label.set_text(topic.body)
            source_button.set_label(f"⌁ Open the code — {topic.source_file}:"
                                    f"{topic.source_line} {topic.symbol}()")
            # The .exe ships compiled code only, so its topics have no file.
            source_button.set_visible(bool(topic.source_file))

        def fill(query=""):
            topics_store.clear()
            hits = {t.topic_id for t in rcm_help.search_topics(query)}
            for section, topics in rcm_help.topics_by_section().items():
                visible = [t for t in topics if t.topic_id in hits]
                if not visible:
                    continue
                parent = topics_store.append(None, [section, ""])
                for topic in visible:
                    topics_store.append(parent, [topic.title, topic.topic_id])
            topics_view.expand_all()

        def on_select(selection):
            model, it = selection.get_selected()
            if it and model[it][1]:
                show_topic(rcm_help.HELP_TOPICS[model[it][1]])
        topics_view.get_selection().connect("changed", on_select)
        search.connect("search-changed", lambda e: fill(e.get_text()))

        def open_source(*_a):
            topic = current["topic"]
            if not topic:
                return
            status = rcm.open_in_editor(topic.source_file, topic.source_line)
            if status:
                self.say(status)
                return
            advice = Gtk.MessageDialog(
                transient_for=d, modal=True, message_type=Gtk.MessageType.INFO,
                buttons=Gtk.ButtonsType.NONE, text="No editor we recognise")
            advice.format_secondary_text(
                "To jump to a file and line, install a goto-capable editor "
                "(VS Code, Sublime, gedit, Kate). Or open the file in a plain "
                f"text editor — the topic lives at {topic.source_file} "
                f"line {topic.source_line}.")
            advice.add_buttons("Open with text editor", 1, Gtk.STOCK_CLOSE, 0)
            if advice.run() == 1:
                rcm.open_path(rcm.APP / topic.source_file)
            advice.destroy()
        source_button.connect("clicked", open_source)

        fill()
        if topic_id and topic_id in rcm_help.HELP_TOPICS:
            show_topic(rcm_help.HELP_TOPICS[topic_id])
        elif rcm_help.HELP_TOPICS:
            show_topic(next(iter(rcm_help.HELP_TOPICS.values())))
        d.show_all()
        d.run()
        d.destroy()

    def rebuild_buttons(self) -> None:
        """Redraw the Connect row from protocols.conf."""
        for child in self.button_box.get_children():
            child.destroy()
        protos = protocols_safe()
        if not protos:
            lbl = Gtk.Label()
            lbl.set_markup("<small>no protocols configured — see Protocols…</small>")
            self.button_box.add(lbl)
        # One character of padding either side of the content, which sits at
        # the left: the buttons share one width, so their names line up.
        metrics = self.get_pango_context().get_metrics(None, None)
        char = max(1, metrics.get_approximate_char_width() // Pango.SCALE)
        for pr in protos.values():
            # ▶ and the protocol's name, not "Connect RDP": the row then fits
            # every protocol on one line far more often. The tooltip says it.
            b = Gtk.Button()
            content = Gtk.Box(spacing=max(2, char // 2))
            content.set_halign(Gtk.Align.START)
            content.set_margin_start(char)
            content.set_margin_end(char)
            content.pack_start(Gtk.Image.new_from_icon_name(
                "media-playback-start-symbolic", Gtk.IconSize.BUTTON),
                False, False, 0)
            content.pack_start(Gtk.Label(label=pr.label), False, False, 0)
            b.add(content)
            b.set_tooltip_text(f"Connect {pr.label} — the ticked connections, "
                               "else the selected ones")
            css = "suggested-action" if pr.color in ("", "accent") \
                else protocol_css_class(pr.id)
            b.get_style_context().add_class(css)
            b.get_style_context().add_class("rcm-connect")
            b.connect("clicked", lambda _w, pid=pr.id: self.connect_selected(pid))
            self.button_box.add(b)
        self.button_box.show_all()

    # ---- helpers ----------------------------------------------------------- #
    def say(self, msg: str) -> None:
        self.status.set_text(msg)

    def _tick(self) -> bool:
        # The 4s repaint used to land in the middle of a cell edit and cancel
        # it -- which is why renaming only worked if you typed fast enough.
        if getattr(self, "_editing_cell", False):
            return True
        self.refresh_live()
        return True

    def reload(self) -> None:
        rcm.conns_cached(refresh=True)
        self.sync_tab_states()   # sidebar/filter changes reflect in the strip
        if self.current_layout == "inspector":
            self.reload_inspector()
            self.refresh_health()
            return
        if getattr(self, "icon_box", None) is not None:
            self.refresh_icon_view()
            self.refresh_details_pane()
            self.refresh_sidebar()
            self.refresh_live()
            self.refresh_health()
            return
        if self.store is None:
            return
        keys = rcm.session_bindings()
        ticked = self.checked_sels()
        registry = protocols_safe()
        self.store.clear()

        query = self.parsed_query()

        def highlight(text: str, field_name: str) -> str:
            """Escape, and wrap what the filter matched in the search tint.

            Matched on the raw text and escaped piece by piece, so a regex
            never lands inside an &amp; it did not write.
            """
            patterns = query.patterns_for(field_name) \
                if self.highlight_matches else []
            spans = sorted((m.start(), m.end()) for p in patterns
                           for m in p.finditer(text) if m.end() > m.start())
            out, at = [], 0
            for start, end in spans:
                if end <= at:
                    continue
                start = max(start, at)
                out.append(GLib.markup_escape_text(text[at:start]))
                out.append('<span background="#f8e45c" foreground="#000000">'
                           f'{GLib.markup_escape_text(text[start:end])}</span>')
                at = end
            out.append(GLib.markup_escape_text(text[at:]))
            return "".join(out)

        def connection_row(c, parent):
            name_markup = highlight(c.name, "name")
            state, _scope = rcm.connection_password_state(c)
            if state == "none":
                name_markup += ('\n<small><span foreground="#c04040">'
                                'no password — will prompt</span></small>')
            self.store.append(parent, [
                c.sel in ticked, "", self.net_cell(c), name_markup,
                highlight(c.host, "host"), c.username,
                protocol_badges(c.protocols, registry, c.default_protocol),
                pretty_key(keys.get(c.sel, "")), c.sel, 400, Pango.Style.NORMAL])

        # One shape for every layout: groups are real parent rows, so a group
        # tick carries its members, and a group can be collapsed.
        visible = 0
        nodes: dict[str, Gtk.TreeIter] = {}

        def group_iter(path: str):
            if not path:
                return None
            if path not in nodes:
                parent = group_iter(path.rsplit("/", 1)[0] if "/" in path else "")
                nodes[path] = self.store.append(
                    parent, [False, "", "", GLib.markup_escape_text(
                        path.rsplit("/", 1)[-1]), "", "", "", "", "",
                        700, Pango.Style.NORMAL])
            return nodes[path]

        for c in rcm.conns_cached():
            if not self.connection_matches_query(c):
                continue
            if self.flat_list and not self.chip_filters_allow(c):
                continue
            connection_row(c, group_iter(c.group))
            visible += 1
        for path in sorted(nodes, key=lambda g: g.count("/"), reverse=True):
            self._sync_group_check(nodes[path])
        self.restore_expansion(nodes)

        total = len(rcm.conns_cached())
        if getattr(self, "count_lbl", None):
            self.count_lbl.set_text(f"({visible})" if visible == total
                                    else f"({visible} of {total})")
        if self.filter_entry is not None:
            self.filter_entry.set_tooltip_text(f"{visible} of {total} match")
        self.refresh_select_all()
        self.refresh_sidebar()
        self.refresh_live()
        self.refresh_health()

    def refresh_live(self) -> None:
        """Repaint everything that shows liveness, on the 4s timer."""
        if self.current_layout == "inspector":
            return
        self.refresh_cockpit_cards()
        if self.store is None or self.tree is None:
            return
        live = rcm.active_sels()

        if self.slist is not None:
            smodel, spaths = self.slist.get_selection().get_selected_rows()
            keep = {smodel[smodel.get_iter(p)][4] for p in spaths}
            keys = rcm.session_bindings()
            self.sstore.clear()
            for s in rcm.sessions():
                self.sstore.append([s.proto, s.label, s.host,
                                    pretty_key(keys.get(s.label, "")), s.pid,
                                    s.window])
            if keep:
                sel = self.slist.get_selection()
                for row in self.sstore:
                    if row[4] in keep:
                        sel.select_path(self.sstore.get_path(row.iter))

        def paint(it) -> bool:
            any_live = False
            while it:
                child = self.store.iter_children(it)
                if child:
                    lit = paint(child)
                    self.store[it][C_MARK] = "●" if lit else ""
                    self.store[it][C_WEIGHT] = 700   # group headers stay bold
                    any_live |= lit
                else:
                    sel = self.store[it][C_SEL]
                    protos = live.get(sel, [])
                    self.store[it][C_MARK] = "●" if protos else ""
                    self.store[it][C_WEIGHT] = 700 if protos else 400
                    any_live |= bool(protos)
                it = self.store.iter_next(it)
            return any_live

        paint(self.store.get_iter_first())

    def _children(self, it) -> list:
        out, k = [], self.store.iter_children(it)
        while k:
            out.append(k)
            k = self.store.iter_next(k)
        return out

    def _sync_group_check(self, it) -> None:
        kids = self._children(it)
        self.store[it][C_CHECK] = bool(kids) and all(
            self.store[k][C_CHECK] for k in kids)

    @help_topic_gui("select-all", "Ticking rows in bulk",
                    ("select all", "tick", "header", "bulk"),
                    section="Connections")
    def attach_select_all_header(self, column) -> None:
        """The tickbox in the column header ticks everything you can see.

        It reports the list's state as much as it sets it: ✓ when every
        visible row is ticked, – when only some are, empty when none. Because
        it acts on *visible* rows, filtering first and then ticking the header
        is the way to select a whole group, tag or search result. The Connect
        buttons act on ticked rows, so this is how one click reaches many
        machines.
        """
        header_check = Gtk.CheckButton()
        header_check.show()
        header_check.set_tooltip_text("tick or untick every visible row")
        column.set_widget(header_check)
        column.set_clickable(True)
        # Two click targets, one behaviour: the checkbox itself consumes the
        # clicks that land on it (so the column signal never fires there),
        # while clicks elsewhere in the header only reach the column.
        header_check.connect("toggled", self.on_select_all_toggled)
        column.connect("clicked", self.on_select_all_clicked)
        self.select_all_check = header_check

    def on_select_all_toggled(self, header_check) -> None:
        if getattr(self, "_select_all_syncing", False):
            return       # our own repaint, not a click
        self._select_all_event = Gtk.get_current_event_time()
        self.apply_select_all(header_check.get_active())

    def on_select_all_clicked(self, _column) -> None:
        header_check = getattr(self, "select_all_check", None)
        if header_check is None:
            return
        # One click can reach both paths (checkbox first, then the header
        # button around it). Whichever ran first owns this event.
        if Gtk.get_current_event_time() == getattr(self, "_select_all_event",
                                                   None):
            return
        # none -> all, some -> all, all -> none: from a partial state the
        # useful click is "finish selecting", not "lose my ticks".
        self.apply_select_all(not header_check.get_active())

    def apply_select_all(self, want: bool) -> None:
        if self.store is None:
            return

        def paint_all(it):
            while it is not None:
                self.store[it][C_CHECK] = want
                paint_all(self.store.iter_children(it))
                it = self.store.iter_next(it)
        paint_all(self.store.get_iter_first())
        self.refresh_select_all()
        count = len(self.checked_sels())
        self.say(f"{count} connection(s) ticked" if count else "nothing ticked")

    @help_topic_gui("rename-in-place", "Renaming in the list",
                    ("rename", "edit", "in place", "double click", "group"),
                    section="Connections")
    def attach_cell_editing(self, renderer, column_index: int) -> None:
        """Click a selected row's Connection, Host or User cell to edit it.

        The slow double-click every file manager uses: one click selects the
        row, the next click on the same cell opens it for typing. Enter
        commits, Escape abandons. On a group heading row the Connection cell
        renames the group — which moves the folder, taking every connection
        and sub-group with it. Renaming a connection moves its file, so its
        shortcut and keyring entry follow, exactly as the Edit dialog does.
        """
        if column_index not in (C_LABEL, C_HOST, C_USER):
            return
        renderer.set_property("editable", True)
        renderer.connect("edited", self.on_cell_edited, column_index)
        renderer.connect("editing-started", self.on_cell_editing, True)
        renderer.connect("editing-canceled", self.on_cell_editing, False)

    def on_cell_editing(self, renderer, *args) -> None:
        """Editing holds the repaints off until you are done.

        And it opens only in the cell that was clicked: a press in another
        column -- a protocol chip, say -- never hands its row's Host or User
        cell an editor, whatever GTK's own focus bookkeeping would do.
        """
        starting = bool(args[-1])
        if starting and len(args) >= 2:
            pressed, when = getattr(self, "_press_column", (None, 0.0))
            mine = next((col for col in self.tree.get_columns()
                         if renderer in col.get_cells()), None)
            if (pressed is not None and mine is not None and pressed is not mine
                    and time.monotonic() - when < 1.5):
                editable = args[0]
                editable.set_property("editing-canceled", True)
                GLib.idle_add(lambda: (editable.editing_done(),
                                       editable.remove_widget(), False)[2])
                self._editing_cell = False
                return
        self._editing_cell = starting

    def on_cell_edited(self, _renderer, path, text, column_index: int) -> None:
        self._editing_cell = False
        text = text.strip()
        if not text:
            self.say("a name cannot be empty")
            return
        it = self.store.get_iter(path)
        sel = self.store[it][C_SEL]
        try:
            if not sel:
                if column_index != C_LABEL:
                    return          # a group row has no host or user
                group = self.group_of_row(self.store, it)
                renamed = rcm.rename_group(group, text)
                self.say(f"renamed group {group!r} → {renamed!r}")
            else:
                c = rcm.find(sel)
                if c is None:
                    return
                if column_index == C_LABEL:
                    if text == c.name:
                        return
                    moved = rcm.move_connection(c, c.group, text)
                    self.say(f"renamed {sel!r} → {moved.sel!r}")
                elif column_index == C_HOST:
                    rcm.set_fields(c, host=text)
                    self.say(f"{sel}: host is now {text}")
                else:
                    rcm.set_fields(c, username=text)
                    self.say(f"{sel}: user is now {text}")
        except (OSError, ValueError, RuntimeError) as problem:
            self._dialog(Gtk.MessageType.ERROR, "Cannot rename", str(problem))
            return
        rcm.gen_launcher()
        self.reload()

    def paint_group_headings(self) -> None:
        """Group rows get a tinted band so the list reads as sections.

        A cell data function rather than a store column: it runs after the
        attribute mapping, so every existing column keeps its markup and only
        gains a background.
        """
        ok, accent = self.get_style_context().lookup_color(
            "theme_selected_bg_color")
        band = Gdk.RGBA(accent.red, accent.green, accent.blue, 0.16) if ok \
            else Gdk.RGBA(0.5, 0.5, 0.5, 0.16)

        def paint(_column, cell, model, it, _data):
            heading = not model[it][C_SEL]
            cell.set_property("cell-background-rgba", band if heading else None)

        for column in self.tree.get_columns():
            for cell in column.get_cells():
                column.set_cell_data_func(cell, paint)

    @help_topic_gui("collapsing-groups", "Collapsing groups",
                    ("collapse", "expand", "groups", "tree"),
                    section="Connections")
    def restore_expansion(self, nodes: dict) -> None:
        """Groups collapse with their expander, and stay that way.

        Every layout shows groups as real parent rows: the arrow beside a
        group folds it away, ticking a group ticks everything inside it, and
        the list remembers which groups you closed for the rest of the
        session — reloading, filtering or connecting will not spring them
        open again. A filter that matches something inside a closed group
        opens it, so nothing hides from a search.
        """
        collapsed = getattr(self, "collapsed_groups", set())
        searching = bool(self.query_text.strip())
        for path, it in nodes.items():
            row = self.store.get_path(it)
            if searching or path not in collapsed:
                self.tree.expand_row(row, False)
            else:
                self.tree.collapse_row(row)

    def on_group_expansion_changed(self, _tree, it, _path, expanded: bool) -> None:
        group = self.group_of_row(self.store, it)
        if not group:
            return
        collapsed = getattr(self, "collapsed_groups", set())
        collapsed.discard(group) if expanded else collapsed.add(group)
        self.collapsed_groups = collapsed

    def refresh_select_all(self) -> None:
        """Header tickbox mirrors the visible rows: all / some / none."""
        header_check = getattr(self, "select_all_check", None)
        if header_check is None or self.store is None:
            return
        totals = {"rows": 0, "ticked": 0}

        def count(it):
            while it is not None:
                if self.store[it][C_SEL]:
                    totals["rows"] += 1
                    totals["ticked"] += bool(self.store[it][C_CHECK])
                count(self.store.iter_children(it))
                it = self.store.iter_next(it)
        count(self.store.get_iter_first())
        every = totals["rows"] and totals["ticked"] == totals["rows"]
        self._select_all_syncing = True
        try:
            header_check.set_inconsistent(0 < totals["ticked"] < totals["rows"])
            header_check.set_active(bool(every))
        finally:
            self._select_all_syncing = False

    def on_check_toggled(self, _renderer, path) -> None:
        """Tick a row. A group carries its whole subtree with it, at any depth."""
        it = self.store.get_iter(path)
        new = not self.store[it][C_CHECK]

        def cascade(node, value):
            self.store[node][C_CHECK] = value
            for k in self._children(node):
                cascade(k, value)
        cascade(it, new)
        # Walk back up: a parent is ticked only when all of its children are.
        parent = self.store.iter_parent(it)
        while parent is not None:
            self._sync_group_check(parent)
            parent = self.store.iter_parent(parent)
        self.refresh_select_all()
        n = len(self.checked_sels())
        self.say(f"{n} connection(s) ticked" if n else "nothing ticked")

    def checked_sels(self) -> set[str]:
        out: set[str] = set()
        if self.store is None:
            # Icon view keeps its ticks in a set, not in a model column.
            return set(getattr(self, "icon_checked", set()))

        def walk(it):
            while it:
                sel = self.store[it][C_SEL]
                if sel and self.store[it][C_CHECK]:
                    out.add(sel)
                child = self.store.iter_children(it)
                if child:
                    walk(child)
                it = self.store.iter_next(it)
        walk(self.store.get_iter_first())
        return out

    def _checked_conns(self) -> list[rcm.Conn]:
        sels = self.checked_sels()
        return [c for c in rcm.conns_cached() if c.sel in sels]

    def _button_targets(self) -> list[rcm.Conn]:
        """What the Connect buttons act on: ticked rows, else the selection.

        Falling back keeps the buttons useful before anything is ticked, without
        making the tickboxes decorative once they are.
        """
        return self._checked_conns() or self._selected_conns()

    def _selected_conns(self) -> list[rcm.Conn]:
        """Selected connections; a selected group row stands for all its members."""
        if self.tree is None:
            # Icon view: the tiles are the selection.
            return self.selected_tiles()
        model, paths = self.tree.get_selection().get_selected_rows()
        out: list[rcm.Conn] = []
        for p in paths:
            it = model.get_iter(p)
            sel = model[it][C_SEL]
            if sel:
                c = rcm.find(sel)
                if c:
                    out.append(c)
            else:
                # A group row: take every connection beneath it, however deep.
                def descend(node):
                    while node:
                        s = model[node][C_SEL]
                        if s:
                            c = rcm.find(s)
                            if c:
                                out.append(c)
                        child = model.iter_children(node)
                        if child:
                            descend(child)
                        node = model.iter_next(node)
                descend(model.iter_children(it))
        seen, uniq = set(), []
        for c in out:
            if c.sel not in seen:
                seen.add(c.sel)
                uniq.append(c)
        return uniq

    def _one_conn(self) -> rcm.Conn | None:
        cs = self._selected_conns()
        if len(cs) != 1:
            self.say("select exactly one connection" if cs else "select a connection first")
            return None
        return cs[0]

    def _selected_sessions(self) -> list[rcm.Session]:
        model, paths = self.slist.get_selection().get_selected_rows()
        out = []
        for p in paths:
            r = model[model.get_iter(p)]
            out.append(rcm.Session(r[0], r[1], r[2], r[4], r[5]))
        return out

    def _dialog(self, kind, text, secondary="", buttons=Gtk.ButtonsType.OK):
        d = Gtk.MessageDialog(transient_for=self, modal=True, message_type=kind,
                              buttons=buttons, text=text)
        if secondary:
            d.format_secondary_text(secondary)
        answer = d.run()
        d.destroy()
        return answer

    # ---- connecting --------------------------------------------------------- #
    def connect_selected(self, proto: str, launcher: str = "",
                         conns: list | None = None) -> None:
        cs = conns if conns is not None else self._button_targets()
        if not cs:
            self.say("tick or select a connection first")
            return
        skipped = [c.sel for c in cs if proto not in c.protocols]
        cs = [c for c in cs if proto in c.protocols]
        if not cs:
            self.say(f"none of the selected connections offer {proto_label(proto)}")
            return
        what = cs[0].sel if len(cs) == 1 else f"{len(cs)} connections"
        self.say(f"connecting {what} over {proto_label(proto)}"
                 + (f" via {launcher}" if launcher else "") + "…"
                 + (f"  (skipped {', '.join(skipped)})" if skipped else ""))

        def work():
            last = ""
            for i, c in enumerate(cs):
                if i:
                    time.sleep(STAGGER)
                try:
                    last = rcm.launch(c, proto, launcher)
                except RuntimeError as e:
                    last = f"{c.sel}: {e}"
                    GLib.idle_add(self.say, last)
            GLib.idle_add(self.say, last if len(cs) == 1
                          else f"launched {len(cs)} {proto_label(proto)} session(s)")
            GLib.idle_add(self.refresh_live)

        threading.Thread(target=work, daemon=True).start()

    def on_row_activated(self, _tv, path, _col) -> None:
        it = self.store.get_iter(path)
        sel = self.store[it][C_SEL]
        c = rcm.find(sel) if sel else None
        if c and c.default_protocol:
            self.connect_selected(c.default_protocol, "", [c])

    def chip_at_position(self, c, cell_x: int, path=None, column=None):
        """Which protocol chip a click at cell_x landed on, or None.

        Chips are Pango markup inside one text cell, so there are no per-chip
        widgets to receive the click. The cell's own markup is laid out again,
        in the row's weight -- a live row is bold, and bold chips are wider --
        and Pango says which character sits under the click.
        """
        registry = protocols_safe()
        pids = [pid for pid in c.protocols if pid in registry]
        markup = protocol_badges(pids, registry, c.default_protocol)
        weight = 0
        if path is not None and self.store is not None:
            try:
                weight = int(self.store[path][C_WEIGHT])
            except (ValueError, TypeError):
                weight = 0
        if weight:
            markup = f'<span weight="{weight}">{markup}</span>'
        layout = self.tree.create_pango_layout("")
        layout.set_markup(markup)
        # Where the text starts: the cell area inside the column's background,
        # then the renderer's own padding.
        origin = 4
        if path is not None and column is not None:
            cell = self.tree.get_cell_area(path, column)
            back = self.tree.get_background_area(path, column)
            renderers = column.get_cells()
            pad = renderers[0].get_padding()[0] if renderers else 2
            origin = cell.x - back.x + pad
        x = cell_x - origin
        if x < 0 or x >= layout.get_pixel_size()[0]:
            return None
        _inside, index, _trailing = layout.xy_to_index(
            int(x * Pango.SCALE), int(layout.get_pixel_size()[1] * Pango.SCALE / 2))
        for start, end, pid in badge_ranges(pids, registry):
            if start <= index < end:
                return pid
        return None                          # the space between two chips

    def flash_chip(self, path, c, pid: str) -> None:
        """Draw a pressed chip darker for a moment: the click registered."""
        registry = protocols_safe()
        row = Gtk.TreeRowReference.new(self.store, path)
        self.store[path][C_PROTOS] = protocol_badges(
            c.protocols, registry, c.default_protocol, pressed=pid)

        def restore():
            if row.valid():
                self.store[row.get_path()][C_PROTOS] = protocol_badges(
                    c.protocols, registry, c.default_protocol)
            return False
        GLib.timeout_add(CHIP_PRESS_MS, restore)

    @help_topic_gui("protocol-chips", "Protocol chips",
                    ("chips", "left-click", "launcher menu"),
                    section="Connections")
    def open_chip_menu(self, c, pid: str, event) -> None:
        """The coloured protocol chips on a row are controls, not just labels.

        Left-clicking a chip connects to that row over that protocol with its
        default launcher; the chip sinks for a moment to show the click
        landed, and a double-click still connects only once. Right-clicking
        opens the launcher menu — every command configured for the protocol,
        the default marked — plus a jump to editing the launchers. The chip
        for the connection's default protocol is underlined. A click beside
        the chips only selects the row: it never opens the Host or User cell
        for editing, which takes a click on that cell itself.
        """
        registry = protocols_safe()
        proto = registry.get(pid)
        if not proto:
            return
        menu = Gtk.Menu()
        header = Gtk.MenuItem(label=f"CONNECT {proto.label.upper()} VIA")
        header.set_sensitive(False)
        menu.append(header)
        for name in proto.launchers:
            label = f"{name}  (default)" if name == proto.default else name
            item = Gtk.MenuItem(label=label)
            item.connect("activate",
                         lambda _m, n=name: self.connect_selected(pid, n, [c]))
            menu.append(item)
        menu.append(Gtk.SeparatorMenuItem())
        edit = Gtk.MenuItem(label="Edit launchers…")
        edit.connect("activate", lambda _m: self.on_protocols())
        menu.append(edit)
        menu.show_all()
        menu.popup_at_pointer(event)

    def on_tree_click(self, _w, event):
        info = self.tree.get_path_at_pos(int(event.x), int(event.y))
        # Remembered so an editor can only open in the cell that was clicked.
        self._press_column = (info[1] if info else None, time.monotonic())
        if info and getattr(self, "protocols_column", None) is not None:
            path, column, cell_x, _cell_y = info
            if column is self.protocols_column:
                sel = self.store[self.store.get_iter(path)][C_SEL]
                c = rcm.find(sel) if sel else None
                pid = self.chip_at_position(c, cell_x, path, column) if c else None
                if c and pid:
                    # A double-click is press, press, 2BUTTON_PRESS: the
                    # first press connects, and the second press on the same
                    # chip within the double-click time is the same gesture.
                    if event.type != Gdk.EventType.BUTTON_PRESS:
                        return True
                    last = getattr(self, "_last_chip_press", None)
                    self._last_chip_press = (sel, pid, event.button, event.time)
                    window = Gtk.Settings.get_default().get_property(
                        "gtk-double-click-time")
                    if (last and last[:3] == (sel, pid, event.button)
                            and 0 <= event.time - last[3] <= window):
                        return True
                    if event.button == 1:
                        self.flash_chip(path, c, pid)
                        # After the darker chip has been drawn: a launch with
                        # a pre hook or a tunnel can hold this thread a while.
                        GLib.timeout_add(CHIP_PRESS_MS // 3, lambda: (
                            self.connect_selected(pid, "", [c]), False)[1])
                        return True
                    if event.button == 3:
                        self.open_chip_menu(c, pid, event)
                        return True
        if event.button != 3:
            return False
        if not info:
            return False
        path = info[0]
        sel = self.tree.get_selection()
        # Right-clicking inside an existing multi-selection keeps it.
        if not sel.path_is_selected(path):
            sel.unselect_all()
            sel.select_path(path)
        self.popup(event)
        return True

    def popup(self, event) -> None:
        cs = self._selected_conns()
        menu = Gtk.Menu()
        offered = set().union(*(set(c.protocols) for c in cs)) if cs else set()

        for pr in protocols_safe().values():
            top = Gtk.MenuItem(label=f"Connect {pr.label}")
            top.set_sensitive(bool(cs) and pr.id in offered and bool(pr.launchers))
            if len(pr.launchers) <= 1:
                top.connect("activate",
                            lambda _m, pid=pr.id: self.connect_selected(pid, "", cs))
            else:
                sub = Gtk.Menu()
                for nm in pr.launchers:
                    mi = Gtk.MenuItem(label=f"{nm}  (default)" if nm == pr.default else nm)
                    mi.connect("activate",
                               lambda _m, pid=pr.id, n=nm:
                               self.connect_selected(pid, n, cs))
                    sub.append(mi)
                top.set_submenu(sub)
            menu.append(top)

        menu.append(Gtk.SeparatorMenuItem())

        # Terminals (11a): a transport per ssh-ish protocol; one tab per host,
        # offered on ANY connection -- worst case the server refuses.
        term = Gtk.MenuItem(label=f"Open terminal ({len(cs)})" if cs else "Open terminal")
        term.set_sensitive(bool(cs))
        term_sub = Gtk.Menu()
        for proto in protocols_safe().values():
            if proto.id not in ("ssh",) and "ssh" not in proto.detect_process:
                continue
            item = Gtk.MenuItem(label=proto.label)
            item.connect("activate",
                         lambda _m: [self.open_terminal_tab(c) for c in cs])
            term_sub.append(item)
        term.set_submenu(term_sub)
        menu.append(term)

        offline = [c for c in cs
                   if getattr(self, "net_state", {}).get(c.sel) is False
                   and c.extra.get("rcm-mac")]
        wake_item = Gtk.MenuItem(label=f"⚡ Wake ({len(offline)})")
        wake_item.set_sensitive(bool(offline))
        def do_wake(_m):
            for c in offline:
                rcm.wake(c.extra["rcm-mac"], host=c.host)
            self.say(f"magic packet(s) sent to {len(offline)} host(s)")
        wake_item.connect("activate", do_wake)
        menu.append(wake_item)

        run_item = Gtk.MenuItem(label=f"Run script ▸ ({len(cs)})" if cs
                                else "Run script")
        run_item.set_sensitive(bool(cs))
        run_item.connect("activate", lambda _m, sel=cs: self.run_script_dialog(sel))
        menu.append(run_item)

        backup_item = Gtk.MenuItem(label=f"Back up… ({len(cs)})" if cs
                                   else "Back up…")
        backup_item.set_sensitive(bool(cs))
        backup_item.connect("activate", lambda _m, sel=cs: self.backup_dialog(sel))
        menu.append(backup_item)

        save_ws = Gtk.MenuItem(label=f"Save as workspace… ({len(cs)})" if cs
                               else "Save as workspace…")
        save_ws.set_sensitive(bool(cs))

        def do_save_ws(_m):
            name = self._ask_text("New workspace", "Workspace name")
            if not name:
                return
            spaces = rcm.load_workspaces()
            if name in spaces:
                self._dialog(Gtk.MessageType.ERROR,
                             f"Workspace {name!r} already exists")
                return
            spaces[name] = [{"sel": c.sel, "protocol": "", "monitor": ""}
                            for c in cs]
            rcm.save_workspaces(spaces)
            self.refresh_sidebar()
            self.say(f"workspace {name!r} saved — double-click it in the "
                     "sidebar; monitors and a shortcut live in Setup ▸ "
                     "Workspaces")
        save_ws.connect("activate", do_save_ws)
        menu.append(save_ws)

        if len(cs) == 1:
            history = Gtk.MenuItem(label="History")
            history.connect("activate",
                            lambda _m, c=cs[0]: self.show_connection_history(c))
            menu.append(history)

        menu.append(Gtk.SeparatorMenuItem())

        # Export acts on the selection, and a selected group means all of it.
        exp = Gtk.MenuItem(label=f"Export ({len(cs)})" if cs else "Export")
        exp.set_sensitive(bool(cs))
        esub = Gtk.Menu()
        for label, handler in ((".rdp files…", self.export_rdp),
                               ("Radmin phonebook…", self.export_phonebook_sel),
                               ("CSV (re-importable)…", self.export_csv_sel)):
            mi = Gtk.MenuItem(label=label)
            mi.connect("activate", lambda _m, h=handler, sel=cs: h(sel))
            esub.append(mi)
        exp.set_submenu(esub)
        menu.append(exp)

        menu.append(Gtk.SeparatorMenuItem())
        rows = self.selected_rows_for_copy()
        copy_item = Gtk.MenuItem(label="Copy  (Ctrl+C)")
        copy_item.set_sensitive(bool(rows["conns"] or rows["groups"]))
        copy_item.connect("activate", lambda _m: self.copy_selection())
        menu.append(copy_item)
        board = getattr(self, "clipboard", None)
        held = len((board or {}).get("conns", [])) + \
            len((board or {}).get("groups", []))
        paste_item = Gtk.MenuItem(
            label=f"Paste {held} item(s) here  (Ctrl+V)" if held
            else "Paste  (Ctrl+V)")
        paste_item.set_sensitive(bool(held))
        paste_item.connect("activate", lambda _m: self.paste_clipboard_here())
        menu.append(paste_item)

        menu.append(Gtk.SeparatorMenuItem())
        for label, cb, need_one in (("Edit", self.on_edit, True),
                                    ("Duplicate", self.on_dup, True),
                                    ("Delete", self.on_delete, False)):
            mi = Gtk.MenuItem(label=label)
            mi.set_sensitive(len(cs) == 1 if need_one else bool(cs))
            mi.connect("activate", cb)
            menu.append(mi)

        menu.show_all()
        menu.popup_at_pointer(event)

    # ---- editing ------------------------------------------------------------ #
    def on_edit(self, *_):
        c = self._one_conn()
        if c:
            self.edit_dialog(c)

    def on_dup(self, *_):
        c = self._one_conn()
        if not c:
            return
        name = self._ask_text("Duplicate connection", "New name:", f"{c.name}_copy")
        if not name:
            return
        try:
            rcm.copy_conn(c, name)
        except FileExistsError:
            self._dialog(Gtk.MessageType.ERROR, "That name already exists")
            return
        self.reload()
        self.say(f"duplicated {c.sel} -> {name}")

    def on_delete(self, *_):
        cs = self._selected_conns()
        if not cs:
            self.say("select a connection first")
            return
        names = ", ".join(c.sel for c in cs[:6]) + ("…" if len(cs) > 6 else "")
        d = Gtk.MessageDialog(transient_for=self, modal=True,
                              message_type=Gtk.MessageType.WARNING,
                              buttons=Gtk.ButtonsType.OK_CANCEL,
                              text=f"Delete {len(cs)} connection(s)?")
        d.format_secondary_text(f"{names}\n\nRemoves the .rdp file(s). Cannot be undone.")
        resp = d.run()
        d.destroy()
        if resp == Gtk.ResponseType.OK:
            emptied = []
            for c in cs:
                emptied += rcm.delete_conn(c)
            rcm.gen_launcher()
            self.reload()
            msg = f"deleted {len(cs)} connection(s)"
            if emptied:
                msg += f"; removed empty group(s): {', '.join(sorted(set(emptied)))}"
            self.say(msg)

    def _ask_text(self, title, label, initial="") -> str:
        d = Gtk.Dialog(title=title, transient_for=self, modal=True)
        d.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                      Gtk.STOCK_OK, Gtk.ResponseType.OK)
        box = d.get_content_area()
        box.set_spacing(6)
        box.set_border_width(10)
        box.add(Gtk.Label(label=label, xalign=0))
        e = Gtk.Entry(text=initial, activates_default=True)
        box.add(e)
        d.set_default_response(Gtk.ResponseType.OK)
        d.show_all()
        resp = d.run()
        val = e.get_text().strip()
        d.destroy()
        return val if resp == Gtk.ResponseType.OK else ""

    @help_topic_gui("edit-connection", "Creating and editing a connection",
                    ("edit", "new", "rename", "regroup", "default protocol",
                     "kept values"), section="Connections")
    def edit_dialog(self, c) -> None:
        """One dialog defines a connection: identity, target, protocols, keys.

        Group and Name are always editable — renaming or regrouping moves the
        .rdp file, and the keyring entries and keyboard shortcut follow
        automatically. Typing a new group name creates the group. Tags are
        free labels orthogonal to groups (a host can carry many): typed here
        comma-separated, they appear as #chips under TAGS in the Browse
        sidebar and match in the filter box.

        Each configured protocol is a row: tick it to offer that protocol on
        this connection, pick one row as the Default (what double-click and
        the shortcut use — underlined in the list). A row's parameters show
        while it is ticked, and values are never lost by unticking: they are
        kept, shown as e.g. "port 5901 kept", and return on re-tick.

        The password override and the shortcut live in their own expanders;
        a blank password always means "leave as is". Hooks & gateway holds
        the pre/post commands (pre must exit 0 or the launch stops) and the
        via-gateway picker for hosts that are only reachable through a
        bastion's SSH tunnel.
        """
        new = c is None
        registry = protocols_safe()
        d = Gtk.Dialog(title="New connection" if new else f"Edit — {c.sel}",
                       transient_for=self, modal=True)
        d.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                      Gtk.STOCK_SAVE, Gtk.ResponseType.OK)
        d.set_default_response(Gtk.ResponseType.OK)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        body.set_border_width(12)
        d.get_content_area().add(body)
        columns = Gtk.Box(spacing=16)
        body.pack_start(columns, True, True, 0)

        # ---- left column: identity + target ------------------------------ #
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        columns.pack_start(left, True, True, 0)

        def caption(text):
            label = Gtk.Label(xalign=0)
            label.set_markup(f"<small><b>{text}</b></small>")
            label.get_style_context().add_class("dim-label")
            left.pack_start(label, False, False, 2)

        def entry_row(label_text, value, width=24):
            left.pack_start(Gtk.Label(label=label_text, xalign=0), False, False, 0)
            entry = Gtk.Entry(text=value, activates_default=True)
            entry.set_width_chars(width)
            left.pack_start(entry, False, False, 0)
            return entry

        caption("IDENTITY")
        left.pack_start(Gtk.Label(label="Group", xalign=0), False, False, 0)
        group_combo = Gtk.ComboBoxText.new_with_entry()
        for group in rcm.groups():
            group_combo.append_text(group)
        group_combo.get_child().set_text(c.group if c else "")
        left.pack_start(group_combo, False, False, 0)
        name_entry = entry_row("Name", c.name if c else "")
        move_hint = Gtk.Label(xalign=0)
        move_hint.set_markup("<small>renaming or regrouping moves the .rdp file —\n"
                             "keyring entry and shortcut follow</small>")
        move_hint.get_style_context().add_class("dim-label")
        left.pack_start(move_hint, False, False, 2)
        old_tags = ", ".join(c.tags) if c else ""
        tags_entry = entry_row("Tags", old_tags)
        tags_entry.set_placeholder_text("comma-separated — #chips in the sidebar")
        caption("TARGET")
        host_entry = entry_row("Host", c.host if c else "")
        user_entry = entry_row("Username", c.username if c else "")

        # ---- right column: one bordered row per protocol ------------------ #
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        columns.pack_start(right, True, True, 0)
        proto_caption = Gtk.Label(xalign=0)
        proto_caption.set_markup("<small><b>PROTOCOLS</b></small>")
        proto_caption.get_style_context().add_class("dim-label")
        right.pack_start(proto_caption, False, False, 2)

        enabled = set(c.protocols if c else registry)
        current_default = (c.default_protocol if c else
                           next(iter(registry), ""))
        rows: dict[str, dict] = {}
        radio_anchor = None

        def refresh_row_states(*_a):
            checked = [pid for pid, row in rows.items()
                       if row["check"].get_active()]
            for pid, row in rows.items():
                active = row["check"].get_active()
                row["radio"].set_visible(active)
                row["revealer"].set_reveal_child(active)
                port_text = row["port"].get_text().strip() if row["port"] else ""
                proto_default = str(registry[pid].port or "")
                kept = (not active and port_text and port_text != proto_default)
                row["kept"].set_visible(kept)
                if kept:
                    row["kept"].set_markup(
                        f"<small>port {GLib.markup_escape_text(port_text)} kept</small>")
            if checked and not any(rows[pid]["radio"].get_active()
                                   for pid in checked):
                rows[checked[0]]["radio"].set_active(True)

        for proto in registry.values():
            frame = Gtk.Frame()
            row_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            row_box.set_border_width(6)
            frame.add(row_box)
            head = Gtk.Box(spacing=8)
            check = Gtk.CheckButton(label=proto.label)
            check.set_active(proto.id in enabled)
            head.pack_start(check, False, False, 0)
            kept_label = Gtk.Label(xalign=0)
            kept_label.get_style_context().add_class("dim-label")
            head.pack_start(kept_label, False, False, 0)
            radio = Gtk.RadioButton.new_with_label_from_widget(radio_anchor,
                                                               "Default")
            radio_anchor = radio_anchor or radio
            radio.set_active(proto.id == current_default)
            head.pack_end(radio, False, False, 0)
            row_box.pack_start(head, False, False, 0)
            revealer = Gtk.Revealer()
            params = Gtk.Box(spacing=6)
            params.set_margin_start(24)
            port_entry = None
            if proto.port:
                params.pack_start(Gtk.Label(label="port"), False, False, 0)
                port_entry = Gtk.Entry(width_chars=7, activates_default=True)
                port_entry.set_text(str(c.port_for(proto.id) if c else proto.port))
                port_entry.connect("changed", refresh_row_states)
                params.pack_start(port_entry, False, False, 0)
            revealer.add(params)
            row_box.pack_start(revealer, False, False, 0)
            right.pack_start(frame, False, False, 0)
            rows[proto.id] = {"check": check, "radio": radio,
                              "revealer": revealer, "port": port_entry,
                              "kept": kept_label}
            check.connect("toggled", refresh_row_states)
        default_hint = Gtk.Label(xalign=0)
        default_hint.set_markup("<small>Default = double-click and the shortcut; "
                                "underlined in the list.\nUnchecking keeps "
                                "values — saved as rcm-* keys, clients ignore "
                                "them.</small>")
        default_hint.get_style_context().add_class("dim-label")
        default_hint.set_line_wrap(True)
        right.pack_start(default_hint, False, False, 2)

        # ---- password + shortcut expanders -------------------------------- #
        password_expander = Gtk.Expander(label="Password", expanded=True)
        pw_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        pw_box.set_border_width(6)
        password_expander.add(pw_box)
        inherited_user = ""
        has_own = bool(c and rcm.secret_get(c.sel))
        if c:
            inherited_user, _pw = rcm.creds_lookup(c.sel, c.username)
        epw = Gtk.Entry(visibility=False, activates_default=True)
        epw.set_placeholder_text("keep this connection's password" if has_own
                                 else "override for this connection")
        pw_box.pack_start(epw, False, False, 0)
        pw_state, pw_scope = (rcm.connection_password_state(c) if c
                              else ("none", ""))
        pw_info = Gtk.Label(xalign=0)
        if has_own:
            info_text = "This connection has its own password."
        elif pw_state == "inherited":
            info_text = (f"Inherits from {pw_scope.split('@')[0]} "
                         f"(user {inherited_user}).")
        else:
            info_text = "No password anywhere on the chain — will prompt."
        pw_info.set_markup(f"<small>{GLib.markup_escape_text(info_text)} "
                           "Blank = leave as is.</small>")
        pw_info.get_style_context().add_class("dim-label")
        pw_box.pack_start(pw_info, False, False, 0)
        clear_pw = Gtk.CheckButton(
            label="Remove this connection's own password"
                  + ("" if has_own else "  (none set)"))
        clear_pw.set_sensitive(has_own)
        pw_box.pack_start(clear_pw, False, False, 0)
        body.pack_start(password_expander, False, False, 0)

        shortcut_expander = Gtk.Expander(label="Shortcut", expanded=True)
        sc_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        sc_box.set_border_width(6)
        shortcut_expander.add(sc_box)
        cur_binding = rcm.session_bindings().get(c.sel, "") if c else ""
        sc_row = Gtk.Box(spacing=8)
        sc_btn = ShortcutButton(cur_binding)
        sc_row.pack_start(sc_btn, False, False, 0)
        sc_hint = Gtk.Label(xalign=0)
        sc_hint.set_markup("<small>click, then press the combo · Backspace "
                           "clears\nfocuses it if live, connects it if "
                           "not</small>")
        sc_hint.get_style_context().add_class("dim-label")
        sc_row.pack_start(sc_hint, False, False, 0)
        sc_box.pack_start(sc_row, False, False, 0)
        body.pack_start(shortcut_expander, False, False, 0)

        # ---- hooks + via-gateway (10b/10c) -------------------------------- #
        old_pre = c.extra.get("rcm-pre", "") if c else ""
        old_post = c.extra.get("rcm-post", "") if c else ""
        old_via = c.extra.get("rcm-via", "") if c else ""
        try:
            via_names = sorted(rcm.load_vias())
        except rcm.ConfigError:
            via_names = []
        hooks_expander = Gtk.Expander(
            label="Hooks & gateway",
            expanded=bool(old_pre or old_post or old_via))
        hk_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        hk_box.set_border_width(6)
        hooks_expander.add(hk_box)

        def hook_row(label_text, value, placeholder):
            row = Gtk.Box(spacing=6)
            lab = Gtk.Label(label=label_text, xalign=0)
            lab.set_width_chars(4)
            row.pack_start(lab, False, False, 0)
            entry = Gtk.Entry(text=value, activates_default=True)
            entry.set_placeholder_text(placeholder)
            row.pack_start(entry, True, True, 0)
            hk_box.pack_start(row, False, False, 0)
            return entry

        pre_entry = hook_row("pre", old_pre,
                             "must exit 0 or the launch stops")
        post_entry = hook_row("post", old_post,
                              "optional — runs after the launch")
        via_row = Gtk.Box(spacing=6)
        via_lab = Gtk.Label(label="via", xalign=0)
        via_lab.set_width_chars(4)
        via_row.pack_start(via_lab, False, False, 0)
        via_combo = Gtk.ComboBoxText()
        via_combo.append_text("(direct)")
        for nm in via_names:
            via_combo.append_text(nm)
        if old_via and old_via not in via_names:
            via_combo.append_text(f"{old_via} (missing!)")
            via_combo.set_active(len(via_names) + 1)
        else:
            via_combo.set_active(via_names.index(old_via) + 1 if old_via else 0)
        via_row.pack_start(via_combo, False, False, 0)
        hk_box.pack_start(via_row, False, False, 0)
        hook_hint = Gtk.Label(xalign=0)
        hook_hint.set_markup(
            "<small>placeholders: {host} {port} {user} {name} {file} {via}\n"
            "via = SSH tunnel through a [via:*] gateway from protocols.conf "
            "(key auth)</small>")
        hook_hint.get_style_context().add_class("dim-label")
        hook_hint.set_line_wrap(True)
        hk_box.pack_start(hook_hint, False, False, 0)
        body.pack_start(hooks_expander, False, False, 0)

        d.show_all()
        refresh_row_states()
        if d.run() != Gtk.ResponseType.OK:
            d.destroy()
            return

        # ---- collect ------------------------------------------------------ #
        g = group_combo.get_child().get_text().strip().strip("/")
        n = name_entry.get_text().strip()
        h = host_entry.get_text().strip()
        u = user_entry.get_text().strip()
        checked = [pid for pid, row in rows.items() if row["check"].get_active()]
        default_pid = next((pid for pid in checked
                            if rows[pid]["radio"].get_active()),
                           checked[0] if checked else "")
        ports: dict[str, int] = {}
        for pid, row in rows.items():
            if row["port"] is None:
                continue
            try:
                ports[pid] = int(row["port"].get_text().strip())
            except ValueError:
                pass
        rdp_port = ports.pop("rdp", 3389)
        protos = "" if len(checked) == len(registry) else ",".join(checked)
        new_pw = epw.get_text()
        drop_pw = clear_pw.get_active()
        new_binding = sc_btn.binding
        new_pre = pre_entry.get_text().strip()
        new_post = post_entry.get_text().strip()
        via_choice = via_combo.get_active_text() or "(direct)"
        new_via = ("" if via_choice == "(direct)"
                   else via_choice.removesuffix(" (missing!)"))
        new_tags = ",".join(t.strip() for t in
                            tags_entry.get_text().split(",") if t.strip())
        d.destroy()

        if not n or not h:
            self._dialog(Gtk.MessageType.ERROR, "Name and Host are required")
            return
        if new:
            try:
                rcm.write_rdp(g, n, h, u, rdp_port, ports=ports,
                              protocols=protos, default_proto=default_pid)
            except FileExistsError:
                self._dialog(Gtk.MessageType.ERROR,
                             "That connection already exists")
                return
            rcm.conns_cached(refresh=True)
            target = rcm.find(f"{g}/{n}" if g else n)
            self.say(f"created {target.sel}")
        else:
            target = c
            if (g, n) != (c.group, c.name):
                try:
                    target = rcm.move_connection(c, g, n)
                except (FileExistsError, ValueError, RuntimeError) as e:
                    self._dialog(Gtk.MessageType.ERROR, "Cannot move", str(e))
                    return
                self.say(f"moved {c.sel} → {target.sel}")
            rcm.set_fields(target, host=h, username=u, port=rdp_port,
                           ports=ports, protocols=protos,
                           default_proto=default_pid)

        old_tags_stored = c.extra.get("rcm-tags", "") if c else ""
        for key, old, new_val in (("rcm-pre", old_pre, new_pre),
                                  ("rcm-post", old_post, new_post),
                                  ("rcm-via", old_via, new_via),
                                  ("rcm-tags", old_tags_stored, new_tags)):
            if new_val != old:
                rcm.set_connection_extra(target, key, new_val)

        sel = target.sel
        if drop_pw:
            rcm.secret_clear(sel)
            self.say(f"saved {sel}; its own password removed (now inherited)")
        elif new_pw:
            if rcm.secret_set(sel, new_pw):
                self.say(f"saved {sel} with its own password")
            else:
                self._dialog(Gtk.MessageType.ERROR,
                             "Could not store the password",
                             "No keyring is available.")
        key_warnings: list[str] = []
        if new_binding != cur_binding:
            gkeys, per_session = rcm.load_shortcuts()
            if new_binding:
                per_session[sel] = new_binding
            else:
                per_session.pop(sel, None)
            rcm.save_shortcuts(gkeys, per_session)
            _count, key_warnings = self.install_shortcuts()
        rcm.gen_launcher()
        self.reload()
        if key_warnings:     # last, so a refused key is what the status bar says
            self.say(key_warnings[0])

    # ---- sessions ----------------------------------------------------------- #
    def on_focus(self) -> None:
        ss = self._selected_sessions()
        if not ss:
            self.say("select a session first")
            return
        self.say(f"focused {ss[0].label}" if rcm.focus_session(ss[0])
                 else f"no window found for {ss[0].label}")

    def on_disconnect(self) -> None:
        ss = self._selected_sessions()
        if not ss:
            self.say("select a session first")
            return
        names = ", ".join(f"{s.proto} {s.label}" for s in ss[:6]) + ("…" if len(ss) > 6 else "")
        d = Gtk.MessageDialog(transient_for=self, modal=True,
                              message_type=Gtk.MessageType.WARNING,
                              buttons=Gtk.ButtonsType.OK_CANCEL,
                              text=f"Disconnect {len(ss)} session(s)?")
        d.format_secondary_text(
            f"{names}\n\nEnds the session on the remote machine. Anything unsaved there "
            "stays as it is, but the remote desktop closes.")
        resp = d.run()
        d.destroy()
        if resp == Gtk.ResponseType.OK:
            for s in ss:
                rcm.kill_session(s)
            self.say(f"disconnected {len(ss)} session(s)")
            GLib.timeout_add_seconds(1, lambda: (self.refresh_live(), False)[1])

    # ---- export of a selection ------------------------------------------------ #
    def export_rdp(self, conns: list) -> None:
        if not conns:
            return
        d = Gtk.FileChooserDialog(
            title=f"Export {len(conns)} .rdp file(s) to…", transient_for=self,
            action=Gtk.FileChooserAction.SELECT_FOLDER)
        d.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                      Gtk.STOCK_SAVE, Gtk.ResponseType.OK)
        d.set_current_folder(str(rcm.EXPORT_DIR))
        resp, path = d.run(), d.get_filename()
        d.destroy()
        if resp != Gtk.ResponseType.OK or not path:
            return
        n = rcm.export_rdp_files(conns, Path(path))
        self.say(f"exported {n} .rdp file(s) to {path}")

    def export_csv_sel(self, conns: list) -> None:
        if not conns:
            return
        p = self._file_dialog(f"Export {len(conns)} connection(s) to CSV",
                              Gtk.FileChooserAction.SAVE, name="connections.csv")
        if p:
            n = rcm.export_csv(p, conns)
            self.say(f"exported {n} connection(s) to {p} — re-importable")

    def export_phonebook_sel(self, conns: list) -> None:
        if not conns:
            return
        p = self._file_dialog(f"Export {len(conns)} connection(s) as a Radmin phonebook",
                              Gtk.FileChooserAction.SAVE, name="radmin.rpb",
                              patterns=(("Radmin phonebook", "*.rpb"),))
        if not p:
            return
        try:
            n = rcm.export_phonebook(p, conns)
        except RuntimeError as e:
            self._dialog(Gtk.MessageType.ERROR, "Phonebook export failed", str(e))
            return
        self._dialog(Gtk.MessageType.INFO, f"Wrote {n} record(s)",
                     "Your real phonebook was not touched.")

    # ---- import / export ----------------------------------------------------- #
    def _file_dialog(self, title, action, name=None, patterns=(("CSV", "*.csv"),)):
        d = Gtk.FileChooserDialog(title=title, transient_for=self, action=action)
        d.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                      Gtk.STOCK_OPEN if action == Gtk.FileChooserAction.OPEN
                      else Gtk.STOCK_SAVE, Gtk.ResponseType.OK)
        for label, pat in patterns:
            f = Gtk.FileFilter()
            f.set_name(label)
            f.add_pattern(pat)
            d.add_filter(f)
        if name:
            rcm.EXPORT_DIR.mkdir(parents=True, exist_ok=True)
            d.set_current_folder(str(rcm.EXPORT_DIR))
            d.set_current_name(name)
        resp = d.run()
        path = d.get_filename()
        d.destroy()
        return Path(path) if resp == Gtk.ResponseType.OK and path else None

    def on_import(self, *_):
        p = self._file_dialog("Import connections from CSV", Gtk.FileChooserAction.OPEN)
        if not p:
            return
        try:
            created, skipped = rcm.import_csv(p, dry_run=True)
        except SystemExit as e:
            self._dialog(Gtk.MessageType.ERROR, "Import failed", str(e))
            return
        d = Gtk.MessageDialog(transient_for=self, modal=True,
                              message_type=Gtk.MessageType.QUESTION,
                              buttons=Gtk.ButtonsType.OK_CANCEL,
                              text=f"Create {len(created)} connection(s)?")
        detail = "\n".join(created[:12]) or "(nothing to create)"
        if skipped:
            detail += f"\n\nSkipping {len(skipped)}:\n" + "\n".join(skipped[:8])
        d.format_secondary_text(detail)
        resp = d.run()
        d.destroy()
        if resp == Gtk.ResponseType.OK and created:
            rcm.import_csv(p)
            rcm.gen_launcher()
            self.reload()
            self.say(f"imported {len(created)} connection(s) from {p.name}")

    def on_export(self, *_):
        p = self._file_dialog("Export connections to CSV", Gtk.FileChooserAction.SAVE,
                              name="connections.csv")
        if p:
            self.say(f"exported {rcm.export_csv(p)} connection(s) to {p}")

    def on_phonebook(self, *_):
        p = self._file_dialog("Export Radmin phonebook", Gtk.FileChooserAction.SAVE,
                              name="radmin.rpb", patterns=(("Radmin phonebook", "*.rpb"),))
        if not p:
            return
        try:
            n = rcm.export_phonebook(p)
        except RuntimeError as e:
            self._dialog(Gtk.MessageType.ERROR, "Phonebook export failed", str(e))
            return
        self._dialog(Gtk.MessageType.INFO, f"Wrote {n} record(s)",
                     "Your real phonebook was not touched. Test the new file with:\n\n"
                     f'WINEPREFIX="{rcm.RADMIN_PREFIX}" {rcm.WINE} '
                     f'"{rcm.RADMIN_EXE}" /pbpath:"{p}"')

    def on_genlauncher(self, *_):
        self.say(f"jump list rebuilt for {rcm.gen_launcher()} connection(s)")

    # ---- protocols ----------------------------------------------------------- #
    def on_protocols(self, *_, add: bool = False):
        """Edit protocols.conf: buttons, commands, detection and credential typing.

        `add=True` opens straight into the new-protocol prompt, which is what
        Setup ▸ Protocols ▸ "Add protocol" wants.
        """
        d = Gtk.Dialog(title="Protocols", transient_for=self, modal=True)
        d.add_buttons(Gtk.STOCK_CLOSE, Gtk.ResponseType.CLOSE)
        d.set_default_size(760, 620)
        box = d.get_content_area()
        box.set_spacing(8)
        box.set_border_width(12)

        head = Gtk.Label(xalign=0)
        head.set_markup(
            "A protocol is a button, one or more commands, and optionally a "
            "credential prompt to type into.\n"
            "Placeholders: <tt>{host} {port} {user} {password} {name} {file} "
            "{exe}</tt>")
        box.pack_start(head, False, False, 0)

        nb = Gtk.Notebook()
        nb.set_scrollable(True)
        box.pack_start(nb, True, True, 0)

        status = Gtk.Label(xalign=0)
        status.get_style_context().add_class("dim-label")
        box.pack_start(status, False, False, 0)

        pages: dict[str, dict] = {}

        def add_page(pr):
            grid = Gtk.Grid(row_spacing=5, column_spacing=8, border_width=10)
            sw = Gtk.ScrolledWindow()
            sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            sw.add(grid)
            fields, r = {}, 0

            def entry(key, label, value, width=44, hint=""):
                nonlocal r
                grid.attach(Gtk.Label(label=label, xalign=1), 0, r, 1, 1)
                e = Gtk.Entry(text=str(value))
                e.set_width_chars(width)
                e.set_hexpand(True)
                if hint:
                    e.set_placeholder_text(hint)
                grid.attach(e, 1, r, 2, 1)
                fields[key] = e
                r += 1
                return e

            entry("label", "label", pr.label, 20)
            entry("color", "colour", pr.color, 20, "#rrggbb or accent")
            entry("order", "order", pr.order, 8)
            entry("port", "port", pr.port or "", 8, "blank = none")
            e_exe = entry("exe", "exe", pr.exe, 44, "optional; used as {exe}")
            det = Gtk.Button(label="Detect")
            grid.attach(det, 3, r - 1, 1, 1)
            entry("env", "env", " ".join(f"{k}={v}" for k, v in pr.env.items()),
                  44, "NAME=value NAME2=value2")

            # launchers
            lbl = Gtk.Label(xalign=0)
            lbl.set_markup("<b>Commands</b>")
            lbl.set_margin_top(6)
            grid.attach(lbl, 0, r, 3, 1)
            r += 1
            lrows: list[tuple] = []

            def add_launcher(name="", cmd=""):
                nonlocal r
                e_n = Gtk.Entry(text=name)
                e_n.set_width_chars(12)
                e_c = Gtk.Entry(text=cmd)
                e_c.set_width_chars(40)
                e_c.set_hexpand(True)
                xb = Gtk.Button.new_from_icon_name("window-close-symbolic",
                                                   Gtk.IconSize.BUTTON)
                xb.set_relief(Gtk.ReliefStyle.NONE)
                row_widgets = (e_n, e_c, xb)
                grid.attach(e_n, 0, r, 1, 1)
                grid.attach(e_c, 1, r, 2, 1)
                grid.attach(xb, 3, r, 1, 1)

                def drop(*_a):
                    for w in row_widgets:
                        w.destroy()
                    lrows[:] = [t for t in lrows if t[0] is not e_n]
                xb.connect("clicked", drop)
                lrows.append((e_n, e_c))
                r += 1
                grid.show_all()

            for name, cmd in pr.launchers.items():
                add_launcher(name, cmd)
            addb = Gtk.Button(label="Add command")
            grid.attach(addb, 0, r, 2, 1)
            addb.connect("clicked", lambda *_a: add_launcher())
            r += 1
            entry("default", "default", pr.default, 20, "one of the names above")

            lbl = Gtk.Label(xalign=0)
            lbl.set_markup("<b>Session detection</b>")
            lbl.set_margin_top(6)
            grid.attach(lbl, 0, r, 3, 1)
            r += 1
            entry("detect.process", "process regex", pr.detect_process, 44)
            entry("detect.window", "window title", pr.detect_window, 44, "{host}")

            lbl = Gtk.Label(xalign=0)
            lbl.set_markup("<b>Credential typing</b>  "
                           "<small>(leave steps empty if the client handles auth)"
                           "</small>")
            lbl.set_margin_top(6)
            grid.attach(lbl, 0, r, 3, 1)
            r += 1
            entry("inject.window_class", "window class", pr.inject_class, 24)
            entry("inject.window_title", "window title", pr.inject_title, 24)
            entry("inject.wait", "wait (s)", pr.inject_wait, 8)
            entry("inject.settle", "settle (s)", pr.inject_settle, 8)
            entry("inject.delay", "key delay (ms)", pr.inject_delay, 8)
            entry("inject.steps", "steps",
                  " | ".join(op if not arg else f"{op}:{arg}"
                             for op, arg in pr.inject_steps), 44,
                  "type:{user} | key:Tab | type:{password} | key:Return")
            for extra_k, extra_v in pr.extras.items():
                entry(f"extra:{extra_k}", extra_k, extra_v, 44)

            rm = Gtk.Button(label="Remove this protocol")
            rm.get_style_context().add_class("destructive-action")
            rm.set_margin_top(10)
            grid.attach(rm, 0, r, 2, 1)

            def do_detect(*_a):
                pr2 = rcm.Protocol(id=pr.id, exe=fields["exe"].get_text().strip())
                found = rcm.protocol_detect(pr2)
                if not found:
                    status.set_markup("<small>nothing found</small>")
                    return
                fields["exe"].set_text(str(found[0]))
                parts = found[0].parts
                if "drive_c" in parts:
                    prefix = Path(*parts[:parts.index("drive_c")])
                    fields["env"].set_text(f"WINEPREFIX={prefix}")
                status.set_markup(f"<small>found {len(found)}; using {found[0]}</small>")
            det.connect("clicked", do_detect)

            def do_remove(*_a):
                pages.pop(pr.id, None)
                nb.remove_page(nb.page_num(sw))
                status.set_markup(f"<small>{pr.id} removed — Save to apply</small>")
            rm.connect("clicked", do_remove)

            nb.append_page(sw, Gtk.Label(label=pr.label or pr.id))
            pages[pr.id] = {"fields": fields, "launchers": lrows, "page": sw}
            nb.show_all()

        for pr in protocols_safe().values():
            add_page(pr)

        bar = Gtk.Box(spacing=6)
        box.pack_start(bar, False, False, 0)
        newb = Gtk.Button(label="Add protocol")
        bar.pack_start(newb, False, False, 0)
        save = Gtk.Button(label="Save")
        save.get_style_context().add_class("suggested-action")
        bar.pack_end(save, False, False, 0)

        def do_new(*_a):
            name = self._ask_text("New protocol", "Protocol id (lowercase, no spaces):",
                                  "anydesk")
            pid = re.sub(r"[^a-z0-9_-]+", "", name.lower())
            if not pid:
                return
            if pid in pages:
                status.set_markup(f"<small>{pid} already exists</small>")
                return
            add_page(rcm.Protocol(id=pid, label=pid.title(), color="#777777",
                                  order=max((int(v["fields"]["order"].get_text() or 0)
                                             for v in pages.values()), default=0) + 10))
            nb.set_current_page(nb.get_n_pages() - 1)
        newb.connect("clicked", do_new)

        def do_save(*_a):
            out: dict[str, rcm.Protocol] = {}
            for pid, data in pages.items():
                f = data["fields"]
                pr = rcm.Protocol(id=pid, label=f["label"].get_text().strip() or pid)
                pr.color = f["color"].get_text().strip() or "accent"
                for key, cast, attr in (("order", int, "order"), ("port", int, "port"),
                                        ("inject.wait", float, "inject_wait"),
                                        ("inject.settle", float, "inject_settle"),
                                        ("inject.delay", int, "inject_delay")):
                    raw = f[key].get_text().strip()
                    if raw:
                        try:
                            setattr(pr, attr, cast(raw))
                        except ValueError:
                            status.set_markup(
                                f"<small>{pid}: {key}={raw!r} is not a number</small>")
                            return
                pr.exe = f["exe"].get_text().strip()
                for pair in f["env"].get_text().split():
                    k, _, v = pair.partition("=")
                    if k:
                        pr.env[k] = v
                pr.launchers = {n.get_text().strip(): c.get_text().strip()
                                for n, c in data["launchers"]
                                if n.get_text().strip() and c.get_text().strip()}
                pr.default = f["default"].get_text().strip()
                if pr.default and pr.default not in pr.launchers:
                    status.set_markup(f"<small>{pid}: default "
                                      f"{pr.default!r} is not one of its commands</small>")
                    return
                pr.detect_process = f["detect.process"].get_text().strip()
                pr.detect_window = f["detect.window"].get_text().strip() or "{host}"
                pr.inject_class = f["inject.window_class"].get_text().strip()
                pr.inject_title = f["inject.window_title"].get_text().strip()
                steps = f["inject.steps"].get_text().strip()
                if steps:
                    try:
                        pr.inject_steps = rcm.parse_steps(steps)
                    except rcm.ConfigError as e:
                        status.set_markup(
                            f"<small>{GLib.markup_escape_text(str(e))}</small>")
                        return
                for key, ent in f.items():
                    if key.startswith("extra:") and ent.get_text().strip():
                        pr.extras[key[6:]] = ent.get_text().strip()
                out[pid] = pr
            if not out:
                status.set_markup("<small>at least one protocol is required</small>")
                return
            rcm.save_protocols(dict(sorted(out.items(),
                                           key=lambda kv: kv[1].order)))
            install_css(protocols_safe())
            self.rebuild_buttons()
            self.reload()
            status.set_markup("<small>saved</small>")
            self.say(f"protocols saved to {rcm.PROTOCOLS_FILE}")
        save.connect("clicked", do_save)

        d.show_all()
        if add:
            GLib.idle_add(do_new)
        d.run()
        d.destroy()

    # ---- shortcuts ----------------------------------------------------------- #
    def on_shortcuts(self, *_):
        d = Gtk.Dialog(title="Keyboard shortcuts", transient_for=self, modal=True)
        d.add_buttons(Gtk.STOCK_CLOSE, Gtk.ResponseType.CLOSE)
        d.set_default_size(520, -1)
        box = d.get_content_area()
        box.set_spacing(8)
        box.set_border_width(12)

        head = Gtk.Label(xalign=0)
        head.set_markup("Click a shortcut, then press the keys you want.\n"
                        "<b>Backspace</b> clears it, <b>Escape</b> cancels."
                        + (f"\n<small>{rcm.PLATFORM.shortcut_hint}</small>"
                           if rcm.PLATFORM.shortcut_hint else ""))
        box.pack_start(head, False, False, 0)
        host = rcm.PLATFORM.shortcut_host

        g, s = rcm.load_shortcuts()
        buttons: dict[str, ShortcutButton] = {}
        grid = Gtk.Grid(row_spacing=6, column_spacing=10)
        box.pack_start(grid, False, False, 0)

        r = 0
        lb = Gtk.Label(xalign=0)
        lb.set_markup("<b>General</b>")
        grid.attach(lb, 0, r, 2, 1)
        r += 1
        for action, desc in rcm.GLOBAL_ACTIONS:
            grid.attach(Gtk.Label(label=desc, xalign=0), 0, r, 1, 1)
            b = ShortcutButton(g.get(action, ""))
            buttons[f"g:{action}"] = b
            grid.attach(b, 1, r, 1, 1)
            r += 1

        lb = Gtk.Label(xalign=0)
        lb.set_markup("<b>Per connection</b>")
        lb.set_margin_top(8)
        grid.attach(lb, 0, r, 2, 1)
        r += 1
        # Only connections that actually have a shortcut. New ones are assigned
        # from the connection's own Edit dialog.
        bound = [c for c in rcm.conns_cached() if s.get(c.sel)]
        if not bound:
            none_lbl = Gtk.Label(xalign=0)
            none_lbl.set_markup("<small>None yet — set one from a connection's "
                                "Edit dialog.</small>")
            none_lbl.get_style_context().add_class("dim-label")
            grid.attach(none_lbl, 0, r, 2, 1)
            r += 1
        for c in bound:
            grid.attach(Gtk.Label(label=c.sel, xalign=0), 0, r, 1, 1)
            b = ShortcutButton(s.get(c.sel, ""))
            buttons[f"s:{c.sel}"] = b
            grid.attach(b, 1, r, 1, 1)
            xb = Gtk.Button.new_from_icon_name("window-close-symbolic",
                                               Gtk.IconSize.BUTTON)
            xb.set_tooltip_text(f"Remove the shortcut for {c.sel}")
            xb.set_relief(Gtk.ReliefStyle.NONE)
            xb.connect("clicked", lambda _w, sel=c.sel: drop_binding(sel))
            grid.attach(xb, 2, r, 1, 1)
            r += 1

        warn = Gtk.Label(xalign=0)
        warn.set_line_wrap(True)
        warn.set_max_width_chars(64)
        warn.get_style_context().add_class("dim-label")
        box.pack_start(warn, False, False, 0)

        row = Gtk.Box(spacing=6)
        box.pack_start(row, False, False, 0)
        save = Gtk.Button(label="Save and apply")
        save.get_style_context().add_class("suggested-action")
        row.pack_start(save, False, False, 0)
        rm = Gtk.Button(label=f"Remove all from {host}")
        row.pack_end(rm, False, False, 0)

        def drop_binding(sel: str) -> None:
            # No confirmation by request: it is one click to set again.
            gg, ss = rcm.load_shortcuts()
            ss.pop(sel, None)
            rcm.save_shortcuts(gg, ss)
            self.install_shortcuts()
            self.say(f"shortcut removed for {sel}")
            self.reload()
            d.response(Gtk.ResponseType.APPLY)   # reopen so the list redraws

        def collect():
            gg = {a: buttons[f"g:{a}"].binding for a, _ in rcm.GLOBAL_ACTIONS}
            ss = dict(rcm.load_shortcuts()[1])
            for c in bound:
                b = buttons[f"s:{c.sel}"].binding
                if b:
                    ss[c.sel] = b
                else:
                    ss.pop(c.sel, None)
            return gg, ss

        def dupes(gg, ss) -> list[str]:
            seen: dict[str, str] = {}
            out = []
            for name, b in list(gg.items()) + list(ss.items()):
                if not b:
                    continue
                if b in seen:
                    out.append(f"{pretty_key(b)} used by both {seen[b]} and {name}")
                seen[b] = name
            return out

        def do_save(*_a):
            gg, ss = collect()
            clashes = dupes(gg, ss)
            if clashes:
                warn.set_markup("<small>" + "; ".join(clashes) + "</small>")
                return
            rcm.save_shortcuts(gg, ss)
            n, warnings = self.install_shortcuts()
            # Escaped: a warning may quote a binding, and "<Super>w" is not markup.
            warn.set_markup("<small>" + GLib.markup_escape_text(
                "\n".join(warnings)) + "</small>")
            self.say(f"{n} shortcut(s) saved and registered with {host}")
            self.reload()

        def do_remove(*_a):
            try:
                n = rcm.shortcuts_remove()
            except rcm.PlatformError as sorry:
                self.say(str(sorry))
                return
            self.say(f"{n} shortcut(s) removed from {host} "
                     "(shortcuts.conf kept)")

        save.connect("clicked", do_save)
        rm.connect("clicked", do_remove)
        d.show_all()
        resp = d.run()
        d.destroy()
        if resp == Gtk.ResponseType.APPLY:
            self.on_shortcuts()   # a row was removed; redraw the list

    # ---- credentials --------------------------------------------------------- #
    def on_credentials(self, *_):
        d = Gtk.Dialog(title="Credentials", transient_for=self, modal=True)
        d.add_buttons(Gtk.STOCK_CLOSE, Gtk.ResponseType.CLOSE)
        d.set_default_size(560, -1)
        box = d.get_content_area()
        box.set_spacing(8)
        box.set_border_width(12)

        head = Gtk.Label(xalign=0)
        head.set_markup(
            "Passwords are kept in the <b>login keyring</b>, not on disk.\n"
            "Most specific wins, and within a scope a protocol-specific entry beats "
            "the generic one:\n"
            "<tt>Group/Host@radmin → Group/Host → Group@radmin → Group "
            "→ Default@radmin → Default</tt>")
        box.pack_start(head, False, False, 0)
        if not rcm.keyring_available():
            warn = Gtk.Label(xalign=0)
            warn.set_markup("<b>No keyring available</b> — passwords cannot be stored.")
            box.pack_start(warn, False, False, 0)

        grid = Gtk.Grid(row_spacing=6, column_spacing=8)
        box.pack_start(grid, True, True, 0)
        for i, title in enumerate(("Scope", "Username", "Password", "")):
            lb = Gtk.Label(xalign=0)
            lb.set_markup(f"<b>{title}</b>")
            grid.attach(lb, i, 0, 1, 1)

        rows: list[tuple[str, Gtk.Entry, Gtk.Entry, Gtk.Label]] = []

        def add_row(key: str, r: int) -> None:
            user, in_ring, in_file = rcm.creds_status(key)
            name = Gtk.Label(label="Default" if key == "DEFAULT" else key, xalign=0)
            if key == "DEFAULT" or "/" not in key:
                name.set_tooltip_text("Group scope" if key != "DEFAULT" else
                                      "Used when nothing more specific matches")
            grid.attach(name, 0, r, 1, 1)

            eu = Gtk.Entry(text=user, placeholder_text="(from the .rdp)")
            eu.set_width_chars(14)
            grid.attach(eu, 1, r, 1, 1)

            ep = Gtk.Entry(visibility=False)
            ep.set_width_chars(14)
            ep.set_placeholder_text("keep" if in_ring else "not set")
            grid.attach(ep, 2, r, 1, 1)

            state = Gtk.Label(xalign=0)
            state.set_markup("<small>in keyring</small>" if in_ring else
                             "<small>PLAINTEXT</small>" if in_file else
                             "<small>—</small>")
            grid.attach(state, 3, r, 1, 1)
            rows.append((key, eu, ep, state))

        scopes = rcm.creds_scopes()
        for r, key in enumerate(scopes, start=1):
            add_row(key, r)

        # Add a protocol-specific entry for an existing scope.
        addbar = Gtk.Box(spacing=6)
        addbar.set_margin_top(6)
        box.pack_start(addbar, False, False, 0)
        addbar.pack_start(Gtk.Label(label="Add for protocol:"), False, False, 0)
        scope_combo = Gtk.ComboBoxText()
        base_scopes = ["DEFAULT"] + sorted({c.group for c in rcm.conns_cached() if c.group})
        for sc in base_scopes:
            scope_combo.append_text(sc)
        scope_combo.set_active(0)
        addbar.pack_start(scope_combo, False, False, 0)
        proto_combo = Gtk.ComboBoxText()
        for pid in protocols_safe():
            proto_combo.append_text(pid)
        proto_combo.set_active(0)
        addbar.pack_start(proto_combo, False, False, 0)
        addb = Gtk.Button(label="Add")
        addbar.pack_start(addb, False, False, 0)

        def do_add(*_a):
            key = f"{scope_combo.get_active_text()}@{proto_combo.get_active_text()}"
            if any(k == key for k, _e, _p, _s in rows):
                self.say(f"{key} is already listed")
                return
            rcm.creds_set_user(key, "")
            self.say(f"added {key}")
            d.response(Gtk.ResponseType.APPLY)
        addb.connect("clicked", do_add)

        note = Gtk.Label(xalign=0)
        note.set_markup("<small>Leave a password blank to keep what is stored. "
                        "A single connection's override is set from its Edit "
                        "dialog.</small>")
        note.get_style_context().add_class("dim-label")
        box.pack_start(note, False, False, 0)

        btns = Gtk.Box(spacing=6)
        box.pack_start(btns, False, False, 0)
        save = Gtk.Button(label="Save")
        save.get_style_context().add_class("suggested-action")
        btns.pack_start(save, False, False, 0)
        clear = Gtk.Button(label="Clear password for selected scope…")
        btns.pack_start(clear, False, False, 0)
        combo = Gtk.ComboBoxText()
        for key in scopes:
            combo.append_text("Default" if key == "DEFAULT" else key)
        combo.set_active(0)
        btns.pack_end(combo, False, False, 0)

        def do_save(*_a):
            saved = 0
            for key, eu, ep, state in rows:
                rcm.creds_set_user(key, eu.get_text().strip())
                pw = ep.get_text()
                if pw:
                    if rcm.secret_set(key, pw):
                        saved += 1
                        ep.set_text("")
                        ep.set_placeholder_text("keep")
                        state.set_markup("<small>in keyring</small>")
            self.say(f"credentials saved ({saved} password(s) written)")

        def do_clear(*_a):
            idx = combo.get_active()
            if idx < 0:
                return
            key = scopes[idx]
            rcm.secret_clear(key)
            for k, _eu, ep, state in rows:
                if k == key:
                    ep.set_text("")
                    ep.set_placeholder_text("not set")
                    state.set_markup("<small>—</small>")
            self.say(f"cleared password for {key}")

        save.connect("clicked", do_save)
        clear.connect("clicked", do_clear)
        d.show_all()
        resp = d.run()
        d.destroy()
        if resp == Gtk.ResponseType.APPLY:
            self.on_credentials()   # a scope was added; redraw the list


def set_window_icon() -> None:
    """Icon for the window and the task switcher.

    Prefer the theme name so it follows any later reinstall; fall back to the
    file in the repo so a clone that has not run `rcm install-icon` still shows
    the right icon.
    """
    if Gtk.IconTheme.get_default().has_icon(rcm.ICON_NAME):
        Gtk.Window.set_default_icon_name(rcm.ICON_NAME)
        return
    if rcm.ICON_SVG.is_file():
        try:
            Gtk.Window.set_default_icon_from_file(str(rcm.ICON_SVG))
        except Exception:
            pass


def run() -> int:
    # The GUI is the one place allowed to create config: opening the manager is a
    # deliberate setup step, so a fresh clone gets real editable files rather
    # than invisible in-code defaults.
    set_window_icon()
    migrated = rcm.migrate_launchers()
    created = rcm.write_default_configs()
    w = Win()
    install_css(protocols_safe(), w)
    w.reload()
    # The offline guide regenerates whenever the registry grew or the code moved.
    try:
        rcm.dump_help_html()
    except OSError:
        pass
    if migrated:
        w.say("launchers.conf upgraded to protocols.conf")
    elif created:
        w.say("created " + ", ".join(created) + " — see Protocols… to finish setup")
    w.connect("destroy", Gtk.main_quit)
    w.show_all()
    Gtk.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
