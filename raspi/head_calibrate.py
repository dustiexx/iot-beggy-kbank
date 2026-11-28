"""Type-a-number calibration for the pan/tilt head (two 180 deg servos, hwpwm). On the Pi terminal:

    cd ~/iot-beggy-kbank/raspi && .venv/bin/python head_calibrate.py

Stops Beggy while it runs (so they don't fight over the servos) and starts it again on exit.
Every move ramps smoothly (eased, one update per 20 ms PWM frame) from where the servo is to the number you typed.

Commands (then Enter):
    t 100               tilt to 100 deg
    p 80                pan to 80 deg
    tmin / tmid / tmax  lock the current tilt as lowest / straight ahead (posture view) / highest
    pmin / pmid / pmax  lock the current pan as one end / straight ahead / other end
    show                print the angles and what is locked
    off                 release both servos (go limp; the next move starts from the last angle)
    q                   quit: saves head_calibration.json and prints the head/config.py values
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from head.config import HeadConfig
from head.servo import HwPwmHead

OUT = Path(__file__).resolve().parent / "head_calibration.json"
LOW, HIGH = 10, 170        # never the very ends: at 0 / 180 a servo can push into its end stop and buzz
STEP_S = 0.05              # pause per 1 degree step (= 20 deg/s)
START = 90                 # both servos start at the middle

LOCKS = {"tmin": ("tilt", "tilt_min"), "tmid": ("tilt", "home_tilt"), "tmax": ("tilt", "tilt_max"),
         "pmin": ("pan", "pan_min"), "pmid": ("pan", "home_pan"), "pmax": ("pan", "pan_max")}


def main() -> int:
    cfg = HeadConfig()
    if cfg.pan_continuous:
        print("note: head/config.py says pan is a 360 deg servo (pan_continuous = True); "
              "this script drives it as a 180 deg one")
    subprocess.run(["sudo", "systemctl", "stop", "beggy"], check=False)
    head = HwPwmHead(cfg)
    angle = {"pan": START, "tilt": START}
    locked: dict[str, int] = {}

    def go(axis: str, target: int) -> None:
        """Move one servo 1 degree at a time to `target`."""
        target = min(max(target, LOW), HIGH)
        cur = angle[axis]
        step = 1 if target > cur else -1
        for a in range(cur + step, target + step, step) if target != cur else [cur]:
            head._set(head.pins[axis], float(a))
            angle[axis] = a
            time.sleep(STEP_S)
        print(f"  {axis} = {angle[axis]}  (pulse {head.pulse_ns(angle[axis]) / 1e6:.2f} ms)")

    def show() -> None:
        print(f"  pan = {angle['pan']}   tilt = {angle['tilt']}   locked: {locked or '-'}")

    print(__doc__[__doc__.index("Commands"):])
    for axis in ("pan", "tilt"):                     # first move: position unknown, set it straight away
        head._set(head.pins[axis], float(START))
        time.sleep(0.5)
    show()
    try:
        while True:
            try:
                parts = input("> ").strip().lower().split()
            except EOFError:
                break
            if not parts:
                continue
            cmd = parts[0]
            if cmd in ("t", "p") and len(parts) == 2 and parts[1].lstrip("-").isdigit():
                go("tilt" if cmd == "t" else "pan", int(parts[1]))
            elif cmd in LOCKS:
                axis, key = LOCKS[cmd]
                locked[key] = angle[axis]
                print(f"  locked {key} = {angle[axis]}")
            elif cmd == "show":
                show()
            elif cmd == "off":
                head.release()
                print("  released (limp)")
            elif cmd == "q":
                break
            else:
                print("  ? try: t 100 / p 80 / tmin tmid tmax / pmin pmid pmax / show / off / q")
    except KeyboardInterrupt:
        pass
    finally:
        head.close()
        res = dict(locked)
        for a, b in (("tilt_min", "tilt_max"), ("pan_min", "pan_max")):   # min must be the smaller number
            if a in res and b in res and res[a] > res[b]:
                res[a], res[b] = res[b], res[a]
                res[a.split("_")[0] + "_min_was_bigger"] = True   # info only: lowest/one end had the bigger angle
        OUT.write_text(json.dumps(res, indent=1))
        print(f"\nsaved {OUT.name}")
        for key, value in res.items():
            print(f"    {key} = {value}")
        subprocess.run(["sudo", "systemctl", "start", "beggy"], check=False)
        print("beggy started again")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
