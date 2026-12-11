#!/usr/bin/env python3
"""dictate: press a key, talk, press again -> text is typed into the focused window.

One short-lived process per dictation, so nothing sits in RAM/VRAM while idle:

    key press -> start mic (pw-record) + overlay (quickshell) immediately
              -> load whisper model in a background thread *while you talk*
    key press -> stop mic, transcribe (GPU ~0.2-0.5 s), type text, exit

Control (see the `dictate` wrapper script):
    SIGUSR1 -> stop and transcribe     SIGUSR2 / SIGTERM / SIGINT -> cancel
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time

# ---------------------------------------------------------------- start the mic first
# Everything below is ordered so audio capture starts within a few ms of the key press:
# heavy imports (numpy, faster_whisper, CUDA) happen after pw-record is already running.

RATE = 16000
HERE = os.path.dirname(os.path.realpath(__file__))
RUNTIME = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/dictate-{os.getuid()}"
LOCK_PATH = os.path.join(RUNTIME, "dictate.lock")
FIFO_PATH = os.path.join(RUNTIME, f"dictate-{os.getpid()}.fifo")
CONFIG_PATH = os.path.join(
    os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "dictate", "config.toml"
)

DEFAULTS = {
    "model": "base.en",  # tiny.en | base.en | small.en | distil-small.en | path to a CT2 model dir
    "device": "auto",  # auto (cuda, fall back to cpu) | cuda | cpu
    "compute_type": "auto",  # auto -> int8_float16 on cuda, int8 on cpu
    "cpu_threads": 4,
    "language": "en",
    "beam_size": 1,
    "initial_prompt": "",  # vocabulary hint, e.g. "Hyprland, Quickshell, Arch Linux"
    "output": "type",  # type (wtype) | paste (clipboard + ctrl+v, restores clipboard)
    "type_delay_ms": 0,
    "append_space": True,
    "max_seconds": 120,
    "silence_stop_seconds": 0,  # >0: auto-stop after this much silence once you've spoken
    "audio_target": "",  # pw-record --target (empty = default mic)
    "bottom_margin": 56,
    # matugen/material-style JSON (keys: primary, surface_container, on_surface, error, ...);
    # default is where end-4's "ii" Quickshell writes it. Missing file -> built-in dark theme.
    "theme_colors": "~/.local/state/quickshell/user/generated/colors.json",
    "warmup": True,
}

DEBUG = bool(os.environ.get("DICTATE_DEBUG"))
DRY_RUN = bool(os.environ.get("DICTATE_DRY_RUN"))  # print text instead of typing it


def log(*a):
    if DEBUG:
        print(f"[dictate {time.monotonic():.3f}]", *a, file=sys.stderr, flush=True)


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    try:
        import tomllib

        with open(CONFIG_PATH, "rb") as f:
            cfg.update(tomllib.load(f))
    except FileNotFoundError:
        pass
    except Exception as e:  # bad config should not kill dictation
        print(f"dictate: ignoring config ({e})", file=sys.stderr)
    return cfg


def acquire_lock():
    os.makedirs(RUNTIME, exist_ok=True)
    fd = os.open(LOCK_PATH, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return None
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    return fd  # kept open for the life of the process; the kernel releases it on exit


def start_recorder(cfg) -> subprocess.Popen:
    test = os.environ.get("DICTATE_TEST_AUDIO")  # raw s16le 16 kHz mono file, streamed in real time
    if test:
        cmd = ["sh", "-c", 'pv -qL 32000 "$0" 2>/dev/null || cat "$0"', test]
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
    cmd = ["pw-record", "--raw", "--rate", str(RATE), "--channels", "1", "--format", "s16",
           "--latency", "30ms"]
    if cfg["audio_target"]:
        cmd += ["--target", str(cfg["audio_target"])]
    cmd.append("-")
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
    try:  # 1 MiB pipe = ~32 s of audio, so a GIL stall can never drop samples
        fcntl.fcntl(p.stdout.fileno(), 1031, 1 << 20)  # F_SETPIPE_SZ
    except OSError:
        pass
    return p


# ---------------------------------------------------------------- overlay (quickshell)

class Overlay:
    """Separate quickshell instance (qs -p), never touches the user's main shell config.
    Messages are JSON lines written to a FIFO that the overlay reads with `cat`."""

    def __init__(self, cfg):
        self.fd = None
        self.proc = None
        if os.environ.get("DICTATE_NO_OVERLAY"):
            return
        try:
            os.mkfifo(FIFO_PATH, 0o600)
            # O_RDWR never blocks on a FIFO; O_NONBLOCK means a slow/dead overlay can't stall us
            self.fd = os.open(FIFO_PATH, os.O_RDWR | os.O_NONBLOCK)
            env = {k: v for k, v in os.environ.items()
                   if k not in ("QS_CONFIG_NAME", "QS_CONFIG_PATH", "QS_MANIFEST")}
            env.update(DICTATE_FIFO=FIFO_PATH, DICTATE_PID=str(os.getpid()),
                       DICTATE_MARGIN=str(cfg["bottom_margin"]),
                       DICTATE_COLORS=os.path.expanduser(str(cfg["theme_colors"])))
            self.proc = subprocess.Popen(
                ["qs", "-p", os.path.join(HERE, "overlay", "shell.qml")],
                env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL if not DEBUG else None,
                stderr=subprocess.DEVNULL if not DEBUG else None,
            )
        except Exception as e:
            log("overlay disabled:", e)

    def send(self, **msg):
        if self.fd is None:
            return
        try:
            os.write(self.fd, (json.dumps(msg, separators=(",", ":")) + "\n").encode())
        except (BlockingIOError, BrokenPipeError, OSError):
            pass  # drop frames rather than block

    def close(self, linger: float = 0.0):
        if linger:
            time.sleep(linger)
        if self.fd is not None:
            os.close(self.fd)  # reader gets EOF -> overlay fades out and quits
            self.fd = None
        if self.proc:
            try:
                self.proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        try:
            os.unlink(FIFO_PATH)
        except FileNotFoundError:
            pass


# ---------------------------------------------------------------- model loading (background)

class ModelLoader(threading.Thread):
    def __init__(self, cfg):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.model = None
        self.error = None
        self.desc = ""

    @staticmethod
    def _preload_cublas() -> bool:
        """ctranslate2 dlopen()s libcublas.so.12; load the pip-wheel copy first so no
        system CUDA toolkit is needed."""
        import ctypes

        try:
            import nvidia.cublas as c

            lib = os.path.join(list(c.__path__)[0], "lib")
            for name in ("libcublasLt.so.12", "libcublas.so.12"):
                ctypes.CDLL(os.path.join(lib, name), mode=ctypes.RTLD_GLOBAL)
            return True
        except Exception as e:
            log("cublas preload failed:", e)
            return False

    def run(self):
        try:
            os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
            os.environ.setdefault("HF_HUB_OFFLINE", "1")  # never hit the network on a key press
            cfg = self.cfg
            want = cfg["device"]
            if want in ("auto", "cuda") and self._preload_cublas():
                devices = ["cuda", "cpu"] if want == "auto" else ["cuda"]
            else:
                devices = ["cpu"]
            import ctranslate2
            from faster_whisper import WhisperModel

            if "cuda" in devices and ctranslate2.get_cuda_device_count() == 0:
                devices = ["cpu"]
            last = None
            for dev in devices:
                ct = cfg["compute_type"]
                if ct == "auto":
                    ct = "int8_float16" if dev == "cuda" else "int8"
                try:
                    t = time.monotonic()
                    m = WhisperModel(cfg["model"], device=dev, compute_type=ct,
                                     cpu_threads=int(cfg["cpu_threads"]), num_workers=1,
                                     local_files_only=_is_cached(cfg["model"]))
                    if cfg["warmup"]:  # first CUDA decode pays kernel/cuBLAS init; do it now
                        import numpy as np

                        list(m.transcribe(np.zeros(RATE // 2, np.float32), language=cfg["language"] or None,
                                          beam_size=1, without_timestamps=True)[0])
                    self.model, self.desc = m, f"{cfg['model']} {dev}/{ct}"
                    log(f"model ready: {self.desc} in {time.monotonic() - t:.2f}s")
                    return
                except Exception as e:  # CUDA OOM / driver trouble -> try next device
                    last = e
                    log(f"load on {dev} failed: {e}")
            raise last or RuntimeError("no device")
        except Exception as e:
            self.error = e


def _is_cached(model: str) -> bool:
    if os.path.isdir(model):
        return True
    try:
        from faster_whisper.utils import download_model

        download_model(model, local_files_only=True)
        return True
    except Exception:
        return False  # first run: allow a one-time download


# ---------------------------------------------------------------- key-state guard

def wait_for_modifiers_released(timeout=1.5):
    """Typing while Super/Ctrl/Alt is still physically held would turn the text into
    shortcuts (Super+Q...). Read key state straight from evdev (needs `input` group)."""
    import glob

    mods = (29, 97, 42, 54, 56, 100, 125, 126)  # ctrl, shift, alt, meta (L/R)
    paths = {os.path.realpath(p) for p in
             glob.glob("/dev/input/by-path/*-event-kbd") + glob.glob("/dev/input/by-id/*-event-kbd")}
    fds = []
    for p in paths:
        try:
            fds.append(os.open(p, os.O_RDONLY | os.O_NONBLOCK))
        except OSError:
            pass
    if not fds:
        time.sleep(0.15)
        return
    eviocgkey = (2 << 30) | (96 << 16) | (ord("E") << 8) | 0x18
    buf = bytearray(96)
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            held = False
            for fd in fds:
                try:
                    fcntl.ioctl(fd, eviocgkey, buf)
                except OSError:
                    continue
                if any(buf[k // 8] >> (k % 8) & 1 for k in mods):
                    held = True
                    break
            if not held:
                return
            time.sleep(0.02)
    finally:
        for fd in fds:
            os.close(fd)


# ---------------------------------------------------------------- output

TERMINALS = {"kitty", "foot", "alacritty", "wezterm", "org.wezfurlong.wezterm", "ghostty",
             "com.mitchellh.ghostty", "konsole", "org.kde.konsole", "xterm", "st",
             "org.gnome.terminal", "gnome-terminal-server", "tilix", "terminator"}


def output_text(text: str, cfg):
    if DRY_RUN:
        print(text, flush=True)
        return
    wait_for_modifiers_released()
    if cfg["output"] == "paste":
        _paste(text)
    else:
        cmd = ["wtype"]
        if int(cfg["type_delay_ms"]):
            cmd += ["-d", str(int(cfg["type_delay_ms"]))]
        subprocess.run(cmd + ["-"], input=text.encode(), check=False, timeout=30)


def _paste(text: str):
    old = None
    try:
        types = subprocess.run(["wl-paste", "--list-types"], capture_output=True, timeout=1).stdout.decode()
        if "text/plain" in types:
            old = subprocess.run(["wl-paste", "--no-newline"], capture_output=True, timeout=1).stdout
    except Exception:
        pass
    subprocess.run(["wl-copy"], input=text.encode(), check=False, timeout=2)
    try:
        cls = json.loads(subprocess.run(["hyprctl", "activewindow", "-j"], capture_output=True,
                                        timeout=1).stdout or b"{}").get("class", "")
    except Exception:
        cls = ""
    keys = ["-M", "ctrl"] + (["-M", "shift"] if cls.lower() in TERMINALS else [])
    time.sleep(0.04)
    subprocess.run(["wtype", *keys, "-k", "v", "-m", "ctrl"] + (["-m", "shift"] if len(keys) > 2 else []),
                   check=False, timeout=3)
    if old is not None:
        time.sleep(0.3)  # let the app read the clipboard before restoring it
        subprocess.run(["wl-copy"], input=old, check=False, timeout=2)


# ---------------------------------------------------------------- main

def main() -> int:
    cfg = load_config()
    lock = acquire_lock()
    if lock is None:
        print("dictate: already running (use `dictate stop`)", file=sys.stderr)
        return 1

    stop = threading.Event()
    cancel = threading.Event()
    signal.signal(signal.SIGUSR1, lambda *_: stop.set())
    for s in (signal.SIGUSR2, signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: (cancel.set(), stop.set()))

    rec = start_recorder(cfg)
    overlay = Overlay(cfg)
    loader = ModelLoader(cfg)
    loader.start()

    import numpy as np  # after the mic is already capturing

    try:
        audio = record(rec, overlay, cfg, stop, cancel, np)
        if cancel.is_set():
            overlay.send(s="cancelled")
            return 0
        overlay.send(s="transcribing")

        speech = trim_to_speech(audio, np)
        if speech is None:
            overlay.send(s="empty", msg="No speech heard")
            overlay.close(linger=0.6)
            return 0

        loader.join()
        if loader.model is None:
            overlay.send(s="error", msg=f"Model failed: {loader.error}")
            print(f"dictate: model failed: {loader.error}", file=sys.stderr)
            overlay.close(linger=2.0)
            return 2

        t = time.monotonic()
        text = transcribe(loader.model, speech, cfg)
        log(f"transcribed {len(speech) / RATE:.1f}s in {time.monotonic() - t:.2f}s ({loader.desc}): {text!r}")
        if cancel.is_set():
            return 0
        if not text:
            overlay.send(s="empty", msg="No speech heard")
            overlay.close(linger=0.6)
            return 0

        overlay.send(s="done", text=text)
        output_text(text + (" " if cfg["append_space"] else ""), cfg)
        return 0
    finally:
        if rec.poll() is None:
            rec.terminate()
        overlay.close()


def record(rec, overlay, cfg, stop, cancel, np):
    chunk = 512  # 32 ms
    nbands = 16
    win = np.hanning(chunk).astype(np.float32)
    freqs = np.fft.rfftfreq(chunk, 1 / RATE)
    edges = np.geomspace(90, 7000, nbands + 1)
    band_idx = [np.where((freqs >= lo) & (freqs < hi))[0] for lo, hi in zip(edges[:-1], edges[1:])]
    band_idx = [ix if len(ix) else np.array([np.argmin(abs(freqs - lo))]) for ix, lo in zip(band_idx, edges)]
    floor = None
    shown = np.zeros(nbands, np.float32)

    buf = bytearray()
    t0 = time.monotonic()
    overlay.send(s="listening")
    last_voice = None
    voiced = False
    fd = rec.stdout.fileno()
    pending = b""
    max_bytes = int(cfg["max_seconds"]) * RATE * 2

    while not stop.is_set():
        try:
            data = os.read(fd, 4096)
        except InterruptedError:
            continue
        if not data:
            break  # recorder died
        buf += data
        pending += data
        if len(pending) < chunk * 2:
            continue
        frame = np.frombuffer(pending[-chunk * 2:], np.int16).astype(np.float32) / 32768.0
        pending = b""

        spec = np.abs(np.fft.rfft(frame * win))
        db = 20 * np.log10(np.array([spec[ix].mean() for ix in band_idx]) + 1e-6)
        floor = db.copy() if floor is None else np.minimum(db, floor + 0.04)  # slow-rising noise floor
        v = np.clip((db - floor - 4) / 32, 0, 1)
        shown = np.where(v > shown, v, shown * 0.78 + v * 0.22)

        rms_db = 20 * np.log10(np.sqrt(np.mean(frame**2)) + 1e-9)
        now = time.monotonic()
        if rms_db > -45:
            voiced, last_voice = True, now
        overlay.send(b=[round(float(x), 2) for x in shown], t=round(now - t0, 1))

        if len(buf) >= max_bytes:
            break
        sil = float(cfg["silence_stop_seconds"])
        if sil > 0 and voiced and now - last_voice > sil:
            break

    if rec.poll() is None:
        rec.terminate()
    if not cancel.is_set():  # grab whatever is still sitting in the pipe
        try:
            rec.wait(timeout=0.3)
            buf += rec.stdout.read() or b""
        except Exception:
            pass
    buf = buf[: len(buf) // 2 * 2]
    return np.frombuffer(bytes(buf), np.int16).astype(np.float32) / 32768.0


def trim_to_speech(audio, np):
    """Energy gate: skip whisper entirely on silence (that's where it hallucinates
    "Thank you."), and trim leading/trailing silence so decoding is shorter."""
    n = 320  # 20 ms
    if len(audio) < RATE // 4:
        return None
    frames = audio[: len(audio) // n * n].reshape(-1, n)
    db = 20 * np.log10(np.sqrt((frames**2).mean(axis=1)) + 1e-9)
    noise = np.percentile(db, 10)
    voiced = np.where(db > max(noise + 12, -50))[0]
    if len(voiced) < 6:  # < 120 ms of anything louder than the room
        return None
    a = max(0, voiced[0] * n - int(0.25 * RATE))
    b = min(len(audio), (voiced[-1] + 1) * n + int(0.35 * RATE))
    return audio[a:b]


HALLUCINATIONS = {"thank you.", "thanks for watching!", "thank you for watching.", "you", "bye.", "."}


def transcribe(model, audio, cfg) -> str:
    segments, _ = model.transcribe(
        audio,
        language=cfg["language"] or None,
        beam_size=int(cfg["beam_size"]),
        best_of=1,
        temperature=0.0,  # no fallback re-decodes: predictable latency
        without_timestamps=True,
        condition_on_previous_text=False,
        vad_filter=False,
        initial_prompt=cfg["initial_prompt"] or None,
    )
    parts = []
    for s in segments:
        if s.no_speech_prob > 0.6 and s.avg_logprob < -1.0:
            continue
        parts.append(s.text.strip())
    text = " ".join(p for p in parts if p).strip()
    text = " ".join(text.split())
    if text.lower() in HALLUCINATIONS and len(audio) < 1.5 * RATE:
        return ""
    return text


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    sys.stderr.flush()
    # Hard exit: the model thread may still be inside ctranslate2/CUDA (e.g. "no speech" right
    # after start), and normal interpreter teardown would abort there. It's also faster.
    os._exit(code)
