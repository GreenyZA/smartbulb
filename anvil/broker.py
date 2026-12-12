#!/usr/bin/env python3
"""
Smart-bulb status broker. acer :9130 is the sole writer (RFC-2026-001).

One Tapo L530 session owner. Hermes and the bar send state. The worker
is the only thing that talks to the bulb.

A reused Tapo session accepts later commands and then stops moving the
lamp after a colour-mode change. Reconnect on each new state. Do not
remove that.

Stale working / needs_input older than 5 minutes returns to idle.
Error stays until something else is requested.
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENV_FILE = HERE / ".env"
HOST, PORT = "0.0.0.0", 9130
START = time.time()
STALE_EXPIRY_SECONDS = 300

# States that should play again even if already current.
REPLAY = frozenset({"done", "needs_input", "mail_checked", "git_updated", "backup_fail"})
# One-shot flashes. The lamp parks, and the status follows.
RETURN_IDLE = frozenset({"needs_input", "mail_checked", "git_updated", "done"})


def load_env() -> dict:
    cfg: dict[str, str] = {}
    if ENV_FILE.exists():
        for raw in ENV_FILE.read_text().splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            cfg[key.strip()] = value.strip().strip('"').strip("'")
    for key in ("SMARTBULB_TAPO_USER", "SMARTBULB_TAPO_PASS", "SMARTBULB_IP"):
        if os.environ.get(key):
            cfg[key] = os.environ[key]
    return cfg


CFG = load_env()
IP = CFG.get("SMARTBULB_IP", "192.168.1.225")
USER = CFG.get("SMARTBULB_TAPO_USER", "")
PASS = CFG.get("SMARTBULB_TAPO_PASS", "")

# kind is ct (kelvin, brightness), hue (hue, saturation, brightness), or off.
# Brightness is 1-100. Idle is 5. Working only moves 5 to 11, same colour.
BASE = ("ct", (4000, 5), 0)
PATTERNS: dict[str, dict] = {
    "idle": {"loop": False, "steps": [BASE]},
    "working": {
        "loop": True,
        "steps": [("ct", (4000, 5), 2.4), ("ct", (4000, 11), 2.4)],
    },
    "needs_input": {"loop": False, "steps": [("hue", (0, 100, 70), 0.6), BASE]},
    "done": {
        "loop": False,
        "steps": (
            [("ct", (4000, 21), 0.3), ("hue", (0, 100, 70), 0.3)] * 2
            + [BASE]
        ),
    },
    "error": {
        "loop": False,
        "steps": ([("hue", (0, 100, 70), 0.5), ("off", (), 0.3)] * 2 + [BASE]),
    },
    "off": {"loop": False, "steps": [("off", (), 0)]},
    "mail_checked": {"loop": False, "steps": [("hue", (240, 80, 40), 0.4), BASE]},
    "git_updated": {"loop": False, "steps": [("hue", (120, 80, 40), 0.4), BASE]},
    "backup_fail": {
        "loop": False,
        "steps": (
            [
                ("hue", (0, 100, 100), 0.08),
                ("hue", (0, 1, 100), 0.04),
                ("hue", (240, 100, 100), 0.08),
                ("hue", (0, 1, 100), 0.04),
            ]
            * 8
            + [BASE]
        ),
    },
}

LABELS = {
    "idle": "idle",
    "working": "working",
    "needs_input": "NEEDS INPUT",
    "done": "done",
    "error": "error",
    "off": "off",
    "mail_checked": "MAIL CHECKED",
    "git_updated": "GIT UPDATED",
    "backup_fail": "BACKUP FAILED",
}

_lock = threading.Lock()
_desired = {"state": "idle", "seq": 0, "since": time.time()}
_applied = {"state": "idle", "since": time.time(), "connected": False}
_backup_fail_state = {"active": False, "last_flash": 0.0, "end_time": 0.0}

PRECEDENCE = {
    "off": 0,
    "idle": 1,
    "done": 1,
    "error": 2,
    "backup_fail": 2,
    "working": 3,
    "mail_checked": 3,
    "git_updated": 3,
    "needs_input": 4,
}


def _clear_backup() -> None:
    _backup_fail_state["active"] = False
    _backup_fail_state["last_flash"] = 0.0
    _backup_fail_state["end_time"] = 0.0


def set_state(state: str) -> tuple[bool, str]:
    """Return (ok, reason). reason is empty on success."""
    if state not in PATTERNS:
        return False, "invalid state"
    with _lock:
        current = _desired["state"]
        if (
            current == "needs_input"
            and state not in ("idle", "off")
            and PRECEDENCE.get(state, 0) < PRECEDENCE["needs_input"]
        ):
            return False, "needs_input sticky"
        if state == current and state not in REPLAY:
            return True, ""
        now = time.time()
        _desired["state"] = state
        _desired["seq"] += 1
        _desired["since"] = now
        if state == "backup_fail":
            _backup_fail_state["active"] = True
            _backup_fail_state["last_flash"] = now
            _backup_fail_state["end_time"] = now + 3600
        elif _backup_fail_state["active"]:
            _clear_backup()
    return True, ""


def _expire_locked(now: float) -> None:
    state = _desired["state"]
    if state in ("working", "needs_input") and now - _desired["since"] > STALE_EXPIRY_SECONDS:
        _desired["state"] = "idle"
        _desired["seq"] += 1
        _desired["since"] = now


def _arm_backup_repeat(now: float) -> None:
    """Pulse again every 10 minutes while the hour is open. Caller holds the lock."""
    if not _backup_fail_state["active"]:
        return
    if _desired["state"] != "backup_fail":
        _clear_backup()
        return
    if now >= _backup_fail_state["end_time"]:
        _clear_backup()
        _desired["state"] = "idle"
        _desired["seq"] += 1
        _desired["since"] = now
        return
    if now - _backup_fail_state["last_flash"] >= 600:
        _backup_fail_state["last_flash"] = now
        _desired["seq"] += 1
        _desired["since"] = now


def snapshot() -> dict:
    with _lock:
        active = _backup_fail_state["active"]
        return {
            "state": _desired["state"],
            "applied": _applied["state"],
            "since": _applied["since"],
            "seq": _desired["seq"],
            "connected": _applied["connected"],
            "uptime": round(time.time() - START, 1),
            "backup_fail_active": {
                "active": active,
                "started_at": _backup_fail_state["last_flash"] if active else None,
                "end_time": _backup_fail_state["end_time"] if active else None,
            },
        }


async def _apply(dev, kind: str, params: tuple) -> None:
    if kind == "off":
        await dev.off()
        return
    if kind == "ct":
        kelvin, brightness = params
        await dev.set().on().color_temperature(kelvin).brightness(brightness).send(dev)
        return
    if kind == "hue":
        hue, saturation, brightness = params
        await dev.set().on().hue_saturation(hue, saturation).brightness(brightness).send(dev)
        return
    raise ValueError(f"unknown step {kind}")


async def _run_pattern(dev, state: str, seq: int) -> None:
    pattern = PATTERNS[state]
    while True:
        for kind, params, hold in pattern["steps"]:
            with _lock:
                if _desired["seq"] != seq:
                    return
            await _apply(dev, kind, params)
            if hold > 0:
                await asyncio.sleep(hold)
        with _lock:
            if _desired["seq"] != seq:
                return
            _applied["state"] = state
            _applied["since"] = time.time()
            if not pattern["loop"] and state in RETURN_IDLE:
                _desired["state"] = "idle"
                _desired["seq"] += 1
                _desired["since"] = time.time()
                return
        if not pattern["loop"]:
            return


async def _connect():
    from tapo import ApiClient

    return await ApiClient(USER, PASS).l530(IP)


async def _worker() -> None:
    dev = None
    last_seq = -1
    task = None
    fails = 0
    while True:
        if dev is None:
            if not USER or not PASS:
                with _lock:
                    _applied["connected"] = False
                await asyncio.sleep(5)
                continue
            try:
                dev = await _connect()
                with _lock:
                    _applied["connected"] = True
                fails = 0
            except Exception:
                dev = None
                with _lock:
                    _applied["connected"] = False
                await asyncio.sleep(5)
                continue

        with _lock:
            now = time.time()
            _expire_locked(now)
            _arm_backup_repeat(now)
            state = _desired["state"]
            seq = _desired["seq"]

        if seq != last_seq:
            last_seq = seq
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            try:
                # Fresh session per state. See the module docstring.
                dev = await _connect()
                with _lock:
                    _applied["connected"] = True
            except Exception:
                dev = None
                last_seq = -1
                with _lock:
                    _applied["connected"] = False
                await asyncio.sleep(5)
                continue
            task = asyncio.create_task(_run_pattern(dev, state, seq))

        if task and task.done():
            try:
                task.result()
                fails = 0
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                fails += 1
                print(f"bulb step failed: {exc!r}", flush=True)
        if fails >= 3:
            dev = None
            fails = 0
            last_seq = -1
        await asyncio.sleep(0.2)


def start_worker() -> None:
    threading.Thread(target=lambda: asyncio.run(_worker()), daemon=True).start()


def bar_json() -> str:
    snap = snapshot()
    state = snap["state"]
    note = "" if snap["connected"] else "  (disconnected)"
    return json.dumps(
        {
            "text": "●",
            "class": state,
            "tooltip": f"smart bulb: {LABELS.get(state, state)}{note}",
        }
    )


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def _send(self, code: int, body: str) -> None:
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/status":
            self._send(200, json.dumps(snapshot()))
        elif path == "/bar":
            self._send(200, bar_json())
        elif path.startswith("/set/"):
            ok, reason = set_state(path[len("/set/"):])
            if ok:
                self._send(200, bar_json())
            else:
                self._send(400, json.dumps({"error": reason, "valid": sorted(PATTERNS)}))
        elif path in ("/", "/health"):
            self._send(200, json.dumps({"ok": True, "service": "smartbulb-broker"}))
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def do_POST(self):
        if self.path.split("?", 1)[0] != "/state":
            self._send(404, json.dumps({"error": "not found"}))
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            ok, reason = set_state(body.get("state", ""))
        except Exception as exc:
            self._send(400, json.dumps({"error": str(exc)}))
            return
        if ok:
            self._send(200, json.dumps(snapshot()))
        else:
            self._send(400, json.dumps({"error": reason, "valid": sorted(PATTERNS)}))


def main() -> None:
    start_worker()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    creds = "yes" if USER and PASS else "MISSING"
    print(f"smartbulb-broker listening on {HOST}:{PORT}  ip={IP}  creds={creds}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
