"""Pan/tilt head settings. Angles are servo degrees (0..180); 90 is straight ahead."""
from dataclasses import dataclass
from pathlib import Path


@dataclass
class HeadConfig:
    # --- hardware ---
    driver: str = "hwpwm"            # hwpwm (Pi 5 hardware PWM, no jitter) | gpio (gpiozero, jitters) | pca9685 | fake | sim
    pan_pin: int = 12                # GPIO (BCM) for the gpio driver; Pi 5 hardware-PWM capable pins: 12, 13, 18, 19
    tilt_pin: int = 13               # wiring: pan = header pin 32 (GPIO12), tilt = pin 33 (GPIO13)
    pan_channel: int = 0             # PCA9685 channels for the pca9685 driver
    tilt_channel: int = 1
    min_pulse_ms: float = 0.5        # check your servo's datasheet (SG90/MG90S: ~0.5-2.4 ms)
    max_pulse_ms: float = 2.4
    slew_deg_s: float = 30.0         # hwpwm: TOP servo speed; moves ease in/out, updated every 20 ms frame (avg ~19 deg/s)
    release_after_s: float = 0.0     # hwpwm: stop the pulses this long after a move; 0 = hold. 2026-12-01: hold - the
                                     # assembled head is heavy and limp servos let it sag/turn off home (was 0.5 s:
                                     # holding had made the bare SG90 jitter)
    pan_backlash_deg: float = 6.0    # pan gear/horn play: the same angle pointed ~5 deg apart depending on the direction it
                                     # came from, so pan always finishes moving UP: going down, it overshoots by this and
                                     # comes back (CNC-style anti-backlash). 0 = off
    # pan is a 360 deg continuous-rotation SG90: the pulse sets speed/direction, not angle.
    # Moves = spin for |delta| / deg_s seconds, then stop the pulses. Calibrate with head_main.py spin.
    pan_continuous: bool = False     # 2026-11-28: pan is now a 180 deg servo too (True = 360 deg continuous SG90)
    pan_stop_ms: float = 1.45        # pulse where it (almost) stands still
    pan_spin_ms: float = 0.10        # spin pulse = stop +/- this (small = slow and more repeatable)
    pan_deg_s_pos: float = 60.0      # measured 2026-11-26: half a turn in 3 s at 1.55 ms
    pan_deg_s_neg: float = 120.0     # measured: a full turn in 3 s at 1.35 ms (real stop point is ~1.48 ms)
    pan_min_move_deg: float = 2.0    # smaller moves are skipped (too short to time)
    pan_state_path: str = str(Path(__file__).resolve().parent.parent / "head_state.json")  # estimated pan angle (shared)

    # --- limits & home (home = where posture calibration is done) ---
    pan_min: float = 50.0            # calibrated 2026-11-28 with head_calibrate.py
    pan_max: float = 160.0
    tilt_min: float = 60.0
    tilt_max: float = 110.0          # higher tilt angle = looking down (lowest = 110, highest = 60)
    home_pan: float = 98.0           # 2026-11-28: straight ahead at 98 when arriving from below (see pan_backlash_deg)
    home_tilt: float = 80.0
    pan_invert: bool = True          # 2026-11-28: the 180 deg pan servo turned away from the person
    tilt_invert: bool = False

    # --- camera field of view (Camera Module 3 standard lens: 66 x 41 deg) ---
    hfov_deg: float = 50.0           # EFFECTIVE pan degrees per frame width, measured 2026-11-28 after the horn was
                                     # tightened (20 deg = 106-142 px of 320); ~= 66 deg lens x 4:3 crop of the 16:9 sensor
    vfov_deg: float = 41.0

    # --- centering loop ---
    gain: float = 0.8                # fraction of the measured error corrected per step (0..1)
    max_step_deg: float = 25.0       # biggest single move (eased, so a big move is still smooth)
    deadband: float = 0.08           # |error| below this (fraction of frame) counts as centered (0.06 hunted)
    target_y: float = 0.45           # where the face/shoulder point should sit vertically (0 top, 1 bottom)
    settle_s: float = 0.25           # wait after each move so the frame isn't blurred
    flush_frames: int = 2            # frames thrown away after a move (may be from while the head moved)
    average_frames: int = 3          # target point = average of this many frames (landmarks jitter)
    center_tilt: bool = True         # centering also tilts (user: follow when standing). Only real seated/standing people
                                     # with shoulders are followed, so it no longer tilts up to a too-close face
    center_min_shoulder_frac: float = 0.25   # follow only people whose shoulders span >= this much of the frame (the user
                                     # at the desk is ~0.45+); 2026-11-29 it centered on a reflection in a glass door
    centered_frames: int = 2         # consecutive centered checks (each = average_frames frames) needed to finish
    timeout_s: float = 8.0
    lost_after_s: float = 2.0        # give up if nobody is visible this long

    # --- follow (while checking posture: pan only, small slow steps) ---
    follow_deadband: float = 0.15    # only turn when the person is this far off center (fraction of frame)
    follow_gain: float = 0.5
    follow_max_step_deg: float = 5.0
    follow_every_s: float = 0.8      # at most one step this often
    follow_settle_s: float = 0.5     # after a step, ignore frames this long (taken while the head was moving)
    follow_smooth: float = 0.3       # EMA weight of a new frame for the person's x (landmarks jitter per frame)
    follow_confirm_frames: int = 4   # off center on the same side this many frames in a row (~0.5 s) before turning
