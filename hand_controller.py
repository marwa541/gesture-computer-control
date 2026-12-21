"""
Hand Gesture Controller (Windows)
=================================
Runs in the background. The camera stays OFF (light off) until you say a command.

VOICE (works offline, nothing is sent to the internet). Always start with "computer":
  "computer light"     ->  camera turns on; RIGHT hand pinch + move up/down = BRIGHTNESS
  "computer sound"     ->  camera turns on; LEFT  hand pinch + move up/down = VOLUME
  "computer close"     ->  closes the window you are on, right away
  "computer minimize"  ->  minimizes the window you are on, right away

The camera turns off again 5 seconds after your hand leaves the view.

Snaps work any time (the mic hears the click, the camera sees which hand). If the camera
is off, the click turns it on for about a second to see which hand is raised, then off again:
  RIGHT hand snap -> close the window you are on
  LEFT  hand snap -> minimize the window you are on

A small blue icon sits in the system tray (bottom-right, near the clock).
Right-click it to Pause, Quit, or turn "Start with Windows" on/off.

Run with  --show  to see the camera view while it's on (useful for testing).
"""

import argparse
from types import SimpleNamespace as P
import ctypes
import json
import logging
import math
import os
import queue
import sys
import threading
import time
import urllib.request
import zipfile

# Without this, Windows' camera system (MSMF) can take 5-10 seconds to open the webcam.
os.environ.setdefault("OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS", "0")
import cv2  # noqa: E402
import numpy as np
import mediapipe as mp
from mediapipe.tasks.python import BaseOptions, vision

# --------------------------------------------------------------------------------------
# Settings you can change
# --------------------------------------------------------------------------------------
CAMERA_OFF_AFTER = 5.0   # seconds without a hand in view before the camera turns off
MAX_FPS = 20             # camera pictures checked per second (lower = less CPU)
SHOW_BRIGHTNESS_BAR = False # show a Windows-style brightness pop-up when the light changes
TAP_COUNT = 3            # table taps needed to turn the camera on
TAP_GAP = (0.12, 0.8)    # seconds allowed between one knock and the next
TAP_LOUD = 8.0           # a knock must be this many times louder than the background

PINCH_ON = 0.30          # thumb-index distance (relative to hand size) to START a pinch
PINCH_OFF = 0.45         # distance to END a pinch
PINCH_GAIN = 2.2         # how fast the value changes when you move your hand
PINCH_DEADZONE = 0.01    # ignore tiny hand jitter (fraction of the screen height)

# Snap = the microphone hears a sharp click AND the camera saw that hand's thumb and
# middle finger touching just before it. That decides which hand snapped.
SNAP_CONTACT = 0.55      # thumb-middle distance that counts as "touching" (snap ready)
SNAP_HAND_WINDOW = 0.8   # the touch must be at most this many seconds before the click
SNAP_SOUND_MIN = 0.08    # how loud the click must be (0..1). Raise it if noises trigger snaps.
SNAP_SOUND_RATIO = 10.0  # how much louder than the background noise the click must be
SNAP_COOLDOWN = 1.0      # seconds before another snap can trigger
SNAP_ALONE = 0.7         # quiet needed after a snap (or a double-snap) before it counts
SNAP_NO_TYPING = 1.0     # ignore clicks for this many seconds after you type or use the mouse
SNAP_CAMERA_ON_SLACK = 0.25 # while the camera is on (and sees your hand) a snap may match less closely
DOUBLE_SNAP_SLACK = 0.1     # each of the two snaps that turn the camera on may match this much less
SNAP_MATCH = None        # how closely a click must match your recorded snap (0..1).
                         # None = use the value worked out when you recorded your snap.
DOUBLE_SNAP_GAP = 0.7    # camera off: two snaps at most this many seconds apart turn it on

WAKE_WORD = "computer"   # say "computer" to turn the camera on; "computer close" etc.
WAKE_TIMEOUT = 3.0       # seconds you have after the wake word to say a command

VOICE_WORDS = {          # what you say after the wake word -> command
    "light": "wake", "lights": "wake", "sound": "wake", "volume": "wake",
    "close": "close",
    "minimize": "minimize", "minimise": "minimize",
}

HERE = os.path.dirname(os.path.abspath(__file__))
HAND_MODEL_URL = ("https://storage.googleapis.com/mediapipe-models/hand_landmarker/"
                  "hand_landmarker/float16/latest/hand_landmarker.task")
HAND_MODEL = os.path.join(HERE, "hand_landmarker.task")
VOICE_MODEL_NAME = "vosk-model-small-en-us-0.15"
VOICE_MODEL_URL = f"https://alphacephei.com/vosk/models/{VOICE_MODEL_NAME}.zip"
VOICE_MODEL = os.path.join(HERE, VOICE_MODEL_NAME)
LOG_PATH = os.path.join(HERE, "hand_controller.log")
SNAP_PROFILE = os.path.join(HERE, "my_snap.json")
WINDOW_NAME = "Hand Gesture Controller"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                    handlers=[logging.FileHandler(LOG_PATH, encoding="utf-8")]
                    + ([logging.StreamHandler()] if sys.stdout else []))
log = logging.getLogger("hand")
logging.getLogger("screen_brightness_control").setLevel(logging.CRITICAL)

WRIST, THUMB_TIP, INDEX_TIP, MIDDLE_MCP, MIDDLE_TIP = 0, 4, 8, 9, 12
MIDDLE_PIP, RING_PIP, RING_TIP, PINKY_PIP, PINKY_TIP = 10, 14, 16, 18, 20
HAND_CONNECTIONS = [(0, 1), (1, 2), (2, 3), (3, 4), (0, 5), (5, 6), (6, 7), (7, 8),
                    (5, 9), (9, 10), (10, 11), (11, 12), (9, 13), (13, 14), (14, 15),
                    (15, 16), (13, 17), (17, 18), (18, 19), (19, 20), (0, 17)]


# --------------------------------------------------------------------------------------
# System controls: volume, brightness, windows
# --------------------------------------------------------------------------------------
class VolumeControl:
    def __init__(self):
        self.ep = None
        try:
            from pycaw.pycaw import AudioUtilities
            speakers = AudioUtilities.GetSpeakers()
            if hasattr(speakers, "EndpointVolume"):          # pycaw 2025+
                self.ep = speakers.EndpointVolume
            else:                                            # older pycaw
                from comtypes import CLSCTX_ALL
                from pycaw.pycaw import IAudioEndpointVolume
                iface = speakers.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
                self.ep = iface.QueryInterface(IAudioEndpointVolume)
        except Exception as e:
            log.warning("volume control not available: %s", e)

    def get(self):
        return 50.0 if self.ep is None else self.ep.GetMasterVolumeLevelScalar() * 100

    _last_osd = 0.0
    _reapply_at = None
    _target = None

    def set(self, percent):
        if self.ep is None:
            return
        v = max(0.0, min(1.0, percent / 100))
        if abs(v - self.ep.GetMasterVolumeLevelScalar()) < 0.005:
            return
        self._target = v
        self.ep.SetMasterVolumeLevelScalar(v, None)
        now = time.monotonic()
        if user32 is not None and now - self._last_osd > 0.3:
            # Press "volume up" then "volume down" (no net change) so Windows shows its
            # own volume bar, then put back the exact level a moment later.
            for vk in (0xAF, 0xAE):
                user32.keybd_event(vk, 0, 0, 0)
                user32.keybd_event(vk, 0, 2, 0)
            self._last_osd = now
            self._reapply_at = now + 0.15

    def tick(self):
        if self._reapply_at is not None and time.monotonic() >= self._reapply_at:
            self._reapply_at = None
            if self.ep is not None and self._target is not None:
                self.ep.SetMasterVolumeLevelScalar(self._target, None)


class BrightnessControl:
    """Brightness changes are slow on Windows, so they run in a background thread."""

    def __init__(self):
        self.sbc = None
        self.wmi = None                 # fast path for laptop screens
        self.bar = BrightnessBar()
        self.target = None
        self.current = 50.0
        try:
            import screen_brightness_control as sbc
            self.sbc = sbc
            try:
                from screen_brightness_control.windows import WMI
                self.current = float(WMI.get_brightness(display=0)[0])
                self.wmi = WMI
            except Exception:
                self.current = float(sbc.get_brightness(display=0)[0])
        except Exception as e:
            log.warning("brightness control not available: %s", e)
        threading.Thread(target=self._worker, daemon=True).start()

    def get(self):
        return self.current

    def set(self, percent):
        self.current = max(0.0, min(100.0, percent))
        self.target = self.current
        self.bar.show(self.current)

    def _worker(self):
        last = None
        while True:
            t = self.target
            if self.sbc is not None and t is not None and (last is None or abs(t - last) >= 1):
                try:
                    if self.wmi is not None:
                        self.wmi.set_brightness(int(t), display=0)
                    else:
                        self.sbc.set_brightness(int(t), display=0)
                    last = t
                    show_windows_brightness_popup()
                except Exception as e:
                    log.warning("brightness error: %s", e)
                    self.wmi = None
                    time.sleep(1)
            time.sleep(0.05)


user32 = ctypes.windll.user32 if sys.platform == "win32" else None


def show_windows_brightness_popup():
    """Ask Windows to show its own brightness pop-up, the same one the brightness keys show
    (an undocumented shell message; harmless if this Windows version ignores it)."""
    if user32 is None:
        return
    try:
        msg = user32.RegisterWindowMessageW("SHELLHOOK")
        hwnd = user32.FindWindowW("NativeHWNDHost", "")
        if hwnd:
            user32.PostMessageW(hwnd, msg, 0x37, 0)
    except Exception:
        pass


class BrightnessBar:
    """A lookalike of the Windows 11 brightness pop-up (Windows doesn't let programs show
    the real one). Click-through and never takes focus, so it can't get in your way."""

    W, H = 236, 56
    BG, TRACK, FILL, TEXT = "#2c2c2c", "#9a9a9a", "#d29be6", "#ffffff"
    KEY = "#010203"                                  # colour made transparent (rounded corners)

    def __init__(self):
        self.q = queue.Queue()
        if SHOW_BRIGHTNESS_BAR and sys.platform == "win32":
            threading.Thread(target=self._run, daemon=True).start()

    def show(self, value):
        self.q.put(value)

    def _run(self):
        try:
            import tkinter as tk
            root = tk.Tk()
            root.title("HGC brightness bar")
            root.overrideredirect(True)
            root.attributes("-topmost", True, "-alpha", 0.0, "-transparentcolor", self.KEY)
            sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
            root.geometry(f"{self.W}x{self.H}+{(sw - self.W) // 2}+{sh - self.H - 110}")
            c = tk.Canvas(root, width=self.W, height=self.H, bg=self.KEY, highlightthickness=0)
            c.pack()
            r, W, H = 12, self.W, self.H
            for x0, y0 in ((0, 0), (W - 2 * r, 0), (0, H - 2 * r), (W - 2 * r, H - 2 * r)):
                c.create_oval(x0, y0, x0 + 2 * r, y0 + 2 * r, fill=self.BG, outline=self.BG)
            c.create_rectangle(r, 0, W - r, H, fill=self.BG, outline=self.BG)
            c.create_rectangle(0, r, W, H - r, fill=self.BG, outline=self.BG)
            cx, cy = 30, H // 2                                   # sun icon
            c.create_oval(cx - 5, cy - 5, cx + 5, cy + 5, outline=self.TEXT, width=1.5)
            for k in range(8):
                a = k * math.pi / 4
                c.create_line(cx + 8 * math.cos(a), cy + 8 * math.sin(a),
                              cx + 11 * math.cos(a), cy + 11 * math.sin(a), fill=self.TEXT, width=1.5)
            x1, x2 = 58, 182
            c.create_line(x1, cy, x2, cy, fill=self.TRACK, width=3, capstyle="round")
            fill = c.create_line(x1, cy, x1 + 1, cy, fill=self.FILL, width=4, capstyle="round")
            num = c.create_text(206, cy, text="", fill=self.TEXT, font=("Segoe UI", 13))
            root.update()
            hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
            ex = user32.GetWindowLongW(hwnd, -20)
            user32.SetWindowLongW(hwnd, -20, ex | 0x08000000 | 0x80 | 0x20 | 0x8)  # no-activate, tool, click-through, topmost
            state = {"until": 0.0}

            def poll():
                v = None
                while not self.q.empty():
                    v = self.q.get()
                if v is not None:
                    c.coords(fill, x1, cy, x1 + max(1, (x2 - x1) * v / 100), cy)
                    c.itemconfigure(num, text=str(int(round(v))))
                    root.attributes("-alpha", 0.97)
                    state["until"] = time.monotonic() + 1.5
                elif state["until"] and time.monotonic() > state["until"]:
                    root.attributes("-alpha", 0.0)
                    state["until"] = 0.0
                root.after(30, poll)

            poll()
            root.mainloop()
        except Exception as e:
            log.warning("brightness bar not available: %s", e)
WM_CLOSE, SW_MINIMIZE = 0x0010, 6


def _win_text(fn, hwnd):
    buf = ctypes.create_unicode_buffer(256)
    fn(hwnd, buf, 256)
    return buf.value


class WindowTracker:
    """Remembers the window you are on (ignoring the taskbar, desktop and camera preview)."""

    IGNORE_CLASSES = {"Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW"}
    IGNORE_TITLES = {"", WINDOW_NAME, "TaskbarExtendedUIFlyout", "Program Manager",
                     "HGC brightness bar"}

    def __init__(self):
        self.target = None

    def update(self):
        if user32 is None:
            return
        hwnd = user32.GetForegroundWindow()
        if (hwnd and _win_text(user32.GetWindowTextW, hwnd) not in self.IGNORE_TITLES
                and _win_text(user32.GetClassNameW, hwnd) not in self.IGNORE_CLASSES):
            self.target = hwnd

    def _ready(self):
        self.update()
        return user32 is not None and self.target and user32.IsWindow(self.target)

    def close(self):
        if self._ready():
            log.info("closing window %r", _win_text(user32.GetWindowTextW, self.target))
            user32.PostMessageW(self.target, WM_CLOSE, 0, 0)   # closes only this window
            self.target = None
            return True
        return False

    def minimize(self):
        if self._ready():
            log.info("minimizing window %r", _win_text(user32.GetWindowTextW, self.target))
            user32.ShowWindow(self.target, SW_MINIMIZE)
            self.target = None
            return True
        return False


# --------------------------------------------------------------------------------------
# Voice commands (Vosk, offline)
# --------------------------------------------------------------------------------------
def ensure_voice_model():
    if os.path.isdir(VOICE_MODEL):
        return
    zip_path = VOICE_MODEL + ".zip"
    log.info("Downloading voice model (about 40 MB, first run only)")
    urllib.request.urlretrieve(VOICE_MODEL_URL, zip_path)
    with zipfile.ZipFile(zip_path) as z:
        z.extractall(HERE)
    os.remove(zip_path)


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


def seconds_since_typing():
    """Seconds since the last keyboard or mouse input (typing/clicking sounds like snaps)."""
    if user32 is None:
        return 999.0
    info = _LASTINPUTINFO(ctypes.sizeof(_LASTINPUTINFO), 0)
    if not user32.GetLastInputInfo(ctypes.byref(info)):
        return 999.0
    return ((ctypes.windll.kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000.0


SR = 16000
RING = SR * 4
_BAND_EDGES = np.geomspace(400, 7800, 25)


def snap_fingerprint(seg):
    """Shape of a click's sound across 24 pitch bands (loudness removed)."""
    seg = seg.astype(np.float32)
    spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg)))) ** 2
    freqs = np.fft.rfftfreq(len(seg), 1 / SR)
    bands = np.array([spec[(freqs >= a) & (freqs < b)].sum() for a, b in zip(_BAND_EDGES[:-1], _BAND_EDGES[1:])])
    v = np.log(bands + 1e-10)
    v -= v.mean()
    return v / (np.linalg.norm(v) + 1e-9)


def load_snap_profile():
    try:
        with open(SNAP_PROFILE) as f:
            d = json.load(f)
        return np.array(d["fingerprint"]), float(d["threshold"])
    except Exception:
        return None, None


class VoiceListener:
    """Listens to the microphone and puts recognized commands in a queue."""

    def __init__(self, commands):
        self.commands = commands
        self.paused = False
        self.clicks = queue.Queue()        # ("single" or "double", time, match score)
        self._bg = 0.01                    # background noise level
        self._last_transient = -100.0
        self._bg_raw = 0.005               # background loudness (for spotting speech)
        self._grp = []                     # clicks close together: (time, sample pos, strong?)
        self._grp_last = -100.0
        self._grp_bad = False              # talking/music during the group
        self._busy_run = 0
        self.knocks = queue.Queue()        # times of table-tap patterns
        self._seg = None                   # [start time, blocks] of the current loud sound
        self._segs = []                    # recent loud sounds: (start time, blocks)
        self._seg_end = -100.0
        self._ring = np.zeros(RING, dtype=np.float32)  # the last few seconds of sound
        self._n = 0                                   # samples heard so far
        self.profile, threshold = load_snap_profile()
        self.threshold = SNAP_MATCH if SNAP_MATCH is not None else threshold
        if self.profile is None:
            log.warning("No recorded snap yet: snaps are off. Run calibrate_snap.bat once.")
        threading.Thread(target=self._run, daemon=True).start()

    def _segment(self, pos):
        """512 samples of sound around sample number pos (from the last few seconds)."""
        start = pos - 64
        if self._n - start > RING or start + 512 > self._n:
            return None
        idx = np.arange(start, start + 512) % RING
        return self._ring[idx]

    def _snap_score(self, pos):
        if self.profile is None:
            return 0.0
        seg = self._segment(pos)
        if seg is None:
            return 0.0
        return float(np.dot(snap_fingerprint(seg), self.profile))

    def _judge_group(self):
        """A quiet moment after some clicks: was it one snap, two snaps, or something else?"""
        grp, bad = self._grp, self._grp_bad
        self._grp, self._grp_bad = [], False
        if bad or not all(strong for _, _, strong in grp) or seconds_since_typing() < SNAP_NO_TYPING:
            return
        scores = [self._snap_score(pos) for _, pos, _ in grp]
        text = ", ".join(f"{sc * 100:.0f}%" for sc in scores)
        if len(grp) == 1:
            log.info("click sounds %s like your snap (needs %d%%, or %d%% while the camera is on)",
                     text, self.threshold * 100, (self.threshold - SNAP_CAMERA_ON_SLACK) * 100)
            self.clicks.put(("single", grp[0][0], scores[0]))
        elif len(grp) == 2 and 0.12 <= grp[1][0] - grp[0][0] <= DOUBLE_SNAP_GAP:
            # one clear match is enough as long as the pair together is close to your snap
            avg = sum(scores) / 2
            score = avg if max(scores) >= self.threshold else min(avg, max(scores))
            log.info("two clicks sound %s like your snap: together %d%% (needs %d%%, with one "
                     "click at %d%%+)", text, avg * 100, (self.threshold - DOUBLE_SNAP_SLACK) * 100,
                     self.threshold * 100)
            self.clicks.put(("double", grp[1][0], score))

    def _check_click(self, data, t):
        """A finger snap is a very short, sharp sound much louder than the background."""
        x = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
        block_start = self._n
        idx = np.arange(self._n, self._n + len(x)) % RING
        self._ring[idx] = x
        self._n += len(x)
        hp = np.abs(np.diff(x))                      # keeps the sharp, high-pitched part
        peak = float(hp.max()) if hp.size else 0.0
        level = float(hp.mean()) if hp.size else 0.0
        loud = peak > SNAP_SOUND_MIN and peak > self._bg * SNAP_SOUND_RATIO
        weak = peak > SNAP_SOUND_MIN * 0.4 and peak > self._bg * SNAP_SOUND_RATIO * 0.4
        # Speech is loud for a long time; a snap is a tiny click in silence. Treat any
        # "busy" block (talking, music, typing) next to the click as "not a snap".
        raw = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
        busy = raw > max(self._bg_raw * 4, 0.01)
        if not busy:
            self._bg_raw = 0.95 * self._bg_raw + 0.05 * max(raw, 0.001)
        weak = weak or busy
        self._check_knocks(raw, t)
        # group clicks that come close together; judge the group once it's quiet again
        self._busy_run = self._busy_run + 1 if busy else 0
        if self._busy_run > 2:                       # loud for a while: talking or music
            self._grp_bad = True
            self._grp_last = t
            if not self._grp:
                self._grp.append((t, block_start, False))
        if weak and (not self._grp or t - self._grp[-1][0] > 0.08):
            self._grp.append((t, block_start + int(np.argmax(hp)), loud))
        if weak:
            self._grp_last = t
        if self._grp and t - self._grp_last > SNAP_ALONE:
            self._judge_group()
        if weak:
            self._last_transient = t
        else:
            self._bg = 0.95 * self._bg + 0.05 * max(level * 4, 0.002)

    def _check_knocks(self, raw, t):
        """Table taps: exactly TAP_COUNT short knocks, a moment apart, in a quiet moment.
        Judged by rhythm, not by sound, so it works on any table."""
        loud = raw > max(self._bg_raw * TAP_LOUD, 0.015)
        if loud:
            if self._seg is None:
                self._seg = [t, 0]
            self._seg[1] += 1
            return
        if self._seg is not None:                 # a loud sound just ended
            self._segs.append(tuple(self._seg))
            self._seg = None
            self._seg_end = t
        if self._segs and t - self._seg_end > 0.6:  # quiet again: judge what we heard
            segs, self._segs = self._segs, []
            gaps = [b[0] - a[0] for a, b in zip(segs, segs[1:])]
            if (len(segs) == TAP_COUNT and all(n <= 2 for _, n in segs)   # short knocks
                    and all(TAP_GAP[0] <= g <= TAP_GAP[1] for g in gaps)
                    and seconds_since_typing() > SNAP_NO_TYPING):
                log.info("%d table taps heard", TAP_COUNT)
                self.knocks.put(t)

    def _run(self):
        try:
            import sounddevice as sd
            import vosk
            vosk.SetLogLevel(-1)
            ensure_voice_model()
            model = vosk.Model(VOICE_MODEL)
            # Only listen for our phrases; anything else becomes [unk] and is ignored.
            phrases = [f"{WAKE_WORD} {w}" for w in sorted(VOICE_WORDS)]
            grammar = json.dumps(phrases + [WAKE_WORD] + sorted(VOICE_WORDS) + ["[unk]"])
            rec = vosk.KaldiRecognizer(model, 16000, grammar)
            audio = queue.Queue()

            def on_audio(data, *_):
                data = bytes(data)
                if not self.paused:
                    self._check_click(data, time.monotonic())
                audio.put(data)

            with sd.RawInputStream(samplerate=16000, blocksize=800, dtype="int16", channels=1,
                                   callback=on_audio):
                log.info("Voice commands ready: say '%s' to turn the camera on, "
                         "'%s close' or '%s minimize'", *[WAKE_WORD] * 3)
                woke_at = -100.0
                while True:
                    data = audio.get()
                    if self.paused:
                        continue
                    if not rec.AcceptWaveform(data):
                        continue
                    words = json.loads(rec.Result()).get("text", "").split()
                    now = time.monotonic()
                    if words == [WAKE_WORD]:                  # just "computer": camera on
                        log.info("heard: %s", WAKE_WORD)
                        self.commands.put("wake")
                    for i, word in enumerate(words):
                        if word == WAKE_WORD:
                            woke_at = now
                        elif word in VOICE_WORDS and now - woke_at <= WAKE_TIMEOUT \
                                and (i == 0 or words[i - 1] == WAKE_WORD):
                            log.info("heard: %s %s", WAKE_WORD, word)
                            self.commands.put(VOICE_WORDS[word])
                            woke_at = -100.0
                            break
        except Exception as e:
            log.error("voice commands not available: %s", e)


# --------------------------------------------------------------------------------------
# Gestures
# --------------------------------------------------------------------------------------
def dist(a, b):
    return math.hypot(a.x - b.x, a.y - b.y)


class HandState:
    """Tracks pinch and snap for one hand."""

    def __init__(self):
        self.pinching = False
        self.pinch_start_y = 0.0
        self.pinch_start_val = 0.0
        self.control = None
        self.last_contact = -100.0           # last time thumb and middle finger touched
        self.last_seen = -100.0              # last time the camera saw this hand
        self.last_pinch = -100.0             # last time this hand was pinching

    def reset(self):
        self.pinching = False
        self.last_contact = -100.0
        self.last_seen = -100.0

    def update(self, lm, now, control):
        """control = the VolumeControl/BrightnessControl this hand may move, or None."""
        self.last_seen = now
        size = dist(lm[WRIST], lm[MIDDLE_MCP]) + 1e-6
        d_index = dist(lm[THUMB_TIP], lm[INDEX_TIP]) / size
        d_middle = dist(lm[THUMB_TIP], lm[MIDDLE_TIP]) / size
        pinch_y = (lm[THUMB_TIP].y + lm[INDEX_TIP].y) / 2

        def straight(tip, pip):          # finger stretched out (tip much further from wrist)
            return dist(lm[tip], lm[WRIST]) > dist(lm[pip], lm[WRIST]) * 1.15
        others_open = sum(straight(t, p) for t, p in
                          ((MIDDLE_TIP, MIDDLE_PIP), (RING_TIP, RING_PIP), (PINKY_TIP, PINKY_PIP)))
        # Pinch = thumb + index touching, the other 3 fingers stretched out (at least 2 of them).
        # Snap set-up = ring and little finger curled in, thumb against the middle/index finger.
        pinch_pose = others_open >= 2
        snap_pose = not straight(RING_TIP, RING_PIP) and not straight(PINKY_TIP, PINKY_PIP)

        # ---------- Pinch (thumb + index) -> slider ----------
        if not self.pinching and control is not None and d_index < PINCH_ON and pinch_pose:
            self.pinching = True
            self.control = control
            self.pinch_start_y = pinch_y
            self.pinch_start_val = control.get()
        elif self.pinching and (d_index > PINCH_OFF or control is not self.control or snap_pose):
            self.pinching = False

        if self.pinching:
            self.last_pinch = now
            dy = self.pinch_start_y - pinch_y            # moving UP = positive
            if abs(dy) > PINCH_DEADZONE:
                self.control.set(self.pinch_start_val + dy * 100 * PINCH_GAIN)
            v = self.control.get()
            if v <= 0 or v >= 100:                       # at the limit: respond at once on the way back
                self.pinch_start_val, self.pinch_start_y = v, pinch_y
            return

        # ---------- Snap set-up: thumb and middle finger touching ----------
        if snap_pose and min(d_middle, d_index) < SNAP_CONTACT:
            self.last_contact = now


# --------------------------------------------------------------------------------------
# Camera that can be switched on and off (its light is off while it's off)
# --------------------------------------------------------------------------------------
class Camera:
    """Reads frames in its own thread and keeps only the newest one, so the hand
    tracking never works on old, queued-up frames (that's what causes lag)."""

    def __init__(self, index):
        self.index = index
        self.cap = None
        self.frame = None
        self.frame_id = 0
        self.used_id = 0
        self.cond = threading.Condition()

    @property
    def on(self):
        return self.cap is not None

    def start(self):
        if self.cap is not None:
            return True
        # Open with default settings: changing resolution/format after opening restarts
        # the webcam several times, which makes its light flash.
        t_open = time.monotonic()
        cap = None
        backends = (cv2.CAP_MSMF, cv2.CAP_DSHOW) if sys.platform == "win32" else (cv2.CAP_ANY,)
        for backend in backends:
            cap = cv2.VideoCapture(self.index, backend)
            if cap.isOpened():
                break
            cap.release()
        if not cap.isOpened():
            log.error("Could not open the webcam. Close other apps using it, or try --camera 1")
            return False
        self.cap = cap
        threading.Thread(target=self._grab, args=(cap,), daemon=True).start()
        log.info("camera on (took %.1f s)", time.monotonic() - t_open)
        return True

    def _grab(self, cap):
        while self.cap is cap:
            ok, frame = cap.read()
            if not ok:
                time.sleep(0.01)
                continue
            with self.cond:
                self.frame = frame
                self.frame_id += 1
                self.cond.notify()

    def stop(self):
        if self.cap is not None:
            cap, self.cap = self.cap, None
            time.sleep(0.05)            # let the reader thread notice
            cap.release()
            self.frame = None
            log.info("camera off")

    def read(self):
        """Newest frame not processed yet (waits up to 0.2 s for it)."""
        with self.cond:
            if self.frame_id == self.used_id:
                self.cond.wait(0.2)
            if self.frame is None or self.frame_id == self.used_id:
                return False, None
            self.used_id = self.frame_id
            return True, self.frame


# --------------------------------------------------------------------------------------
# Tray icon and "Start with Windows"
# --------------------------------------------------------------------------------------
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "HandGestureController"


def autostart_enabled():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, RUN_NAME)
        return True
    except OSError:
        return False


def set_autostart(enable):
    import winreg
    exe = sys.executable
    pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.exists(pyw):
        exe = pyw
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if enable:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, f'"{exe}" "{os.path.abspath(__file__)}"')
        else:
            try:
                winreg.DeleteValue(k, RUN_NAME)
            except OSError:
                pass
    log.info("start with Windows: %s", "on" if enable else "off")


class Tray:
    def __init__(self):
        self.paused = False
        self.quit = False
        self.icon = None
        try:
            import pystray
            from PIL import Image, ImageDraw
            img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            d.ellipse((4, 4, 60, 60), fill=(0, 150, 255))
            d.text((22, 20), "H", fill="white")
            menu = pystray.Menu(
                pystray.MenuItem(lambda _: "Resume" if self.paused else "Pause", self._toggle),
                pystray.MenuItem("Start with Windows", self._toggle_autostart,
                                 checked=lambda _: autostart_enabled()),
                pystray.MenuItem("Quit", self._quit))
            self.icon = pystray.Icon("hand_controller", img, "Hand Gesture Controller", menu)
            self.icon.run_detached()
        except Exception as e:
            log.warning("tray icon not available: %s", e)

    def _toggle(self, *_):
        self.paused = not self.paused
        log.info("paused" if self.paused else "resumed")

    def _toggle_autostart(self, *_):
        try:
            set_autostart(not autostart_enabled())
        except Exception as e:
            log.warning("could not change start with Windows: %s", e)

    def _quit(self, *_):
        self.quit = True

    def stop(self):
        if self.icon is not None:
            self.icon.stop()


QUIT_FILE = os.path.join(HERE, ".quit_request")
_instance_lock = None


def take_single_instance_lock():
    """Only one copy may run. Starting a new copy closes the old one first."""
    global _instance_lock
    if sys.platform != "win32":
        return True
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    for attempt in range(60):                           # wait up to ~6 s for the old copy
        h = k32.CreateMutexW(None, False, "Local\\HandGestureControllerMutex")
        if ctypes.get_last_error() != 183:              # 183 = already exists
            _instance_lock = h
            if os.path.exists(QUIT_FILE):
                os.remove(QUIT_FILE)
            return True
        k32.CloseHandle(h)
        if attempt == 0:
            log.info("another copy is running, asking it to close")
            open(QUIT_FILE, "w").close()
        time.sleep(0.1)
    log.error("the other copy did not close; quit it from the tray icon and try again")
    return False


def calibrate_snap():
    """Record a few of your snaps and save what they sound like."""
    import sounddevice as sd
    n_snaps, secs = 6, 14
    print(f"\nRecording for {secs} seconds. Snap {n_snaps} times, about one every 2 seconds,")
    print("in a quiet room, with the hand you normally use. Starting in 2 seconds...")
    time.sleep(2)
    print("GO - snap now!")
    audio = sd.rec(int(secs * SR), samplerate=SR, channels=1, dtype="float32")
    sd.wait()
    x = audio[:, 0]
    hp = np.abs(np.diff(x, prepend=0))
    noise = np.median(hp) + 1e-6
    picks = []
    order = np.argsort(hp)[::-1]
    for i in order:
        if hp[i] < noise * 15 or len(picks) >= n_snaps:
            break
        if all(abs(i - j) > SR * 0.5 for j in picks) and 64 <= i < len(x) - 512:
            picks.append(int(i))
    if len(picks) < 3:
        print(f"Only heard {len(picks)} snaps. Snap a bit louder or closer to the laptop and try again.")
        return
    prints = np.array([snap_fingerprint(x[i - 64:i + 448]) for i in picks])
    mean = prints.mean(axis=0)
    mean /= np.linalg.norm(mean)
    scores = prints @ mean
    threshold = float(max(0.55, min(0.9, scores.min() - 0.08)))
    with open(SNAP_PROFILE, "w") as f:
        json.dump({"fingerprint": mean.tolist(), "threshold": threshold, "snaps": len(picks)}, f)
    print(f"\nGot {len(picks)} snaps. Saved your snap sound (match level {threshold:.2f}).")
    print("Restart the program to use it.")


# --------------------------------------------------------------------------------------
# Drawing (only with --show)
# --------------------------------------------------------------------------------------
def draw_hand(frame, lm, color):
    h, w = frame.shape[:2]
    pts = [(int((1 - p.x) * w), int(p.y * h)) for p in lm]   # mirrored for display
    for a, b in HAND_CONNECTIONS:
        cv2.line(frame, pts[a], pts[b], color, 2)
    for p in pts:
        cv2.circle(frame, p, 4, (255, 255, 255), -1)
    return pts


def draw_bar(frame, x, label, value, color, active):
    h = frame.shape[0]
    top, bottom = 80, h - 60
    cv2.rectangle(frame, (x, top), (x + 30, bottom), (60, 60, 60), 2)
    fill = int(bottom - (bottom - top) * value / 100)
    cv2.rectangle(frame, (x + 3, fill), (x + 27, bottom - 3), color if active else (120, 120, 120), -1)
    cv2.putText(frame, f"{int(value)}%", (x - 8, bottom + 25), cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2)
    cv2.putText(frame, label, (x - 20, top - 15), cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2)


# --------------------------------------------------------------------------------------
# Main loop
# --------------------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--camera", type=int, default=0, help="camera index (default 0)")
    ap.add_argument("--show", action="store_true", help="show the camera view while it's on")
    ap.add_argument("--swap-hands", action="store_true",
                    help="use this if your left and right hands are detected the wrong way round")
    ap.add_argument("--autostart", choices=["on", "off"],
                    help="turn starting with Windows on or off, then exit")
    ap.add_argument("--calibrate", action="store_true", help="record your snap sound, then exit")
    args = ap.parse_args()
    if args.calibrate:
        calibrate_snap()
        return
    if not take_single_instance_lock():
        return
    if args.autostart:
        set_autostart(args.autostart == "on")
        print(f"Start with Windows is now {args.autostart}.")
        return

    if not os.path.exists(HAND_MODEL):
        log.info("Downloading hand tracking model (about 8 MB, first run only)")
        urllib.request.urlretrieve(HAND_MODEL_URL, HAND_MODEL)
    detector = vision.HandLandmarker.create_from_options(vision.HandLandmarkerOptions(
        base_options=BaseOptions(model_asset_path=HAND_MODEL),
        running_mode=vision.RunningMode.VIDEO,
        num_hands=2,
        min_hand_detection_confidence=0.6,
        min_hand_presence_confidence=0.5,
        min_tracking_confidence=0.5,
    ))

    volume, brightness, windows = VolumeControl(), BrightnessControl(), WindowTracker()
    controls = {"light": brightness, "sound": volume}
    hands = {"Left": HandState(), "Right": HandState()}
    camera = Camera(args.camera)
    commands = queue.Queue()
    voice = VoiceListener(commands)
    tray = Tray()

    last_snap = -100.0
    last_hand_seen = 0.0
    t0 = time.monotonic()
    preview_open = False
    log.info("Hand Gesture Controller started (camera off until you say '%s', "
             "double-snap or tap the table 3 times)", WAKE_WORD)

    def camera_on():
        nonlocal last_hand_seen
        camera.start()
        last_hand_seen = time.monotonic()     # gives you a few seconds to bring your hand up

    def camera_off():
        camera.stop()
        for h in hands.values():
            h.reset()

    last_frame_t = 0.0
    while not tray.quit:
        if os.path.exists(QUIT_FILE):         # a newer copy was started: make room for it
            log.info("a new copy was started, closing this one")
            break
        now = time.monotonic()
        windows.update()
        volume.tick()
        voice.paused = tray.paused
        if tray.paused and camera.on:
            camera.stop()

        # ---------- voice commands ----------
        while not commands.empty():
            cmd = commands.get()
            if tray.paused:
                continue
            if cmd == "close":
                windows.close()
            elif cmd == "minimize":
                windows.minimize()
            elif cmd == "wake":
                camera_on()

        # ---------- table taps: camera on ----------
        while not voice.knocks.empty():
            voice.knocks.get()
            if not tray.paused and not camera.on:
                camera_on()

        # ---------- camera off: wait for voice, a double-snap or a double-tap ----------
        if not camera.on:
            while not voice.clicks.empty():
                kind, click, score = voice.clicks.get()
                if (not tray.paused and kind == "double"
                        and score >= voice.threshold - DOUBLE_SNAP_SLACK):
                    log.info("double-snap: camera on")
                    last_snap = click                # don't count it as a close/minimize snap
                    camera_on()
                    break
            if preview_open:
                cv2.destroyWindow(WINDOW_NAME)
                preview_open = False
            time.sleep(0.05)
            continue

        ok, frame = camera.read()
        if not ok:
            continue
        # at most MAX_FPS pictures a second keeps the laptop cool and responsive
        wait = 1.0 / MAX_FPS - (time.monotonic() - last_frame_t)
        if wait > 0:
            time.sleep(wait)
        last_frame_t = time.monotonic()
        # MediaPipe only tracks the whole picture correctly when it is square, so pad the
        # frame into a square (otherwise hands are only found in one corner).
        fh, fw = frame.shape[:2]
        side_len = max(fh, fw)
        square = np.zeros((side_len, side_len, 3), dtype=np.uint8)
        square[:fh, :fw] = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        result = detector.detect_for_video(mp.Image(image_format=mp.ImageFormat.SRGB, data=square),
                                           int((time.monotonic() - t0) * 1000))
        sx, sy = side_len / fw, side_len / fh      # square coords -> frame coords (drawing)
        display = cv2.flip(frame, 1) if args.show else None

        seen = set()
        for lm, handed in zip(result.hand_landmarks, result.handedness):
            side = handed[0].category_name
            if args.swap_hands:
                side = "Left" if side == "Right" else "Right"
            if side in seen:
                continue
            seen.add(side)
            last_hand_seen = now

            control = controls["light"] if side == "Right" else controls["sound"]
            state = hands[side]
            state.update(lm, now, control)

            if display is not None:
                color = (0, 200, 255) if side == "Right" else (255, 180, 0)
                pts = draw_hand(display, [P(x=p.x * sx, y=p.y * sy) for p in lm], color)
                if state.pinching:
                    cv2.circle(display, pts[INDEX_TIP], 14, (0, 255, 0), 3)

        for side in ("Left", "Right"):
            if side not in seen:
                hands[side].pinching = False

        # ---------- snaps: a click sound + the hand whose thumb and middle just touched ----------
        while not voice.clicks.empty():
            kind, click, score = voice.clicks.get()
            if click - last_snap < SNAP_COOLDOWN or score < voice.threshold - SNAP_CAMERA_ON_SLACK:
                continue
            # 1) the hand whose thumb and middle finger touched just before the click
            candidates = [(hands[sd].last_contact, sd) for sd in hands
                          if 0 <= click - hands[sd].last_contact <= SNAP_HAND_WINDOW]
            # 2) otherwise, if only one hand is in view, it must be that one
            if not candidates:
                visible = [sd for sd in hands if abs(click - hands[sd].last_seen) <= SNAP_HAND_WINDOW]
                if len(visible) == 1:
                    candidates = [(0, visible[0])]
            if not candidates:
                log.info("snap heard but couldn't tell which hand (keep the hand in view)")
            if candidates:
                side = max(candidates)[1]          # the hand that touched most recently
                last_snap = click
                log.info("%s hand snap", side)
                if side == "Right":
                    windows.close()
                else:
                    windows.minimize()
                for h in hands.values():
                    h.last_contact = -100.0

        # ---------- turn the camera off when no hand for a while ----------
        if now - last_hand_seen > CAMERA_OFF_AFTER:
            camera_off()

        if display is not None:
            w = display.shape[1]
            draw_bar(display, 40, "Sound", volume.get(), (255, 180, 0), hands["Left"].pinching)
            draw_bar(display, w - 70, "Light", brightness.get(), (0, 200, 255), hands["Right"].pinching)
            status = "Right pinch = light, left pinch = sound"
            if not seen:
                status = f"No hand - camera off in {max(0, int(CAMERA_OFF_AFTER - (now - last_hand_seen)))}s"
            cv2.putText(display, status, (110, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 255, 0), 2)
            cv2.imshow(WINDOW_NAME, display)
            preview_open = True
            if (cv2.waitKey(1) & 0xFF) in (ord("q"), 27):
                break

    log.info("Hand Gesture Controller stopped")
    camera.stop()
    tray.stop()
    cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
