# ShortCuts overlay for FreeCAD
# Copyright (C) 2016, 2017, 2018 triplus @ FreeCAD
#
#
# This library is free software; you can redistribute it and/or
# modify it under the terms of the GNU Lesser General Public
# License as published by the Free Software Foundation; either
# version 2.1 of the License, or (at your option) any later version.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public
# License along with this library; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA  02110-1301 USA

"""Global pop-up keyboard overlay.

While a modifier key (Ctrl / Shift / Alt) is held anywhere in FreeCAD, show the
ShortCuts keyboard as a floating, non-focusable overlay focused on that
modifier's layer, so the user can glance at what each key does without opening
the manager. Caps Lock shows the overview (direct, no-modifier shortcuts).

The overlay only appears after the key is held for a short delay, so the
modifiers pressed constantly during normal editing don't make it flash; pressing
any non-modifier key (i.e. actually firing a shortcut) dismisses it. The window
never takes focus or mouse input, so it never interferes with the shortcut being
pressed. It is toggled from the preferences dialog and remembered in FreeCAD's
parameters (off by default).

Each layer is drawn once into a cached pixmap, so showing the overlay is just a
pixmap swap - near instant. The cache is rebuilt (in the background) whenever the
active workbench changes, so the shown shortcuts always match it.
"""

from PySide import QtCore, QtGui, QtWidgets
import FreeCADGui as Gui
import FreeCAD as App

from freecad.ShortCuts import Keyboard_Layout as kb

_PARAM = "User parameter:BaseApp/ShortCuts/User"
_ENABLE_KEY = "OverlayEnabled"
_DELAY_KEY = "OverlayDelayMs"

# Physical modifier key -> focus family shown on the overlay.
_MOD_FAMILY = {
    QtCore.Qt.Key_Control: "ctrl",
    QtCore.Qt.Key_Shift: "shift",
    QtCore.Qt.Key_Alt: "alt",
    QtCore.Qt.Key_Meta: "meta",
}
# Keys that show the overview (no modifier focus = direct shortcuts filled in).
_OVERVIEW_KEYS = {QtCore.Qt.Key_CapsLock}

# The layers we cache, in warm-up order (overview first, then the modifiers).
_LAYERS = [None, "ctrl", "shift", "alt", "meta"]


class _OverlayWindow(QtWidgets.QWidget):
    """Frameless, non-activating, click-through window that shows a cached board.

    A single hidden KeyboardLayout renders each layer once into a pixmap; the
    visible window is just a QLabel showing the current layer's pixmap.
    """

    def __init__(self):
        super().__init__(None)
        self.setWindowFlags(
            QtCore.Qt.Tool
            | QtCore.Qt.FramelessWindowHint
            | QtCore.Qt.WindowStaysOnTopHint
            | QtCore.Qt.WindowDoesNotAcceptFocus
            | QtCore.Qt.WindowTransparentForInput)
        self.setAttribute(QtCore.Qt.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(QtCore.Qt.NoFocus)

        self._label = QtWidgets.QLabel(self)
        self._label.setAlignment(QtCore.Qt.AlignCenter)
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(14, 14, 14, 14)
        lay.addWidget(self._label)

        # Off-screen renderer (never shown); only its board is grabbed.
        self._renderer = kb.KeyboardLayout(compact=True)
        self._pix = {}          # family -> QPixmap
        self._cache_key = None  # workbench the cache belongs to
        self._sized = False

    # --- sizing / rendering ------------------------------------------------

    def _ensure_size(self):
        if self._sized:
            return
        screen = QtWidgets.QApplication.primaryScreen()
        avail = (screen.availableGeometry() if screen
                 else QtCore.QRect(0, 0, 1280, 800))
        # Fit the board to ~65% of the screen width, capped for large monitors.
        self._renderer.fit_to_width(min(int(avail.width() * 0.65), 1300))
        self._sized = True

    def _render_layer(self, family):
        self._ensure_size()
        self._renderer.active_prefix = None
        self._renderer.active_mods = set([family]) if family else set()
        self._renderer._rebuild()
        QtWidgets.QApplication.processEvents()
        board = self._renderer.board
        size = board.size()
        if size.width() <= 0 or size.height() <= 0:
            size = board.sizeHint()
            board.resize(size)
        pm = QtGui.QPixmap(size)
        pm.fill(QtCore.Qt.transparent)
        board.render(pm)
        return pm

    # --- cache -------------------------------------------------------------

    def set_entries(self, entries, dim_global, cache_key):
        """Feed new shortcut data and drop the cached layers."""
        self._renderer.set_shortcuts(entries, dim_global=dim_global)
        self._pix = {}
        self._cache_key = cache_key

    def has_entries(self, cache_key):
        return self._cache_key == cache_key

    def layer_pixmap(self, family):
        pm = self._pix.get(family)
        if pm is None:
            pm = self._render_layer(family)
            self._pix[family] = pm
        return pm

    def warm_step(self):
        """Render one not-yet-cached layer. Returns True if more remain."""
        for fam in _LAYERS:
            if fam not in self._pix:
                self._pix[fam] = self._render_layer(fam)
                break
        return any(fam not in self._pix for fam in _LAYERS)

    # --- display -----------------------------------------------------------

    def show_layer(self, family):
        pm = self.layer_pixmap(family)
        self._label.setPixmap(pm)
        self._label.resize(pm.size())
        self.adjustSize()
        self._place()
        if not self.isVisible():
            self.show()
        self.raise_()

    def _place(self):
        screen = QtWidgets.QApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        g = self.frameGeometry()
        x = avail.x() + (avail.width() - g.width()) // 2
        # Sit low on the screen so it doesn't cover the 3D view's focus point.
        y = avail.y() + int((avail.height() - g.height()) * 0.74)
        self.move(x, max(avail.y(), y))


class _Controller(QtCore.QObject):
    """Watches physical modifier keys and shows/hides the overlay window."""

    def __init__(self):
        super().__init__()
        self._win = None
        self._installed = False   # workbenchActivated hooked up
        self._filtering = False   # app-wide key event filter currently installed
        self._dirty = True        # cache needs a refresh for the active workbench

        self._timer = QtCore.QTimer(self)   # hold-delay before showing
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._fire)
        self._warm = QtCore.QTimer(self)    # background layer pre-render
        self._warm.setSingleShot(True)
        self._warm.timeout.connect(self._warm_step)

        self._pending = None      # (family_or_None, trigger_key) awaiting the delay
        self._active_key = None   # key whose hold is currently showing the overlay
        try:
            p = App.ParamGet(_PARAM)
            self._enabled = p.GetBool(_ENABLE_KEY, False)
            self._delay_ms = max(0, p.GetInt(_DELAY_KEY, 250))
        except Exception:
            self._enabled = False
            self._delay_ms = 250

    # --- enable state (cached so every key event stays cheap) --------------

    def is_enabled(self):
        return self._enabled

    def set_enabled(self, on):
        self._enabled = bool(on)
        try:
            App.ParamGet(_PARAM).SetBool(_ENABLE_KEY, self._enabled)
        except Exception:
            pass
        if self._enabled:
            # Watch keys and build/warm the cache now, so the first hold is fast.
            self._start_filtering()
            self._dirty = True
            QtCore.QTimer.singleShot(0, self._refresh_and_warm)
        else:
            # Stop seeing every key press once the overlay is off again.
            self._stop_filtering()
            self._cancel()
            self._hide()

    def delay_ms(self):
        return self._delay_ms

    def set_delay_ms(self, ms):
        self._delay_ms = max(0, int(ms))
        try:
            App.ParamGet(_PARAM).SetInt(_DELAY_KEY, self._delay_ms)
        except Exception:
            pass
        # A pending show keeps the old delay; cancel it so the new one applies.
        self._cancel()

    # --- lifecycle ---------------------------------------------------------

    def install(self):
        """Hook into workbench changes. The app-wide key event filter is not
        installed here: it goes in only while the overlay is enabled (see
        _start_filtering), so a disabled overlay costs nothing per key press."""
        if not self._installed:
            try:
                Gui.getMainWindow().workbenchActivated.connect(self._on_workbench)
            except Exception:
                pass
            self._installed = True
        if self._enabled:
            self._start_filtering()
            QtCore.QTimer.singleShot(0, self._refresh_and_warm)

    def _start_filtering(self):
        if self._filtering:
            return
        app = QtWidgets.QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
            self._filtering = True

    def _stop_filtering(self):
        if not self._filtering:
            return
        app = QtWidgets.QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        self._filtering = False

    def _window(self):
        if self._win is None:
            self._win = _OverlayWindow()
        return self._win

    def _on_workbench(self, *args):
        self._dirty = True
        if self._enabled:
            self._refresh_and_warm()

    # --- cache refresh -----------------------------------------------------

    def _refresh(self):
        try:
            from freecad.ShortCuts import ShortCuts_Gui
            entries, dim_global = ShortCuts_Gui.overlayEntries()
            workbench = Gui.activeWorkbench().__class__.__name__
        except Exception as exc:
            App.Console.PrintLog("ShortCuts overlay: %s\n" % exc)
            return False
        self._window().set_entries(entries, dim_global, workbench)
        self._dirty = False
        return True

    def _refresh_and_warm(self):
        if self._refresh():
            self._warm.start(0)

    def _warm_step(self):
        if not self._enabled or self._win is None:
            return
        if self._win.warm_step():
            self._warm.start(0)

    # --- key handling ------------------------------------------------------

    def eventFilter(self, obj, event):
        et = event.type()
        if et == QtCore.QEvent.KeyPress:
            self._on_press(event)
        elif et == QtCore.QEvent.KeyRelease:
            self._on_release(event)
        return False  # never consume: FreeCAD still receives every key

    def _typing(self):
        fw = QtWidgets.QApplication.focusWidget()
        return isinstance(fw, (QtWidgets.QLineEdit, QtWidgets.QTextEdit,
                               QtWidgets.QPlainTextEdit,
                               QtWidgets.QAbstractSpinBox))

    def _on_press(self, event):
        if event.isAutoRepeat() or not self._enabled:
            return
        if self._typing():
            return
        key = event.key()
        if key in _MOD_FAMILY:
            family = _MOD_FAMILY[key]
        elif key in _OVERVIEW_KEYS:
            family = None
        else:
            # A real (non-modifier) key: the user is firing a shortcut, not
            # dwelling on a modifier. Drop any pending show and hide.
            self._cancel()
            self._hide()
            return
        self._pending = (family, key)
        self._timer.start(self._delay_ms)

    def _on_release(self, event):
        if event.isAutoRepeat():
            return
        key = event.key()
        if self._pending is not None and self._pending[1] == key:
            self._cancel()
        if self._active_key is not None and key == self._active_key:
            self._hide()

    def _cancel(self):
        self._timer.stop()
        self._pending = None

    def _fire(self):
        if self._pending is None or not self._enabled:
            return
        family, key = self._pending
        self._pending = None
        if self._dirty and not self._refresh():
            return
        try:
            self._window().show_layer(family)
            self._active_key = key
        except Exception as exc:
            App.Console.PrintLog("ShortCuts overlay: %s\n" % exc)
            return
        self._warm.start(0)  # finish caching the other layers in the background

    def _hide(self):
        self._active_key = None
        if self._win is not None and self._win.isVisible():
            self._win.hide()


_controller = None


def controller():
    """The process-wide overlay controller (created on first use)."""
    global _controller
    if _controller is None:
        _controller = _Controller()
    return _controller


def install():
    """Install the modifier-key watcher. Cheap no-op while the overlay is off."""
    c = controller()
    c.install()
    return c
