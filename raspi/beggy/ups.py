"""Waveshare UPS HAT (E) over I2C (address 0x2D). Register map: docs.waveshare.com/UPS-HAT-E-Tutorials-Register"""
from __future__ import annotations

ADDR = 0x2D
ACTIVITY = ["standby", "trickle", "constant_current", "constant_voltage", "pending", "full", "timeout", "invalid"]


def _u16(b, i):
    return int.from_bytes(b[i:i + 2], "little")


def _s16(b, i):
    return int.from_bytes(b[i:i + 2], "little", signed=True)


def parse(status: int, vbus: bytes, batt: bytes, cells: bytes) -> dict:
    """Turn raw register bytes into a reading (pure function, unit-tested)."""
    current = _s16(batt, 2)
    cell_mv = [_u16(cells, i) for i in (0, 2, 4, 6)]
    return {
        "percent": _u16(batt, 4),
        "voltage_v": round(_u16(batt, 0) / 1000, 3),
        "current_ma": current,                          # + charging, - discharging
        "remaining_mah": _u16(batt, 6),
        "minutes_to_empty": _u16(batt, 8) if current < 0 else None,
        "minutes_to_full": _u16(batt, 10) if current >= 0 else None,
        "cell_v": [round(c / 1000, 3) for c in cell_mv],
        "min_cell_v": round(min(cell_mv) / 1000, 3),
        "charging": bool(status & 0x80),
        "fast_charge": bool(status & 0x40),
        "plugged_in": bool(status & 0x20),
        "charger": ACTIVITY[status & 0x07],
        "input_v": round(_u16(vbus, 0) / 1000, 2),
        "input_w": round(_u16(vbus, 4) / 1000, 2),
    }


class Ups:
    def __init__(self, bus: int = 1):
        from smbus2 import SMBus
        self.bus = SMBus(bus)

    def _rd(self, reg, n):
        return bytes(self.bus.read_i2c_block_data(ADDR, reg, n))

    def read(self) -> dict:
        return parse(self._rd(0x02, 1)[0], self._rd(0x10, 6), self._rd(0x20, 12), self._rd(0x30, 8))


# Resting Li-ion (18650/21700) cell voltage -> charge %, typical curve. Under load the voltage sags, so this
# reads low while discharging: that is on purpose (the warning should come early, not late).
CELL_CURVE = [(3.27, 0), (3.61, 5), (3.69, 10), (3.71, 15), (3.73, 20), (3.75, 25), (3.77, 30), (3.79, 35),
              (3.80, 40), (3.82, 45), (3.84, 50), (3.85, 55), (3.87, 60), (3.91, 65), (3.95, 70), (3.98, 75),
              (4.02, 80), (4.08, 85), (4.11, 90), (4.15, 95), (4.20, 100)]


def cell_percent(v: float) -> int:
    """Charge % of one cell from its voltage (linear between the points of CELL_CURVE)."""
    if v <= CELL_CURVE[0][0]:
        return 0
    for (v0, p0), (v1, p1) in zip(CELL_CURVE, CELL_CURVE[1:]):
        if v <= v1:
            return round(p0 + (p1 - p0) * (v - v0) / (v1 - v0))
    return 100


def effective(r: dict) -> dict:
    """The HAT's percent is a pack-wide fuel-gauge estimate, but the pack shuts off when its WEAKEST cell is
    empty (2026-11-28: gauge said 58 %, cell 1 was ~0.2 V below the others, the Pi lost power). While
    discharging, percent = min(gauge, weakest cell's %). While charging the cell voltages read high, so the
    gauge is kept. Adds gauge_percent / cell_percent so the dashboard can show both."""
    out = {**r, "gauge_percent": r["percent"], "cell_percent": cell_percent(r["min_cell_v"])}
    if r["current_ma"] < 0 and not r["plugged_in"]:
        out["percent"] = min(r["percent"], out["cell_percent"])
    return out
