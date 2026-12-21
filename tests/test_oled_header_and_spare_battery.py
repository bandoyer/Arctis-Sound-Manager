# Copyright (C) 2026 loteran
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for OLED header auto-sizing (no overlap) and spare/dock battery display."""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from arctis_sound_manager.oled_manager import OledManager
from arctis_sound_manager.oled_renderer import OledRenderer
from arctis_sound_manager.settings import GeneralSettings
from tests.test_oled_battery_states import _Core, _render_params


def _lit_x_range(image, x0: int, y0: int, x1: int, y1: int) -> tuple[int, int] | None:
    """Return (min_x, max_x) of lit pixels inside the box, or None if empty."""
    box = image.crop((x0, y0, x1, y1)).getbbox()
    if box is None:
        return None
    return x0 + box[0], x0 + box[2] - 1


# ── Header auto-sizing (time vs battery / Offline) ──────────────────────────

@pytest.mark.parametrize("time_str,connected,battery_percent,font_sizes", [
    ("11:35 AM", False, 0, None),
    ("12:59 PM", True, 100, None),
    ("11:35 AM", True, 80, None),
    ("9:05 AM", False, 0, None),
    ("12:59 PM", False, 0, {"time": 30, "battery": 30}),
    ("12:59 PM", True, 100, {"time": 28, "battery": 24}),
    ("23:59", False, 0, {"time": 30, "battery": 26}),
    ("23:59", True, 100, None),
])
def test_header_time_and_battery_never_overlap(time_str, connected, battery_percent, font_sizes):
    """Rendered pixels of the clock on the left and Offline/battery on the right
    must never collide, with a clear blank gap between them."""
    r = OledRenderer()
    common = dict(
        battery_percent=battery_percent,
        charging=False,
        connected=connected,
        time_str=time_str,
        active_profile="Default",
        show_profile=False,
        show_eq=False,
        show_mic_status=False,
        show_sonar_mode=False,
        font_sizes=font_sizes,
    )

    # Render both together so auto-sizing chooses the effective header fonts,
    # then verify the exact same effective sizes drawn separately do not overlap.
    img, header_h = r.render_status_image(show_time=True, show_battery=True, **common)
    assert header_h > 0

    fs = font_sizes or {}
    eff_time, eff_bat, _, _, _, _ = r._header_layout(
        show_time=True,
        show_battery=True,
        connected=connected,
        time_str=time_str,
        battery_percent=battery_percent,
        sz_time=max(7, min(30, fs.get("time", 20))),
        sz_battery=max(7, min(30, fs.get("battery", 16))),
    )

    time_only, time_header_h = r.render_status_image(
        show_time=True, show_battery=False,
        **{**common, "font_sizes": {"time": eff_time}},
    )
    bat_only, bat_header_h = r.render_status_image(
        show_time=False, show_battery=True,
        **{**common, "font_sizes": {"battery": eff_bat}},
    )

    # Exclude each image's own horizontal separator line at header_h - 3.
    time_span = _lit_x_range(time_only, 0, 0, r.WIDTH, time_header_h - 4)
    bat_span = _lit_x_range(bat_only, 0, 0, r.WIDTH, bat_header_h - 4)
    assert time_span is not None
    assert bat_span is not None
    assert time_span[1] + 2 < bat_span[0], (
        f"Overlap or no gap for {time_str!r} (connected={connected}, bat={battery_percent}): "
        f"time ends at x={time_span[1]}, battery starts at x={bat_span[0]}"
    )
    assert bat_span[1] < r.WIDTH


def test_default_24h_header_keeps_configured_font_sizes():
    """24-hour clock at default 20/16 already fits and must not be shrunk."""
    r = OledRenderer()
    eff_time, eff_bat, _, _, _, _ = r._header_layout(
        show_time=True,
        show_battery=True,
        connected=True,
        time_str="23:59",
        battery_percent=100,
        sz_time=20,
        sz_battery=16,
    )
    assert (eff_time, eff_bat) == (20, 16)


def test_header_height_fits_battery_icon_when_fonts_are_small():
    """With tiny fonts and a 14px battery icon, the separator must sit below the icon."""
    r = OledRenderer()
    img, header_h = r.render_status_image(
        battery_percent=80,
        charging=False,
        connected=True,
        time_str="12:00",
        active_profile="P",
        show_profile=False,
        show_eq=False,
        font_sizes={"time": 8, "battery": 8},
    )
    # Separator line is at y = header_h - 3; row_h must be at least 14 for the battery icon.
    assert header_h >= 1 + 14 + 2 + 3
    sep_y = header_h - 3
    assert all(img.getpixel((x, sep_y)) == 1 for x in range(r.WIDTH))


# ── Spare / charging-slot battery rendering ─────────────────────────────────

def test_spare_battery_row_renders_when_present():
    r = OledRenderer()
    common = dict(
        battery_percent=0, charging=False, connected=False, time_str="11:35 AM",
        active_profile="P", show_profile=False, show_eq=False,
        display_order=["spare_battery"], font_sizes={"spare_battery": 8},
    )
    with_spare, header_h = r.render_status_image(
        show_spare_battery=True, spare_battery_percent=80, **common,
    )
    without_spare, _ = r.render_status_image(
        show_spare_battery=True, spare_battery_percent=0, **common,
    )
    disabled, _ = r.render_status_image(
        show_spare_battery=False, spare_battery_percent=80, **common,
    )

    assert with_spare.crop((0, header_h, r.WIDTH, with_spare.height)).getbbox() is not None
    assert without_spare.crop((0, header_h, r.WIDTH, without_spare.height)).getbbox() is None
    assert disabled.crop((0, header_h, r.WIDTH, disabled.height)).getbbox() is None


def test_spare_battery_presence_only_renders_without_percentage():
    """Arctis Pro Wireless reports presence (battery_in_base) without a percentage."""
    r = OledRenderer()
    img, header_h = r.render_status_image(
        battery_percent=50, charging=False, connected=True, time_str="12:00",
        active_profile="P", show_profile=False, show_eq=False,
        show_spare_battery=True, spare_battery_percent=None, spare_battery_present=True,
        display_order=["spare_battery"], font_sizes={"spare_battery": 8},
    )
    assert img.crop((0, header_h, r.WIDTH, img.height)).getbbox() is not None


# ── OledManager status forwarding ───────────────────────────────────────────

@pytest.fixture
def _no_oled_hw(monkeypatch):
    monkeypatch.setattr(OledManager, "set_brightness", lambda *a, **k: None)


def test_oled_manager_forwards_charge_slot_battery_percentage(monkeypatch, _no_oled_hw):
    params = _render_params(monkeypatch, {
        "headset_power_status": "offline",
        "headset_battery_charge": 0,
        "charge_slot_battery_charge": 80,
    })
    assert params["show_spare_battery"] is True
    assert params["spare_battery_percent"] == 80
    assert params["spare_battery_present"] is False


def test_oled_manager_forwards_presence_only_charge_slot(monkeypatch, _no_oled_hw):
    params = _render_params(monkeypatch, {
        "headset_power_status": "online",
        "headset_battery_charge": 60,
        "charge_slot_battery": "battery_in_base",
    })
    assert params["spare_battery_percent"] is None
    assert params["spare_battery_present"] is True


# ── Settings migration ──────────────────────────────────────────────────────

def test_saved_display_order_gains_spare_battery():
    gs = GeneralSettings(oled_display_order=["sonar_mode", "profile", "eq", "eq_chat", "weather"])
    assert gs.oled_show_spare_battery is True
    assert gs.oled_font_spare_battery == 8
    assert "spare_battery" in gs.oled_display_order
    assert gs.oled_display_order[:5] == ["sonar_mode", "profile", "eq", "eq_chat", "weather"]


# ── DAC page row visibility ─────────────────────────────────────────────────

def test_dac_page_spare_battery_row_tracks_device_capability():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from arctis_sound_manager.gui.dac_page import DacPage

    class _Row:
        def __init__(self) -> None:
            self.calls: list[bool] = []

        def setVisible(self, value: bool) -> None:  # noqa: N802
            self.calls.append(bool(value))

    bat_row = _Row()
    spare_row = _Row()
    stub = SimpleNamespace(
        _display_rows={"oled_show_battery": bat_row},
        _orderable_rows={"spare_battery": spare_row},
    )

    DacPage.update_status(stub, {})
    assert spare_row.calls == []

    DacPage.update_status(stub, {
        "headset": {"headset_battery_charge": {"value": 80, "type": "percentage"}},
        "gamedac": {"charge_slot_battery_charge": {"value": 60, "type": "percentage"}},
    })
    assert spare_row.calls == [True]

    DacPage.update_status(stub, {
        "gamedac": {"charge_slot_battery": {"value": "battery_in_base", "type": "label"}},
    })
    assert spare_row.calls == [True, True]

    DacPage.update_status(stub, {
        "headset": {"mic_status": {"value": "unmuted", "type": "label"}},
    })
    assert spare_row.calls == [True, True, False]
