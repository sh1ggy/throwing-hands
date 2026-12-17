"""Hand, LEDs, fill light and voice through the XIAO (design doc §8.2, §9.2, §9.5).

Fingers are normalised (D11): 0 = closed, 1 = open, in channel order index (CH0), middle (CH1),
ring+little (CH2). That is the hand as built (confirmed on the rig 2026-11-21): no thumb, so it differs from
§8.2's four channels (see TODO "Design-doc issues to resolve"). A legacy 4-value pose [thumb, index, middle,
ring+little] is still accepted: the thumb is dropped and the middle follows the index, because poses written for
the two-finger hand held the unfitted middle open, and copying that over would raise a lone middle finger.
Each value maps straight onto the servo's full travel: 1 = open = ``OPEN_US``, 0 = closed = ``CLOSED_US``
(NFR-05). There is no per-finger calibration; the fingers are tied directly to the MG90S min/max. A watchdog
relaxes the hand if any finger has been held closed for more than ``HOLD_LIMIT_S`` (NFR-09).

``link`` is anything with ``call(cmd, **args) -> dict`` speaking §9.2: ``bridge.Bridge`` on the rig,
``bridge.FakeBridge`` without hardware. ``lock`` is shared with the camera, because both talk over the
same serial port.
"""

from __future__ import annotations

import platform
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

FINGERS = ["index", "middle", "ring_little"]
LEGACY_FINGERS = 4          # [thumb, index, middle, ring+little], from before the hand was rebuilt
HOLD_LIMIT_S = 5.0          # NFR-09
RELAX_SETTLE_S = 0.45       # full 500->2500 travel on an MG90S, before relax cuts the pulse
CLOSED_BELOW = 0.5          # a finger value below this counts as "closed" for the hold limit
RAW_US_RANGE = (500, 2500)  # full MG90S travel, and the firmware clamp
OPEN_US, CLOSED_US = RAW_US_RANGE   # fingers map straight onto it: 1 = open = 500 µs, 0 = closed = 2500 µs
FIRMWARE_LED_COUNT = 16


class HardwareError(RuntimeError):
    pass


def check_fingers(fingers) -> list[float]:
    if not isinstance(fingers, (list, tuple)) or len(fingers) not in (len(FINGERS), LEGACY_FINGERS):
        raise HardwareError(f"fingers must be {len(FINGERS)} values ({', '.join(FINGERS)}), 0 = closed .. 1 = open")
    out = []
    for v in fingers:
        v = float(v)
        if not 0.0 <= v <= 1.0:
            raise HardwareError(f"finger values must be in [0, 1], got {v} (NFR-05)")
        out.append(v)
    if len(out) == LEGACY_FINGERS:
        out = [out[1], out[1], out[3]]  # drop the thumb; the middle follows the index (see the module docstring)
    index, middle, ring_little = out
    if middle >= 0.75 and index < 0.5 and ring_little < 0.5:
        raise HardwareError("refused: middle open with index and ring+little closed is a rude gesture; "
                            "open the index too, or keep the middle under 0.75")
    return out


def check_colour(c) -> str:
    if isinstance(c, (list, tuple)) and len(c) == 3:
        return "#" + "".join(f"{max(0, min(255, int(v))):02x}" for v in c)
    s = str(c).strip().lstrip("#")
    if len(s) != 6:
        raise HardwareError(f"colour must be '#rrggbb' or [r, g, b], got {c!r}")
    try:
        int(s, 16)
    except ValueError as e:
        raise HardwareError(f"colour must be '#rrggbb' or [r, g, b], got {c!r}") from e
    return "#" + s.lower()


class Hardware:
    def __init__(self, link_provider: Callable[[], object], lock: threading.RLock, data_dir: Path,
                 tts: bool = True, simulated: bool = False):
        self._link_provider = link_provider
        self.simulated = simulated  # software gameplay: no physical hand/LEDs; outputs go to a FakeBridge
        self.lock = lock
        self.tts = tts
        self.fingers: list[float] | None = None      # last commanded pose, None = relaxed
        self.closed_since: list[float | None] = [None] * len(FINGERS)
        self.led = "#000000"
        self.relay_on = False
        self._stop = threading.Event()
        self._watchdog = threading.Thread(target=self._watch, daemon=True, name="hold-watchdog")
        self._watchdog.start()

    # ------------------------------------------------------------------ plumbing
    def link(self):
        link = self._link_provider()
        if not hasattr(link, "call"):
            raise HardwareError("the hand needs the XIAO bridge; the camera is connected over its own USB. "
                                "Plug in the XIAO and reconnect (husky_connect link='bridge')")
        return link

    def call(self, cmd: str, **args) -> dict:
        with self.lock:
            r = self.link().call(cmd, **args)
        if not r.get("ok"):
            raise HardwareError(f"XIAO {cmd}: {r.get('error', r)}")
        return r

    def close(self) -> None:
        self._stop.set()

    # ------------------------------------------------------------------ fingers
    def finger_index(self, finger) -> int:
        if isinstance(finger, int) or str(finger).isdigit():
            i = int(finger)
        else:
            name = str(finger).lower().replace("+", "_").replace(" ", "_")
            name = {"ring": "ring_little", "little": "ring_little", "ring_little": "ring_little"}.get(name, name)
            if name not in FINGERS:
                raise HardwareError(f"finger must be 0-{len(FINGERS) - 1} or one of {FINGERS} (there is no thumb)")
            i = FINGERS.index(name)
        if not 0 <= i < len(FINGERS):
            raise HardwareError(f"finger must be 0-{len(FINGERS) - 1} (CH0 index, CH1 middle, CH2 ring+little)")
        return i

    def drive_us(self, finger, us: int) -> dict:
        """Drive one channel to a raw pulse width, bypassing the normalised 0..1 mapping."""
        i = self.finger_index(finger)
        lo, hi = RAW_US_RANGE
        if not lo <= int(us) <= hi:
            raise HardwareError(f"us must be {lo}..{hi} µs")
        self.call("servo", ch=i, us=int(us))
        self.fingers = None  # raw position: no longer a known normalised pose
        return {"finger": FINGERS[i], "channel": i, "us": int(us)}

    def drive_pose_us(self, us, ms: int = 0) -> dict:
        """Drive several channels to raw pulse widths in ONE firmware command, CH0 upwards. The low-level batch:
        no 0..1 mapping, no pose guards. ms=0 writes every channel together; ms>0 ramps them in step."""
        if not isinstance(us, (list, tuple)) or not 1 <= len(us) <= len(FINGERS):
            raise HardwareError(f"us must be 1..{len(FINGERS)} values (CH0 upwards: {', '.join(FINGERS)})")
        lo, hi = RAW_US_RANGE
        vals = []
        for v in us:
            v = int(v)
            if not lo <= v <= hi:
                raise HardwareError(f"us must be {lo}..{hi} µs, got {v}")
            vals.append(v)
        ms = max(0, min(int(ms), 2000))
        self.call("pose", us=vals, ms=ms)
        self.fingers = None  # raw positions: no longer a known normalised pose
        return {"us": vals, "ms": ms, "channels": list(range(len(vals)))}

    def to_us(self, fingers: list[float]) -> list[int]:
        out = []
        for v in fingers:
            out.append(int(round(CLOSED_US + (OPEN_US - CLOSED_US) * v)))
        return out

    # ------------------------------------------------------------------ hand
    def pose(self, fingers, ms: int = 150) -> dict:
        f = check_fingers(fingers)
        ms = max(0, min(int(ms), 2000))
        us = self.to_us(f)
        self.call("pose", us=us, ms=ms)
        now = time.monotonic()
        for i, v in enumerate(f):
            if v < CLOSED_BELOW:
                if self.closed_since[i] is None:
                    self.closed_since[i] = now
            else:
                self.closed_since[i] = None
        self.fingers = f
        return {"fingers": f, "us": us, "ms": ms}

    def servo(self, finger, value: float) -> dict:
        """Move one finger (0 closed .. 1 open), leaving the others where they are."""
        i = self.finger_index(finger)
        base = list(self.fingers) if self.fingers else [1.0] * len(FINGERS)
        base[i] = value
        return self.pose(base, ms=150)

    def relax(self) -> dict:
        """Open the hand, then cut the PWM. Dropping the pulse alone does not open anything: the MG90S gear train
        holds position and the elastic return cord cannot back-drive it, so a bare relax freezes the fingers wherever
        they were (a fist stays a fist). Relax therefore drives to open first (ms=0, because a ramp is a firmware job
        that ``relax`` would cancel), waits for the travel, then drops power so the hand rests open and unpowered."""
        opened = False
        try:
            self.call("pose", us=self.to_us([1.0] * len(FINGERS)), ms=0)
            if not self.simulated:
                time.sleep(RELAX_SETTLE_S)
            opened = True
        except Exception:
            pass        # link trouble: still cut the PWM below, and let that raise if it also fails
        self.call("relax")
        self.fingers = None
        self.closed_since = [None] * len(FINGERS)
        return {"relaxed": True, "opened": opened}

    def held_closed_s(self) -> float:
        now = time.monotonic()
        return max((now - t for t in self.closed_since if t is not None), default=0.0)

    def _watch(self) -> None:
        while not self._stop.wait(0.25):
            if self.held_closed_s() > HOLD_LIMIT_S:
                try:
                    self.relax()
                except Exception:
                    self.closed_since = [None] * len(FINGERS)  # link gone: nothing to hold

    # ------------------------------------------------------------------ LEDs, light, voice
    def led_fill(self, colour, brightness: float | None = None) -> dict:
        c = check_colour(colour)
        args = {"fill": c}
        if brightness is not None:
            args["brightness"] = max(0.0, min(1.0, float(brightness)))
        self.call("led", **args)
        self.led = c
        return {"led": c, **({"brightness": args["brightness"]} if "brightness" in args else {})}

    def led_off(self) -> dict:
        return self.led_fill("#000000")

    def led_countdown(self, beats: int, period_ms: int, colours: list | None = None) -> dict:
        cols = [check_colour(c) for c in (colours or ["#ffffff"])]
        r = self.call("countdown", beats=int(beats), period_ms=int(period_ms), colours=cols)
        self.led = cols[(int(beats) - 1) % len(cols)]
        return {"beats": r.get("beats"), "period_ms": r.get("period_ms"), "total_ms": r.get("total_ms")}

    def fill_light(self, on: bool) -> dict:
        self.call("relay", on=bool(on))
        self.relay_on = bool(on)
        return {"fill_light": self.relay_on}

    def voice_play(self, ms: int) -> dict:
        return self.call("voice", play_ms=int(ms))

    def voice_record(self, ms: int) -> dict:
        return self.call("voice", rec_ms=int(ms))

    # ------------------------------------------------------------------ laptop speech (§9.3 speak)
    def speak(self, text: str) -> dict:
        """Say a line on the laptop speaker without blocking. macOS `say`, Windows SAPI, Linux espeak."""
        text = " ".join(str(text).split())[:400]
        if not text:
            return {"spoken": False, "reason": "empty"}
        if not self.tts:
            return {"spoken": False, "reason": "speech off", "text": text}
        system = platform.system()
        if system == "Darwin" and shutil.which("say"):
            cmd = ["say", text]
        elif system == "Windows":
            safe = text.replace("'", "''")
            cmd = ["powershell", "-NoProfile", "-Command",
                   f"Add-Type -AssemblyName System.Speech; (New-Object System.Speech.Synthesis.SpeechSynthesizer).Speak('{safe}')"]
        elif shutil.which("espeak"):
            cmd = ["espeak", text]
        else:
            return {"spoken": False, "reason": "no speech engine found", "text": text}
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"spoken": True, "text": text}

    def status(self) -> dict:
        return {"hand": "simulated" if self.simulated else "real", "fingers": self.fingers, "relaxed": self.fingers is None, "held_closed_s": round(self.held_closed_s(), 2),
                "led": self.led, "fill_light": self.relay_on,
                "travel_us": {"open": OPEN_US, "closed": CLOSED_US}}
