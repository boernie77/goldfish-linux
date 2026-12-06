"""Bildbetrachter für Bilder-Bibliotheken (Server 1.6.12+).

Gegenstück zu `imageviewer.js` im Browser: ein Bild groß, ←/→ blättern,
Leertaste startet/stoppt die Diashow (5 s je Bild), Esc geht zurück.
Zoom: Strg+Mausrad, Pinch (Touchpad/Touchscreen), Doppelklick, +/−/0 und die
Zoom-Buttons; gezoomt verschiebt Ziehen das Bild. „1:1" = Originalgröße.

Bewusst eine Seite auf dem Adw.NavigationView und KEIN eigenes Fenster: ein
zweites Toplevel-Fenster ist in dieser App schon einmal zur Falle geworden
(Dialog unsichtbar dahinter, siehe AGENTS.md „nur EIN Wiedergabefenster").

Das Original wird im Hintergrund geladen und auf höchstens 2560 px Breite
dekodiert — Kamera-Fotos mit 6000 px kosten sonst unnötig Speicher.
"""

from __future__ import annotations

import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, Gdk, GLib, Gtk, Pango  # noqa: E402

from ..widgets.poster import _texture_from_bytes  # noqa: E402

_DECODE_WIDTH = 2560
_SLIDESHOW_MS = 5000
_MAX_ZOOM = 8.0
_DOUBLE_CLICK_MS = 250


class ImageViewerPage(Adw.NavigationPage):
    def __init__(self, ctx, nav_view: Adw.NavigationView, images: list[dict], index: int):
        toolbar_view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        toolbar_view.add_top_bar(header)
        super().__init__(title="Bild", tag=f"image-viewer-{id(self)}", child=toolbar_view)
        self.ctx = ctx
        self.nav_view = nav_view
        self.images = images
        self.index = max(0, min(index, len(images) - 1))
        self._gen = 0
        self._slideshow = 0
        self._zoom = 1.0
        self._texture: Gdk.Texture | None = None
        self._click_timer = 0

        self.prev_button = Gtk.Button(icon_name="go-previous-symbolic", tooltip_text="Vorheriges Bild (←)")
        self.prev_button.connect("clicked", lambda *_: self.step(-1))
        self.next_button = Gtk.Button(icon_name="go-next-symbolic", tooltip_text="Nächstes Bild (→)")
        self.next_button.connect("clicked", lambda *_: self.step(1))
        self.play_button = Gtk.Button(icon_name="media-playback-start-symbolic", tooltip_text="Diashow (Leertaste)")
        self.play_button.connect("clicked", lambda *_: self.toggle_slideshow())
        header.pack_start(self.prev_button)
        header.pack_start(self.next_button)
        header.pack_end(self.play_button)
        zoom_out = Gtk.Button(icon_name="zoom-out-symbolic", tooltip_text="Verkleinern (−)")
        zoom_out.connect("clicked", lambda *_: self._zoom_by(1 / 1.5))
        zoom_in = Gtk.Button(icon_name="zoom-in-symbolic", tooltip_text="Vergrößern (+)")
        zoom_in.connect("clicked", lambda *_: self._zoom_by(1.5))
        zoom_1 = Gtk.Button(label="1:1", tooltip_text="Originalgröße / einpassen (0)")
        zoom_1.connect("clicked", lambda *_: self._toggle_actual_size())
        header.pack_end(zoom_in)
        header.pack_end(zoom_out)
        header.pack_end(zoom_1)

        self.picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True, hexpand=True, vexpand=True)
        self.spinner = Gtk.Spinner(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER, width_request=48, height_request=48)
        # Scroller: bei Zoom 1 ohne Scrollleisten (Bild wird eingepasst), gezoomt scrollbar.
        self.scroller = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
        self.scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.NEVER)
        self.scroller.set_child(self.picture)
        overlay = Gtk.Overlay(child=self.scroller)
        overlay.add_overlay(self.spinner)
        self.caption = Gtk.Label(margin_top=6, margin_bottom=8, ellipsize=Pango.EllipsizeMode.MIDDLE)
        self.caption.add_css_class("dim-label")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(overlay)
        box.append(self.caption)
        toolbar_view.set_content(box)

        # Wischen/Klick: Klick auf die linke Bildhälfte = zurück, rechte = weiter.
        click = Gtk.GestureClick()
        click.connect("released", self._on_click)
        self.picture.add_controller(click)

        # Zoom: Pinch, Strg+Mausrad; Verschieben per Ziehen.
        pinch = Gtk.GestureZoom()
        pinch.connect("begin", self._on_pinch_begin)
        pinch.connect("scale-changed", self._on_pinch)
        self.scroller.add_controller(pinch)
        wheel = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL)
        wheel.connect("scroll", self._on_wheel)
        self.scroller.add_controller(wheel)
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        self.scroller.add_controller(drag)
        self._pinch_base = 1.0
        self._drag_start = (0.0, 0.0)

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)
        self.connect("hidden", lambda *_: (self._stop_slideshow(), self._cancel_click()))

        self._show()

    # -- Anzeige ---------------------------------------------------------

    def _show(self) -> None:
        if not self.images:
            return
        image = self.images[self.index]
        title = image.get("title") or (image.get("relPath") or "").rsplit("/", 1)[-1]
        self.set_title(f"{self.index + 1} / {len(self.images)}")
        self.caption.set_text(title)
        self.prev_button.set_sensitive(len(self.images) > 1)
        self.next_button.set_sensitive(len(self.images) > 1)
        self._reset_zoom()
        self._gen += 1
        gen = self._gen
        self.spinner.set_visible(True)
        self.spinner.start()
        image_id = image.get("id")

        def worker() -> None:
            data = self.ctx.client.fetch_bytes(f"/api/images/{image_id}/file", timeout=60)
            texture = _texture_from_bytes(data, _DECODE_WIDTH) if data else None
            GLib.idle_add(self._apply, gen, texture)

        threading.Thread(target=worker, daemon=True).start()

    def _apply(self, gen: int, texture: Gdk.Texture | None) -> bool:
        if gen != self._gen:
            return False  # inzwischen weitergeblättert
        self.spinner.stop()
        self.spinner.set_visible(False)
        self._texture = texture
        self.picture.set_paintable(texture)
        if texture is None:
            self.caption.set_text(self.caption.get_text() + " — konnte nicht geladen werden")
        return False

    def step(self, delta: int) -> None:
        if not self.images:
            return
        self.index = (self.index + delta) % len(self.images)
        self._show()

    # -- Diashow ---------------------------------------------------------

    def toggle_slideshow(self) -> None:
        if self._slideshow:
            self._stop_slideshow()
            return
        self._slideshow = GLib.timeout_add(_SLIDESHOW_MS, self._slideshow_tick)
        self.play_button.set_icon_name("media-playback-pause-symbolic")

    def _slideshow_tick(self) -> bool:
        self.step(1)
        return True

    def _stop_slideshow(self) -> None:
        if self._slideshow:
            GLib.source_remove(self._slideshow)
            self._slideshow = 0
        self.play_button.set_icon_name("media-playback-start-symbolic")

    # -- Eingaben --------------------------------------------------------

    def _on_click(self, _gesture, n: int, x: float, y: float) -> None:
        # Doppelklick/-tipp zoomt; ein einzelner Klick blättert erst nach kurzer
        # Wartezeit (sonst würde der erste Klick des Doppelklicks schon blättern).
        if self._click_timer:
            GLib.source_remove(self._click_timer)
            self._click_timer = 0
        if n >= 2:
            if self._zoom > 1.001:
                self._reset_zoom()
            else:
                self._set_zoom(2.5, anchor=(x, y))
            return
        if self._zoom > 1.001:
            return  # gezoomt: Klick/Ziehen verschiebt, blättert nicht
        width = self.picture.get_width() or 1
        delta = -1 if x < width / 2 else 1

        def fire() -> bool:
            self._click_timer = 0
            self.step(delta)
            return False

        self._click_timer = GLib.timeout_add(_DOUBLE_CLICK_MS, fire)

    # -- Zoom ------------------------------------------------------------

    def _cancel_click(self) -> None:
        if self._click_timer:
            GLib.source_remove(self._click_timer)
            self._click_timer = 0

    def _viewport(self) -> tuple[int, int]:
        return max(self.scroller.get_width(), 1), max(self.scroller.get_height(), 1)

    def _reset_zoom(self) -> None:
        self._zoom = 1.0
        self.picture.set_size_request(-1, -1)
        self.scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.NEVER)

    def _set_zoom(self, zoom: float, anchor: tuple[float, float] | None = None) -> None:
        """Zoom auf `zoom` (1 = einpassen). `anchor` = Punkt im Scroller, der stehen bleibt."""
        zoom = min(_MAX_ZOOM, max(1.0, zoom))
        if zoom <= 1.001:
            self._reset_zoom()
            return
        vw, vh = self._viewport()
        hadj, vadj = self.scroller.get_hadjustment(), self.scroller.get_vadjustment()
        ax, ay = anchor if anchor else (vw / 2, vh / 2)
        # Bruchteil des Bildes unter dem Anker VOR dem Zoomen (bei 1× ist alles sichtbar → 0-Offset).
        fx = (hadj.get_value() + ax) / max(hadj.get_upper(), 1.0) if self._zoom > 1.001 else ax / vw
        fy = (vadj.get_value() + ay) / max(vadj.get_upper(), 1.0) if self._zoom > 1.001 else ay / vh
        self._zoom = zoom
        self.scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.picture.set_size_request(int(vw * zoom), int(vh * zoom))

        def settle() -> bool:
            hadj.set_value(fx * hadj.get_upper() - ax)
            vadj.set_value(fy * vadj.get_upper() - ay)
            return False

        GLib.timeout_add(40, settle)  # nach dem Layout, damit upper schon stimmt

    def _zoom_by(self, factor: float, anchor: tuple[float, float] | None = None) -> None:
        self._set_zoom(self._zoom * factor, anchor)

    def _toggle_actual_size(self) -> None:
        if self._zoom > 1.001:
            self._reset_zoom()
            return
        tex = self._texture
        if tex is None:
            return
        vw, vh = self._viewport()
        fit = min(vw / max(tex.get_width(), 1), vh / max(tex.get_height(), 1))
        self._set_zoom(max(1.5, 1.0 / fit) if fit > 0 else 2.0)

    def _on_pinch_begin(self, _gesture, _seq) -> None:
        self._pinch_base = self._zoom

    def _on_pinch(self, gesture, scale: float) -> None:
        ok, cx, cy = gesture.get_bounding_box_center()
        self._set_zoom(self._pinch_base * scale, anchor=(cx, cy) if ok else None)

    def _on_wheel(self, ctrl, _dx: float, dy: float) -> bool:
        if not ctrl.get_current_event_state() & Gdk.ModifierType.CONTROL_MASK:
            return False
        self._zoom_by(1.2 if dy < 0 else 1 / 1.2)
        return True

    def _on_drag_begin(self, _gesture, _x: float, _y: float) -> None:
        self._drag_start = (self.scroller.get_hadjustment().get_value(), self.scroller.get_vadjustment().get_value())

    def _on_drag_update(self, _gesture, dx: float, dy: float) -> None:
        if self._zoom <= 1.001:
            return
        self.scroller.get_hadjustment().set_value(self._drag_start[0] - dx)
        self.scroller.get_vadjustment().set_value(self._drag_start[1] - dy)

    def _on_key(self, _ctrl, keyval: int, _code: int, _state) -> bool:
        if keyval in (Gdk.KEY_Left, Gdk.KEY_KP_Left):
            self.step(-1)
        elif keyval in (Gdk.KEY_Right, Gdk.KEY_KP_Right):
            self.step(1)
        elif keyval == Gdk.KEY_space:
            self.toggle_slideshow()
        elif keyval in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add):
            self._zoom_by(1.5)
        elif keyval in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
            self._zoom_by(1 / 1.5)
        elif keyval in (Gdk.KEY_0, Gdk.KEY_KP_0):
            self._reset_zoom()
        elif keyval == Gdk.KEY_Escape:
            self._stop_slideshow()
            self.nav_view.pop()
        else:
            return False
        return True
