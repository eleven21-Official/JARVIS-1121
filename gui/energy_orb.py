"""Optional Energy Orb HUD. Original pre-rendered artwork; existing audio level only."""
from __future__ import annotations
import math
from pathlib import Path
from PyQt6.QtCore import QRectF
from PyQt6.QtGui import QPainter, QPixmap


class EnergyOrb:
    SIZE = 224
    COUNT = 48
    COLUMNS = 8

    def __init__(self):
        assets = Path(__file__).resolve().parent / "assets"
        self._sheet = QPixmap(str(assets / "energy_orb_frames.png"))
        self._muted = QPixmap(str(assets / "energy_orb_muted.png"))
        if (self._sheet.isNull() or self._muted.isNull()
                or (self._sheet.width(), self._sheet.height()) != (1792, 1344)
                or (self._muted.width(), self._muted.height()) != (224, 224)):
            raise ValueError("Energy Orb artwork missing or invalid")
        self.phase = 0.0
        self.clock = 0.0
        self.amp = 0.0

    def step(self, dt, amp, *, muted, speaking):
        dt = min(0.1, max(0.0, float(dt)))
        level = min(1.0, max(0.0, float(amp))) if (not muted or speaking) else 0.0
        self.amp += (level - self.amp) * (1.0 - math.exp(-dt * 15.0))
        self.clock = (self.clock + dt) % (2.0 * math.pi * 100.0)
        # Integrate phase: no jump when a voice starts or stops.
        speed = (0.0 if muted else 0.30 + 0.28 * self.amp
                 + (0.13 if speaking else 0.0))
        self.phase = (self.phase + dt * speed) % 1.0

    def paint(self, p, cx, cy, diameter, *, muted, speaking):
        level = self.amp if (not muted or speaking) else 0.0
        # Smooth scale pulses plus tiny horizontal/vertical motion at the audio level.
        # No audio device, timer, or work on the audio thread is created here.
        wobble = math.sin(self.clock * 17.0) if speaking else math.sin(self.clock * 23.0)
        scale = 1.0 + level * (0.10 + 0.045 * wobble)
        if not muted:
            scale += 0.012 * math.sin(self.clock * 2.0)
        dx = diameter * level * 0.013 * wobble
        dy = diameter * level * 0.009 * math.sin(self.clock * 19.0)
        d = diameter * scale
        target = QRectF(cx + dx - d / 2, cy + dy - d / 2, d, d)
        p.save()
        try:
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            if muted:
                p.drawPixmap(target, self._muted, QRectF(0, 0, self.SIZE, self.SIZE))
                return
            idx = int(self.phase * self.COUNT) % self.COUNT
            # Source rectangles avoid per-frame image allocations/copies.
            src = QRectF((idx % self.COLUMNS) * self.SIZE,
                         (idx // self.COLUMNS) * self.SIZE, self.SIZE, self.SIZE)
            p.drawPixmap(target, self._sheet, src)
        finally:
            p.restore()
