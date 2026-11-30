"""
node-26#11 — which dongle each secondary decoder may use.

Run from secondary-sdr-container/:  PYTHONPATH=app python -m pytest -q tests
"""
from unittest.mock import patch

import pytest

from internal import decoder_control as dc

# radio-box's real pair: op25's dongle and the one with the 1090 antenna.
DEVS = [
    {"index": 0, "serial": "69420", "name": "RTL", "duplicate_serial": False},
    {"index": 1, "serial": "00000001", "name": "RTL", "duplicate_serial": False},
]


def test_unpinned_mode_never_gets_op25s_dongle():
    assert dc._candidates("adsb", {}, ["00000001"], DEVS) == [0]


def test_pinned_mode_gets_exactly_its_dongle():
    assert dc._candidates("ais", {"ais": "69420"}, ["00000001"], DEVS) == [0]


def test_unpinned_mode_skips_a_dongle_pinned_to_another_service():
    assert dc._candidates("ais", {"adsb": "69420"}, ["00000001"], DEVS) == []


def test_missing_or_ambiguous_pin_gets_nothing():
    assert dc._candidates("adsb", {"adsb": "nope"}, [], DEVS) == []
    dup = [dict(d, serial="00000001") for d in DEVS]
    assert dc._candidates("adsb", {"adsb": "00000001"}, [], dup) == []


class FakeDecoders:
    """Stands in for real processes: one decoder per free index."""

    def __init__(self):
        self.live = {}

    def start(self, mode, candidates=None):
        free = [i for i in candidates if i not in self.live.values()]
        if not free:
            return False
        self.live[mode] = free[0]
        return True

    def stop(self, mode):
        self.live.pop(mode, None)


@pytest.fixture
def fake():
    f = FakeDecoders()
    with patch.object(dc, "devices", return_value=DEVS), \
         patch.object(dc, "_start_one", side_effect=f.start), \
         patch.object(dc, "_stop_one", side_effect=f.stop), \
         patch.object(dc, "running", side_effect=lambda: [m for m in dc.MODES if m in f.live]), \
         patch.dict(dc._indices, clear=True):
        dc._indices.update(f.live)
        yield f


def _apply(fake, priority, pins=None):
    dc.apply(priority, pins, ["00000001"])
    dc._indices.clear()
    dc._indices.update(fake.live)
    return fake.live


def test_one_spare_goes_to_the_top_pick(fake):
    assert _apply(fake, ["ais", "adsb"]) == {"ais": 0}


def test_reordering_hands_the_spare_to_the_new_top_pick(fake):
    _apply(fake, ["adsb", "ais"])
    assert _apply(fake, ["ais", "adsb"]) == {"ais": 0}


def test_pinned_lower_priority_still_runs_when_top_pick_has_no_dongle(fake):
    # AIS ranked first but its only candidate is ADS-B's pinned antenna dongle.
    assert _apply(fake, ["ais", "adsb"], {"adsb": "69420"}) == {"adsb": 0}


# ---------------------------------------------------------------------------
# Serial anchoring — duplicate 00000001 dongles get unique EEPROM serials
# ---------------------------------------------------------------------------

DUP = [
    {"index": 0, "serial": "00000001", "name": "RTL", "duplicate_serial": True},
    {"index": 1, "serial": "00000001", "name": "RTL", "duplicate_serial": True},
]


class FakeEeprom:
    """rtl_eeprom stand-in: `busy` indices can't be opened (OP25 holds them)."""

    def __init__(self, busy=(), sticks=True):
        self.busy, self.sticks, self.writes = set(busy), sticks, []

    def __call__(self, index, new_serial=None):
        if index in self.busy:
            return None
        if new_serial:
            self.writes.append((index, new_serial))
            return new_serial if self.sticks else "00000001"
        return "00000001"


@pytest.fixture
def eeprom():
    dc._anchor_tried.clear()
    with patch.object(dc, "running", return_value=[]), \
         patch.object(dc, "_reenumerate"), \
         patch.object(dc.time, "sleep"):
        yield


def _anchor(fake_eeprom, devs, pins=None, reserved=None):
    with patch.object(dc, "_eeprom", side_effect=fake_eeprom):
        return dc.anchor_serials(pins or {}, reserved or [], devs=devs)


def test_free_duplicate_gets_an_anchored_serial_and_op25s_is_left(eeprom):
    e = FakeEeprom(busy={0})                  # OP25 holds index 0
    written = _anchor(e, DUP, reserved=["00000001"])
    assert [i for i, _ in e.writes] == [1]
    assert len(written) == 1 and dc._ANCHOR_RE.match(written[0])


def test_anchored_serials_are_never_rewritten(eeprom):
    e = FakeEeprom()
    _anchor(e, [{"index": 0, "serial": "DRB3F9A1C"}, {"index": 1, "serial": "DRB000001"}])
    assert e.writes == []


def test_pinned_and_unique_op25_serials_are_protected(eeprom):
    e = FakeEeprom()
    devs = [{"index": 0, "serial": "69420"}, {"index": 1, "serial": "12345"}]
    _anchor(e, devs, pins={"adsb": "69420"}, reserved=["12345"])
    assert e.writes == []


def test_a_dongle_a_decoder_holds_is_skipped(eeprom):
    e = FakeEeprom()
    with patch.object(dc, "running", return_value=["adsb"]), patch.dict(dc._indices, {"adsb": 1}, clear=True):
        _anchor(e, DUP)
    assert [i for i, _ in e.writes] == [0]


def test_two_free_duplicates_get_different_serials(eeprom):
    written = _anchor(FakeEeprom(), DUP)
    assert len(written) == 2 and written[0] != written[1]


def test_a_dongle_that_wont_take_the_write_is_not_retried(eeprom):
    e = FakeEeprom(sticks=False)
    assert _anchor(e, DUP[:1]) == []
    _anchor(e, DUP[:1])
    assert len(e.writes) == 1


def _r(rc, out):
    return type("R", (), {"returncode": rc, "stdout": out, "stderr": ""})()


DUMP = "Current configuration:\n__\nSerial number:\t\t{}\nIR endpoint enabled:\tyes\nRemote wakeup enabled:\tno\n__\n"


def test_eeprom_read_succeeds_on_a_dump_even_with_exit_code_1():
    # node-26#53: what Toughny's rtl_eeprom really does on a successful read.
    with patch.object(dc.subprocess, "run", return_value=_r(1, DUMP.format("00000001"))):
        assert dc._eeprom(1) == "00000001"


def test_eeprom_write_is_confirmed_by_a_separate_read_back():
    seq = [_r(1, DUMP.format("00000001") + "New configuration:\nSerial number:\t\tDRB3F9A1C\n"
              "Configuration successfully written.\n"), _r(1, DUMP.format("DRB3F9A1C"))]
    with patch.object(dc.subprocess, "run", side_effect=seq) as run:
        assert dc._eeprom(1, "DRB3F9A1C") == "DRB3F9A1C"
    assert run.call_args_list[0].args[0] == ["rtl_eeprom", "-d", "1", "-s", "DRB3F9A1C"]
    assert run.call_args_list[1].args[0] == ["rtl_eeprom", "-d", "1"]


def test_eeprom_write_that_did_not_stick_reads_back_the_old_serial():
    seq = [_r(0, DUMP.format("00000001")), _r(1, DUMP.format("00000001"))]
    with patch.object(dc.subprocess, "run", side_effect=seq):
        assert dc._eeprom(1, "DRB3F9A1C") == "00000001"


def test_eeprom_returns_none_when_the_dongle_is_busy():
    busy = type("R", (), {"returncode": 1, "stdout": "", "stderr": "usb_claim_interface error -6"})()
    with patch.object(dc.subprocess, "run", return_value=busy):
        assert dc._eeprom(0) is None


def test_shared_reserved_serial_does_not_exclude_every_dongle():
    # node-26#53 (Toughny): OP25's serial 00000001 is on both dongles.
    from internal import decoder_control as dc
    devs = [{"index": 0, "serial": "00000001"}, {"index": 1, "serial": "00000001"}]
    assert dc._candidates("adsb", {}, ["00000001"], devs) == [0, 1]
    uniq = [{"index": 0, "serial": "00000001"}, {"index": 1, "serial": "DRB123ABC"}]
    assert dc._candidates("adsb", {}, ["00000001"], uniq) == [1]
