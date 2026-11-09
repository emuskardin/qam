"""The resident application: owns the config, the overlay and the D-Bus action."""

from __future__ import annotations

import os

# qam only draws a small, flat 2D menu.  GTK's default Vulkan renderer loads
# the Vulkan compiler stack and every installed ICD; on hybrid-GPU systems that
# alone can account for hundreds of megabytes.  Cairo handles this small 2D
# workload without loading a GPU compiler at all.  Honour an explicit user
# choice made before qam starts.
os.environ.setdefault("GSK_RENDERER", "cairo")

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib  # noqa: E402

from .. import APP_ID  # noqa: E402
from ..core import actions, config as config_module  # noqa: E402
from ..core.model import Config, ConfigError, Item  # noqa: E402
from ..platform import detect  # noqa: E402
from ..ui import theme  # noqa: E402
from ..ui.editor import install_css as install_editor_css  # noqa: E402
from ..ui.overlay import Overlay  # noqa: E402
from .editing import EditSession  # noqa: E402


class Daemon(Adw.Application):
    def __init__(self, service: bool = False):
        # GTK hands the program name to Wayland as the surface's app id, and
        # GNOME matches that against the desktop entry to find an icon. Left
        # alone it would be "__main__.py", and the wheel would show up in the
        # dash and the switcher as an unknown application.
        GLib.set_prgname(APP_ID)
        GLib.set_application_name("qam")
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.FLAGS_NONE)
        # Started by systemd at login the daemon has to come up invisibly: it is
        # a hotkey listener, not a window. GApplication.run() activates the
        # application when it is given no arguments, so a service start has to
        # swallow that first activation - later ones are real user requests.
        self._swallow_activation = service
        self.platform = detect()
        self.store: config_module.ConfigStore | None = None
        self.window: Overlay | None = None
        self.editing = EditSession(self)
        self._accent = theme.DEFAULT_ACCENT

        show = Gio.SimpleAction.new("show", None)
        show.connect("activate", lambda *_: self.show_wheel())
        self.add_action(show)

        toggle = Gio.SimpleAction.new("toggle", None)
        toggle.connect("activate", lambda *_: self.toggle_wheel())
        self.add_action(toggle)

        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self.quit())
        self.add_action(quit_action)

    # ------------------------------------------------------------------ config
    @property
    def config(self) -> Config:
        return self.store.config if self.store else Config()

    @property
    def editor_open(self) -> bool:
        return self.editing.open

    @property
    def accent(self):
        return self._accent

    def _resolve_accent(self):
        override = self.config.settings.accent
        if override:
            try:
                self._accent = theme.rgba(override)
                return
            except ValueError:
                pass
        # Follow the user's GNOME accent colour so qam looks native by default.
        try:
            style = Adw.StyleManager.get_default()
            colour = style.get_accent_color_rgba()
            self._accent = (colour.red, colour.green, colour.blue, 1.0)
        except (AttributeError, TypeError):
            self._accent = theme.DEFAULT_ACCENT

    def _on_config_changed(self, _config):
        self._resolve_accent()
        if self.window:
            self.window.refresh()

    def _sync_theme(self, style, *_args):
        """Keep both GTK widgets and our custom snapshot drawing in sync."""
        theme.set_dark(style.get_dark())
        if self.window:
            self.window.refresh()

    # ----------------------------------------------------------------- startup
    def do_startup(self):
        Adw.Application.do_startup(self)
        self.hold()                       # stay resident with no window on screen
        install_editor_css()
        try:
            config_module.ensure_exists()
            self.store = config_module.ConfigStore()
        except (ConfigError, OSError) as exc:
            self.platform.notify("qam could not start", str(exc))
            raise SystemExit(1) from exc
        self.store.watch(self._on_config_changed)
        self._resolve_accent()
        style = Adw.StyleManager.get_default()
        style.set_color_scheme(Adw.ColorScheme.DEFAULT)
        self._sync_theme(style)
        style.connect("notify::dark", self._sync_theme)

    def do_activate(self):
        # Plain activation (no action) also opens the wheel, so `qam` on its own
        # works even before the keybinding is installed - every activation except
        # the one that starting the service produces.
        if self._swallow_activation:
            self._swallow_activation = False
            return
        self.show_wheel()

    # ------------------------------------------------------------------- wheel
    def show_wheel(self, wheel_id: str | None = None):
        if self.window is None:
            self.window = Overlay(self, self)
        self.window.open_wheel(wheel_id)

    def toggle_wheel(self):
        """What the hotkey calls: open the wheel, or close it if it is up."""
        if self.window and self.window.is_open:
            self.close_wheel()
        else:
            self.show_wheel()

    def close_wheel(self):
        # Drop the editor first: it is a real widget over the overlay and would
        # otherwise linger on a surface that is fading out.
        self.editing.close()
        if self.window:
            self.window.close_wheel()

    def release_window(self, window: Overlay) -> None:
        """Discard a closed overlay and its screen-sized render buffers."""
        if self.window is not window:
            return
        self.editing.close()
        self.window = None
        window.destroy()

    # ----------------------------------------------------- overlay callbacks
    def activate(self, item: Item):
        outcome = actions.execute(item, self.platform)
        if outcome.switch_to:
            self.window.switch_to(outcome.switch_to)
            return
        if outcome.error:
            self.window.show_toast(outcome.message, error=True)
            self.window.show_flash(outcome.message, outcome.detail, error=True)
            self.platform.notify(outcome.message, outcome.detail)
            return
        # Confirm the pick in the wheel, briefly, then get out of the way: the
        # point of the wheel is to hand you back to whatever you were doing.
        self.window.show_toast(outcome.toast or outcome.message)
        self.window.show_flash(outcome.message, outcome.detail)
        GLib.timeout_add(int(theme.TOAST_MS), self._close_after_action)
        if self.config.settings.notify and item.type == "snippet":
            self.platform.notify(f"{outcome.message}: {item.label}", outcome.detail)

    def _close_after_action(self):
        self.close_wheel()
        return GLib.SOURCE_REMOVE

    def edit_item(self, wheel_index: int, item_index: int | None):
        self.editing.edit(wheel_index, item_index)

    def delete_item(self, wheel_index: int, item_index: int):
        self.editing.delete(wheel_index, item_index)
