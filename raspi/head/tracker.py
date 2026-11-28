"""Turn the head so the person is in the middle of the camera frame."""
from __future__ import annotations

import time
from dataclasses import dataclass

from head.config import HeadConfig

# MediaPipe Pose landmark indices
NOSE, L_SHOULDER, R_SHOULDER = 0, 11, 12


def target_point(landmarks, min_visibility: float = 0.5) -> tuple[float, float] | None:
    """Point to center on, in normalized frame coords (0..1): between the nose and the
    middle of the shoulders, so head and shoulders both stay in view.
    Falls back to whatever of those is visible; None if nothing is."""
    if landmarks is None:
        return None

    def vis(i):
        lm = landmarks[i]
        return lm if getattr(lm, "visibility", 1.0) >= min_visibility else None

    nose = vis(NOSE)
    ls, rs = vis(L_SHOULDER), vis(R_SHOULDER)
    pts = []
    if nose:
        pts.append((nose.x, nose.y))
    if ls and rs:
        pts.append(((ls.x + rs.x) / 2, (ls.y + rs.y) / 2))
    if not pts:
        return None
    return sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)


def correction(point: tuple[float, float], cfg: HeadConfig) -> tuple[float, float, float, float]:
    """(err_x, err_y, d_pan, d_tilt) for one step. err is the offset from the target as a
    fraction of the frame (+x = person is right of center, +y = person is below target)."""
    err_x = point[0] - 0.5
    err_y = point[1] - cfg.target_y

    def step(err, fov, invert):
        d = err * fov * cfg.gain
        d = max(-cfg.max_step_deg, min(cfg.max_step_deg, d))
        return -d if invert else d

    # person on the right -> turn right -> lower pan angle; person low -> tilt down -> higher tilt angle
    d_pan = -step(err_x, cfg.hfov_deg, cfg.pan_invert) if abs(err_x) > cfg.deadband else 0.0
    d_tilt = step(err_y, cfg.vfov_deg, cfg.tilt_invert) if cfg.center_tilt and abs(err_y) > cfg.deadband else 0.0
    return err_x, err_y, d_pan, d_tilt


def follow_pan(point: tuple[float, float], cfg: HeadConfig) -> float:
    """Pan step (deg) to keep the person roughly centered while posture is checked. Pan only: tilt changes
    the camera angle and with it the posture measurements, so it stays at the calibrated angle."""
    err_x = point[0] - 0.5
    if abs(err_x) <= cfg.follow_deadband:
        return 0.0
    d = max(-cfg.follow_max_step_deg, min(cfg.follow_max_step_deg, err_x * cfg.hfov_deg * cfg.follow_gain))
    return d if cfg.pan_invert else -d   # same direction as correction(): person on the right -> lower pan


class Follower:
    """Decides when to pan while checking posture, without hunting back and forth: the person's x is smoothed,
    has to be off center on the same side for a few frames, and frames from just after a move are ignored."""

    def __init__(self, cfg: HeadConfig):
        self.cfg = cfg
        self.x = None          # smoothed x of the person (0..1)
        self.side = 0          # -1 left / +1 right of the deadband, 0 inside
        self.count = 0         # frames in a row on that side
        self.quiet_until = 0.0

    def moved(self, now: float) -> None:
        self.x, self.side, self.count = None, 0, 0
        self.quiet_until = now + max(self.cfg.follow_settle_s, self.cfg.follow_every_s)

    def update(self, point, now: float) -> float:
        """Feed one frame (target_point or None); returns the pan step to take now (0 = stay)."""
        c = self.cfg
        if now < self.quiet_until:
            return 0.0
        if point is None:
            self.x, self.side, self.count = None, 0, 0
            return 0.0
        self.x = point[0] if self.x is None else self.x + c.follow_smooth * (point[0] - self.x)
        d = follow_pan((self.x, point[1]), c)
        side = (d > 0) - (d < 0)
        self.count = self.count + 1 if side and side == self.side else (1 if side else 0)
        self.side = side
        if side and self.count >= c.follow_confirm_frames:
            return d
        return 0.0


@dataclass
class CenterResult:
    status: str          # centered | no_person | timeout | at_limit
    pan: float
    tilt: float
    steps: int
    seconds: float

    def to_dict(self):
        return {"status": self.status, "pan": round(self.pan, 1), "tilt": round(self.tilt, 1),
                "steps": self.steps, "seconds": round(self.seconds, 2)}


def center_on_person(get_landmarks, head, cfg: HeadConfig, on_step=None) -> CenterResult:
    """Closed loop: look, move a bit toward the person, wait to settle, repeat.

    get_landmarks() -> landmarks of the person in the *current* view, or None.
    on_step(info_dict) is called after every step (for logging / preview).
    After a move the first frames are thrown away (they can be from while the head moved) and the target is
    averaged over a few frames, so landmark jitter doesn't make the head hunt back and forth."""
    t0 = time.monotonic()
    last_seen = t0
    good = steps = 0
    pts: list[tuple[float, float]] = []
    flush = 0
    while True:
        now = time.monotonic()
        if now - t0 > cfg.timeout_s:
            status = "timeout"
            break
        pt = target_point(get_landmarks())
        if flush > 0:
            flush -= 1
            continue
        if pt is None:
            pts.clear()
            if now - last_seen > cfg.lost_after_s:
                status = "no_person"
                break
            continue
        last_seen = now
        pts.append(pt)
        if len(pts) < max(1, cfg.average_frames):
            continue
        avg = (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
        pts.clear()
        err_x, err_y, d_pan, d_tilt = correction(avg, cfg)
        if d_pan == 0.0 and d_tilt == 0.0:
            good += 1
            if on_step:
                on_step({"err_x": err_x, "err_y": err_y, "pan": head.pan, "tilt": head.tilt, "moved": False})
            if good >= cfg.centered_frames:
                status = "centered"
                break
            continue
        good = 0
        before = (head.pan, head.tilt)
        head.move_to(head.pan + d_pan, head.tilt + d_tilt)
        steps += 1
        if on_step:
            on_step({"err_x": err_x, "err_y": err_y, "pan": head.pan, "tilt": head.tilt, "moved": True})
        if (head.pan, head.tilt) == before and head.at_limit:
            status = "at_limit"   # wants to go further but can't
            break
        time.sleep(cfg.settle_s)
        flush = cfg.flush_frames
    return CenterResult(status, head.pan, head.tilt, steps, time.monotonic() - t0)
