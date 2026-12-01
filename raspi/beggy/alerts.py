"""Spoken alerts (+ an MQTT event on the existing topics, so the dashboard / AWS can show them too).

  bad posture     posture has been "bad" (classifier already waited posture_bad_after_s): Beggy says what to fix,
                  then again every posture_alert_repeat_s while it stays bad.
                  -> beggy/pi/posture  {"type": "posture_alert", "issues": [...], "text": "..."}
  calendar soon   a timed event starts within calendar_alert_min minutes: said once per event (and again if
                  the event is moved to a new time).
                  -> beggy/pi/calendar {"type": "calendar_alert", "id", "title", "start", "minutes", "text"}

Alerts never cut into a conversation: while Beggy is answering, they wait for the next check.
"""
from __future__ import annotations

import datetime as dt
import logging
import threading
import time

log = logging.getLogger("alerts")

POSTURE_SAY = {   # first matching issue (in this order) decides the sentence
    "slouch": "นั่งหลังค่อมอยู่นะคะ ลองนั่งหลังตรงหน่อยค่ะ",
    "head_down": "ก้มหน้านานแล้วนะคะ เงยหน้าขึ้นหน่อยค่ะ",
    "too_close": "นั่งใกล้จอไปหน่อยค่ะ ถอยออกมานิดนึงนะคะ",
    "uneven_shoulders": "นั่งเอียงอยู่นะคะ ลองนั่งให้ไหล่ตรงค่ะ",
}
POSTURE_DEFAULT = "ท่านั่งยังไม่ค่อยดีนะคะ ลองนั่งหลังตรงหน่อยค่ะ"
FRESH_S = 20   # a posture status older than this is stale (vision stopped): never alert from it


def posture_text(issues) -> str:
    for issue in POSTURE_SAY:
        if issue in (issues or []):
            return POSTURE_SAY[issue]
    return POSTURE_DEFAULT


def calendar_text(title: str, minutes: int) -> str:
    what = f"นัด {title}" if title and title != "(no title)" else "นัด"
    return f"อีก {minutes} นาทีจะถึง{what}แล้วค่ะ" if minutes > 1 else f"{what}กำลังจะเริ่มแล้วค่ะ"


def due_events(events, now: dt.datetime, lead_min: float) -> list[tuple[dict, int]]:
    """Timed events starting within lead_min minutes (not yet started), with whole minutes left."""
    out = []
    for ev in events or []:
        if ev.get("all_day") or not ev.get("start"):
            continue
        try:
            start = dt.datetime.fromisoformat(ev["start"])
        except ValueError:
            continue
        left = (start - now).total_seconds() / 60
        if 0 <= left <= lead_min:
            out.append((ev, max(1, round(left))))
    return out


class AlertWorker(threading.Thread):
    def __init__(self, robot, settings, bus, say, every_s: float = 2.0):
        super().__init__(name="alerts", daemon=True)
        self.robot, self.settings, self.bus, self.say, self.every_s = robot, settings, bus, say, every_s
        self.stop_evt = threading.Event()
        self.last_posture_alert = None     # monotonic time of the last posture alert in this bad stretch
        self.calendar_done: set[tuple] = set()   # (event id, start) already announced

    def busy(self) -> bool:
        voice = getattr(self.robot, "voice", None)
        return bool(voice and voice.busy.locked())

    def speak(self, text: str) -> None:
        try:
            self.say(text)
        except Exception:  # noqa: BLE001 - a missed alert must not stop the worker
            log.exception("could not speak the alert")

    # --- checks (also called directly by tests) ---
    def check_posture(self, now: float) -> None:
        rt = self.settings.get()
        st = self.robot.posture()
        fresh = time.time() * 1000 - st.get("unix_ms", 0) < FRESH_S * 1000
        if st.get("state") != "bad" or not fresh or not rt["posture_alert_enabled"]:
            if st.get("state") != "bad":
                self.last_posture_alert = None     # stretch over: next bad stretch alerts right away
            return
        if self.last_posture_alert is not None and now - self.last_posture_alert < rt["posture_alert_repeat_s"]:
            return
        if self.busy():
            return
        issues = st.get("issues") or st.get("raw_issues") or []
        text = posture_text(issues)
        self.last_posture_alert = now
        self.bus("posture", {"type": "posture_alert", "issues": issues, "bad_seconds": st.get("bad_seconds"),
                             "text": text})
        self.speak(text)

    def check_calendar(self, now_dt: dt.datetime) -> None:
        rt = self.settings.get()
        if not rt["calendar_alert_enabled"]:
            return
        feed = self.robot._get("calendar", "calendar_upcoming") or {}
        for ev, minutes in due_events(feed.get("events"), now_dt, rt["calendar_alert_min"]):
            key = (ev.get("id"), ev.get("start"))
            if key in self.calendar_done or self.busy():
                continue
            self.calendar_done.add(key)
            text = calendar_text(ev.get("title", ""), minutes)
            self.bus("calendar", {"type": "calendar_alert", "id": ev.get("id"), "title": ev.get("title"),
                                  "start": ev.get("start"), "minutes": minutes, "text": text})
            # The backend keeps only the last message per topic, so the alert would hide the
            # upcoming list on the dashboard until the next 5-min feed: send the list again.
            self.bus("calendar", {k: v for k, v in feed.items() if k != "unix_ms"})
            self.speak(text)

    def run(self):
        while not self.stop_evt.is_set():
            try:
                self.check_posture(time.monotonic())
                self.check_calendar(dt.datetime.now().astimezone())
            except Exception:  # noqa: BLE001
                log.exception("alert check failed")
            self.stop_evt.wait(self.every_s)
