"""RPS-Bot MCP server (design doc D4, §9.3): HuskyLens, hand/LED/voice hardware, and gesture games.

The server is a state-machine runtime: a game is a JSON machine that Claude defines and patches live
(machine.py, machine_runtime.py). Claude writes new games live;
fallback_machines/ holds pre-written, tested fallbacks (rps.json, higher_lower.json) for when a live one fails.

Tools, in groups:
  husky_*, train_gesture, read_gesture   the HuskyLens (every protocol command) and gesture training
  define/patch/get/list/delete_machine, start/stop_machine, machine_state, poke, machine_reference   state machines
  gesture_set, random_number              what the camera's IDs mean now; fair randomness for games
  hand_*, led_*, fill_light, voice_*, speak                     the XIAO hardware (hardware.py, NFR-05/NFR-09)
  list/define/delete/perform_move, *_rule, load_ruleset          moves and rules (D11, FR-11/12)
  *_sequence, attach_sequence                                    behaviour sequences (D20, FR-19)
  register/identify/list players, set_player_mode               players and modes (D10, FR-13)
  play_round, play_match, get_score, reset_score                the game (game.py, §9.4)
  set_vision_source, banter_preview                              vision swap (FR-16) and banter (D16)

The game's modes are SECRET from the audience: tool results are for you, never read a player's mode out loud.

The camera is found the same way the training tools find it (server/connect.py): the
XIAO bridge first (the rig link, D1-A), then the camera's micro-USB (firmware >= 0.5.1).

    .venv/bin/python server/server.py            # stdio, for Claude Desktop / Claude Code
    .venv/bin/python server/server.py --fake     # simulated XIAO + camera, no hardware
    .venv/bin/python server/server.py --fake --speak     # also speak banter on the laptop (voice is off by default)
    RPSBOT_LINK=bridge RPSBOT_PORT=/dev/cu.usbmodem103 .venv/bin/python server/server.py

Game data (moves, rules, players, sequences, settings, history) lives in server/data/;
--fake uses server/data/fake/ so simulated runs never touch real data. RPSBOT_DATA overrides the directory.

Claude Code:   claude mcp add rps-bot -- /abs/path/.venv/bin/python /abs/path/server/server.py

Remote (another machine, e.g. through a Cloudflare Tunnel; docs/remote-mcp.md):
    .venv/bin/python server/server.py --http                  # http://127.0.0.1:8770/mcp; token from .env; opens /view
The repo-root .env (gitignored; copy .env.example) is read at start-up for any RPSBOT_* setting, e.g. RPSBOT_TOKEN.
Variables already set in the shell win over the file.
Every HTTP request needs the token: `Authorization: Bearer <token>` or `?key=<token>` on the URL.
Only one program can hold the serial port: stop train_ui.py / train_gestures.py first.
Every training call writes a run log to server/data/vision/runs/ (tools/runlog.py, §9.1).
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import secrets
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]


def load_dotenv(path: Path) -> None:
    """KEY=value lines from `path` into os.environ (no quotes needed, # comments, blank lines skipped). Variables already
    set in the real environment win. Only when run as a script, so tests importing this module never see the file."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


if __name__ == "__main__":
    load_dotenv(ROOT / ".env")  # before the module-level RPSBOT_* reads below

sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ROOT / "tools"))

from mcp.server.mcpserver import MCPServer  # noqa: E402  (mcp 2.x name for FastMCP)
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402  (message reaches Claude)

from banter import Banter  # noqa: E402
import camera_modes  # noqa: E402
from bridge import FakeBridge
from connect import NoCamera, open_link  # noqa: E402
from game import Game, GameError  # noqa: E402
from gestures import GestureError, GestureSets  # noqa: E402
from hardware import Hardware, HardwareError  # noqa: E402
from huskylens import ALGORITHMS, HuskyError, HuskyLens  # noqa: E402
from machine import Context, MachineError, MachineStore, camera_mode, reference, validate  # noqa: E402
from machine_runtime import Runtime  # noqa: E402
import game_view  # noqa: E402
import rps_functions  # noqa: E402,F401  (registers the rps.* machine functions)
from runlog import LoggedHusky, RunLog  # noqa: E402
from vision import HuskyVision, MediaPipeVision, VisionError  # noqa: E402

# D9: Object Classification, IDs 1-4 = rock/paper/scissors/nothing by default. gestures.py names the IDs
# and a machine's `gestures` (swap_gestures) swaps in a new set live.
CLASSIFICATION = "object_classification"


class Camera:
    """One shared, lazily opened HuskyLens connection. Reconnects after a link error."""

    def __init__(self, kind: str, port: str | None, baud: int | None):
        self.kind, self.port, self.baud = kind, port, baud
        self.link = None
        self.hl: HuskyLens | None = None
        self.desc: str | None = None
        self.run: RunLog | None = None
        self.lock = threading.RLock()

    def connect(self, kind: str | None = None, port: str | None = None, baud: int | None = None) -> dict:
        with self.lock:
            if kind is not None:
                self.kind, self.port, self.baud = kind, port, baud
            self.close()
            try:
                self.link, self.desc = open_link(self.kind, self.port, self.baud)
            except NoCamera as e:
                raise ToolError(f"No HuskyLens found: {e}") from e
            except OSError as e:
                raise ToolError(f"Could not open the camera link: {e}") from e
            self.hl = LoggedHusky(HuskyLens(self.link), lambda: self.run)
            knock = retry(self.hl.knock)
            return {"link": self.desc, "knock": knock}

    def close(self) -> None:
        if self.link is not None:
            try:
                self.link.close()
            except Exception:
                pass
        self.link = self.hl = self.desc = None

    def get(self) -> HuskyLens:
        if self.hl is None:
            self.connect()
        return self.hl  # type: ignore[return-value]

    def live(self) -> HuskyLens:
        """get(), but first knock on an already-open link and reconnect once if it has dropped (e.g. another
        program had the XIAO port meanwhile). For multi-step jobs (swap, training) that use the HuskyLens
        directly instead of call(). Costs one knock."""
        with self.lock:
            if self.hl is not None:
                try:
                    self.hl.knock()
                except (OSError, RuntimeError):
                    self.close()
            try:
                return self.get()
            except (OSError, RuntimeError) as e:
                raise ToolError(f"camera link failed after reconnecting: {e}") from e

    def call(self, method: str, *args, **kwargs):
        """Run one HuskyLens method; on a link error reconnect once and retry."""
        with self.lock:
            try:
                return getattr(self.get(), method)(*args, **kwargs)
            except HuskyError as e:  # bad arguments etc.: retrying won't help
                raise ToolError(str(e)) from e
            except (OSError, RuntimeError):  # dropped link: reconnect once
                self.close()
                try:
                    return getattr(self.get(), method)(*args, **kwargs)
                except (OSError, RuntimeError, HuskyError) as e:
                    raise ToolError(f"{method} failed after reconnecting: {e}") from e


def retry(fn, *args, tries: int = 4, **kwargs) -> dict:
    """Retry on BUSY / no reply (same policy as tools/train_gestures.py)."""
    r: dict = {}
    for _ in range(tries):
        r = fn(*args, **kwargs)
        if r.get("ok"):
            return r
        time.sleep(0.25)
    return r


def ensure_algorithm(hl, algorithm: str) -> None:
    """Switch the camera to ``algorithm`` unless it's already there (the last switch we made; it can't be queried)."""
    if hl.algorithm == ALGORITHMS[algorithm]:
        return
    r = retry(hl.set_algorithm, algorithm)
    if not r.get("ok"):
        raise ToolError(f"could not switch the camera to {algorithm}: {r.get('status')}")


def majority_read(hl, window_s: float, labels: GestureSets) -> dict:
    """Majority vote over ~window_s of block reads (§5 step 4)."""
    votes: list[int] = []
    t_end = time.monotonic() + window_s
    while time.monotonic() < t_end:
        try:
            blocks = hl.blocks()
        except HuskyError:
            continue
        votes.append(blocks[0]["id"] if blocks else -1)
    if not votes:
        return {"gesture": "no_reply", "votes": votes, "confidence": 0.0, "confident": False}
    top, n = Counter(votes).most_common(1)[0]
    share = round(n / len(votes), 2)
    return {"gesture": labels.label(top), "id": max(top, 0), "confidence": share,
            "confident": top > 0 and share >= 0.6 and len(votes) >= 3,
            "votes": {labels.label(k): v for k, v in Counter(votes).items()}, "reads": len(votes)}


cam = Camera(os.environ.get("RPSBOT_LINK", "auto"), os.environ.get("RPSBOT_PORT") or None,
             int(os.environ["RPSBOT_BAUD"]) if os.environ.get("RPSBOT_BAUD") else None)

mcp = MCPServer(
    "rps-bot",
    instructions=(
        "Controls a gesture-game robot hand: HuskyLens camera, hand, LEDs, voice and games. "
        "HOW GAMES WORK: the server runs STATE MACHINES. A game is one JSON machine (vars, initial, states; each state has "
        "on_enter actions and event handlers) that the server runs on its own loop: it reads the camera, fires "
        "see:<label> (gesture:<name> in classification) / timer / enter / poke events, evaluates safe JSON conditions and runs actions (speak, show, led, "
        "pose, random, countdown, call library functions...). You are NOT in the per-turn loop. Games, gestures, moves, rules "
        "and sequences are all DATA changed through these tools, NEVER by editing code or pushing firmware to the XIAO or "
        "the camera. To play something new: machine_reference (the format), define_machine (rejected with a clear message "
        "if invalid), train the gestures it needs (a machine that declares gestures refuses to start until the camera has "
        "them; define_machine/start_machine with swap_gestures=true wipes the camera and names the new set, then "
        "train_gesture each, including 'nothing' = empty play zone; for a quick swap samples=8, interval_s=0.4, "
        "countdown_s=2; verify with read_gesture), then start_machine and follow it with machine_state. CHANGING THE RULES "
        "= patch_machine on the running machine (atomic: a bad patch leaves the game untouched). poke steers a running "
        "machine from chat. Use random_number or the machine's random action for anything random; never pick outcomes "
        "yourself. Fallback machines (pre-written and tested; use them when a game you write fails, or when asked): 'rps' (the back-up game: Object Classification IDs 1 rock, 2 paper, 3 scissors, "
        "4 nothing; vars mode/player/match/best_of; its logic is the rps.* function library, game settings under $cfg) and "
        "'higher_lower' (thumbs up/down, numbers 1-10, a wrong guess ends it). get_machine shows one in full to copy. When asked for a new game, write your own; don't just start a fallback. "
        "The robot's outputs (hand_pose, perform_move, led_fill, play_sequence, speak, husky_text) work any time. "
        "CAMERA MODES: a machine isn't tied to gestures. Its optional \"camera\" picks what the camera reads: "
        "classification (default, trained whole-frame gestures) or qr_code, barcode, tag (AprilTag), color, object, "
        "tracking, face (things in the frame, learned as IDs and named by the machine's camera.labels). Its events are "
        "see:<label> with the position in $payload; see:nothing = empty frame. swap_gestures=true sets up whatever mode "
        "the machine uses; train with train_gesture(label, mode=...), check with read_gesture(mode=...). "
        "PANELS: when the user starts a game (\"start game\", \"let's play\", any game), first open show_game and "
        "show_train once each in this chat (skip one that's already open), then start the machine. show_train is the "
        "gesture-training panel the person drives with buttons. "
        "TO PLAY RPS (\"let's play rps\", \"again\", \"best of 3\"): start_machine('rps') (one round; vars "
        "{\"match\": true, \"best_of\": 3} for a match), then machine_state until it reaches 'done', and report the result. "
        "Only the machine shows on the live game view (show_game / the /view page). play_round/play_match are the old "
        "deterministic engine (same behaviour, but invisible to the view): use them only if the machine runtime fails. "
        "Both need the rps gestures. To train: ask the user to hold the gesture in view, then call train_gesture; vary hand "
        "position/angle and people between calls. husky_forget wipes ALL learned IDs for the current algorithm: always "
        "ask the user first. Use read_gesture to check what the camera sees. "
        "RPS players: identify_player (optional face scan; an unknown face is a stranger), then start_machine('rps', "
        "vars={\"player\": name}); or start_machine('rps', vars={\"identify\": true}) to scan inside the machine. Any machine can "
        "scan faces with its identify action; the face tools refuse while a machine runs. The RPS modes (fair, predict, rigged_win, rigged_lose/mercy, grudge, bribery, bluff, "
        "sore_loser) are SECRET from the audience: results show the mode for you only, so never say a player's mode "
        "or that the robot is rigged out loud, and never pass it to speak. The robot already speaks its own banter. "
        "Claude can invent moves and rules live (define_move, define_rule) and behaviour sequences "
        "(define_sequence, then play_sequence or attach_sequence to on_win / on_loss / on_reveal). "
        "Fingers map straight onto the servo travel (1 = open = 500 µs, 0 = closed = 2500 µs); the hand relaxes "
        "after every round and sequence."
    ),
)

# --- Game wiring (built on first use, so the camera and data dir can be chosen at startup) --------

OPTIONS: dict = {"speak": None, "data_dir": None, "hand": os.environ.get("RPSBOT_HAND", "auto")}
HAND_MODES = ("auto", "real", "sim")
_game: Game | None = None
_game_lock = threading.Lock()


_gsets: GestureSets | None = None


def gsets() -> GestureSets:
    """The gesture registry for the current data dir (built on first use, like the game)."""
    global _gsets
    path = data_dir() / "gestures.json"
    if _gsets is None or _gsets.path != path:
        _gsets = GestureSets(path)
    return _gsets


_lsets: dict[Path, GestureSets] = {}


def label_set(mode: str) -> GestureSets:
    """A camera mode's label set: the gesture set for classification, else <data>/labels_<mode>.json (no implied
    'nothing': an empty frame already reads as nothing in the detection modes)."""
    if mode == camera_modes.CLASSIFICATION:
        return gsets()
    path = data_dir() / f"labels_{mode}.json"
    if path not in _lsets:
        _lsets[path] = GestureSets(path, default={}, implied_nothing=False, name="")
    return _lsets[path]


def all_label_sets() -> dict[str, GestureSets]:
    """Every detection mode's label set that has been named or trained in this data dir."""
    return {m: label_set(m) for m in camera_modes.MODES
            if m != camera_modes.CLASSIFICATION and (data_dir() / f"labels_{m}.json").exists()}


def mode_or_error(mode: str) -> str:
    try:
        return camera_modes.mode_name(mode)
    except camera_modes.CameraModeError as e:
        raise ToolError(str(e)) from e


def need_rps() -> None:
    if not gsets().rps_ready():
        g = gsets()
        raise ToolError(f"the camera holds the {g.name!r} gesture set {list(g.ids)}, not rock/paper/scissors; "
                        "start_machine('rps', swap_gestures=true) and train them first")


def data_dir() -> Path:
    if OPTIONS["data_dir"]:
        return Path(OPTIONS["data_dir"])
    if os.environ.get("RPSBOT_DATA"):
        return Path(os.environ["RPSBOT_DATA"])
    return ROOT / "server" / "data" / ("fake" if cam.kind == "fake" else "")


def get_game() -> Game:
    global _game
    with _game_lock:
        if _game is None:
            d = data_dir()
            d.mkdir(parents=True, exist_ok=True)
            # Laptop voice is opt-in (--speak or RPSBOT_SPEAK=1): it should never start talking by surprise.
            tts = bool(OPTIONS["speak"]) or os.environ.get("RPSBOT_SPEAK") == "1"
            hand, why = resolve_hand()
            if hand == "real":
                hw = Hardware(lambda: (cam.get(), cam.link)[1], cam.lock, d, tts=tts)
            else:  # software gameplay: the real (or fake) camera reads throws; the hand, LEDs, relay and voice are simulated
                sim = FakeBridge()
                hw = Hardware(lambda: sim, cam.lock, d, tts=tts, simulated=True)
            hw.hand_reason = why
            vision = HuskyVision(cam)
            _game = Game(hw, vision, Banter(d), d, vision_sources={
                "huskylens": lambda: HuskyVision(cam), "mediapipe": lambda: MediaPipeVision()})
        return _game


def resolve_hand() -> tuple[str, str]:
    """Hardware gameplay (real hand on the XIAO's PCA9685) or software gameplay (simulated hand).

    auto: fake camera → sim; camera on its own USB (no XIAO) → sim; XIAO answers `relax` → real;
    XIAO says the PCA9685 is unavailable → sim.
    """
    want = OPTIONS["hand"]
    if want not in HAND_MODES:
        raise ToolError(f"hand must be one of {HAND_MODES}")
    if want == "real":
        return "real", "--hand real"
    if want == "sim":
        return "sim", "--hand sim"
    if cam.kind == "fake":
        return "sim", "fake camera"
    try:
        cam.get()
    except ToolError as e:
        return "sim", f"no camera link yet ({e})"
    link = cam.link
    if not hasattr(link, "call"):
        return "sim", "camera on its own USB, no XIAO"
    with cam.lock:
        r = link.call("relax")
    if r.get("ok"):
        return "real", "XIAO drives the PCA9685"
    return "sim", f"XIAO: {r.get('error', 'no servo board')}"


def reset_game() -> None:
    """Forget the built game and the machine runtime on it (tests, or after changing the data dir)."""
    global _game, _rt
    with _game_lock:
        if _rt is not None:
            _rt.stop()
            _rt = None
        if _game is not None:
            _game.wait_idle()
            _game.hw.close()
        _game = None


def hw() -> Hardware:
    return get_game().hw


def guard(fn):
    """Turn engine/hardware/vision errors into ToolErrors so Claude gets the message."""
    @functools.wraps(fn)
    def wrapper(*a, **k):
        try:
            return fn(*a, **k)
        except ToolError:
            raise
        except (GameError, HardwareError, VisionError, MachineError, HuskyError, ValueError, KeyError, RuntimeError,
                OSError) as e:
            raise ToolError(f"{type(e).__name__}: {e}" if not isinstance(e, (GameError, HardwareError, VisionError, MachineError))
                            else str(e)) from e
    return wrapper


# --- Connection --------------------------------------------------------------------


@mcp.tool()
def husky_connect(link: Literal["auto", "usb", "bridge", "serial", "fake"] = "auto",
                  port: str | None = None, baud: int | None = None) -> dict:
    """(Re)connect to the HuskyLens. auto = the XIAO bridge first, then the camera's micro-USB.
    baud: HuskyLens UART speed via XIAO/adapter (default 9600); for usb, fixes the speed instead of probing."""
    return cam.connect(link, port, baud)


@mcp.tool()
def husky_status() -> dict:
    """Current link, the camera's learned-ID count and what it sees right now."""
    r = cam.call("request", "blocks")
    return {"link": cam.desc, "algorithm": r.get("algorithm"), "status": r.get("status"),
            "learned_ids": r.get("info", {}).get("learned_ids"), "blocks": r.get("blocks", [])}


# --- HuskyLens protocol (§9.3: complete coverage) ----------------------------------


@mcp.tool()
def husky_knock() -> dict:
    """Connection check (0x2C)."""
    return cam.call("knock")


@mcp.tool()
def husky_info() -> dict:
    """Is-pro (0x3B) and firmware version (0x3C). Both need firmware >= 0.5.1."""
    return cam.call("info")


@mcp.tool(description="Switch algorithm (0x2D). Names: " + ", ".join(ALGORITHMS) + "; or a numeric ID.")
def husky_set_algorithm(algorithm: str) -> dict:
    # Retried: a switch sent while the camera is still loading the last model can get a bad reply.
    return retry(cam.call, "set_algorithm", algorithm, tries=3)


@mcp.tool()
def husky_request(kind: Literal["all", "blocks", "arrows"] = "all", learned_only: bool = False,
                  id: int | None = None) -> dict:
    """Read results (0x20-0x28): INFO (count, learned_ids, frame) plus blocks/arrows."""
    return cam.call("request", kind, learned_only, id)


@mcp.tool()
def husky_learn(id: int) -> dict:
    """Learn whatever is in front of the camera now as ID `id` (0x36). One call = one sample."""
    return cam.call("learn", id)


@mcp.tool()
def husky_forget(confirm: bool = False) -> dict:
    """Wipe ALL learned data for the current algorithm (0x37). Ask the user first; pass confirm=true."""
    if not confirm:
        return {"ok": False, "status": "NOT_CONFIRMED", "hint": "ask the user, then call with confirm=true"}
    return cam.call("forget")


@mcp.tool()
def husky_set_name(id: int, name: str) -> dict:
    """Name a learned ID on the camera's screen (0x2F), max 20 ASCII chars."""
    return cam.call("set_name", id, name)


@mcp.tool()
def husky_text(text: str, x: int = 10, y: int = 10) -> dict:
    """Overlay text on the camera's screen (0x34). Screen is 320x240; max 20 chars."""
    return cam.call("text", text, x, y)


@mcp.tool()
def husky_clear_text() -> dict:
    """Clear the screen overlay (0x35)."""
    return cam.call("clear_text")


@mcp.tool()
def husky_photo() -> dict:
    """Save a photo to the camera's SD card (0x30)."""
    return cam.call("photo")


@mcp.tool()
def husky_screenshot() -> dict:
    """Save a screenshot (with overlays) to the camera's SD card (0x39)."""
    return cam.call("screenshot")


@mcp.tool()
def husky_save_model(slot: int) -> dict:
    """Save the current algorithm's learned model to SD-card slot `slot` (0x32)."""
    return cam.call("save_model", slot)


@mcp.tool()
def husky_load_model(slot: int) -> dict:
    """Load a learned model from SD-card slot `slot` into the current algorithm (0x33)."""
    return cam.call("load_model", slot)


@mcp.tool()
def husky_measure_fps(seconds: float = 3.0) -> dict:
    """Poll the camera for `seconds` (0.5-15) and report camera FPS and request latency (D10, R7)."""
    return cam.call("measure_fps", seconds)


@mcp.tool()
def husky_raw(hex: str, expect: int | None = None, timeout_ms: int | None = None,
              add_checksum: bool = False) -> dict:
    """Send raw bytes (e.g. '55 AA 11 00 2C 3C') and return every reply frame decoded (R9 probing)."""
    return cam.call("raw", hex, expect, timeout_ms, add_checksum)


# --- Training (§9.3 Training, D9) --------------------------------------------------


@mcp.tool()
def train_gesture(move: str, samples: int = 15, interval_s: float = 0.8, countdown_s: float = 3.0,
                  mode: str = "classification") -> dict:
    """Learn `samples` samples of a gesture (rock/paper/scissors/nothing or a numeric ID) in
    Object Classification. Shows a countdown on the camera's screen first; the person should hold the
    gesture in the play zone and shift it slightly between samples. Adds to existing samples
    (use husky_forget to start over). D9 suggests 10-20 samples per class from several hands.
    A name that isn't in the current gesture set is added with the next free ID.
    mode = any other camera mode (qr_code, barcode, tag, color, object, tracking, face) teaches a LABEL in that
    mode instead: hold the card/tag/object in the middle of the camera's view (fewer samples are fine, e.g. 3-5).
    There 'nothing' and 'unknown' are built in and can't be trained."""
    if trainer_busy():
        raise ToolError("the Train page (/train) is running a job; stop it there first")
    m = mode_or_error(mode)
    alg = camera_modes.algorithm(m)
    try:
        gid, name = label_set(m).resolve(move)
    except GestureError as e:
        raise ToolError(str(e)) from e
    samples = max(1, min(int(samples), 50))
    with cam.lock:
        hl = cam.live()
        cam.run = run = RunLog(f"train_{name}", tool="mcp", link=cam.desc,
                               settings={"move": name, "id": gid, "samples": samples,
                                         "interval_s": interval_s, "countdown_s": countdown_s})
        outcome, err, out = "ok", None, {}
        try:
            r = retry(hl.set_algorithm, alg)
            if not r.get("ok"):
                raise HuskyError(f"could not switch to {alg}: {r.get('status')}")
            for left in range(int(round(countdown_s)), 0, -1):
                hl.text(f"{name.upper()} {left}", 10, 10)
                time.sleep(1)
            accepted, failures = 0, Counter()
            for i in range(1, samples + 1):
                hl.text(f"{name.upper()} {i}/{samples}", 10, 10)
                time.sleep(interval_s)
                r = retry(hl.learn, gid)
                if r.get("ok"):
                    accepted += 1
                else:
                    failures[r.get("status", "?")] += 1
                    if r.get("status") == "UNSUPPORTED":
                        break  # firmware < 0.5.1: no point continuing
            hl.set_name(gid, name)
            hl.clear_text()
            info = hl.request("blocks").get("info", {})
            out = {"move": name, "id": gid, "mode": m, "accepted": accepted, "samples": samples,
                   "failures": dict(failures), "learned_ids": info.get("learned_ids"), "run_log": run.rel()}
            if failures.get("UNSUPPORTED"):
                out["hint"] = "camera firmware can't learn over serial (< 0.5.1); flash it (tools/flash_huskylens.py)"
            return out
        except Exception as e:
            outcome, err = "error", f"{type(e).__name__}: {e}"
            if isinstance(e, (HuskyError, OSError, RuntimeError)):
                cam.close()  # force a clean reconnect next call
                raise ToolError(f"training {name} failed: {e}") from e
            raise
        finally:
            run.end(outcome, summary=out, error=err)
            cam.run = None


@mcp.tool()
def read_gesture(window_s: float = 0.3, mode: str = "classification") -> dict:
    """What the camera sees now: a majority vote over `window_s` seconds of reads (§5). confidence = the winner's
    share of the votes; confident = at least 60 % of 3+ reads. mode = any camera mode (classification default:
    gestures named from the gesture set; qr_code, barcode, tag, color, object, tracking, face: the biggest thing in
    frame, named from that mode's labels, with its position, 'nothing' for an empty frame, 'unknown' if not learned).
    For a turn in a game, ask the player to hold still and use window_s about 0.6."""
    m = mode_or_error(mode)
    window_s = max(0.05, min(window_s, 5.0))
    if m != camera_modes.CLASSIFICATION:
        return camera_read(m, window_s)
    with cam.lock:
        hl = cam.get()
        ensure_algorithm(hl, CLASSIFICATION)
        return majority_read(hl, window_s, gsets())


@mcp.tool()
def gesture_set() -> dict:
    """The current gesture set (classification: gesture name -> camera ID), plus the label sets of the other camera
    modes under labels (mode -> {set, ids})."""
    return {**gsets().status(), "labels": {m: {"set": ls.name, "ids": dict(ls.ids)} for m, ls in all_label_sets().items()}}


def swap_gestures(name: str, gestures: list[str]) -> dict:
    """WIPE the camera's Object Classification data and name a new gesture set (bad names fail before the wipe)."""
    g = gsets()
    try:
        g.prepare(name, gestures)
    except GestureError as e:
        raise ToolError(str(e)) from e
    with cam.lock:
        hl = cam.live()  # the demo swap: survive a link dropped since the last call
        r = retry(hl.set_algorithm, CLASSIFICATION)
        if not r.get("ok"):
            raise ToolError(f"could not switch to object classification: {r.get('status')}")
        r = retry(hl.forget, tries=2)
        if not r.get("ok"):
            raise ToolError(f"wiping the camera failed: {r.get('status')}")
        out = g.start(name, gestures)
        hl.clear_text()
        hl.text(g.name[:20], 10, 10)
    return out


def swap_labels(mode: str, name: str, labels: list[str]) -> dict:
    """WIPE what the camera learned in ``mode`` and name a new label set (bad names fail before the wipe)."""
    if mode == camera_modes.CLASSIFICATION:
        return swap_gestures(name, labels)
    ls = label_set(mode)
    try:
        ls.prepare(name, labels)
    except GestureError as e:
        raise ToolError(str(e)) from e
    alg = camera_modes.algorithm(mode)
    with cam.lock:
        hl = cam.live()
        ensure_algorithm(hl, alg)
        r = retry(hl.forget, tries=2)
        if not r.get("ok"):
            raise ToolError(f"wiping the camera's {mode} data failed: {r.get('status')}")
        out = ls.start(name, labels)
        for lbl, i in ls.ids.items():
            hl.set_name(i, lbl)
        hl.clear_text()
        hl.text(f"{mode} {ls.name}"[:20], 10, 10)
    return out


# --- Train page (/train): tools/train_ui.py's page and trainer on this server's camera link -----------
# Agreed 2026-11-21 (not in the design doc): one program, so training no longer means stopping the server.

_trainer = None


class TrainHost:
    """What the shared trainer may use: the server's camera (under cam.lock), its gesture set, and a veto."""

    cam = cam

    @property
    def fake(self) -> bool:
        return cam.kind == "fake"

    @staticmethod
    def gestures() -> dict[str, int]:
        return gsets().ids

    @staticmethod
    def blocked() -> str | None:
        if _rt is not None and _rt.running:
            return f"A game is running ({_rt.name}): training is paused until it ends (stop_machine)."
        return None


def trainer():
    """The Train page's worker, started on the first request to /train."""
    global _trainer
    if _trainer is None:
        import train_ui

        _trainer = train_ui.Trainer(False, None, None, shared=TrainHost())
        _trainer.start()
    return _trainer


def trainer_busy() -> bool:
    return _trainer is not None and _trainer.busy()


TRAIN_URI = "ui://rps-bot/train"


def train_page(source: str = "http") -> str:
    """The Train page; source "mcp" makes it an MCP App that calls train_state / train_action through the host."""
    import train_ui

    return train_ui.PAGE.replace("__SOURCE__", source)


@mcp.resource(TRAIN_URI, name="train", title="Gesture training", mime_type=game_view.MIME,
              description="Train the camera's gestures: per-class training, a live 'camera sees' readout, accuracy test.")
def train_resource() -> str:
    return train_page("mcp")


@mcp.tool(meta={"ui": {"resourceUri": TRAIN_URI}, "ui/resourceUri": TRAIN_URI})
@guard
def show_train() -> dict:
    """Open the gesture-training panel in the chat (the same page as /train): one row per gesture in the current set
    with a Train button and sample count, what the camera sees right now, and a 30-throw accuracy test. The person
    drives it with the buttons, so you don't call train_gesture while it's open. It pauses while a game runs and
    follows gesture swaps. Call it once per chat (each call opens another panel)."""
    return json.loads(trainer().snapshot())


@mcp.tool(meta={"ui": {"resourceUri": TRAIN_URI, "visibility": ["app"]}})
@guard
def train_state() -> dict:
    """For the training panel to poll (not for the model)."""
    return json.loads(trainer().snapshot())


@mcp.tool(meta={"ui": {"resourceUri": TRAIN_URI, "visibility": ["app"]}})
@guard
def train_action(action: str, body: dict | None = None) -> dict:
    """For the training panel's buttons (not for the model): train / test / stop / forget / save / load / settings /
    player."""
    code, out = trainer().handle(action, body or {})
    return out if code == 200 else {"error": out.get("error", f"HTTP {code}")}


# --- Fair randomness for machines and chat --------------------------------------------


@mcp.tool()
def random_number(low: int = 1, high: int = 10, avoid: int | None = None) -> dict:
    """A fair random integer in [low, high] (secrets). avoid: re-draw if it equals this (e.g. no ties in
    higher-or-lower). Use this for anything a game outcome depends on; don't pick numbers yourself."""
    if high < low:
        raise ToolError("high must be >= low")
    if avoid is not None and low == high == avoid:
        raise ToolError("nothing left to draw once `avoid` is excluded")
    while True:
        n = low + secrets.randbelow(high - low + 1)
        if n != avoid:
            return {"value": n, "low": low, "high": high}


# --- State machines (machine.py, machine_runtime.py): games are data Claude edits while they run ------

FALLBACK_MACHINES = ROOT / "server" / "fallback_machines"  # pre-written, tested games for when a live one fails
_rt: Runtime | None = None


def machine_reader(window_s: float) -> dict:
    """Camera gesture read for machine events: a majority vote over window_s, named from the gesture set."""
    with cam.lock:
        hl = cam.get()
        ensure_algorithm(hl, CLASSIFICATION)
        return majority_read(hl, max(0.05, min(window_s, 3.0)), gsets())


def camera_read(mode: str, window_s: float) -> dict:
    """A read in any detection mode (camera_modes.py), named from that mode's label set."""
    with cam.lock:
        hl = cam.get()
        ensure_algorithm(hl, camera_modes.algorithm(mode))
        return camera_modes.read(hl, mode, max(0.05, min(window_s, 3.0)), label_set(mode).names())


def get_runtime() -> Runtime:
    """The machine runtime on the current game (built on first use, like the game)."""
    global _rt
    game = get_game()
    if _rt is None or _rt.env is not game:
        if _rt is not None:
            _rt.stop()
        _rt = Runtime(game, reader=machine_reader, camera=camera_read,
                      store=MachineStore(data_dir() / "machines", FALLBACK_MACHINES))
    return _rt


def machine_ctx() -> Context:
    game = get_game()
    return Context(gestures=set(gsets().ids), labels={m: set(ls.ids) for m, ls in all_label_sets().items() if ls.ids},
                   moves={m["name"] for m in game.list_moves()},
                   sequences={s["name"] for s in game.store.get("sequences")})


def gesture_plan(m: dict, swap: bool) -> dict | None:
    """Check (or swap) what the camera knows for a machine: its gestures (classification) or its labels (any other
    camera mode)."""
    mode = camera_mode(m)
    if mode != camera_modes.CLASSIFICATION:
        return label_plan(m, mode, swap)
    need = m.get("gestures")
    if not need:
        return None
    ids = gsets().ids
    missing = [g for g in need if g not in ids]
    if swap:
        out = swap_gestures(m["name"], need)
        return {"swapped": True, "camera_ids": out["gestures"],
                "next": [f"train_gesture('{g}')" for g in out["gestures"]] + ["read_gesture to test each",
                                                                              f"start_machine('{m['name']}')"]}
    if missing:
        raise ToolError(f"machine {m['name']!r} needs the gestures {need} but the camera set is {gsets().name!r} "
                        f"{list(ids)}; pass swap_gestures=true (WIPES the camera's gesture training; then train each "
                        "gesture and start again)")
    return None


def label_plan(m: dict, mode: str, swap: bool) -> dict | None:
    need = (m.get("camera") or {}).get("labels")
    ls = label_set(mode)
    if swap and need:
        out = swap_labels(mode, m["name"], need)
        return {"swapped": True, "camera_mode": mode, "camera_ids": out["gestures"],
                "next": [f"train_gesture('{g}', mode='{mode}')" for g in out["gestures"]]
                + [f"read_gesture(mode='{mode}') to test each", f"start_machine('{m['name']}')"]}
    used = {ev[4:] for st in m["states"].values() for ev in st["on"] if ev.startswith("see:")}
    named = set(need or []) | set(ls.ids)
    missing = sorted(g for g in (set(need or []) | used)
                     if g not in ls.ids and g not in camera_modes.RESERVED and not camera_modes.ID_LABEL_RE.match(g))
    if missing:
        how = ("pass swap_gestures=true (WIPES the camera's " + mode + " data and names the labels; then train each "
               "and start again)") if need else ('declare them with "camera": {"mode": "' + mode + '", "labels": [...]} '
                                                 "and pass swap_gestures=true, or train_gesture(label, mode=...) each")
        raise ToolError(f"machine {m['name']!r} reads {missing} in {mode} mode but the camera's {mode} labels are "
                        f"{sorted(named - set(missing)) or 'empty'}; {how}")
    return None


@mcp.tool()
@guard
def define_machine(machine: dict, swap_gestures: bool = False) -> dict:
    """Create or replace a state machine (a game) from JSON, validated first: unknown states/gestures/actions/functions,
    unreachable states, dead ends without an exit and bad conditions are rejected with a message and nothing is saved.
    Call machine_reference first for the format. A machine declaring "gestures": [...] needs those on the camera:
    swap_gestures=true WIPES the camera's gesture training, names the new set (IDs follow the list order, then
    'nothing'), and you then train_gesture each one before start_machine. Redefining the RUNNING machine doesn't
    change it: use patch_machine for live edits. Saved to <data>/machines/ (a fallback's name gets a user copy that shadows it)."""
    rt = get_runtime()
    m = validate(machine, machine_ctx())
    plan = gesture_plan(m, swap_gestures)
    rt.store.save(m)
    out = {"machine": m["name"], "states": list(m["states"]), "initial": m["initial"], "saved": True,
           "running": rt.running and rt.name == m["name"]}
    if out["running"]:
        out["note"] = "this machine is running with its OLD definition; stop_machine + start_machine, or use patch_machine"
    return {**out, **(plan or {})}


@mcp.tool()
@guard
def patch_machine(name: str, ops: list[dict], goto: str | None = None) -> dict:
    """Edit a machine, live if it's running. ATOMIC: all ops apply and validate, or none do and the running machine is
    untouched. Ops (each an object with "op"):
      {"op":"set_state","state":s,"value":{on_enter,on,timeout_ms,final}}  add or replace a whole state
      {"op":"remove_state","state":s}
      {"op":"set_handler","state":s,"event":"gesture:up","handlers":[{if,do,to},...]}  replace one event's handlers
      {"op":"add_handler","state":s,"event":e,"handler":{if,do,to},"index":i?}        add one (default: last)
      {"op":"remove_handler","state":s,"event":e}
      {"op":"set_on_enter","state":s,"actions":[...]}   {"op":"set_timeout","state":s,"ms":n|null}
      {"op":"set_vars","vars":{...},"live":true}  change defaults (and the live values when running, default true)
      {"op":"remove_vars","names":[...]}  {"op":"set_initial","state":s}  {"op":"set_settings","settings":{...}}  {"op":"set_view","view":{"hide":[...],"headline":[...]}}
    A running machine keeps its current state and variables, and uses the new handlers from the next event. Removing
    the state it is in needs goto='<state>' (runs that state's on_enter). 'Changing the rules' is a patch."""
    rt = get_runtime()
    base = rt.store.get(name)
    new, notes = rt.patch(base, ops, machine_ctx(), goto)
    rt.store.save(new)
    return {"machine": name, "applied": notes, "states": list(new["states"]),
            "running": rt.running and rt.name == name}


@mcp.tool()
@guard
def get_machine(name: str) -> dict:
    """A machine's full JSON (the running definition if it is running, else the saved one)."""
    rt = get_runtime()
    if rt.running and rt.name == name and rt.machine:
        return rt.machine
    return validate(rt.store.get(name), machine_ctx())


@mcp.tool()
@guard
def list_machines() -> list[dict]:
    """Saved and fallback machines: name, source (fallback/user), description, gestures needed, states, running."""
    rt = get_runtime()
    out = []
    for n, source in rt.store.names().items():
        try:
            m = rt.store.get(n)
            out.append({"name": n, "source": source, "description": m.get("description", ""),
                        "gestures": m.get("gestures", []), "camera": (m.get("camera") or {}).get("mode", "classification"),
                        "states": list(m.get("states", {})),
                        "running": rt.running and rt.name == n})
        except MachineError as e:
            out.append({"name": n, "source": source, "error": str(e)})
    return out


@mcp.tool()
@guard
def delete_machine(name: str) -> dict:
    """Delete a user machine (a fallback with that name comes back). Fallbacks can't be deleted."""
    rt = get_runtime()
    if rt.running and rt.name == name:
        raise ToolError(f"{name!r} is running; stop_machine first")
    return {"machine": name, "result": rt.store.delete(name)}


@mcp.tool()
@guard
def start_machine(name: str, vars: dict | None = None, swap_gestures: bool = False) -> dict:
    """Run a machine on the server's own loop (stops any running one). The server handles camera gestures, timers and
    transitions itself, so you are NOT in the per-turn loop: start it, then watch with machine_state, steer with poke,
    change it with patch_machine. vars override the machine's initial variables (e.g. rps takes
    {"mode": "fair", "player": "guest", "match": true, "best_of": 3}). If the camera lacks the gestures the machine
    declares this refuses; swap_gestures=true WIPES the camera's gesture training and names the set, and does NOT start:
    train each gesture, then start_machine again."""
    if trainer_busy():
        raise ToolError("the Train page (/train) is running a job; stop it there (or let it finish) first")
    rt = get_runtime()
    m = validate(rt.store.get(name), machine_ctx())
    plan = gesture_plan(m, swap_gestures)
    if plan:
        return plan
    started = rt.start(m, vars)
    return {**started, "status": rt.status, "hint": "machine_state shows the state, vars and recent events"}


@mcp.tool()
@guard
def stop_machine() -> dict:
    """Stop the running machine now and relax the hand (NFR-09)."""
    rt = get_runtime()
    was = rt.stop()
    return {"stopped": was, **{k: v for k, v in rt.snapshot(5).items() if k in ("machine", "status", "state", "vars")}}


@mcp.tool()
@guard
def machine_state(events: int = 20) -> dict:
    """The running (or last) machine: status (running/finished/stopped/error), current state, vars, seconds in the
    state and until its timer, the last `events` events (gestures, timers, pokes, and what the robot said/showed/
    emitted: entries with "output": true and event speak/show/emit) and transitions, warnings (soft action failures), and the
    camera's gesture set. Poll this to follow a game you started."""
    rt = get_runtime()
    return {**rt.snapshot(max(1, min(int(events), 100))), "gesture_set": gsets().status()}


# --- Live game view (MCP App + HTTP page; server/game_view.py) -------------------------

_UI = {"ui": {"resourceUri": game_view.URI}, "ui/resourceUri": game_view.URI}   # current key + the older flat one


@mcp.resource(game_view.URI, name="game-view", title="Live game view", mime_type=game_view.MIME,
              description="Draws the running state machine: its graph with the current state lit, timer, vars, events.")
def game_view_resource() -> str:
    return game_view.page("mcp")


@mcp.tool(meta=_UI)
@guard
def show_game() -> dict:
    """Open the live game view in the chat: the running machine's state graph with the current state lit, its timer,
    vars (minus the machine's view.hide) and recent events, updating on its own while the game runs. Works for ANY
    machine, including one you just wrote. Call it once (each call opens another panel); it keeps up with starts and
    patches. For the projector, the same view is at /view on the --http server or the --view side server."""
    rt = get_runtime()
    return game_view.payload(rt, None, 40, gsets().status())


@mcp.tool(meta={"ui": {"resourceUri": game_view.URI, "visibility": ["app"]}})
@guard
def game_view_state(rev: int | None = None, events: int = 40) -> dict:
    """For the live game view to poll (not for the model): the snapshot, plus the definition if it changed since rev."""
    return game_view.payload(get_runtime(), rev, events, gsets().status())


@mcp.tool()
@guard
def poke(payload: Any = None) -> dict:
    """Send the running machine a `poke` event (optionally with a JSON payload, readable as $payload). Use it to steer
    a game from chat: a state's "poke" handlers decide what happens."""
    return get_runtime().poke(payload)


@mcp.tool()
def machine_reference() -> dict:
    """The machine format in one object: states, events, handlers, every action, the expression language and the
    function library (rps.*) with arguments. Read this before writing or patching a machine."""
    return reference()


# --- Hardware (§9.3): hand, LEDs, fill light, voice, speech ------------------------


@mcp.tool()
@guard
def hand_servo(finger: str, value: float) -> dict:
    """Move one finger, leaving the others. finger: index/middle/ring_little or 0-2 (no thumb). value: 0 closed .. 1 open
    (mapped onto the full servo travel)."""
    return hw().servo(finger, value)


@mcp.tool()
@guard
def hand_pose(fingers: list[float], ms: int = 150) -> dict:
    """Pose the three fingers [index, middle, ring+little], each 0 closed .. 1 open, ramping over `ms`. No thumb.
    A finger held closed more than 5 s is relaxed automatically (NFR-09); the middle alone open is refused.
    Shapes and idioms: machine_reference()['hand']."""
    return hw().pose(fingers, ms)


@mcp.tool()
@guard
def hand_relax() -> dict:
    """Open the hand, then turn the servo PWM off. The geared servos hold position without a pulse, so relaxing
    alone would leave the fingers parked where they were; this drives them open first."""
    return hw().relax()


@mcp.tool()
@guard
def hand_pose_us(us: list[int], ms: int = 0) -> dict:
    """Low-level batch: drive channels CH0 upwards to raw pulse widths (500-2500 µs) in ONE firmware command.
    us is 1-3 values [index, middle, ring+little]; ms=0 writes them all together, ms>0 ramps them in step.
    No 0..1 mapping and no pose guards -- this is the raw API. Prefer it over repeated hand_drive_us calls:
    one round trip instead of N, so the fingers move together."""
    return hw().drive_pose_us(us, ms)


@mcp.tool()
@guard
def hand_drive_us(finger: str, us: int) -> dict:
    """Drive one finger to a raw pulse width (500-2500 µs, the full MG90S travel), bypassing the 0..1 mapping.
    There is no calibration: hand_pose/hand_servo map 1 = open = 500 µs and 0 = closed = 2500 µs directly."""
    return hw().drive_us(finger, us)


@mcp.tool()
@guard
def led_fill(colour: str, brightness: float | None = None) -> dict:
    """Fill the LED strip with a colour ('#rrggbb'), optional brightness 0-1."""
    return hw().led_fill(colour, brightness)


@mcp.tool()
@guard
def led_countdown(beats: int, period_ms: int, colours: list[str] | None = None) -> dict:
    """Run the on-device LED countdown: `beats` beats of `period_ms`, cycling through `colours`."""
    return hw().led_countdown(beats, period_ms, colours)


@mcp.tool()
@guard
def fill_light(on: bool) -> dict:
    """Switch the relay fill light on or off."""
    return hw().fill_light(on)


@mcp.tool()
@guard
def voice_play(ms: int) -> dict:
    """Play the ISD1820 recording for `ms` milliseconds (it holds PLAYL; it can only start from the beginning)."""
    return hw().voice_play(ms)


@mcp.tool()
@guard
def voice_record(ms: int) -> dict:
    """Record on the ISD1820 for `ms` milliseconds (overwrites its one recording)."""
    return hw().voice_record(ms)


@mcp.tool()
@guard
def speak(text: str) -> dict:
    """Say something on the laptop speaker (the audience hears it). Never say a player's mode or that the robot
    is rigged. Doesn't block."""
    return hw().speak(text)


# --- Game (§9.3): moves, rules, sequences, players, play, score, banter ------------


@mcp.tool()
@guard
def list_moves() -> list[dict]:
    """All moves: name, fingers [index, middle, ring+little] (0 closed..1 open), LED colour, husky_id."""
    return get_game().list_moves()


@mcp.tool()
@guard
def define_move(name: str, fingers: list[float], led: str, husky_id: int | None = None) -> dict:
    """Create or update a move (FR-11). fingers: four values 0..1. led: '#rrggbb'. husky_id: the HuskyLens
    Object Classification ID if it should be recognised from the human (unique; 4 is 'nothing'). Add rules
    with define_rule or the new move never gets thrown."""
    return get_game().define_move(name, fingers, led, husky_id)


@mcp.tool()
@guard
def delete_move(name: str) -> dict:
    """Delete a move and every rule that mentions it (even rock/paper/scissors; load_ruleset restores them)."""
    return get_game().delete_move(name)


@mcp.tool()
@guard
def perform_move(name: str) -> dict:
    """Show a move on the hand and LEDs, then relax after 2 s."""
    return get_game().perform_move(name)


@mcp.tool()
@guard
def define_sequence(name: str, steps: list[dict]) -> dict:
    """Create or replace a behaviour sequence (D20). Steps: {"pose": [index, middle, ring+little] 0..1, "ms": n}, {"led": "#rrggbb"},
    {"voice": "play", "ms": n}, {"wait": ms}, {"relay": bool}, {"repeat": n} (plays the steps since the start or the
    previous repeat n times in total). Timed steps are at least 60 ms; total at most 10 s including repeats;
    repeat at most 10; no finger closed more than 5 s. Invalid values are rejected."""
    return get_game().define_sequence(name, steps)


@mcp.tool()
@guard
def list_sequences() -> list[dict]:
    """All sequences with their steps, length and where they are attached."""
    return get_game().list_sequences()


@mcp.tool()
@guard
def play_sequence(name: str) -> dict:
    """Play a sequence now. The hand relaxes at the end."""
    return get_game().play_sequence(name)


@mcp.tool()
@guard
def delete_sequence(name: str) -> dict:
    """Delete a sequence (and detach it from any event)."""
    return get_game().delete_sequence(name)


@mcp.tool()
@guard
def attach_sequence(event: Literal["on_win", "on_loss", "on_reveal"], name: str | None, player: str | None = None) -> dict:
    """Play sequence `name` after a round: on_win = the robot wins, on_loss = the robot loses, on_reveal = every
    round. Global, or only for `player`. name=null detaches."""
    return get_game().attach_sequence(event, name, player)


@mcp.tool()
@guard
def list_rules() -> list[dict]:
    """The win rules: winner beats loser with a verb."""
    return get_game().list_rules()


@mcp.tool()
@guard
def define_rule(winner: str, loser: str, verb: str = "beats") -> dict:
    """Add (or re-word) a rule: `winner` <verb> `loser` (FR-12). Both moves must exist; contradictions
    (the loser already beats the winner) are rejected."""
    return get_game().define_rule(winner, loser, verb)


@mcp.tool()
@guard
def delete_rule(winner: str, loser: str) -> dict:
    """Remove the rule 'winner beats loser'."""
    return get_game().delete_rule(winner, loser)


@mcp.tool()
@guard
def load_ruleset(name: str = "classic") -> dict:
    """Reset the rules to the classic rock/paper/scissors (restoring those three moves if deleted)."""
    return get_game().load_ruleset(name)


@mcp.tool()
@guard
def register_player(name: str, face_id: int | None = None) -> dict:
    """PREP ONLY (D10): learn a person's face as a new player ahead of the demo, using the next free face ID.
    Have them look at the camera first. Not used at the table. Refuses while a machine is running."""
    _no_machine_running("register_player")
    return get_game().register_player(name, face_id)


@mcp.tool()
@guard
def identify_player(check_bribe: bool = False) -> dict:
    """Setup scan: face recognition -> the known player, or a stranger (unknown face or none). Counts spectators.
    check_bribe also looks for the QR bribe card. Returns the player and their mode (secret: don't say it).
    Refuses while a machine is running: a machine scans faces itself with its identify action (rps: vars.identify)."""
    _no_machine_running("identify_player")
    return get_game().identify_player(check_bribe)


def _no_machine_running(tool: str) -> None:
    """Face tools switch the camera off gestures (D10: setup only), so they never run under a live machine."""
    if _rt is not None and _rt.running:
        raise ToolError(f"{tool} can't run while machine {_rt.name!r} is running (it would switch the camera off "
                        "gestures mid-game). stop_machine first, or scan inside the machine with an identify action")


@mcp.tool()
@guard
def set_player_mode(name: str, mode: str) -> dict:
    """Set a player's mode: fair, predict, rigged_win, rigged_lose (alias mercy), grudge, bribery, bluff,
    sore_loser. 'guest' and 'stranger' are valid names. The mode is secret from the audience."""
    return get_game().set_player_mode(name, mode)


@mcp.tool()
@guard
def list_players() -> list[dict]:
    """Players with mode, record and their last 10 throws."""
    return get_game().list_players()


@mcp.tool()
@guard
def play_round(mode: str | None = None, player: str | None = None) -> dict:
    """FALLBACK ONLY: to play RPS use start_machine('rps'), which the live game view shows; this old engine doesn't.
    Play one round now: LED countdown, hand pump, throw, read the human, score, banter (spoken). Uses the
    identified player's mode unless `mode` is given. Returns the result (mode and timings are for you only).
    On an unreadable throw it replays up to twice, then reports outcome 'no_read'."""
    need_rps()
    return get_game().play_round(mode, player)


@mcp.tool()
@guard
def play_match(best_of: int = 5, mode: str | None = None, player: str | None = None) -> dict:
    """FALLBACK ONLY: use start_machine('rps', vars={"match": true, "best_of": 5}), which the live game view shows.
    Play rounds until someone has a majority of `best_of` (odd) wins; draws and unreadable rounds don't count."""
    need_rps()
    return get_game().play_match(best_of, mode, player)


@mcp.tool()
@guard
def get_score(player: str | None = None) -> dict:
    """Session score (robot / human / draws) and each player's record."""
    return get_game().get_score(player)


@mcp.tool()
@guard
def reset_score(scope: str = "session", confirm: bool = False) -> dict:
    """scope: 'session', a player's name, or 'all' (every player's record; needs confirm=true: ask the user)."""
    return get_game().reset_score(scope, confirm)


@mcp.tool()
@guard
def set_vision_source(name: Literal["huskylens", "mediapipe"]) -> dict:
    """Choose what reads the human's throw. mediapipe (D15 fallback) isn't built yet and will say so."""
    return get_game().set_vision_source(name)


@mcp.tool()
@guard
def banter_preview(state: dict | None = None) -> dict:
    """Preview a banter line for a game state (keys: outcome robot/human/draw, player, robot, human, verb,
    robot_score, human_score, streak, streak_by, family, ...). Doesn't use up the line."""
    return get_game().banter_preview(state)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fake", action="store_true", help="simulated camera (no hardware)")
    ap.add_argument("--link", choices=("auto", "usb", "bridge", "serial"), help="default: $RPSBOT_LINK or auto")
    ap.add_argument("--port", help="serial port (default: auto-detect)")
    ap.add_argument("--baud", type=int)
    ap.add_argument("--speak", action="store_true", help="speak banter on the laptop (off by default; or RPSBOT_SPEAK=1)")
    ap.add_argument("--data", help="game data directory (default server/data, or server/data/fake with --fake)")
    ap.add_argument("--hand", choices=HAND_MODES, help="hardware gameplay (real), software gameplay (sim: real camera, "
                    "simulated hand/LEDs), or auto-detect (default: $RPSBOT_HAND or auto)")
    ap.add_argument("--http", nargs="?", const="127.0.0.1:8770", metavar="HOST:PORT",
                    help="serve MCP over streamable HTTP at /mcp instead of stdio (default 127.0.0.1:8770); "
                         "needs a token (--token, $RPSBOT_TOKEN, or one is generated and printed)")
    ap.add_argument("--view", nargs="?", const="127.0.0.1:8771", metavar="HOST:PORT",
                    help="stdio mode: also serve the live game view at http://HOST:PORT/view for a projector and "
                         "gesture training at /train (default 127.0.0.1:8771; no token, keep it on localhost). "
                         "--http serves both already")
    ap.add_argument("--token", help="--http: the shared secret clients must send (default $RPSBOT_TOKEN, e.g. from .env)")
    ap.add_argument("--no-open", action="store_true",
                    help="--http: don't open the live game view in the browser at start-up (or RPSBOT_OPEN=0)")
    args = ap.parse_args()
    if args.fake:
        cam.kind = "fake"
    elif args.link:
        cam.kind = args.link
    if args.speak:
        OPTIONS["speak"] = True
    OPTIONS["data_dir"] = args.data
    if args.hand:
        OPTIONS["hand"] = args.hand
    cam.port = args.port or cam.port
    cam.baud = args.baud or cam.baud
    if args.http:
        serve_http(args.http, args.token or os.environ.get("RPSBOT_TOKEN"),
                   open_view=not args.no_open and os.environ.get("RPSBOT_OPEN", "1") != "0")
    else:
        view = args.view or os.environ.get("RPSBOT_VIEW")
        if view:
            game_view.serve_side(view, lambda rev, events: game_view.payload(get_runtime(), rev, events,
                                                                                  gsets().status()),
                                 train=(trainer, train_page))
            print(f"rps-bot: live game view on http://{view}/view, gesture training on http://{view}/train",
                  file=sys.stderr)
        mcp.run("stdio")  # connects lazily on the first tool call


class TokenGate:
    """ASGI middleware: every HTTP request must carry the token, as `Authorization: Bearer <token>` or `?key=<token>`
    (the query form is for clients that can't set headers, e.g. a claude.ai custom connector).

    The live view is often on a projector, so its page drops ?key= from the address bar on load. Opening /view or
    /train with the key also sets an HttpOnly, SameSite=Strict cookie that is accepted on /view and /train paths, so a
    reload still works and the view's Train link opens without the key (user decision 2026-11-21). The cookie never
    authorises /mcp: that stays header or ?key= only."""

    COOKIE = "rpsbot_view"

    def __init__(self, app, token: str):
        self.app, self.token = app, token

    def check(self, scope) -> str | None:
        """How the request proved the token: "header", "key", "cookie", or None."""
        import hmac
        from http.cookies import SimpleCookie
        from urllib.parse import parse_qs

        headers = dict(scope.get("headers") or [])
        auth = headers.get(b"authorization", b"").decode("latin-1")
        if auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].strip(), self.token):
            return "header"
        keys = parse_qs(scope.get("query_string", b"").decode("latin-1")).get("key", [])
        if any(hmac.compare_digest(k, self.token) for k in keys):
            return "key"
        if self.cookie_path(scope):
            jar = SimpleCookie()
            try:
                jar.load(headers.get(b"cookie", b"").decode("latin-1"))
            except Exception:
                return None
            c = jar.get(self.COOKIE)
            if c is not None and hmac.compare_digest(c.value, self.token):
                return "cookie"
        return None

    @staticmethod
    def cookie_path(scope) -> bool:
        path = scope.get("path", "")
        return any(path == p or path.startswith(p + "/") for p in ("/view", "/train"))

    def ok(self, scope) -> bool:
        return self.check(scope) is not None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope.get("path", "").startswith("/.well-known/"):
            # OAuth discovery (claude.ai probes this before connecting): a 401 here reads as "this server needs an
            # OAuth login", and the connector gives up. A plain 404 says "no OAuth", so it falls back to the URL's ?key=.
            await send({"type": "http.response.start", "status": 404,
                        "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": b'{"error": "not found"}'})
            return
        how = self.check(scope)
        if how is None:
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json"), (b"www-authenticate", b"Bearer")]})
            await send({"type": "http.response.body", "body": b'{"error": "missing or wrong token"}'})
            return
        if how == "key" and scope.get("path") in ("/view", "/train") and all(ch.isalnum() or ch in "-._~" for ch in self.token):
            headers = dict(scope.get("headers") or [])
            secure = scope.get("scheme") == "https" or headers.get(b"x-forwarded-proto") == b"https"
            cookie = (f"{self.COOKIE}={self.token}; Path=/; HttpOnly; SameSite=Strict"
                      + ("; Secure" if secure else "")).encode("latin-1")

            async def send_with_cookie(msg):
                if msg["type"] == "http.response.start":
                    msg = {**msg, "headers": [*msg.get("headers", []), (b"set-cookie", cookie)]}
                await send(msg)

            await self.app(scope, receive, send_with_cookie)
            return
        await self.app(scope, receive, send)


def open_when_listening(host: str, port: int, url: str, timeout: float = 15.0) -> None:
    """Open ``url`` in the default browser once the server accepts connections (a background thread)."""
    import socket
    import webbrowser

    def wait_then_open():
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                with socket.create_connection((host, port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.2)
        else:
            return
        webbrowser.open(url)

    threading.Thread(target=wait_then_open, daemon=True, name="open-view").start()


def serve_http(bind: str, token: str | None, open_view: bool = False) -> None:
    """Streamable-HTTP MCP at http://HOST:PORT/mcp behind TokenGate. Keep HOST at 127.0.0.1 and expose it with a
    tunnel (cloudflared): the tunnel gives HTTPS, the token gives auth. DNS-rebinding protection is off because it
    rejects the tunnel's public Host header; the token does that job (a browser page can't attach it)."""
    import uvicorn
    from mcp.server.transport_security import TransportSecuritySettings

    host, _, port = bind.rpartition(":")
    host = host or "127.0.0.1"
    if not token:
        token = secrets.token_urlsafe(24)
        print(f"rps-bot: no --token / RPSBOT_TOKEN (.env) given; generated one for this run:\n  {token}", file=sys.stderr)
    if len(token) < 16:
        sys.exit("rps-bot: the token must be at least 16 characters")
    from starlette.responses import HTMLResponse, JSONResponse

    @mcp.custom_route("/view", methods=["GET"])
    async def view_page(request):  # token-gated by TokenGate like everything else: open /view?key=<token>
        return HTMLResponse(game_view.page("http"), headers={"Cache-Control": "no-store"})

    @mcp.custom_route("/view/state", methods=["GET"])
    async def view_state(request):
        q = request.query_params
        try:
            body = game_view.payload(get_runtime(), int(q["rev"]) if q.get("rev") else None, int(q.get("events", 40)),
                                    gsets().status())
            return JSONResponse(json.loads(json.dumps(body, default=str)), headers={"Cache-Control": "no-store"})
        except Exception as e:
            return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=500)

    from starlette.responses import Response

    @mcp.custom_route("/train", methods=["GET"])
    async def train_view(request):  # token-gated: open /train?key=<token>
        return HTMLResponse(train_page(), headers={"Cache-Control": "no-store"})

    @mcp.custom_route("/train/api/state", methods=["GET"])
    async def train_state(request):
        return Response(trainer().snapshot(), media_type="application/json", headers={"Cache-Control": "no-store"})

    @mcp.custom_route("/train/api/{action}", methods=["POST"])
    async def train_action(request):
        try:
            body = json.loads(await request.body() or b"{}")
        except ValueError:
            return JSONResponse({"error": "bad json"}, status_code=400)
        code, out = trainer().handle(request.path_params["action"], body if isinstance(body, dict) else {})
        return JSONResponse(out, status_code=code)

    app = mcp.streamable_http_app(
        host=host, transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    print(f"rps-bot: MCP over HTTP on http://{host}:{port}/mcp (token required); "
          f"live game view at http://{host}:{port}/view?key=<token>, "
          f"gesture training at http://{host}:{port}/train?key=<token>", file=sys.stderr)
    if open_view:  # the page drops the key from its address bar on load (it's often on a projector)
        local = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
        open_when_listening(local, int(port), f"http://{local}:{port}/view?key={quote(token)}")
        print("rps-bot: opening the live game view in your browser (--no-open to skip)", file=sys.stderr)
    uvicorn.run(TokenGate(app, token), host=host, port=int(port), log_level="warning")


if __name__ == "__main__":
    main()
