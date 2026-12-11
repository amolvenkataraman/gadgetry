"""Plain GTK 3 widget kit for gadgetry: the libhandy/libadwaita patterns rebuilt with stock widgets and CSS.

  Clamp       centred column with a maximum width            ActionRow   title/subtitle row with prefix/suffix
  BoxedList   rounded bordered ListBox, rows separated       Group       heading + description + boxed list
  status_page big icon, title, steps, buttons                page_layout heading + clamp + scroll + bottom bar
  ListView    one TreeView drawn like a boxed list (fast for thousands of rows): checkbox, avatar/icon, two-line
              text, pills, chevron
  pill, card, Segmented (linked toggle filter), ActionBar, avatar

Only theme colours plus the theme's accent and three semantic colours (style.css), so light, dark and the Pop!_OS
theme all work. No libhandy, no GTK 4, nothing polls.
"""
from __future__ import annotations

import math
import os
import zlib
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, Gio, GLib, GObject, Gtk, Pango, PangoCairo  # noqa: E402

HERE = Path(__file__).resolve().parent
PILL_KINDS = ("ok", "warn", "bad", "info", "mute")
AVATAR_COLORS = ("#3584e4", "#2190a4", "#3a944a", "#c88800", "#e66100", "#c01c28", "#9141ac", "#c061cb",
                 "#865e3c", "#1c71d8", "#26a269", "#613583")


# ---- stylesheet, dark variant, system colour scheme -----------------------------------------------------
_providers: dict = {}


def install_style(screen=None):
    """Load ui/style.css for the whole screen (once)."""
    if "base" in _providers:
        return
    screen = screen or Gdk.Screen.get_default()
    p = Gtk.CssProvider()
    p.load_from_path(str(HERE / "style.css"))
    Gtk.StyleContext.add_provider_for_screen(screen, p, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    _providers["base"] = p
    extra = platform_css()
    if extra:                                     # Windows / macOS only; Linux keeps exactly style.css
        q = Gtk.CssProvider()
        q.load_from_data(extra.encode())
        Gtk.StyleContext.add_provider_for_screen(screen, q, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        _providers["platform"] = q


# style.css only names the generic "monospace" (fontconfig resolves it on Linux). GTK on Windows and macOS uses
# Pango's native backends, where the generic families map to Courier, so name the systems' own fonts first. The
# UI font itself comes from the system there (Segoe UI on Windows, the system font on macOS).
PLATFORM_CSS = {
    "win32": '.pk-mono, .pk-copy > label, textview.pk-log, textview.pk-log text '
             '{ font-family: "Cascadia Mono", Consolas, "Lucida Console", monospace; }\n',
    "darwin": '.pk-mono, .pk-copy > label, textview.pk-log, textview.pk-log text '
              '{ font-family: Menlo, "SF Mono", Monaco, monospace; }\n',
}


def platform_css(platform: str | None = None) -> str:
    import sys
    plat = platform or sys.platform
    return PLATFORM_CSS["win32" if plat.startswith("win") else plat] if (plat.startswith("win") or
                                                                          plat == "darwin") else ""


def is_dark(widget) -> bool:
    ok, c = widget.get_style_context().lookup_color("theme_bg_color")
    return bool(ok) and (0.2126 * c.red + 0.7152 * c.green + 0.0722 * c.blue) < 0.5


def update_dark(widget):
    """Brighter semantic colours on dark themes (style-dark.css). Call after realize and after theme changes."""
    screen = widget.get_screen()
    dark, have = is_dark(widget), "dark" in _providers
    if dark and not have:
        p = Gtk.CssProvider()
        p.load_from_path(str(HERE / "style-dark.css"))
        Gtk.StyleContext.add_provider_for_screen(screen, p, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        _providers["dark"] = p
    elif have and not dark:
        Gtk.StyleContext.remove_provider_for_screen(screen, _providers.pop("dark"))
    return False


def system_prefers_dark(platform: str | None = None, run=None) -> bool | None:
    """Windows: the "Choose your app mode" switch (HKCU ...Themes\\Personalize AppsUseLightTheme = 0 means dark).
    macOS: `defaults read -g AppleInterfaceStyle` prints Dark. None on Linux (GNOME's setting is followed live)
    or when it can't be read."""
    import subprocess
    import sys
    plat = platform or sys.platform
    if plat.startswith("win"):
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
                return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
        except (ImportError, OSError):
            return None
    if plat == "darwin":
        try:
            out = (run or (lambda a: subprocess.run(a, capture_output=True, text=True, timeout=3).stdout))(
                ["defaults", "read", "-g", "AppleInterfaceStyle"])
        except (OSError, subprocess.SubprocessError):
            return None
        return "dark" in (out or "").lower()
    return None


def follow_system_scheme():
    """GTK 3 ignores GNOME's dark-style switch; mirror it into prefer-dark (signal driven, no polling).
    Leaves an explicit GTK_THEME alone. Returns the Gio.Settings to keep alive (or None)."""
    if os.environ.get("GTK_THEME"):
        return None
    dark = system_prefers_dark()
    if dark is not None:                          # Windows / macOS: read once at start (no signal to follow)
        Gtk.Settings.get_default().set_property("gtk-application-prefer-dark-theme", dark)
        return None
    src = Gio.SettingsSchemaSource.get_default()
    schema = src.lookup("org.gnome.desktop.interface", True) if src else None
    if not schema or not schema.has_key("color-scheme"):
        return None
    gs = Gio.Settings.new("org.gnome.desktop.interface")

    def apply(*_):
        Gtk.Settings.get_default().set_property("gtk-application-prefer-dark-theme",
                                                gs.get_string("color-scheme") == "prefer-dark")
    gs.connect("changed::color-scheme", apply)
    apply()
    return gs


# ---- tiny helpers -----------------------------------------------------------------------------------------
def esc(s) -> str:
    return GLib.markup_escape_text("" if s is None else str(s))


def cls(w, *names):
    ctx = w.get_style_context()
    for n in names:
        if n:
            ctx.add_class(n)
    return w


def label(text="", *, markup=False, wrap=False, dim=False, xalign=0.0, selectable=False, css=None,
          ellipsize=False, max_chars=None) -> Gtk.Label:
    lb = Gtk.Label()
    lb.set_markup(text) if markup else lb.set_text(text)
    lb.set_xalign(xalign)
    lb.set_line_wrap(wrap)
    if wrap:
        lb.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        lb.set_max_width_chars(max_chars or 90)
    elif max_chars:
        lb.set_max_width_chars(max_chars)
    if ellipsize:
        lb.set_ellipsize(Pango.EllipsizeMode.END)
    lb.set_selectable(selectable)
    if dim:
        cls(lb, "dim-label")
    for c in ([css] if isinstance(css, str) else css or []):
        cls(lb, c)
    return lb


def button(text, cb=None, *, style=None, tooltip=None, icon=None, flat=False) -> Gtk.Button:
    b = Gtk.Button.new_from_icon_name(icon, Gtk.IconSize.BUTTON) if icon else Gtk.Button(label=text)
    if icon and text:
        b.set_label(text)
        b.set_always_show_image(True)
    if cb:
        b.connect("clicked", lambda *_: cb())
    for s in ([style] if isinstance(style, str) else style or []):
        cls(b, s)
    if flat:
        b.set_relief(Gtk.ReliefStyle.NONE)
    if tooltip:
        b.set_tooltip_text(tooltip)
        if icon and not text:
            b.get_accessible().set_name(tooltip)          # icon-only: screen readers need a name, not just a tooltip
    return b


def hbox(*kids, spacing=6) -> Gtk.Box:
    b = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=spacing)
    for k in kids:
        if k is not None:
            b.pack_start(k, False, False, 0)
    return b


def vbox(*kids, spacing=8, border=0) -> Gtk.Box:
    b = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing)
    b.set_border_width(border)
    for k in kids:
        if k is not None:
            b.pack_start(k, False, False, 0)
    return b


def entry(placeholder="", text="", width=None) -> Gtk.Entry:
    e = Gtk.Entry()
    e.set_placeholder_text(placeholder)
    e.set_text(text)
    if width:
        e.set_width_chars(width)
    return e


def combo(options, active=None) -> Gtk.ComboBoxText:
    """options: [(id, text)]"""
    c = Gtk.ComboBoxText()
    for oid, txt in options:
        c.append(oid, txt)
    c.set_active_id(active if active is not None else (options[0][0] if options else None))
    return c


def clear(container: Gtk.Container):
    for c in container.get_children():
        container.remove(c)
        c.destroy()


def scrolled(child, *, min_h=0, max_h=0, vexpand=True, frame=False) -> Gtk.ScrolledWindow:
    sw = Gtk.ScrolledWindow()
    sw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
    sw.set_shadow_type(Gtk.ShadowType.IN if frame else Gtk.ShadowType.NONE)
    if min_h:
        sw.set_min_content_height(min_h)
    if max_h:
        sw.set_propagate_natural_height(True)
        sw.set_max_content_height(max_h)
    sw.set_vexpand(vexpand)
    sw.add(child)
    return sw


def mono_text(text: str) -> Gtk.TextView:
    tv = Gtk.TextView(editable=False, cursor_visible=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
    tv.set_left_margin(10)
    tv.set_right_margin(10)
    tv.set_top_margin(8)
    tv.set_bottom_margin(8)
    tv.get_buffer().set_text(text)
    cls(tv, "pk-log")
    return tv


def icon(name, size=Gtk.IconSize.BUTTON, css=None) -> Gtk.Image:
    im = Gtk.Image.new_from_icon_name(name, size)
    return cls(im, css) if css else im


def pill(text, kind="mute") -> Gtk.Label:
    lb = label(text, css=["pk-pill", kind if kind in PILL_KINDS else "mute"])
    lb.set_valign(Gtk.Align.CENTER)
    return lb


def copy_block(text, on_copied=None, max_chars=64) -> Gtk.Box:
    """Monospace, selectable text with a Copy button (a command or checklist the user pastes elsewhere)."""
    lb = label(text, wrap=True, selectable=True, max_chars=max_chars)
    b = button("", None, icon="edit-copy-symbolic", tooltip="Copy to the clipboard", flat=True)
    b.set_valign(Gtk.Align.START)

    def copy(*_):
        Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(text, -1)
        if on_copied:
            on_copied()
    b.connect("clicked", copy)
    box = cls(Gtk.Box(spacing=8), "pk-copy")
    box.pack_start(lb, True, True, 0)
    box.pack_start(b, False, False, 0)
    box.copy_text = text
    return box


def card(*kids, spacing=6) -> Gtk.Box:
    return cls(vbox(*kids, spacing=spacing), "pk-card")


def dot(kind="") -> Gtk.Box:
    d = cls(Gtk.Box(), "pk-dot")
    if kind:
        cls(d, kind)
    d.set_valign(Gtk.Align.CENTER)
    return d


def set_kind(w, kind, kinds=PILL_KINDS):
    """Swap the semantic class (ok/warn/bad/...) of a pill, dot or banner."""
    ctx = w.get_style_context()
    for k in kinds:
        ctx.remove_class(k)
    if kind:
        ctx.add_class(kind)


# ---- Clamp: a centred column no wider than `maximum` ----------------------------------------------------
class Clamp(Gtk.Bin):
    __gtype_name__ = "PkClamp"

    def __init__(self, child=None, maximum=920):
        super().__init__()
        self.maximum = maximum
        if child is not None:
            self.add(child)

    def _kid(self):
        c = self.get_child()
        return c if c is not None and c.get_visible() else None

    def do_get_request_mode(self):
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_get_preferred_width(self):
        c = self._kid()
        if not c:
            return 0, 0
        m, n = c.get_preferred_width()
        return m, max(m, min(n, self.maximum))

    def do_get_preferred_height(self):
        c = self._kid()
        return c.get_preferred_height() if c else (0, 0)

    def do_get_preferred_height_for_width(self, width):
        c = self._kid()
        if not c:
            return 0, 0
        return c.get_preferred_height_for_width(max(min(width, self.maximum), c.get_preferred_width()[0]))

    def do_get_preferred_width_for_height(self, _h):
        return self.do_get_preferred_width()

    def do_size_allocate(self, a):
        self.set_allocation(a)
        c = self._kid()
        if not c:
            return
        w = max(min(a.width, self.maximum), min(c.get_preferred_width()[0], a.width))
        r = Gdk.Rectangle()
        r.x, r.y, r.width, r.height = a.x + (a.width - w) // 2, a.y, w, a.height
        c.size_allocate(r)


# ---- rows, boxed lists, groups ------------------------------------------------------------------------------
class ActionRow(Gtk.ListBoxRow):
    """title + dim subtitle, an optional prefix (icon name or widget) and suffix widgets."""

    def __init__(self, title="", subtitle="", *, prefix=None, suffix=(), markup=False, on_activate=None,
                 tooltip=None, wrap=True, selectable_sub=False, chevron=True):
        super().__init__()
        self.set_selectable(False)
        self.set_activatable(on_activate is not None)
        self._cb = on_activate
        box = cls(Gtk.Box(spacing=12), "pk-row")
        if isinstance(prefix, str):
            prefix = icon(prefix, css="pk-rowicon")
        if prefix is not None:
            prefix.set_valign(Gtk.Align.CENTER)
            box.pack_start(prefix, False, False, 0)
        texts = vbox(spacing=2)
        texts.set_valign(Gtk.Align.CENTER)
        self.title_lbl = label(title, markup=markup, wrap=wrap, max_chars=60)
        self.sub_lbl = label(subtitle, markup=markup, wrap=wrap, css="pk-row-sub", max_chars=80,
                             selectable=selectable_sub)
        texts.pack_start(self.title_lbl, False, False, 0)
        texts.pack_start(self.sub_lbl, False, False, 0)
        self.sub_lbl.set_no_show_all(not subtitle)
        box.pack_start(texts, True, True, 0)
        self.suffix = hbox(spacing=8)
        self.suffix.set_valign(Gtk.Align.CENTER)
        for s in suffix:
            if s is not None:
                s.set_valign(Gtk.Align.CENTER)
                self.suffix.pack_start(s, False, False, 0)
                if isinstance(s, (Gtk.Switch, Gtk.Entry, Gtk.ComboBox)) and self.title_lbl.get_text() and \
                        not s.get_accessible().get_name():
                    s.get_accessible().set_name(self.title_lbl.get_text())     # the row's title names its control
        box.pack_start(self.suffix, False, False, 0)
        if on_activate is not None and chevron:
            box.pack_start(icon("go-next-symbolic", css="pk-rowicon"), False, False, 0)
        if tooltip:
            self.set_tooltip_text(tooltip)
        self.add(box)

    def set_subtitle(self, text, markup=False):
        self.sub_lbl.set_markup(text) if markup else self.sub_lbl.set_text(text)
        self.sub_lbl.set_no_show_all(not text)
        self.sub_lbl.set_visible(bool(text))

    def set_title(self, text, markup=False):
        self.title_lbl.set_markup(text) if markup else self.title_lbl.set_text(text)

    def set_suffix(self, *widgets):
        clear(self.suffix)
        for w in widgets:
            if w is not None:
                w.set_valign(Gtk.Align.CENTER)
                self.suffix.pack_start(w, False, False, 0)
        self.suffix.show_all()


def _sep_header(row, before):
    if before is not None and row.get_header() is None:
        row.set_header(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
    elif before is None and row.get_header() is not None:
        row.set_header(None)


class BoxedList(Gtk.ListBox):
    def __init__(self, *rows, placeholder=None):
        super().__init__()
        self.set_selection_mode(Gtk.SelectionMode.NONE)
        self.set_valign(Gtk.Align.START)
        cls(self, "pk-boxed")
        self.set_header_func(_sep_header)
        self.connect("row-activated", lambda _lb, r: getattr(r, "_cb", None) and r._cb())
        self.placeholder_text = placeholder or ""      # GTK 3 has no get_placeholder(); tests read this
        if placeholder:
            ph = label(placeholder, css="pk-placeholder", xalign=0.0, wrap=True)
            ph.show()
            self.set_placeholder(ph)
        for r in rows:
            if r is not None:
                self.add(r)


class Group(Gtk.Box):
    """Preferences-group look: bold heading, dim description, then a boxed list. add_row() / clear()."""

    def __init__(self, title="", description="", *rows, suffix=(), placeholder=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        head = Gtk.Box(spacing=12)
        texts = vbox(spacing=2)
        texts.set_valign(Gtk.Align.END)
        self.title_lbl = label(title, css="pk-group-title")
        self.desc_lbl = label(description, wrap=True, css="pk-group-desc")
        texts.pack_start(self.title_lbl, False, False, 0)
        texts.pack_start(self.desc_lbl, False, False, 0)
        self.title_lbl.set_no_show_all(not title)
        self.desc_lbl.set_no_show_all(not description)
        head.pack_start(texts, True, True, 0)
        for s in suffix:
            s.set_valign(Gtk.Align.END)
            head.pack_start(s, False, False, 0)
        head.set_margin_bottom(8)
        if title or description or suffix:
            self.pack_start(head, False, False, 0)
        self.list = BoxedList(*rows, placeholder=placeholder)
        self.pack_start(self.list, False, False, 0)

    def add_row(self, *rows):
        for r in rows:
            if r is not None:
                self.list.add(r)
                r.show_all()
        return rows[0] if len(rows) == 1 else rows

    def clear(self):
        clear(self.list)

    def set_title(self, text):
        self.title_lbl.set_text(text)
        self.title_lbl.set_no_show_all(not text)
        self.title_lbl.set_visible(bool(text))

    def set_description(self, text):
        self.desc_lbl.set_text(text)
        self.desc_lbl.set_no_show_all(not text)
        self.desc_lbl.set_visible(bool(text))


# ---- page scaffolding -----------------------------------------------------------------------------------------
def page_head(title, subtitle="", actions=()):
    """Large bold title, dim subtitle, primary actions on the right. Returns (box, title_label, subtitle_label)."""
    t = label(title, css="pk-h1", ellipsize=True)
    s = label(subtitle, wrap=True, css="pk-sub", selectable=False)
    box = Gtk.Box(spacing=12)
    texts = vbox(t, s, spacing=2)
    box.pack_start(texts, True, True, 0)
    for a in actions:
        if a is not None:
            a.set_valign(Gtk.Align.CENTER)
            box.pack_start(a, False, False, 0)
    return box, t, s


def page_layout(head, *kids, fill=None, footer=None, scroll=True, spacing=18, maximum=920):
    """Heading + sections in a centred clamp. scroll: one vertical scroller for the page; otherwise `fill` (e.g. a
    long ListView) takes the remaining height. footer: an ActionBar under everything, full width."""
    content = vbox(head, *kids, spacing=spacing)
    content.set_margin_top(22)
    content.set_margin_bottom(26)
    content.set_margin_start(28)
    content.set_margin_end(28)
    if fill is not None:
        content.pack_start(fill, True, True, 0)
    clamp = Clamp(content, maximum)
    if scroll:
        main = Gtk.ScrolledWindow()
        main.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        main.add(clamp)
        vp = main.get_child()
        if isinstance(vp, Gtk.Viewport):
            vp.set_shadow_type(Gtk.ShadowType.NONE)
    else:
        main = clamp
    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    outer.pack_start(main, True, True, 0)
    if footer is not None:
        outer.pack_end(footer, False, False, 0)
    outer.content = content
    outer.scroller = main if scroll else None
    return outer


def status_page(icon_name, title, description="", *, steps=(), body=(), buttons=(), extra=()) -> Gtk.Widget:
    """Empty state: big dim icon, title, description, numbered steps, body widgets, buttons, extra widgets."""
    box = vbox(spacing=12)
    box.set_valign(Gtk.Align.CENTER)
    box.set_halign(Gtk.Align.CENTER)
    box.set_margin_top(30)
    box.set_margin_bottom(30)
    box.set_margin_start(30)
    box.set_margin_end(30)
    im = icon(icon_name, css="pk-status-icon")
    im.set_pixel_size(96)                                  # a size with pre-rendered PNGs: no SVG loader (~10 MB)
    im.set_margin_bottom(8)
    box.pack_start(im, False, False, 0)
    box.pack_start(label(title, css="pk-status-title", xalign=0.5), False, False, 0)
    if description:
        d = label(description, wrap=True, xalign=0.5, css="pk-sub", max_chars=64)
        d.set_justify(Gtk.Justification.CENTER)
        box.pack_start(d, False, False, 0)
    if steps:
        sb = vbox(spacing=10)
        sb.set_halign(Gtk.Align.CENTER)
        sb.set_margin_top(8)
        for i, s in enumerate(steps, 1):
            n = label(str(i), css="pk-step", xalign=0.5)
            n.set_valign(Gtk.Align.START)
            sb.pack_start(hbox(n, label(s, wrap=True, max_chars=58, markup=True), spacing=12), False, False, 0)
        box.pack_start(sb, False, False, 0)
    for w in body:
        box.pack_start(w, False, False, 0)
    if buttons:
        bb = hbox(*buttons, spacing=10)
        bb.set_halign(Gtk.Align.CENTER)
        bb.set_margin_top(14)
        box.pack_start(bb, False, False, 0)
    for e in extra:
        box.pack_start(e, False, False, 0)
    return box


class ActionBar(Gtk.Box):
    """Bottom bar for the current selection: '2 selected · both reversible'  [buttons]. show()/hide()."""

    def __init__(self, *buttons):
        super().__init__(spacing=8)
        cls(self, "pk-actionbar")
        self.title = label("", markup=True)
        self.caption = label("", css="pk-caption", ellipsize=True)
        self.pack_start(self.title, False, False, 0)
        self.pack_start(self.caption, True, True, 0)
        for b in buttons:
            self.pack_start(b, False, False, 0)
        for c in self.get_children():
            c.show_all()
        self.set_no_show_all(True)

    def set_text(self, title, caption=""):
        self.title.set_markup(title)
        self.caption.set_text(f"· {caption}" if caption else "")


class Segmented(Gtk.Box):
    """Linked toggle buttons acting as one choice (All / Mine / ...)."""

    def __init__(self, options, active=None, on_change=None):
        super().__init__()
        cls(self, "linked")
        self.buttons: dict[str, Gtk.RadioButton] = {}
        grp = None
        for oid, text in options:
            b = Gtk.RadioButton.new_with_label_from_widget(grp, text)
            b.set_mode(False)
            grp = grp or b
            self.buttons[oid] = b
            self.pack_start(b, False, False, 0)
        self.set_active_id(active or options[0][0])
        if on_change:
            for oid, b in self.buttons.items():
                b.connect("toggled", lambda b, oid=oid: b.get_active() and on_change(oid))

    def get_active_id(self):
        return next((k for k, b in self.buttons.items() if b.get_active()), None)

    def set_active_id(self, oid):
        if oid in self.buttons:
            self.buttons[oid].set_active(True)


# ---- avatars ----------------------------------------------------------------------------------------------------
def avatar_spec(name: str, key: str) -> str:
    letter = next((ch for ch in (name or key or "?") if ch.isalnum()), "?").upper()
    return f"{letter}|{AVATAR_COLORS[zlib.crc32((key or name or '').encode()) % len(AVATAR_COLORS)]}"


def _rounded(cr, x, y, w, h, r):
    r = min(r, h / 2, w / 2)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
    cr.close_path()


def _font(widget, scale=1.0, bold=False):
    f = widget.get_pango_context().get_font_description().copy()
    if bold:
        f.set_weight(Pango.Weight.HEAVY if scale > 1 else Pango.Weight.BOLD)
    if scale != 1.0:
        f.set_size(int(f.get_size() * scale))
    return f


def paint_avatar(cr, widget, spec, x, y, size):
    letter, _, color = spec.partition("|")
    c = Gdk.RGBA()
    c.parse(color or AVATAR_COLORS[0])
    _rounded(cr, x, y, size, size, size * 0.28)
    cr.set_source_rgba(c.red, c.green, c.blue, 1)
    cr.fill()
    lay = widget.create_pango_layout(letter)
    lay.set_font_description(_font(widget, 1.05, True))
    tw, th = lay.get_pixel_size()
    cr.set_source_rgba(1, 1, 1, 1)
    cr.move_to(x + (size - tw) / 2, y + (size - th) / 2)
    PangoCairo.show_layout(cr, lay)


def avatar(spec, size=36) -> Gtk.DrawingArea:
    da = Gtk.DrawingArea()
    da.set_size_request(size, size)
    da.set_valign(Gtk.Align.CENTER)
    da.connect("draw", lambda w, cr: paint_avatar(cr, w, spec, 0, 0, size) or False)
    return da


# ---- ListView: a styled TreeView for long lists ---------------------------------------------------------------
def _rgba(widget, name, fallback="#888888"):
    ok, c = widget.get_style_context().lookup_color(name)
    if ok:
        return c
    c = Gdk.RGBA()
    c.parse(fallback)
    return c


class PillRenderer(Gtk.CellRenderer):
    """Draws 'text\x1fkind' items (joined by \x1e) as rounded pills, right-aligned."""
    __gtype_name__ = "PkPillRenderer"
    pills = GObject.Property(type=str, default="")

    def _items(self):
        return [p.split("\x1f", 1) for p in (self.pills or "").split("\x1e") if p and "\x1f" in p]

    def _layouts(self, widget):
        f = _font(widget, 0.85, True)
        out = []
        for text, kind in self._items():
            lay = widget.create_pango_layout(text)
            lay.set_font_description(f)
            out.append((lay, kind) + tuple(lay.get_pixel_size()))
        return out

    def do_get_preferred_width(self, widget):
        lays = self._layouts(widget)
        w = sum(lw + 20 for _, _, lw, _ in lays) + 6 * max(0, len(lays) - 1) + 2 * self.props.xpad
        return w, w

    def do_get_preferred_height(self, widget):
        lays = self._layouts(widget)
        h = (max(lh for _, _, _, lh in lays) + 6 if lays else 0) + 2 * self.props.ypad
        return h, h

    def do_render(self, cr, widget, _bg, cell, _flags):
        lays = self._layouts(widget)
        if not lays:
            return
        total = sum(lw + 20 for _, _, lw, _ in lays) + 6 * (len(lays) - 1)
        x = cell.x + cell.width - self.props.xpad - total
        fg = widget.get_style_context().get_color(Gtk.StateFlags.NORMAL)
        for lay, kind, lw, lh in lays:
            h = lh + 4
            y = cell.y + (cell.height - h) / 2
            if kind == "mute":
                bg, txt, a = fg, fg, 0.09
            elif kind == "info":
                bg, txt = _rgba(widget, "pk_info_bg", "#3584e4"), _rgba(widget, "pk_accent_fg", "#1c5fb4")
                a = bg.alpha
            else:
                bg = txt = _rgba(widget, f"pk_{kind}", "#888888")
                a = 0.16
            _rounded(cr, x, y, lw + 20, h, h / 2)
            cr.set_source_rgba(bg.red, bg.green, bg.blue, a)
            cr.fill()
            cr.set_source_rgba(txt.red, txt.green, txt.blue, 1)
            cr.move_to(x + 10, y + 2)
            PangoCairo.show_layout(cr, lay)
            x += lw + 26


class AvatarRenderer(Gtk.CellRenderer):
    """Coloured rounded square with an initial: 'B|#7b61ff'."""
    __gtype_name__ = "PkAvatarRenderer"
    spec = GObject.Property(type=str, default="")
    SIZE = 34

    def do_get_preferred_width(self, _w):
        n = self.SIZE + 2 * self.props.xpad
        return n, n

    def do_get_preferred_height(self, _w):
        n = self.SIZE + 2 * self.props.ypad
        return n, n

    def do_render(self, cr, widget, _bg, cell, _flags):
        if self.spec:
            paint_avatar(cr, widget, self.spec, cell.x + self.props.xpad, cell.y + (cell.height - self.SIZE) / 2,
                         self.SIZE)


class ListView:
    """Long list in one GtkTreeView, styled like a boxed list (cheap for thousands of rows).
    Rows are dicts: key, title (markup), subtitle (markup), pills [(text, kind)], check, sensitive, tooltip,
    avatar (spec, see avatar_spec) or icon (icon name), sort {name: value} for the `sorts` given, sortname."""
    C_CHECK, C_SENS, C_KEY, C_TIP, C_PREFIX, C_TEXT, C_PILLS, C_NAME = range(8)

    def __init__(self, *, check=False, prefix=None, chevron=False, sorts=(), on_toggle=None, on_activate=None,
                 on_select=None, multi=False, fill=True, max_h=0, scroll=True, empty=("Nothing here", "")):
        self.sorts = list(sorts)
        self.store = Gtk.ListStore(*([bool, bool, str, str, str, str, str, str] + [float] * len(self.sorts)))
        self.filter = self.store.filter_new()
        self.filter.set_visible_func(self._visible)
        self.sort = Gtk.TreeModelSort(model=self.filter)
        v = self.view = Gtk.TreeView(model=self.sort)
        cls(v, "pk-list")
        v.set_headers_visible(False)
        v.set_enable_search(True)
        v.set_search_column(self.C_NAME)
        v.set_tooltip_column(self.C_TIP)
        v.set_grid_lines(Gtk.TreeViewGridLines.HORIZONTAL)
        v.set_rubber_banding(multi)
        v.get_selection().set_mode(Gtk.SelectionMode.MULTIPLE if multi else Gtk.SelectionMode.SINGLE)
        self.visible = None                                  # key -> bool
        self.on_toggle, self.on_activate, self.on_select = on_toggle, on_activate, on_select
        if check:
            r = Gtk.CellRendererToggle(xpad=10)
            r.connect("toggled", self._toggled)
            v.append_column(Gtk.TreeViewColumn("", r, active=self.C_CHECK, activatable=self.C_SENS,
                                               sensitive=self.C_SENS))
        if prefix == "avatar":
            r = AvatarRenderer(xpad=6, ypad=7)
            v.append_column(Gtk.TreeViewColumn("", r, spec=self.C_PREFIX))
        elif prefix == "icon":
            r = Gtk.CellRendererPixbuf(xpad=10, ypad=8)
            r.set_property("stock-size", Gtk.IconSize.LARGE_TOOLBAR)
            v.append_column(Gtk.TreeViewColumn("", r, icon_name=self.C_PREFIX, sensitive=self.C_SENS))
        r = Gtk.CellRendererText(xpad=8 if (check or prefix) else 14, ypad=9, ellipsize=Pango.EllipsizeMode.END)
        c = Gtk.TreeViewColumn("", r, markup=self.C_TEXT)
        c.set_expand(True)
        v.append_column(c)
        v.append_column(Gtk.TreeViewColumn("", PillRenderer(xpad=8), pills=self.C_PILLS))
        self.chev = None
        if chevron:
            r = Gtk.CellRendererPixbuf(icon_name="go-next-symbolic", xpad=12)
            self.chev = Gtk.TreeViewColumn("", r)
            v.append_column(self.chev)
            v.connect("button-press-event", self._press)
        v.connect("row-activated", self._activated)
        v.get_selection().connect("changed", self._selected)
        # frame: list, or an empty-state message
        self.stack = Gtk.Stack()
        if scroll:
            sw = scrolled(v, max_h=0 if fill else (max_h or 420), vexpand=fill)
            self.stack.add_named(sw, "list")
        else:
            self.stack.add_named(v, "list")
        self.empty_title = label(empty[0], css="pk-group-title", xalign=0.5)
        self.empty_desc = label(empty[1], css="pk-caption", xalign=0.5, wrap=True)
        eb = vbox(self.empty_title, self.empty_desc, spacing=4)
        eb.set_valign(Gtk.Align.CENTER)
        eb.set_margin_top(28)
        eb.set_margin_bottom(28)
        self.stack.add_named(eb, "empty")
        self.widget = cls(Gtk.Box(orientation=Gtk.Orientation.VERTICAL), "pk-listframe")
        self.widget.pack_start(self.stack, True, True, 0)
        self.widget.set_vexpand(fill)
        self.stack.show_all()                                # a Stack only switches to visible children
        self._sync_empty()

    # ---- internals ----
    def _visible(self, model, it, _data):
        return True if self.visible is None else self.visible(model[it][self.C_KEY])

    def _store_iter(self, sort_path):
        fp = self.sort.convert_path_to_child_path(Gtk.TreePath(sort_path))
        sp = self.filter.convert_path_to_child_path(fp) if fp else None
        return self.store.get_iter(sp) if sp else None

    def _toggled(self, _r, path):
        it = self._store_iter(path)
        if it is None:
            return
        val = not self.store[it][self.C_CHECK]
        self.store[it][self.C_CHECK] = val
        if self.on_toggle:
            self.on_toggle(self.store[it][self.C_KEY], val)

    def _activated(self, _v, path, _c):
        it = self._store_iter(path.to_string())
        if it is not None and self.on_activate:
            self.on_activate(self.store[it][self.C_KEY])

    def _press(self, v, ev):
        if ev.button != 1 or ev.type != Gdk.EventType.BUTTON_PRESS:
            return False
        hit = v.get_path_at_pos(int(ev.x), int(ev.y))
        if hit and hit[1] is self.chev and self.on_activate:
            it = self._store_iter(hit[0].to_string())
            if it is not None:
                self.on_activate(self.store[it][self.C_KEY])
                return True
        return False

    def _selected(self, _sel):
        if self.on_select:
            self.on_select(self.selected_keys())

    def _sync_empty(self):
        if self.stack.get_child_by_name("empty") is None:     # destroyed (a late reply after its page closed)
            return
        self.stack.set_visible_child_name("list" if self.filter.iter_n_children(None) else "empty")

    # ---- API ----
    def set_empty(self, title, desc=""):
        self.empty_title.set_text(title)
        self.empty_desc.set_text(desc)

    def set_rows(self, rows):
        self.view.set_model(None)                            # detach while filling: much faster for big lists
        self.store.clear()
        for r in rows:
            title, sub = r.get("title") or "", r.get("subtitle")
            text = f"{title}\n<span size='small' alpha='62%'>{sub}</span>" if sub else title
            pills = "\x1e".join(f"{t}\x1f{k}" for t, k in (r.get("pills") or []) if t)
            sorts = [float(r.get("sort", {}).get(n, 0) or 0) for n in self.sorts]
            self.store.append([bool(r.get("check")), r.get("sensitive", True), str(r["key"]), r.get("tooltip") or None,
                               r.get("avatar") or r.get("icon") or "", text, pills,
                               (r.get("sortname") or "").lower()] + sorts)
        self.view.set_model(self.sort)
        self._sync_empty()

    def set_sort(self, name=None, descending=False):
        order = Gtk.SortType.DESCENDING if descending else Gtk.SortType.ASCENDING
        if name is None:
            self.sort.set_sort_column_id(-2, order)          # unsorted: model order
        elif name == "name":
            self.sort.set_sort_column_id(self.C_NAME, order)
        else:
            self.sort.set_sort_column_id(8 + self.sorts.index(name), order)

    def refilter(self):
        self.filter.refilter()
        self._sync_empty()

    def checked(self) -> list[str]:
        return [row[self.C_KEY] for row in self.store if row[self.C_CHECK]]

    def shown_keys(self) -> list[str]:
        return [row[self.C_KEY] for row in self.filter]

    def set_checked(self, keys, value=True):
        keys = set(keys)
        for row in self.store:
            if row[self.C_KEY] in keys and row[self.C_SENS]:
                row[self.C_CHECK] = value

    def selected_keys(self) -> list[str]:
        model, paths = self.view.get_selection().get_selected_rows()
        return [model[p][self.C_KEY] for p in paths] if model is not None else []

    def __len__(self):
        return len(self.store)
