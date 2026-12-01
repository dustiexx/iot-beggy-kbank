"""Pan/tilt drivers. They all share `Head`: move_to(pan, tilt) with clamping, home()."""
from __future__ import annotations

import json
import math
import subprocess
import sys
import threading
import time
from pathlib import Path

from head.config import HeadConfig


class Head:
    def __init__(self, cfg: HeadConfig):
        self.cfg = cfg
        self.pan = cfg.home_pan
        self.tilt = cfg.home_tilt

    def clamp(self, pan: float, tilt: float) -> tuple[float, float]:
        c = self.cfg
        return min(max(pan, c.pan_min), c.pan_max), min(max(tilt, c.tilt_min), c.tilt_max)

    def move_to(self, pan: float, tilt: float) -> tuple[float, float]:
        self.pan, self.tilt = self.clamp(pan, tilt)
        self._write(self.pan, self.tilt)
        return self.pan, self.tilt

    def home(self):
        return self.move_to(self.cfg.home_pan, self.cfg.home_tilt)

    @property
    def at_limit(self) -> bool:
        c = self.cfg
        return self.pan in (c.pan_min, c.pan_max) or self.tilt in (c.tilt_min, c.tilt_max)

    def _write(self, pan: float, tilt: float) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass


class FakeHead(Head):
    """No hardware: just logs the angles (stderr)."""

    def _write(self, pan, tilt):
        print(f"[fake head] pan={pan:.1f} tilt={tilt:.1f}", file=sys.stderr)


class GpioHead(Head):
    """Servos wired straight to the Pi's GPIO pins (signal), powered from a separate 5 V supply."""

    def __init__(self, cfg: HeadConfig):
        super().__init__(cfg)
        from gpiozero import AngularServo
        kw = dict(min_angle=0, max_angle=180,
                  min_pulse_width=cfg.min_pulse_ms / 1000, max_pulse_width=cfg.max_pulse_ms / 1000)
        self.pan_servo = AngularServo(cfg.pan_pin, **kw)
        self.tilt_servo = AngularServo(cfg.tilt_pin, **kw)

    def _write(self, pan, tilt):
        self.pan_servo.angle = pan
        self.tilt_servo.angle = tilt

    def close(self):
        self.pan_servo.detach()
        self.tilt_servo.detach()


class HwPwmHead(Head):
    """Servos on the Pi 5's hardware PWM (RP1 PWM0) through /sys/class/pwm: steady pulses, no jitter.

    Needs in /boot/firmware/config.txt:  dtoverlay=pwm-2chan,pin=12,func=4,pin2=13,func2=4
    Moves are slewed (cfg.slew_deg_s) so the servos never jump, which keeps the current spikes small.
    With cfg.pan_continuous (a 360 deg servo on pan) pan moves are timed spins from an estimated angle.
    """
    PERIOD_NS = 20_000_000                      # 50 Hz
    CHANNEL = {12: 0, 13: 1, 18: 2, 19: 3}      # GPIO -> RP1 PWM0 channel
    FRAME_S = 0.02                              # one position update per 50 Hz PWM frame

    def __init__(self, cfg: HeadConfig, sysfs: str = "/sys/class/pwm"):
        self._last: dict[int, float] = {}      # last angle sent per pin (kept after release: the gears hold it)
        self._on: set[int] = set()             # pins currently pulsing
        self._lock = threading.RLock()
        self._release_timer: threading.Timer | None = None
        self._reassert = False                 # home(): send the pulse even if the saved angle already matches
        self.chip = self._find_chip(Path(sysfs))
        self.pins = {"pan": cfg.pan_pin, "tilt": cfg.tilt_pin}
        for pin in self.pins.values():
            if pin not in self.CHANNEL:
                raise ValueError(f"GPIO{pin} has no hardware PWM (use 12, 13, 18 or 19)")
            self._setup(pin)
        super().__init__(cfg)
        if cfg.pan_continuous:                  # position is an estimate, kept across processes
            self.pan = self._load_pan_estimate()
        else:                                   # last angles from the previous run: first move slews too
            for axis, angle in self._load_angles().items():
                self._last[self.pins[axis]] = angle
                setattr(self, axis, angle)      # where it really is, so "go home" isn't skipped as "already there"

    @staticmethod
    def _find_chip(root: Path) -> Path:
        for chip in sorted(root.glob("pwmchip*")):
            if "1f00098000.pwm" in str((chip / "device").resolve()):   # RP1 PWM0 (pwmchip1 is the fan)
                return chip
        raise RuntimeError("RP1 PWM0 not found - add dtoverlay=pwm-2chan,pin=12,func=4,pin2=13,func2=4 "
                           "to /boot/firmware/config.txt and reboot")

    def _ch(self, pin: int) -> Path:
        return self.chip / f"pwm{self.CHANNEL[pin]}"

    def _put(self, path: Path, value) -> None:
        for _ in range(50):                    # udev gives the gpio group access a moment after export
            try:
                path.write_text(str(value))
                return
            except PermissionError:
                time.sleep(0.02)
        path.write_text(str(value))

    def _setup(self, pin: int) -> None:
        if not self._ch(pin).exists():
            self._put(self.chip / "export", self.CHANNEL[pin])
        subprocess.run(["pinctrl", "set", str(pin), "a0"], check=False,   # in case gpiozero took the pin over
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self._put(self._ch(pin) / "period", self.PERIOD_NS)

    def pulse_ns(self, angle: float) -> int:
        c = self.cfg
        ms = c.min_pulse_ms + (c.max_pulse_ms - c.min_pulse_ms) * min(max(angle, 0.0), 180.0) / 180.0
        return round(ms * 1_000_000)

    def _set(self, pin: int, angle: float) -> None:
        with self._lock:
            self._put(self._ch(pin) / "duty_cycle", self.pulse_ns(angle))
            if pin not in self._on:
                self._put(self._ch(pin) / "enable", 1)
                self._on.add(pin)
            self._last[pin] = angle

    def _slew(self, pin: int, target: float) -> None:
        cur = self._last.get(pin)
        if cur is None:                         # first move: position unknown, go straight there
            self._set(pin, target)
            return
        if abs(target - cur) < 1e-6:            # already there: no pulses (re-enabling makes a resting servo twitch)
            if self._reassert and pin not in self._on:
                self._set(pin, target)          # ...unless asked: a limp head may have been pushed off (hand, cable)
            return
        # One update per PWM frame (20 ms = when the servo reads a new pulse), position from an eased curve:
        # slow start, top speed slew_deg_s in the middle, slow stop. Fixed-size steps with eased gaps made the
        # start/stop visibly step ("tick... tick"); per-frame updates are how smooth slow servo motion is done.
        # Cosine profile: position(t) = (1 - cos(pi t / T)) / 2, so T = distance * pi / (2 * top speed).
        total = abs(target - cur) * math.pi / (2 * self.cfg.slew_deg_s)
        n = max(1, math.ceil(total / self.FRAME_S))
        dt = total / n
        start = time.monotonic()
        for i in range(1, n + 1):
            frac = (1 - math.cos(math.pi * i / n)) / 2
            self._set(pin, cur + (target - cur) * frac)
            time.sleep(max(0.0, start + i * dt - time.monotonic()))   # absolute schedule: no drift

    def _slew_axis(self, axis: str, target: float) -> None:
        """Slew one servo; pan always finishes moving up (anti-backlash, see HeadConfig.pan_backlash_deg)."""
        pin = self.pins[axis]
        cur = self._last.get(pin)
        b = self.cfg.pan_backlash_deg if axis == "pan" else 0.0
        if b > 0 and cur is not None and target < cur - 1e-6:
            self._slew(pin, max(self.cfg.pan_min, target - b))   # never past the calibrated limit
        self._slew(pin, target)

    def _schedule_release(self) -> None:
        """Stop the pulses shortly after a move: a held SG90 keeps correcting itself (jitter, buzz)."""
        if self.cfg.release_after_s <= 0:
            return
        with self._lock:
            if self._release_timer:
                self._release_timer.cancel()
            self._release_timer = threading.Timer(self.cfg.release_after_s, self.release)
            self._release_timer.daemon = True
            self._release_timer.start()

    def _load_angles(self) -> dict[str, float]:
        try:
            d = json.loads(Path(self.cfg.pan_state_path).read_text())
            return {k: float(d[k]) for k in ("pan", "tilt") if k in d}
        except (OSError, ValueError, TypeError):
            return {}

    def _save_angles(self) -> None:
        if self.cfg.pan_continuous:
            return                              # the file holds the pan estimate then
        names = {pin: axis for axis, pin in self.pins.items()}
        try:
            Path(self.cfg.pan_state_path).write_text(
                json.dumps({names[p]: round(a, 2) for p, a in self._last.items() if p in names}))
        except OSError:
            pass

    # --- 360 deg continuous-rotation pan: the pulse sets speed, so moves are timed spins ---
    def _load_pan_estimate(self) -> float:
        try:
            return float(json.loads(Path(self.cfg.pan_state_path).read_text())["pan"])
        except (OSError, ValueError, KeyError):
            return self.cfg.home_pan

    def _save_pan_estimate(self, pan: float) -> None:
        try:
            Path(self.cfg.pan_state_path).write_text(json.dumps({"pan": round(pan, 2)}))
        except OSError:
            pass

    def spin(self, direction: int, seconds: float) -> None:
        """Turn the continuous pan servo for `seconds` (+1 = toward higher pan angles), then stop."""
        c = self.cfg
        if direction == 0 or seconds <= 0:
            return
        pin = self.pins["pan"]
        ms = c.pan_stop_ms + direction * c.pan_spin_ms   # pan_invert is handled by the tracker
        self._put(self._ch(pin) / "duty_cycle", round(ms * 1_000_000))
        self._put(self._ch(pin) / "enable", 1)
        try:
            time.sleep(seconds)
        finally:
            self._put(self._ch(pin) / "enable", 0)   # no pulses = the continuous servo stops

    def _pan_timed(self, old: float, target: float) -> None:
        c = self.cfg
        delta = target - old
        if abs(delta) < c.pan_min_move_deg:
            return
        rate = c.pan_deg_s_pos if delta > 0 else c.pan_deg_s_neg
        self.spin(1 if delta > 0 else -1, abs(delta) / rate)
        self._save_pan_estimate(target)

    def home(self):
        """Always drive the servos to home: after release they are limp, and a head pushed by a hand or the
        camera cable still has the old saved angle, so "already there" skipped the move (2026-12-01)."""
        self._reassert = True
        try:
            return super().home()
        finally:
            self._reassert = False

    def move_to(self, pan: float, tilt: float) -> tuple[float, float]:
        if not self.cfg.pan_continuous:
            return super().move_to(pan, tilt)
        old = self.pan
        self.pan, self.tilt = self.clamp(pan, tilt)
        self._pan_timed(old, self.pan)          # one servo at a time: smaller current peaks
        self._slew(self.pins["tilt"], self.tilt)
        return self.pan, self.tilt

    def set_pan_estimate(self, pan: float) -> None:
        """Tell the driver where pan really is (e.g. after lining the head up by eye)."""
        self.pan = pan
        self._save_pan_estimate(pan)

    def _write(self, pan, tilt):
        with self._lock:
            if self._release_timer:
                self._release_timer.cancel()
        self._slew_axis("pan", pan)             # one servo at a time: smaller current peaks
        self._slew_axis("tilt", tilt)
        self._schedule_release()

    def move_one(self, axis: str, angle: float) -> float:
        """Move only one servo (pan or tilt); the other is not touched / not powered up."""
        c = self.cfg
        lo, hi = (c.pan_min, c.pan_max) if axis == "pan" else (c.tilt_min, c.tilt_max)
        angle = min(max(angle, lo), hi)
        if axis == "pan" and c.pan_continuous:
            self._pan_timed(self.pan, angle)
        else:
            with self._lock:
                if self._release_timer:
                    self._release_timer.cancel()
            self._slew_axis(axis, angle)
            self._schedule_release()
        setattr(self, axis, angle)
        return angle

    def release(self) -> None:
        """Stop the pulses: the servos go limp and quiet (no holding current)."""
        with self._lock:
            for pin in list(self._on):
                self._put(self._ch(pin) / "enable", 0)
            self._on.clear()
            self._save_angles()

    def close(self):
        self.release()


class Pca9685Head(Head):
    """Servos on a PCA9685 board (I2C address 0x40). Needs: pip install adafruit-circuitpython-servokit"""

    def __init__(self, cfg: HeadConfig):
        super().__init__(cfg)
        from adafruit_servokit import ServoKit
        self.kit = ServoKit(channels=16)
        for ch in (cfg.pan_channel, cfg.tilt_channel):
            self.kit.servo[ch].set_pulse_width_range(int(cfg.min_pulse_ms * 1000), int(cfg.max_pulse_ms * 1000))

    def _write(self, pan, tilt):
        self.kit.servo[self.cfg.pan_channel].angle = pan
        self.kit.servo[self.cfg.tilt_channel].angle = tilt


def make_head(cfg: HeadConfig, home: bool = True) -> Head:
    from head.sim import SimHead
    drivers = {"fake": FakeHead, "gpio": GpioHead, "hwpwm": HwPwmHead, "pca9685": Pca9685Head, "sim": SimHead}
    if cfg.driver not in drivers:
        raise ValueError(f"unknown head driver {cfg.driver!r} (choose from {', '.join(drivers)})")
    head = drivers[cfg.driver](cfg)
    if home:
        head.home()
    return head
