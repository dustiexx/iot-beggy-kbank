"""Background workers of the control board. Each runs in its own thread and reports through `bus`
(a callable: bus(topic_name, payload_dict) -> publishes to MQTT and keeps the latest value)."""
from __future__ import annotations

import collections
import concurrent.futures
import logging
import queue
import re
import subprocess
import threading
import time

import numpy as np

from beggy.settings import ROOT

log = logging.getLogger("workers")


# ---------------------------------------------------------------- vision: posture + head
class VisionWorker(threading.Thread):
    """Owns the camera. Normally runs posture detection; on a "center" command it runs the
    head-centering loop with the same camera, then pauses posture until the head is home again
    (posture is only valid from the calibrated home position)."""

    def __init__(self, env, settings, bus):
        super().__init__(name="vision", daemon=True)
        self.env, self.settings, self.bus = env, settings, bus
        self.cmds: queue.Queue = queue.Queue()
        self.fps = 0.0
        self.stop_evt = threading.Event()
        self.view_until = 0.0      # someone is watching GET /view: keep encoding annotated frames until then
        self.jpeg: bytes | None = None
        self.jpeg_seq = 0

    def request(self, action: str, timeout: float = 15) -> dict:
        """Run a head action on the vision thread and wait for its result."""
        done = queue.Queue(maxsize=1)
        self.cmds.put((action, done))
        try:
            return done.get(timeout=timeout)
        except queue.Empty:
            return {"status": "timeout"}

    def run(self):
        import cv2

        from head.config import HeadConfig
        from head.servo import make_head
        from head.sim import SimHead
        from head.tracker import Follower, center_on_person, target_point
        from posture import Baseline, PostureClassifier, PostureConfig, compute_features
        from posture.camera import open_source
        from posture.detector import PoseDetector, draw_debug, draw_status

        pcfg = PostureConfig()
        hcfg = HeadConfig(driver=self.env.head_driver)
        source = open_source(self.env.camera_source, pcfg.width, pcfg.height)
        detector = PoseDetector(pcfg.model_path)
        try:
            baseline = Baseline.load(pcfg.calibration_path)
        except FileNotFoundError:
            baseline = None
            log.warning("no calibration.json - posture disabled (say \"calibrate\" or run posture_main.py calibrate)")
        # home is always HeadConfig.home_pan/home_tilt (fixed). It used to move to wherever calibration's
        # centering stopped, so "go home" pointed somewhere new after every calibrate (2026-12-01).
        if baseline and baseline.pan is not None and (baseline.pan, baseline.tilt) != (hcfg.home_pan, hcfg.home_tilt):
            log.warning("calibration.json was made at pan %.1f tilt %.1f, home is %.1f/%.1f - recalibrate",
                        baseline.pan, baseline.tilt, hcfg.home_pan, hcfg.home_tilt)
        # servos last: if the camera fails, the head is never powered up (hwpwm keeps pulsing after a crash)
        head = make_head(hcfg)
        head.home()   # always start at the fixed home (the saved angles may be from an old moved home)

        def new_classifier():
            rt = self.settings.get()
            pcfg.bad_after_s = rt["posture_bad_after_s"]
            return PostureClassifier(baseline, pcfg) if baseline else None

        clf = new_classifier()
        self.settings.on_change(lambda ch: ch.keys() & {"posture_bad_after_s"} and self.cmds.put(("reload", None)))
        t0 = time.monotonic()
        last_status = 0.0
        frame_times = collections.deque(maxlen=30)
        home_at = None   # when the head should return home after centering
        was_home = True  # posture runs only with the head at home (the calibrated view)

        def at_home():
            return abs(head.pan - hcfg.home_pan) < 0.5 and abs(head.tilt - hcfg.home_tilt) < 0.5
        follower = Follower(hcfg)

        def grab():
            frame = source.read()
            if frame is None:
                return None, None
            if self.env.camera_rotate180:
                frame = cv2.rotate(frame, cv2.ROTATE_180)
            if isinstance(head, SimHead):
                frame = head.view(frame).copy()
            lms = detector.detect(frame, int((time.monotonic() - t0) * 1000))
            frame_times.append(time.monotonic())
            if len(frame_times) > 1:
                self.fps = (len(frame_times) - 1) / (frame_times[-1] - frame_times[0])
            return frame, lms

        def log_center_step(st):
            log.info("center step err=(%+.2f, %+.2f) -> pan %.1f tilt %.1f%s", st["err_x"], st["err_y"],
                     st["pan"], st["tilt"], "" if st["moved"] else " (centered)")

        def publish_view(frame, lms, st=None, note=""):
            """Annotated frame for the live view (only while someone watches: encoding costs CPU)."""
            if time.monotonic() >= self.view_until:
                return
            img = draw_status(frame, lms, st, pcfg.bad_after_s, scale=1.0) if st is not None \
                else draw_debug(frame, lms, note, False)
            ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 75])
            if ok:
                self.jpeg, self.jpeg_seq = buf.tobytes(), self.jpeg_seq + 1

        def person():
            """Landmarks only when they look like a real seated person (same check as posture): MediaPipe
            sometimes fits a skeleton onto a chair or clutter, and centering chased those to the pan limit."""
            frame, lms = grab()
            if frame is None or lms is None:
                return None
            h, w = frame.shape[:2]
            f = compute_features(lms, w, h, pcfg.min_visibility)
            # only someone near the desk: a reflection in the glass wardrobe / a person across the room is small
            return lms if f is not None and f.shoulder_width >= hcfg.center_min_shoulder_frac * w else None

        def go_home():
            nonlocal home_at, clf
            head.home()   # always: a limp head may have been pushed off home (the driver re-sends the pulse)
            home_at = None
            time.sleep(hcfg.settle_s)
            clf = new_classifier()   # fresh smoothing, the view just changed
            self.bus("head", {"type": "head_pos", "pan": head.pan, "tilt": head.tilt, "home": True})

        def calibrate():
            """Go to the fixed home and record the sitting-straight baseline there (the head no longer
            centers first: home must stay the same point). The user is told to sit straight before this starts."""
            nonlocal baseline, clf, home_at
            self.bus("posture", {"type": "posture_state", "state": "paused", "reason": "calibrating"})
            head.home()
            time.sleep(2.0)   # let the user hear "sit up straight" and settle after the head moved
            samples, end = [], time.monotonic() + pcfg.calibration_seconds
            while time.monotonic() < end:
                frame, lms = grab()
                if frame is None:
                    time.sleep(0.1)
                    continue
                h, w = frame.shape[:2]
                f = compute_features(lms, w, h, pcfg.min_visibility) if lms is not None else None
                if f is not None:
                    samples.append(f)
            if len(samples) < 5:
                return {"status": "error", "frames": len(samples),
                        "error": "head and both shoulders must be in view (sit a bit further back)"}
            new = Baseline.from_samples(samples)
            new.pan, new.tilt = round(head.pan, 1), round(head.tilt, 1)
            new.save(pcfg.calibration_path)
            baseline = new
            home_at = None
            clf = new_classifier()
            res = {"status": "calibrated", "frames": len(samples), "pan": new.pan, "tilt": new.tilt}
            self.bus("posture", {"type": "posture_calibrated", **res,
                                 "baseline": {k: round(v, 3) for k, v in vars(new).items() if v is not None}})
            return res

        try:
            while not self.stop_evt.is_set():
                # commands
                try:
                    action, done = self.cmds.get_nowait()
                except queue.Empty:
                    action = None
                if action == "center":
                    res = center_on_person(person, head, hcfg, on_step=log_center_step).to_dict()
                    self.bus("head", {"type": "head_center", **res})
                    # stay facing the user; posture pauses until the head is back home ("กลับท่าปกติ"), see at_home()
                    done.put(res)
                    continue
                if action == "home":
                    go_home()
                    done.put({"status": "home", "pan": head.pan, "tilt": head.tilt})
                    continue
                if action == "calibrate":
                    try:
                        res = calibrate()
                    except Exception as e:  # noqa: BLE001 - report it to the caller instead of killing vision
                        log.exception("calibration failed")
                        res = {"status": "error", "error": str(e)[:100]}
                    done.put(res)
                    continue
                if action == "reload":
                    clf = new_classifier()
                if home_at and time.monotonic() >= home_at:
                    go_home()

                frame, lms = grab()
                if frame is None:
                    log.error("camera returned no frame")
                    time.sleep(1)
                    continue
                rt = self.settings.get()
                if rt["head_follow"] and not home_at:
                    h, w = frame.shape[:2]
                    real = lms is not None and compute_features(lms, w, h, pcfg.min_visibility) is not None
                    d_pan = follower.update(target_point(lms) if real else None, time.monotonic())
                    if d_pan:
                        before = head.pan
                        head.move_to(head.pan + d_pan, head.tilt)   # 1-degree steps (driver slew)
                        follower.moved(time.monotonic())
                        if head.pan != before:
                            self.bus("head", {"type": "head_pos", "pan": round(head.pan, 1),
                                              "tilt": round(head.tilt, 1), "follow": True})
                home_now = at_home()
                if home_now != was_home:
                    was_home = home_now
                    if home_now:
                        clf = new_classifier()   # back in the calibrated view: fresh smoothing / timers
                    else:
                        self.bus("posture", {"type": "posture_state", "state": "paused", "reason": "head not at home"})
                if not home_now:
                    publish_view(frame, lms, note="head turned - posture paused (say: back to normal)")
                    continue
                if home_at or not clf or not rt["posture_enabled"]:
                    publish_view(frame, lms, note="head moved - posture paused" if home_at else
                                 "no calibration" if not clf else "posture off")
                    continue
                h, w = frame.shape[:2]
                feats = compute_features(lms, w, h, pcfg.min_visibility) if lms is not None else None
                st = clf.update(feats, time.monotonic())
                publish_view(frame, lms, st)
                now = time.monotonic()
                if st.changed:
                    self.bus("posture", {"type": "posture_state", **st.to_dict()})
                if now - last_status >= rt["posture_status_every_s"]:
                    self.bus("posture", {"type": "posture_status", **st.to_dict(), "fps": round(self.fps, 1)})
                    last_status = now
                # limit to ~10 fps: enough for posture, leaves CPU for the rest
                time.sleep(max(0.0, 1 / pcfg.fps_limit - (time.monotonic() - now)))
        finally:
            source.close()
            detector.close()
            head.close()


# ---------------------------------------------------------------- voice: wake -> STT -> Gemini -> TTS
DING_IGNORE_S = 0.6   # aplay start-up + the 0.18 s chime: not counted as speech (still kept in the recording)
FOLLOW_UP_S = 6.0   # after Beggy asks a question, wait this long for the answer without a wake word


NOT_HEARD = "ไม่ได้ยิน"   # Gemini's "I couldn't hear you" reply (see AUDIO_QUESTION): said once, no follow-up
MIN_PEAK_RMS = 900.0     # a recording whose loudest 0.1 s is quieter than this has no speech in it: Gemini and
                         # STT invent a question from such noise ("set an alarm"), so it is never sent

def loud_enough(audio, vcfg, skip_s: float = 0.0) -> bool:
    """Is there speech in the recording (after the pre-roll with the wake word)? Peak 0.1 s loudness."""
    x = np.asarray(audio, dtype=np.float32)[int(skip_s * vcfg.rate):]
    n = int(0.1 * vcfg.rate)
    peaks = [float(np.sqrt(np.mean(x[i:i + n] ** 2))) for i in range(0, len(x) - n + 1, n)]
    return bool(peaks) and max(peaks) >= MIN_PEAK_RMS


HEAD_TOOLS = {"center_on_person", "head_home"}
CENTER_FAILED_SAY = {   # what Beggy says when centering didn't work (overrides Gemini's "หันมาแล้วค่ะ")
    "no_person": "เบกกี้มองไม่เห็นใครเลยค่ะ ลองนั่งให้กล้องเห็นหัวกับไหล่ทั้งสองข้างนะคะ",
    "at_limit": "เบกกี้หันได้สุดแค่นี้ค่ะ",
    "error": "ตอนนี้กล้องของเบกกี้ไม่ทำงานค่ะ",
    "timeout": "เบกกี้หาตำแหน่งไม่ค่อยเจอค่ะ ลองนั่งนิ่ง ๆ แล้วเรียกอีกครั้งนะคะ",
}
_OFFER = re.compile(r"\s*(มีอะไร|ต้องการ|อยากให้|ให้เบกกี้ช่วย|ช่วยอะไร).*$")


def head_only(tools) -> bool:
    return bool(tools) and set(tools) <= HEAD_TOOLS


def calibration_text(res: dict | None) -> str:
    """What Beggy says after calibrate_posture (Gemini's own reply was sometimes a confused question)."""
    res = res or {}
    if res.get("status") == "calibrated":
        return "จำท่านั่งที่ถูกต้องเรียบร้อยแล้วค่ะ"
    err = res.get("error", "")
    if "no one" in err:
        return "เบกกี้มองไม่เห็นใครเลยค่ะ ลองนั่งให้กล้องเห็นหัวกับไหล่ทั้งสองข้างแล้วสั่งใหม่นะคะ"
    if "shoulders" in err:
        return "เบกกี้เห็นไหล่ไม่ครบค่ะ ลองนั่งถอยออกมาอีกนิดแล้วสั่งใหม่นะคะ"
    return "จำท่านั่งไม่สำเร็จค่ะ ลองใหม่อีกครั้งนะคะ"


def claimed_head_move(reply: str, tools) -> str | None:
    """The head tool Beggy's reply says it used, when no tool was actually called ("หันมาแล้วค่ะ" with tools [])."""
    if tools or "หัน" not in reply or any(w in reply for w in ("ไม่ได้", "ไม่สามารถ", "หันไม่")):
        return None
    return "head_home" if any(w in reply for w in ("กลับ", "ท่าปกติ", "หน้าตรง", "ที่เดิม")) else "center_on_person"


def strip_offer(reply: str) -> str:
    """Drop a trailing "anything else I can help with?" from a head-move confirmation."""
    cut = _OFFER.sub("", reply).strip()
    return cut or reply


def is_question(reply: str) -> bool:
    """Beggy speaks as a woman: a question ends in "คะ" (a statement in "ค่ะ" / "นะคะ")."""
    r = reply.strip().rstrip(" .!")
    if r.endswith("?") or (r.endswith("คะ") and not r.endswith("นะคะ")):
        return True
    return any(w in r for w in QUESTION_WORDS)


QUESTION_WORDS = ("ขอทราบ", "ไหม", "มั้ย", "อะไร", "เมื่อไร", "เมื่อไหร่", "กี่โมง", "ที่ไหน", "ใคร",
                  "หรือเปล่า", "หรือไม่", "ยังไง", "อย่างไร", "แบบไหน", "ช่วยบอก", "ยืนยัน")


class VoiceWorker(threading.Thread):
    def __init__(self, env, settings, bus, robot, speaker):
        super().__init__(name="voice", daemon=True)
        self.env, self.settings, self.bus, self.robot, self.speaker = env, settings, bus, robot, speaker
        self.stop_evt = threading.Event()
        self.busy = threading.Lock()   # one conversation at a time (voice or POST /ask)
        self.stt = self.assistant = None

    def _ensure_ai(self):
        if self.assistant is None:
            from beggy.assistant import Assistant, Stt
            from beggy.local_stt import make_local_stt
            self.stt, self.assistant = Stt(make_local_stt(self.env.whisper_model)), Assistant(self.robot)

    def handle_audio(self, wav: bytes, source: str = "voice", speak: bool = True) -> dict:
        """Recorded speech (16 kHz wav) -> reply. Used by the mic loop and POST /ask_audio.

        Fast path: Gemini answers straight from the audio while STT runs at the same time (the transcript
        is only for logs / MQTT and to throw the answer away when nobody spoke). If the audio request
        fails, the old way is used: transcript (Gemini or offline Whisper) -> text question."""
        audio_s = round((len(wav) - 44) / 32000, 1)   # 16 kHz mono 16-bit
        self._keep_for_debug(wav)
        try:
            self._ensure_ai()
            with self.busy:
                self._turn_speak, self._turn_announced = speak, False
                pool = concurrent.futures.ThreadPoolExecutor(1)
                t0 = time.time()
                stt_took = {}

                def timed_stt():
                    text = self.stt.transcribe(wav)
                    stt_took["s"] = round(time.time() - t0, 2)   # when STT really finished (for the log)
                    return text
                stt_job = pool.submit(timed_stt)
                pool.shutdown(wait=False)   # the job keeps running; we just never wait for a slow STT
                reply, think_s = None, 0.0
                try:
                    reply = self.assistant.ask(audio=wav)
                    think_s = round(time.time() - t0, 2)
                except Exception as e:  # noqa: BLE001 - fall back to the text path below
                    log.warning("Gemini audio question failed (%s) - using the transcript", str(e)[:100])
                if reply is not None:
                    # Gemini already answered from the audio: don't keep the user waiting for the transcript
                    # (only needed for logs / MQTT and to drop an answer to noise). Late ones are logged later.
                    try:
                        text = stt_job.result(timeout=1.0)
                    except concurrent.futures.TimeoutError:
                        stt_job.add_done_callback(lambda job: self._late_transcript(job, source, t0))
                        return self._finish("(transcript pending)", reply, think_s, source, speak)
                    except Exception:  # noqa: BLE001
                        log.warning("STT failed, but Gemini already answered from the audio", exc_info=True)
                        text = "(no transcript)"
                else:
                    text = stt_job.result()
                stt = {"stt_s": stt_took.get("s", round(time.time() - t0, 2)), "stt_model": self.stt.last_model,
                       "audio_s": audio_s}
                if not text:
                    out = {"type": "no_speech", "source": source, **stt}
                    self.bus("voice", out)
                    return out
                self.bus("voice", {"type": "transcript", "source": source, "text": text, **stt})
                if reply is None:
                    return {**self._answer(text, source, speak), **stt}
                self.assistant.set_last_question(text)
                return {**self._finish(text, reply, think_s, source, speak), **stt}
        except Exception as e:   # network / quota problems must not kill the robot
            log.exception("voice pipeline failed")
            out = {"type": "voice_error", "source": source, "error": str(e)[:300]}
            self.bus("voice", out)
            if speak:
                self.say_error(e)
            return out

    DEBUG_DIR = ROOT / "voice_debug"
    DEBUG_KEEP = 20
    FALSE_WAKE_KEEP = 100   # voice_debug/false*.wav: wake audio nobody followed up on, negatives for retraining

    PROGRESS_SAY = {
        "calibrate": "นั่งหลังตรง มองมาที่เบกกี้ แล้วค้างไว้ห้าวินาทีนะคะ",
        "history": "รอสักครู่นะคะ เบกกี้กำลังดูข้อมูลย้อนหลังให้ค่ะ",
    }

    def progress(self, kind: str) -> None:
        """Called by a slow tool: say what Beggy is doing (once per spoken question, without blocking it).
        The final answer waits for this to finish playing (Speaker's play lock)."""
        text = self.PROGRESS_SAY.get(kind)
        if not text or not getattr(self, "_turn_speak", False) or getattr(self, "_turn_announced", False):
            return
        self._turn_announced = True
        self.bus("voice", {"type": "progress", "kind": kind, "text": text})
        voice = self.settings.get()["tts_voice"]
        threading.Thread(target=self._say_quietly, args=(text, voice), name="progress", daemon=True).start()

    def _prepare_progress(self):
        """Synthesize the "please wait" phrases at start-up so the first one plays instantly."""
        voice = self.settings.get()["tts_voice"]
        for text in self.PROGRESS_SAY.values():
            try:
                self.speaker.prepare(text, voice)
            except Exception as e:  # noqa: BLE001 - no internet yet: they'll be made on first use
                log.info("could not prepare progress phrase: %s", str(e)[:80])
                return

    def _say_quietly(self, text, voice):
        try:
            self.speaker.say(text, voice, cache=True)
        except Exception:  # noqa: BLE001 - a missed "please wait" must not break the answer
            log.exception("progress message failed")

    def _keep_for_debug(self, wav: bytes, prefix: str = "q") -> None:
        """Keep the last few recordings (voice_debug/, gitignored) to check what Gemini actually heard."""
        try:
            self.DEBUG_DIR.mkdir(exist_ok=True)
            (self.DEBUG_DIR / f"{prefix}_{time.strftime('%Y%m%d_%H%M%S')}.wav").write_bytes(wav)
            kind = prefix.rstrip("0123456789")   # "near93" -> "near", "false99" -> "false"
            keep = self.FALSE_WAKE_KEEP if kind == "false" else self.DEBUG_KEEP
            for old in sorted(self.DEBUG_DIR.glob(f"{kind}*.wav"))[:-keep]:
                old.unlink()
        except OSError:
            pass

    def _late_transcript(self, job, source, t0) -> None:
        try:
            text = job.result()
        except Exception as e:  # noqa: BLE001
            log.warning("late STT failed: %s", str(e)[:100])
            return
        self.bus("voice", {"type": "transcript", "source": source, "text": text, "late": True,
                           "stt_s": round(time.time() - t0, 2), "stt_model": self.stt.last_model})

    def say_error(self, e: Exception) -> None:
        """Tell the user out loud, so a failed question isn't just silence."""
        from beggy.assistant import RETRYABLE
        busy = any(k in str(e) for k in RETRYABLE)
        text = ("ตอนนี้ระบบคิดของเบกกี้ไม่ว่าง ลองถามใหม่อีกทีนะคะ" if busy
                else "ขอโทษค่ะ เบกกี้มีปัญหานิดหน่อย ลองถามใหม่อีกครั้งนะคะ")
        try:
            self.speaker.say(text, self.settings.get()["tts_voice"])
        except Exception:
            log.exception("could not speak the error message")

    def handle_text(self, text: str, source: str = "voice", speak: bool = True) -> dict:
        """Text -> Gemini -> reply (spoken). Also used by the API / MQTT 'ask' command."""
        with self.busy:
            self._ensure_ai()
            self._turn_speak, self._turn_announced = speak, False
            return self._answer(text, source, speak)

    def _answer(self, text, source, speak) -> dict:
        t0 = time.time()
        r = self.assistant.ask(text)
        return self._finish(text, r, round(time.time() - t0, 2), source, speak)

    def _finish(self, text, r, think_s, source, speak) -> dict:
        if r.get("ignored"):   # not said to Beggy (false wake): no reply, no follow-up
            out = {"type": "ignored", "source": source, "transcript": text, "model": r.get("model"),
                   "think_s": think_s}
            self.bus("voice", out)
            return out
        fake = claimed_head_move(r["reply"], r.get("tools_called"))
        if fake:   # Gemini said "turned" without calling the tool (it thought it had just done it): do it now
            log.warning("reply claims a head move without a tool call: %r -> running %s", r["reply"][:60], fake)
            (self.robot.head_home if fake == "head_home" else self.robot.center_head)()
            r = {**r, "tools_called": [fake], "forced_tool": fake}
        if "calibrate_posture" in (r.get("tools_called") or []):   # say the real result, no question / follow-up
            r = {**r, "reply": calibration_text(getattr(self.robot, "last_calibration", None))}
        elif head_only(r.get("tools_called")):   # "turn to me" etc.: just confirm, no "anything else?" / follow-up
            r = {**r, "reply": strip_offer(r["reply"])}
            said = CENTER_FAILED_SAY.get((getattr(self.robot, "last_center", None) or {}).get("status"))
            if "center_on_person" in r["tools_called"] and said:   # Gemini said "turned" even when it found nobody
                r = {**r, "reply": said}
        out = {"type": "voice_reply", "source": source, "transcript": text, **r, "think_s": think_s}
        if speak and r["reply"]:
            out["tts"] = self.speaker.say(r["reply"], self.settings.get()["tts_voice"])
        self.bus("voice", out)
        return out

    def run(self):
        from voice.audio import Mic, MicStalled, rms, to_wav
        from voice.config import VoiceConfig
        from voice_main import record_utterance

        vcfg = VoiceConfig(device=self.env.mic_device)
        if hasattr(self.speaker, "prepare"):
            threading.Thread(target=self._prepare_progress, name="tts-prepare", daemon=True).start()
        wake = None
        if self.env.wake_mode == "wake":
            from voice.wake import make_wake
            wake = make_wake(self.settings.get()["wakeword"])   # built-in name or models/hey_beggy.joblib
        else:
            log.info("WAKE_MODE=%s: voice only through POST /ask or the 'ask' command", self.env.wake_mode)
            self.reported_dead = True   # not an error: there is just no mic loop
            return
        levels = collections.deque(maxlen=int(3 * vcfg.rate / vcfg.chunk))
        recent = collections.deque(maxlen=int(1.0 * vcfg.rate / vcfg.chunk))   # pre-roll for the question
        last2s = collections.deque(maxlen=int(2.0 * vcfg.rate / vcfg.chunk))   # saved on a near miss (debug)
        while not self.stop_evt.is_set():   # reopen the mic if it stalls (USB hiccup) instead of hanging
            try:
                with Mic(vcfg.device, vcfg.mic_rate, vcfg.rate, vcfg.chunk) as mic:
                    log.info("listening for wake word '%s'", self.settings.get()["wakeword"])
                    last_near = 0.0
                    while not self.stop_evt.is_set():
                        c = mic.read()
                        levels.append(rms(c))
                        recent.append(c)
                        last2s.append(c)
                        rt = self.settings.get()
                        if not rt["voice_enabled"]:
                            continue
                        score = wake.predict(c)
                        if score < rt["wake_threshold"]:
                            if score >= 0.2 and time.monotonic() - last_near > 1.0:   # helps tuning the threshold
                                last_near = time.monotonic()
                                log.info("wake near miss: score %.2f < threshold %.2f", score, rt["wake_threshold"])
                                if score >= 0.5:
                                    self._keep_for_debug(to_wav(np.concatenate(last2s), vcfg.rate),
                                                         prefix=f"near{int(score * 100)}")
                            continue
                        self.bus("voice", {"type": "wake", "score": round(float(score), 3)})
                        wake_wav = to_wav(np.concatenate(last2s), vcfg.rate)   # what triggered it
                        # quiet part of the last 3 s: the median also counted the "hey Beggy" itself
                        noise = float(np.percentile(levels, 25)) if levels else 100.0
                        self.speaker.ding()   # "I'm listening"
                        audio = record_utterance(mic, vcfg, noise, preroll=list(recent), ignore_s=DING_IGNORE_S)
                        false_wake = True   # until a real question shows up
                        if audio is None:
                            self.bus("voice", {"type": "no_speech"})
                        elif not loud_enough(audio, vcfg, skip_s=len(recent) * vcfg.chunk / vcfg.rate):
                            self.bus("voice", {"type": "no_speech", "reason": "too quiet"})   # skip the "hey Beggy"
                        else:
                            out = self.handle_audio(to_wav(audio, vcfg.rate))
                            false_wake = out.get("type") == "no_speech" or bool(out.get("ignored"))
                            for _ in range(3):   # Beggy asked something back: listen for the answer, no wake word
                                if out.get("type") != "voice_reply" or not is_question(out.get("reply", "")) \
                                        or NOT_HEARD in out.get("reply", ""):
                                    break
                                mic.flush()      # drop Beggy's own voice
                                self.bus("voice", {"type": "follow_up"})
                                audio = record_utterance(mic, vcfg, noise, start_timeout_s=FOLLOW_UP_S)
                                if audio is None:
                                    break
                                if not loud_enough(audio, vcfg):
                                    self.bus("voice", {"type": "no_speech", "reason": "too quiet"})
                                    break
                                out = self.handle_audio(to_wav(audio, vcfg.rate))
                        if false_wake:   # keep it: these are the negatives the wake word needs to learn from
                            self._keep_for_debug(wake_wav, prefix=f"false{int(score * 100)}")
                        recent.clear()
                        mic.flush()
                        wake.reset()
                        end = time.time() + vcfg.wake_cooldown_s
                        while time.time() < end:   # warm the detector up meanwhile, but ignore its scores
                            c = mic.read()
                            recent.append(c)
                            wake.predict(c)
            except MicStalled as e:
                log.warning("%s - reopening the mic", e)
                time.sleep(2)
            except Exception:  # noqa: BLE001 - e.g. the device still busy right after a stall: keep retrying
                log.exception("mic error - retrying in 5 s")
                self.stop_evt.wait(5)


# ---------------------------------------------------------------- battery (UPS HAT E, I2C)
class BatteryAlerts:
    """iPhone-style low battery warnings: once at 20 %, once more at 10 %, re-armed when charging.

    Percent comes from the HAT's fuel gauge, which can be off for the first charge cycles, so a
    low cell voltage also counts: the weakest cell at <= cell_v_10 is treated as 10 %."""

    def __init__(self):
        self.warned: set[int] = set()

    def update(self, r: dict, levels=(20, 10), cell_v_10: float = 3.45) -> int | None:
        """Returns the level (20 / 10) to warn about now, or None."""
        if r["plugged_in"] or r["charging"]:
            self.warned.clear()
            return None
        pct = r["percent"]
        if r["min_cell_v"] <= cell_v_10:
            pct = min(pct, min(levels))
        due = [lv for lv in sorted(levels) if pct <= lv and lv not in self.warned]
        if not due:
            return None
        self.warned.update(lv for lv in levels if lv >= due[0])   # 20 % is skipped if we're already at 10 %
        return due[0]


class BatteryWorker(threading.Thread):
    LOW_CELL_V = 3.50          # below this, read every FAST_EVERY_S: the last few % go quickly
    FAST_EVERY_S = 5.0
    SHUTDOWN_AFTER = 3         # readings in a row at/below battery_shutdown_cell_v (one load dip isn't enough)

    def __init__(self, settings, bus, say=None, shutdown=None):
        super().__init__(name="battery", daemon=True)
        self.settings, self.bus, self.say = settings, bus, say
        self.shutdown = shutdown or (lambda: subprocess.run(["sudo", "-n", "shutdown", "-h", "now"], check=False))
        self.stop_evt = threading.Event()
        self.alerts = BatteryAlerts()
        self.low_count = 0

    def check_critical(self, r: dict, limit_v: float) -> bool:
        """True when the weakest cell has been at/below limit_v long enough to shut down (unplugged only)."""
        if limit_v <= 0 or r["plugged_in"] or r["current_ma"] >= 0 or r["min_cell_v"] > limit_v:
            self.low_count = 0
            return False
        self.low_count += 1
        return self.low_count >= self.SHUTDOWN_AFTER

    def next_wait(self, r: dict | None, every_s: float) -> float:
        return min(every_s, self.FAST_EVERY_S) if r and r["min_cell_v"] < self.LOW_CELL_V else every_s

    def run(self):
        from beggy.ups import Ups, effective
        try:
            ups = Ups()
        except Exception as e:
            log.warning("UPS HAT not available: %s", e)
            return
        while not self.stop_evt.is_set():
            rt = self.settings.get()
            try:
                r = effective(ups.read())
            except OSError as e:
                log.warning("UPS read failed: %s", e)
                self.stop_evt.wait(rt["battery_every_s"])
                continue
            self.bus("battery", {"type": "battery_status", **r})
            level = self.alerts.update(r, (int(rt["battery_low_pct"]), int(rt["battery_very_low_pct"])))
            if level:
                self.bus("battery", {"type": "battery_low", "level_pct": level, "percent": r["percent"],
                                     "min_cell_v": r["min_cell_v"], "minutes_to_empty": r["minutes_to_empty"]})
                if self.say:
                    try:
                        self.say(f"แบตเตอรี่เหลือ {r['percent']} เปอร์เซ็นต์ค่ะ ช่วยเสียบสายชาร์จให้เบกกี้ด้วยนะคะ")
                    except Exception:
                        log.exception("could not speak the battery warning")
            if self.check_critical(r, rt["battery_shutdown_cell_v"]):
                log.warning("weakest cell %.2f V: shutting down before the pack cuts power", r["min_cell_v"])
                self.bus("battery", {"type": "battery_critical", "min_cell_v": r["min_cell_v"],
                                     "cell_v": r["cell_v"], "gauge_percent": r["gauge_percent"],
                                     "action": "shutdown"})
                if self.say:
                    try:
                        self.say("แบตเตอรี่หมดแล้วค่ะ เบกกี้ขอปิดเครื่องก่อนนะคะ")
                    except Exception:
                        log.exception("could not speak the shutdown warning")
                time.sleep(2)   # let MQTT send the event
                self.shutdown()
                return
            self.stop_evt.wait(self.next_wait(r, rt["battery_every_s"]))


# ---------------------------------------------------------------- calendar feed for deadline notifications
class CalendarWorker(threading.Thread):
    """Every few minutes publish on beggy/pi/calendar either
      {"type": "calendar_upcoming", "hours": 24, "events": [...]}   the next 24 h, or
      {"type": "calendar_error", "reason": "not_connected" | "login_expired" | "api_error", "error": "..."}
    (calendar_created / calendar_deleted are sent right away by Robot.calendar when Gemini changes events)
    so the backend can send "calendar deadline" notifications and the dashboard can tell
    "no events" apart from "Beggy can't read the calendar"."""

    def __init__(self, robot, bus, every_s: float = 300, hours: float = 24):
        super().__init__(name="calendar", daemon=True)
        self.robot, self.bus, self.every_s, self.hours = robot, bus, every_s, hours
        self.stop_evt = threading.Event()
        self.wake = threading.Event()

    def refresh(self):
        """Send the list again now (an event was created / changed / deleted). The backend keeps only
        the last beggy/pi/calendar message, so calendar_created alone would blank the dashboard list."""
        self.wake.set()

    def tick(self):
        if hasattr(self.robot, "_refresh_cal_cache"):   # keep Gemini's 7-day calendar view warm too
            self.robot._refresh_cal_cache()
        res = self.robot.calendar("list", {"days_ahead": self.hours / 24})
        if "events" in res:
            self.bus("calendar", {"type": "calendar_upcoming", "hours": self.hours, **res})
        else:
            self.bus("calendar", {"type": "calendar_error", "reason": res.get("reason", "api_error"),
                                  "error": res.get("error", "unknown error")})

    def run(self):
        while not self.stop_evt.is_set():
            self.wake.clear()
            self.tick()
            self.wake.wait(self.every_s)

    def stop(self):
        self.stop_evt.set()
        self.wake.set()
