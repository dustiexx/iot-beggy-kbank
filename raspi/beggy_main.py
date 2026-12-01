#!/usr/bin/env python3
"""Beggy control board server (Raspberry Pi 5).

Runs everything on the Pi in one process:
  vision  - camera -> MediaPipe posture (edge) + pan/tilt head centering
  voice   - wake word -> STT (Gemini) -> thinking (Gemini + tools) -> TTS (edge-tts) -> speaker
  battery - UPS HAT (E) over I2C
  mqtt    - publishes beggy/pi/*, receives sensor board data, commands and settings
  calendar- Google Calendar for Gemini + upcoming events on beggy/pi/calendar (for deadline notifications)
  api     - small HTTP API (default port 8080)

    python beggy_main.py                    # everything
    python beggy_main.py --no-vision        # e.g. while the camera is unplugged
    python beggy_main.py --no-voice

API:
    GET  /status      latest posture / battery / environment / head / voice + fps
    GET  /settings    runtime settings
    POST /settings    {"posture_bad_after_s": 5, ...}
    POST /cmd         {"action": "center" | "home" | "say", "text": "..."}   (local testing only, not on MQTT)
    POST /ask         {"text": "...", "speak": true}   type to Beggy instead of talking
    POST /ask_audio   body = 16 kHz mono wav (?speak=0 to stay quiet)   same path as the mic: STT -> Gemini -> TTS
"""
from __future__ import annotations

import argparse
import faulthandler
import json
import logging
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from beggy.alerts import AlertWorker
from beggy.mqtt import MqttLink
from beggy.settings import ROOT, Env, Settings
from beggy.tts import Speaker
from beggy.workers import BatteryWorker, CalendarWorker, VisionWorker, VoiceWorker

log = logging.getLogger("beggy")


class Robot:
    """Shared state + the actions Gemini tools, the API and MQTT commands can trigger."""

    def __init__(self, env, settings, mqtt):
        self.env, self.settings, self.mqtt = env, settings, mqtt
        self.latest: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.vision: VisionWorker | None = None
        self.voice: VoiceWorker | None = None
        self.calendar_worker: CalendarWorker | None = None
        self.started = time.time()
        self.last_center: dict | None = None   # result of the last center_head (the voice reply must match it)
        self.last_calibration: dict | None = None

    # everything any worker reports goes through here
    def bus(self, name: str, payload: dict, publish: bool = True):
        payload.setdefault("unix_ms", int(time.time() * 1000))
        with self.lock:
            self.latest.setdefault(name, {})[payload.get("type", name)] = payload
        if publish:
            self.mqtt.publish(name, dict(payload))
        log.info("%s %s", name, json.dumps(payload, ensure_ascii=False)[:300])

    def _get(self, name, typ=None):
        with self.lock:
            d = self.latest.get(name, {})
            if typ:
                return d.get(typ)
            return max(d.values(), key=lambda p: p.get("unix_ms", 0)) if d else None

    def _calendar_changed(self):
        w = getattr(self, "calendar_worker", None)
        if w:
            w.refresh()

    # --- tool / command actions ---
    def center_head(self):
        if not self.vision:
            self.last_center = {"status": "error", "error": "camera not running"}
        else:
            self.last_center = self.vision.request("center")
        return self.last_center

    def head_home(self):
        if not self.vision:
            return {"status": "error", "error": "camera not running"}
        return self.vision.request("home")

    def calibrate_posture(self):
        if not self.vision:
            return {"status": "error", "error": "camera not running"}
        self.last_calibration = self.vision.request("calibrate", timeout=30)
        return self.last_calibration

    def environment(self):
        env = self._get("esp")
        if not env:
            return {"error": "no data from the sensor board yet"}
        age = (time.time() * 1000 - env.get("unix_ms", 0)) / 1000
        return {**{k: v for k, v in env.items() if k not in ("unix_ms", "type", "device")}, "age_s": round(age)}

    def posture(self):
        state, status = self._get("posture", "posture_state"), self._get("posture", "posture_status")
        if state and state.get("state") == "paused" and (not status or state["unix_ms"] >= status["unix_ms"]):
            return {"state": "paused", "reason": state.get("reason"),
                    "note": "posture is only checked with the head at its normal position: say back to normal"}
        return status or self._get("posture") or {"state": "unknown"}

    def battery(self):
        b = self._get("battery", "battery_status")
        if not b:
            return {"error": "battery status not available"}
        return {k: b[k] for k in ("percent", "charging", "plugged_in", "minutes_to_empty", "minutes_to_full")}

    def history(self, kind, args):
        from beggy.history import History
        if not hasattr(self, "_history"):
            self._history = History()
        if kind == "posture":
            return self._history.posture(args.get("period", "today"))
        return self._history.environment(args.get("metric", ""), args.get("period", "today"))

    def calendar(self, op, args):
        """Calendar actions for Gemini tools / the feed. Errors come back as
        {"error": message, "reason": not_connected | login_expired | api_error}."""
        from google.auth.exceptions import RefreshError

        from beggy.gcal import Calendar, NotConnected
        if getattr(self, "_cal", None) is None:
            self._cal = Calendar()
        try:
            if op == "list":
                return {"events": self._cal.list_events(float(args.get("days_ahead", 1)),
                                                        limit=int(args.get("limit", 20)),
                                                        days_back=int(args.get("days_back", 0)))}
            self._cal_cache = None    # any change: Gemini's view of the calendar must be refreshed
            if op == "create":
                ev = self._cal.create_event(args["title"], args["start"], args["end"])
                self.bus("calendar", {"type": "calendar_created", **ev})
                self._calendar_changed()
                return {"created": ev}
            if op == "update":
                ev = self._cal.update_event(args["event_id"], args.get("title"), args.get("start"), args.get("end"))
                self.bus("calendar", {"type": "calendar_updated", **ev})
                self._calendar_changed()
                return {"updated": ev}
            if op == "delete":
                ev = self._cal.delete_event(args["event_id"])
                self.bus("calendar", {"type": "calendar_deleted", **ev})
                self._calendar_changed()
                return {"deleted": ev}
            return {"error": f"unknown calendar op {op}", "reason": "api_error"}
        except NotConnected as e:
            self._cal = None          # pick up a fresh login next time, no restart needed
            return {"error": str(e), "reason": e.reason}
        except RefreshError as e:     # token died while the service was already built
            self._cal = None
            return {"error": "Google Calendar login expired (run: python -m beggy.gcal login)",
                    "reason": "login_expired", "detail": str(e)[:120]}
        except Exception as e:   # bad dates from the model, network, API errors -> let Gemini explain
            log.warning("calendar %s failed: %s", op, e)
            return {"error": str(e)[:200], "reason": "api_error"}

    def progress(self, kind: str) -> None:
        if self.voice:
            self.voice.progress(kind)

    CAL_CACHE_S = 120

    def calendar_context(self) -> list | None:
        """Events from 00:00 yesterday to 7 days ahead (with ids) for Gemini's instructions, so it can answer / edit / delete
        without a list_calendar_events round trip first. Cached; cleared whenever Beggy changes an event."""
        cache = getattr(self, "_cal_cache", None)
        if cache and time.time() - cache[0] >= self.CAL_CACHE_S:   # old: answer now, refresh in the background
            threading.Thread(target=self._refresh_cal_cache, name="cal-refresh", daemon=True).start()
        return cache[1] if cache else self._refresh_cal_cache()

    def _refresh_cal_cache(self):
        events = self.calendar("list", {"days_ahead": 7, "days_back": 1, "limit": 50}).get("events")
        self._cal_cache = (time.time(), events) if events is not None else None
        return events

    def status(self):
        with self.lock:
            latest = json.loads(json.dumps(self.latest))
        return {"uptime_s": round(time.time() - self.started), "mqtt_connected": self.mqtt.connected,
                "vision_fps": round(self.vision.fps, 1) if self.vision else None, "latest": latest}

    def command(self, data: dict) -> dict:
        action = data.get("action")
        if action == "center":
            return self.center_head()
        if action == "home":
            return self.head_home()
        if action == "calibrate":
            return self.calibrate_posture()
        if action == "say":
            sp = getattr(self, "speaker", None) or Speaker(self.env.audio_out, ROOT / "tts_out", gain_db=self.env.audio_gain_db)
            return sp.say(str(data.get("text", "")), self.settings.get()["tts_voice"])
        if action == "ask":
            return self.ask(str(data.get("text", "")), speak=data.get("speak", True), source="api")
        return {"error": f"unknown action {action!r}"}

    def ask_audio(self, wav: bytes, speak=True):
        if not self.voice:
            return {"error": "voice disabled"}
        return self.voice.handle_audio(wav, source="api", speak=speak)

    def ask(self, text, speak=True, source="api"):
        if not self.voice:
            return {"error": "voice disabled"}
        try:
            return self.voice.handle_text(text, source=source, speak=speak)
        except Exception as e:
            log.exception("ask failed")
            return {"type": "voice_error", "error": str(e)[:300]}


def settings_reply(settings: Settings, msg: dict) -> dict:
    """Apply a beggy/pi/settings message and build the settings_result reply.
    Accepts flat {"key": value} or the backend's envelope {"type", "unix_ms", "device", "settings": {...}}."""
    log.info("settings request %s", json.dumps(msg, ensure_ascii=False)[:300])
    inner = msg.get("settings")
    changes = inner if isinstance(inner, dict) else msg
    reply = {"type": "settings_applied", **settings.update(changes)}
    if isinstance(inner, dict):
        reply["request_unix_ms"] = msg.get("unix_ms")   # lets the backend match reply to request
        if "device" in msg:
            reply["device"] = msg["device"]
    return reply


def make_api(robot: Robot, settings: Settings):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                return json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                return None

        def _view_stream(self):
            """MJPEG stream of what posture sees (annotated), for a browser: GET /view."""
            v = robot.vision
            if not v:
                return self._send(503, {"error": "camera not running"})
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            seq = -1
            try:
                while True:
                    v.view_until = time.monotonic() + 3
                    if v.jpeg is not None and v.jpeg_seq != seq:
                        seq, jpg = v.jpeg_seq, v.jpeg
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                         + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")
                        self.wfile.flush()
                    time.sleep(0.1)
            except (BrokenPipeError, ConnectionResetError):
                pass

        VIEW_PAGE = b"<!doctype html><meta charset=utf-8><title>Beggy camera</title>\n<body style='margin:0;background:#111;display:grid;place-items:center;height:100vh;color:#888;font:14px sans-serif'>\n<img id=v style='max-width:100%;max-height:100vh'><div id=s style='position:fixed;top:6px;right:10px'></div>\n<script>\nconst v=document.getElementById('v'),st=document.getElementById('s');\nconst sleep=ms=>new Promise(r=>setTimeout(r,ms));\nfunction find(b,x,y,from){for(let i=from;i<b.length-1;i++)if(b[i]===x&&b[i+1]===y)return i;return -1}\nasync function run(){for(;;){try{\n  const ctl=new AbortController();const r=await fetch('/view.mjpg?'+Date.now(),{signal:ctl.signal});\n  const rd=r.body.getReader();let buf=new Uint8Array(0);st.textContent='';\n  for(;;){\n    const t=setTimeout(()=>ctl.abort(),4000);            // no data for 4 s (Beggy restarted): reconnect\n    const {value,done}=await rd.read();clearTimeout(t);if(done)break;\n    const n=new Uint8Array(buf.length+value.length);n.set(buf);n.set(value,buf.length);buf=n;\n    for(;;){const a=find(buf,0xff,0xd8,0);if(a<0)break;const e=find(buf,0xff,0xd9,a+2);if(e<0)break;\n      const url=URL.createObjectURL(new Blob([buf.slice(a,e+2)],{type:'image/jpeg'}));\n      const old=v.src;v.src=url;if(old.startsWith('blob:'))URL.revokeObjectURL(old);buf=buf.slice(e+2)}\n  }}catch(e){}st.textContent='reconnecting...';await sleep(1000)}}\nrun();\n</script>"

        SENSORS_PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>Beggy sensors</title>
<style>body{margin:0;background:#111;color:#eee;font:16px system-ui,sans-serif;padding:20px}h1{font-size:18px;color:#aaa;margin:0 0 16px}
.g{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}.c{background:#1e1e1e;border-radius:10px;padding:14px}
.l{color:#999;font-size:13px}.v{font-size:34px;font-variant-numeric:tabular-nums;margin-top:4px}.u{font-size:15px;color:#888}
#age{margin-top:16px;color:#888;font-size:14px}.stale{color:#e66!important}</style>
<h1>Beggy: live sensors (updates every second)</h1><div class=g id=g></div><div id=age>loading...</div>
<script>
const F=[['esp','env','temperature_c','Temperature','\\u00b0C'],['esp','env','humidity_pct','Humidity','%'],['esp','env','light_lux','Light','lux'],
['esp','env','dust_pm25','Dust PM2.5','\\u00b5g/m\\u00b3'],['battery','battery_status','percent','Battery','%'],['posture','posture_status','state','Posture','']];
const g=document.getElementById('g'),age=document.getElementById('age');
g.innerHTML=F.map((f,i)=>`<div class=c><div class=l>${f[3]}</div><div class=v><span id=v${i}>-</span> <span class=u>${f[4]}</span></div></div>`).join('');
async function tick(){try{const d=await (await fetch('/status',{cache:'no-store'})).json(),L=d.latest||{};
F.forEach((f,i)=>{const o=(L[f[0]]||{})[f[1]]||{};document.getElementById('v'+i).textContent=o[f[2]]??'-'});
const e=(L.esp||{}).env,s=e?Math.round((Date.now()-e.unix_ms)/1000):null;
age.textContent=s==null?'no ESP32 data yet':`ESP32 last reading ${s} s ago \\u00b7 MQTT ${d.mqtt_connected?'connected':'DISCONNECTED'}`;
age.className=(s==null||s>20||!d.mqtt_connected)?'stale':''}catch(x){age.textContent='Beggy not reachable (restarting?)';age.className='stale'}}
tick();setInterval(tick,1000);
</script>""".encode()

        def do_GET(self):
            if self.path == "/sensors":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(self.SENSORS_PAGE)))
                self.end_headers()
                return self.wfile.write(self.SENSORS_PAGE)
            if self.path == "/view":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(self.VIEW_PAGE)))
                self.end_headers()
                return self.wfile.write(self.VIEW_PAGE)
            if self.path.split("?")[0] == "/view.mjpg":
                return self._view_stream()
            if self.path == "/status":
                return self._send(200, robot.status())
            if self.path == "/settings":
                return self._send(200, settings.get())
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path.split("?")[0] == "/ask_audio":
                wav = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if wav[:4] != b"RIFF":
                    return self._send(400, {"error": "body must be a wav file"})
                return self._send(200, robot.ask_audio(wav, speak="speak=0" not in self.path))
            data = self._body()
            if data is None:
                return self._send(400, {"error": "body must be JSON"})
            if self.path == "/settings":
                return self._send(200, settings.update(data))
            if self.path == "/cmd":
                return self._send(200, robot.command(data))
            if self.path == "/ask":
                return self._send(200, robot.ask(str(data.get("text", "")), speak=data.get("speak", True)))
            self._send(404, {"error": "not found"})

        def log_message(self, fmt, *args):
            log.debug("api " + fmt, *args)

    return Handler


def main() -> int:
    p = argparse.ArgumentParser(description="Beggy control board")
    p.add_argument("--no-vision", action="store_true")
    p.add_argument("--no-voice", action="store_true")
    p.add_argument("--no-battery", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)-9s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")

    env = Env.load()
    settings = Settings()
    mqtt = MqttLink(env)
    robot = Robot(env, settings, mqtt)

    # inbound MQTT
    mqtt.subscribe(f"{env.topic_prefix}/esp/+", lambda t, d: robot.bus("esp", {"type": "env", **d}, publish=False))
    # Sensor board data is only cached (the broker already has it).
    # The reply goes to settings_result - never back to beggy/pi/settings, or we'd receive our
    # own reply as new settings and loop forever.
    mqtt.subscribe(mqtt.t_settings, lambda t, d: robot.bus(
        "settings_result", settings_reply(settings, d)))
    mqtt.start()

    workers = []
    speaker = Speaker(env.audio_out, ROOT / "tts_out", gain_db=env.audio_gain_db)   # one speaker: no overlapping sounds
    say = lambda text: speaker.say(text, settings.get()["tts_voice"])  # noqa: E731
    robot.speaker = speaker
    if not args.no_vision:
        robot.vision = VisionWorker(env, settings, robot.bus)
        workers.append(robot.vision)
    if not args.no_voice:
        robot.voice = VoiceWorker(env, settings, robot.bus, robot, speaker)
        workers.append(robot.voice)
    robot.calendar_worker = CalendarWorker(robot, robot.bus)
    workers.append(robot.calendar_worker)
    if not args.no_battery and env.ups_enabled:
        workers.append(BatteryWorker(settings, robot.bus, say=say))
    workers.append(AlertWorker(robot, settings, robot.bus, say))
    for w in workers:
        w.start()

    api = ThreadingHTTPServer(("0.0.0.0", env.api_port), make_api(robot, settings))
    threading.Thread(target=api.serve_forever, name="api", daemon=True).start()
    log.info("API on http://0.0.0.0:%d  (MQTT %s:%d)", env.api_port, env.mqtt_host, env.mqtt_port)

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *a: stop.set())
    signal.signal(signal.SIGINT, lambda *a: stop.set())
    last_hb = 0.0
    while not stop.wait(1):
        if time.time() - last_hb >= 60:   # heartbeat for the dashboard's "online" indicator
            mqtt.publish("status", {"type": "status", "online": True, "uptime_s": round(time.time() - robot.started),
                                    "vision_fps": round(robot.vision.fps, 1) if robot.vision else None}, retain=True)
            last_hb = time.time()
        for w in workers:
            if not w.is_alive() and not getattr(w, "reported_dead", False):
                log.error("worker %s stopped", w.name)
                w.reported_dead = True

    log.info("shutting down")
    # If something (mic, camera, a library thread) keeps the process alive, print every thread's stack
    # to the journal and exit after 10 s instead of making systemd wait 90 s and SIGKILL us.
    faulthandler.dump_traceback_later(10, exit=True)
    for w in workers:
        w.stop() if hasattr(w, "stop") else w.stop_evt.set()
    api.shutdown()
    mqtt.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
