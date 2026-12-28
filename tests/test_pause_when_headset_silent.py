# SPDX-License-Identifier: GPL-3.0-or-later
"""
A headset that stops answering is not written to over and over. Each
unanswered write holds a kernel lock for 5 s that opening any /dev/hidraw*
needs, which made every Proton game take over a minute longer to start.
"""

from __future__ import annotations

import errno
import logging
import os
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import usb.core

from arctis_sound_manager import hidraw_transport
from arctis_sound_manager.config import CommandTransport, DeviceConfiguration
from arctis_sound_manager.core import CoreEngine
from arctis_sound_manager.hidraw_transport import DeviceNotAnswering, HidrawTransport


class Headset:
    """The kernel's side: which writes reach it, and whether it answers."""

    def __init__(self, monkeypatch):
        self.now = 1000.0
        self.silent = True
        self.error = errno.ETIMEDOUT
        self.tries = 0
        self.recovered = 0
        monkeypatch.setattr(hidraw_transport.os, "open", lambda path, flags: 99)
        monkeypatch.setattr(hidraw_transport.os, "close", lambda fd: None)
        monkeypatch.setattr(hidraw_transport.os, "write", self._write)
        monkeypatch.setattr(hidraw_transport.fcntl, "ioctl", lambda fd, nr, buf, *a: self._write(fd, buf))
        monkeypatch.setattr(hidraw_transport.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(HidrawTransport, "_read_numbered", staticmethod(lambda node: True))
        self.engine = CoreEngine.__new__(CoreEngine)
        self.engine._schedule_settings_replay = self._recovered
        self.connect(address=12)

    def _recovered(self):
        self.recovered += 1

    def connect(self, address: int) -> None:
        guard = self.engine._silence_guard_for(MagicMock(bus=10, address=address))
        self.transport = HidrawTransport({4: Path("/dev/hidraw3")}, guard=guard)

    def _write(self, fd, data):
        self.tries += 1
        if self.silent:
            self.now += 5
            raise OSError(self.error, os.strerror(self.error))
        return len(data)

    def write(self, **kwargs):
        try:
            self.transport.write_output(4, [0x06, 0xB0], **kwargs)
            return "answered"
        except DeviceNotAnswering:
            return "held back"
        except usb.core.USBError as e:
            return e.errno


@pytest.fixture
def headset(monkeypatch):
    return Headset(monkeypatch)


def test_writing_pauses_after_three_unanswered_in_a_row(headset):
    assert [headset.write() for _ in range(5)] == [errno.ETIMEDOUT] * 3 + ["held back"] * 2
    assert headset.tries == 3


def test_a_single_try_after_the_pause_and_longer_pauses_each_time(headset):
    for _ in range(3):
        headset.write()
    pauses = []
    for _ in range(6):
        start = headset.now
        while headset.write() == "held back":
            headset.now += 1
        pauses.append(headset.now - 5 - start)
        assert headset.write() == "held back"
    assert pauses == [30, 60, 120, 240, 300, 300]


def test_in_an_hour_of_polling_it_blocks_for_a_minute_or_so(headset):
    end = headset.now + 3600
    while headset.now < end:
        headset.write()
        headset.now += 2
    assert headset.tries * 5 <= 90      # was half of the hour


def test_an_answer_ends_the_pause_and_reports_it_once(headset):
    for _ in range(3):
        headset.write()
    headset.silent = False
    assert headset.write() == "held back"
    headset.now += 30
    assert [headset.write() for _ in range(3)] == ["answered"] * 3
    assert headset.recovered == 1


def test_now_and_then_a_timeout_does_not_pause(headset):
    for _ in range(5):
        headset.silent = True
        assert [headset.write(), headset.write()] == [errno.ETIMEDOUT] * 2
        headset.silent = False
        assert headset.write() == "answered"
    assert headset.recovered == 0


def test_other_errors_do_not_count_as_silence(headset):
    headset.error = errno.EBUSY
    assert [headset.write() for _ in range(10)] == [errno.EBUSY] * 10


def test_a_replugged_headset_starts_afresh(headset):
    for _ in range(3):
        headset.write()
    headset.connect(address=13)
    assert [headset.write() for _ in range(4)] == [errno.ETIMEDOUT] * 3 + ["held back"]


def test_reconnecting_to_a_stuck_headset_costs_one_try_only(headset):
    for _ in range(3):
        headset.write()
    headset.connect(address=12)
    assert [headset.write() for _ in range(5)] == [errno.ETIMEDOUT] + ["held back"] * 4


def test_a_reset_that_helped_is_noticed_at_once(headset):
    for _ in range(3):
        headset.write()
    headset.connect(address=12)
    headset.silent = False
    assert headset.write() == "answered"
    assert headset.recovered == 1


def test_a_screen_that_never_acknowledges_does_not_pause_anything(headset):
    assert [headset.write(answer_expected=False) for _ in range(10)] == [errno.ETIMEDOUT] * 10
    headset.silent = False
    assert headset.write() == "answered"


def test_the_screen_is_held_back_too_while_commands_go_unanswered(headset):
    for _ in range(3):
        headset.write()
    assert headset.write(answer_expected=False) == "held back"
    with pytest.raises(usb.core.USBError) as first:     # its own first try
        headset.transport.send_feature(4, [0x06], answer_expected=False)
    assert not isinstance(first.value, DeviceNotAnswering)
    with pytest.raises(DeviceNotAnswering):
        headset.transport.send_feature(4, [0x06], answer_expected=False)
    with pytest.raises(DeviceNotAnswering):
        headset.transport.get_feature(4, 0x06, 64)


def test_screen_updates_that_get_through_do_not_end_the_pause(headset):
    """A Nova Pro Wireless playing sound: no output report gets through,
    every feature report does."""
    results = []
    for _ in range(10):
        results.append(headset.write())
        headset.silent = False
        headset.transport.send_feature(4, [0x06, 0x93], answer_expected=False)
        headset.silent = True
    assert results == [errno.ETIMEDOUT] * 3 + ["held back"] * 7
    assert headset.recovered == 0


def test_only_one_thread_gets_to_try_after_the_pause(headset):
    for _ in range(3):
        headset.write()
    headset.now += 30
    guard, passed = headset.transport._guard, []

    def one():
        try:
            guard.before("output")
            passed.append(1)
        except DeviceNotAnswering:
            pass
    threads = [threading.Thread(target=one) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(passed) == 1


def test_commands_held_back_fail_without_a_log_line_each(headset, caplog):
    engine = CoreEngine.__new__(CoreEngine)
    engine.logger = logging.getLogger("test-engine")
    engine.device_config = MagicMock(
        command_transport=CommandTransport.CTRL_OUTPUT, time_between_commands_ms=0,
        status=None, command_padding=MagicMock(length=4, filler=0x00))
    engine.usb_device = MagicMock()
    engine._usb_write_lock = threading.Lock()
    engine._last_usb_write_monotonic = 0.0
    engine._command_interface_number = lambda: 4
    engine._hidraw = headset.transport
    with caplog.at_level(logging.INFO):
        assert [engine.send_command([0x06, 0xB0], 0) for _ in range(20)] == [False] * 20
        assert engine.send_feature_report([0x06], 8) is False
        assert engine.get_feature_report(0x06, 8) is None
    assert headset.tries == 4      # three commands, one feature report
    assert sum("Error sending command" in r.message for r in caplog.records) == 3
    assert sum("pausing" in r.message for r in caplog.records) == 1


def test_nova_pro_wireless_commands_go_out_as_feature_reports():
    """The base takes no output report while it plays sound."""
    from ruamel.yaml import YAML
    path = Path(hidraw_transport.__file__).parent / "devices" / "nova_pro_wireless.yaml"
    config = DeviceConfiguration(YAML(typ="safe").load(path))
    engine = CoreEngine.__new__(CoreEngine)
    engine.device_config, engine.usb_device = config, MagicMock()
    engine._usb_write_lock, engine._last_usb_write_monotonic = threading.Lock(), 0.0
    engine._untagged_requests_pending = []
    engine._command_interface_number = lambda: 4
    engine._hidraw = MagicMock(spec=HidrawTransport)
    endpoint = engine.get_command_endpoint_address()
    assert engine.send_command([0x06, 0xB0], endpoint) is True
    engine._hidraw.write_output.assert_not_called()
    engine._hidraw.send_feature.assert_called_once_with(4, [0x06, 0xB0] + [0] * 62)


@pytest.mark.parametrize("profile, sent_with, not_with", [
    ("nova_pro_wireless", "send_feature", "write_output"),
    ("arctis_nova_pro_wired", "write_output", "send_feature"),   # #76: rejects anything else
])
def test_screen_brightness_goes_out_the_way_the_commands_do(profile, sent_with, not_with):
    pytest.importorskip("PIL")
    from ruamel.yaml import YAML
    from arctis_sound_manager.oled_manager import OledManager
    path = Path(hidraw_transport.__file__).parent / "devices" / f"{profile}.yaml"
    core = MagicMock(device_config=DeviceConfiguration(YAML(typ="safe").load(path)),
                     _usb_write_lock=threading.Lock(), _hidraw=MagicMock(spec=HidrawTransport))
    OledManager(core).set_brightness(5)
    getattr(core._hidraw, sent_with).assert_called_once()
    getattr(core._hidraw, not_with).assert_not_called()
