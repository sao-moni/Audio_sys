"""
Real-Time System Audio Loopback Equalizer
==========================================
Captures system audio (loopback), applies a 10-band EQ in real-time,
and plays it back through your output device.

Requirements (install before running):
    pip install sounddevice numpy scipy websockets

On Windows: sounddevice supports WASAPI loopback natively.
On Linux:   use a PulseAudio monitor source (e.g. "pulse" with monitor device).
On macOS:   requires BlackHole or Loopback virtual audio driver.

Usage:
    python equalizer.py
Then open  http://localhost:8765  in your browser.
"""

import asyncio
import json
import threading
import time
import sys
import numpy as np
from scipy.signal import butter, sosfilt, sosfilt_zi
import websockets
import http.server
import socketserver
import os

# ── Optional sounddevice import (warn gracefully if missing) ──────────────────
try:
    import sounddevice as sd
    SD_AVAILABLE = True
except ImportError:
    SD_AVAILABLE = False
    print("[WARN] sounddevice not installed – audio will be simulated.")

# ─────────────────────────────────────────────────────────────────────────────
# EQ Configuration
# ─────────────────────────────────────────────────────────────────────────────

EQ_BANDS = [
    ("32 Hz",   32,    45),
    ("64 Hz",   64,    90),
    ("125 Hz",  125,  175),
    ("250 Hz",  250,  355),
    ("500 Hz",  500,  710),
    ("1 kHz",  1000, 1400),
    ("2 kHz",  2000, 2800),
    ("4 kHz",  4000, 5600),
    ("8 kHz",  8000, 11200),
    ("16 kHz", 16000, 20000),
]

SAMPLE_RATE = 48000
BLOCK_SIZE = 1024
CHANNELS = 2

# Shared state (thread-safe via GIL for simple floats)


class State:
    gains_db = [0.0] * len(EQ_BANDS)   # -12 … +12 dB per band
    volume = 1.0                       # master volume 0–1
    bypass = False                     # true = pass through unmodified
    active = True                      # set False to stop stream
    peak_l = 0.0                       # VU meter left
    peak_r = 0.0                       # VU meter right
    latency_ms = 0.0


state = State()

# ─────────────────────────────────────────────────────────────────────────────
# Filter helpers
# ─────────────────────────────────────────────────────────────────────────────


def make_bandpass_sos(low, high, fs, order=2):
    nyq = 0.5 * fs
    low = max(low / nyq, 1e-4)
    high = min(high / nyq, 0.9999)
    if low >= high:
        return None
    return butter(order, [low, high], btype='band', output='sos')


def make_lowshelf_sos(freq, fs, order=2):
    nyq = 0.5 * fs
    wn = min(freq / nyq, 0.9999)
    return butter(order, wn, btype='low', output='sos')


def make_highshelf_sos(freq, fs, order=2):
    nyq = 0.5 * fs
    wn = max(freq / nyq, 1e-4)
    return butter(order, wn, btype='high', output='sos')


class RealtimeEQ:
    """Maintains per-band IIR filter states for gapless streaming."""

    def __init__(self, bands, fs, channels):
        self.bands = bands
        self.fs = fs
        self.channels = channels
        self._build_filters()

    def _build_filters(self):
        self.sos_list = []
        self.zi_list = []          # one zi per band per channel
        n = self.channels
        for i, (name, low, high) in enumerate(self.bands):
            sos = make_bandpass_sos(low, high, self.fs)
            if sos is None:
                self.sos_list.append(None)
                self.zi_list.append(None)
            else:
                zi = np.zeros((sos.shape[0], 2, n))
                self.sos_list.append(sos)
                self.zi_list.append(zi)

    def process(self, data: np.ndarray, gains_db) -> np.ndarray:
        """data shape: (frames, channels)"""
        out = np.zeros_like(data)
        for i, (sos, zi) in enumerate(zip(self.sos_list, self.zi_list)):
            if sos is None:
                continue
            gain = 10 ** (gains_db[i] / 20.0)
            if abs(gain) < 1e-6:
                continue
            # Filter each channel
            filtered = np.empty_like(data)
            for ch in range(self.channels):
                y, self.zi_list[i][:, :, ch] = sosfilt(
                    sos, data[:, ch], zi=zi[:, :, ch])
                filtered[:, ch] = y
            out += filtered * gain
        return out


eq_processor = RealtimeEQ(EQ_BANDS, SAMPLE_RATE, CHANNELS)

# ─────────────────────────────────────────────────────────────────────────────
# Audio stream
# ─────────────────────────────────────────────────────────────────────────────


def audio_callback(indata, outdata, frames, time_info, status):
    t0 = time.perf_counter()

    if status:
        print(f"[AUDIO] {status}", file=sys.stderr)

    audio = indata.copy().astype(np.float32)

    # Ensure stereo
    if audio.ndim == 1:
        audio = np.column_stack([audio, audio])
    elif audio.shape[1] == 1:
        audio = np.column_stack([audio[:, 0], audio[:, 0]])
    elif audio.shape[1] > 2:
        audio = audio[:, :2]

    if state.bypass:
        processed = audio
    else:
        processed = eq_processor.process(audio, state.gains_db)

    # Master volume + soft-clip
    processed *= state.volume
    processed = np.tanh(processed)   # gentle saturation instead of hard clip

    # VU meter (peak in this block)
    state.peak_l = float(np.max(np.abs(processed[:, 0])))
    state.peak_r = float(np.max(np.abs(processed[:, 1])))

    outdata[:] = processed
    state.latency_ms = (time.perf_counter() - t0) * 1000


def find_loopback_device():
    """Find a WASAPI loopback device (Windows) or return None."""
    if not SD_AVAILABLE:
        return None, None
    devices = sd.query_devices()
    # On Windows with WASAPI, loopback devices have 'loopback' in name
    # or we look for the default output device's hostapi index
    try:
        hostapis = sd.query_hostapis()
        wasapi_index = next(
            (i for i, h in enumerate(hostapis) if 'WASAPI' in h['name']), None)
        if wasapi_index is not None:
            for i, d in enumerate(devices):
                if d['hostapi'] == wasapi_index and d['max_input_channels'] > 0:
                    if 'loopback' in d['name'].lower() or \
                       d['name'] == sd.query_devices(kind='output')['name']:
                        print(
                            f"[AUDIO] Found loopback device: [{i}] {d['name']}")
                        return i, d['default_samplerate']
    except Exception as e:
        print(f"[AUDIO] Loopback search: {e}")

    # Fallback: use default input (microphone / monitor)
    try:
        default = sd.query_devices(kind='input')
        print(f"[AUDIO] Using default input: {default['name']}")
        return None, default['default_samplerate']
    except:
        return None, SAMPLE_RATE


def run_audio_stream():
    if not SD_AVAILABLE:
        print("[AUDIO] Simulating audio (sounddevice not installed).")
        while state.active:
            t = time.time()
            state.peak_l = abs(np.sin(t * 2.3)) * 0.5
            state.peak_r = abs(np.sin(t * 1.7)) * 0.5
            time.sleep(0.05)
        return

    device_in, sr = find_loopback_device()
    fs = int(sr) if sr else SAMPLE_RATE

    print(f"[AUDIO] Starting stream  fs={fs}  block={BLOCK_SIZE}")

    try:
        with sd.Stream(
            samplerate=fs,
            blocksize=BLOCK_SIZE,
            dtype='float32',
            channels=CHANNELS,
            device=(device_in, None),   # None = default output
            callback=audio_callback,
            latency='low',
        ):
            while state.active:
                time.sleep(0.1)
    except Exception as e:
        print(f"[AUDIO ERROR] {e}")
        print("Tip: On Windows make sure you select a WASAPI loopback device.")
        print("     On Linux, use a PulseAudio monitor source.")
        print("     On macOS, install BlackHole virtual audio cable.")


# ─────────────────────────────────────────────────────────────────────────────
# WebSocket server  (control plane)
# ─────────────────────────────────────────────────────────────────────────────

CLIENTS = set()


async def broadcast(msg: dict):
    if CLIENTS:
        data = json.dumps(msg)
        await asyncio.gather(*[c.send(data) for c in CLIENTS], return_exceptions=True)


async def vu_pusher():
    """Push VU meter + latency to all clients ~20 fps."""
    while True:
        await asyncio.sleep(0.05)
        await broadcast({
            "type": "vu",
            "l": round(state.peak_l, 4),
            "r": round(state.peak_r, 4),
            "latency": round(state.latency_ms, 2),
        })


async def ws_handler(ws):
    CLIENTS.add(ws)
    # Send initial state
    await ws.send(json.dumps({
        "type": "init",
        "bands": [b[0] for b in EQ_BANDS],
        "gains": state.gains_db,
        "volume": state.volume,
        "bypass": state.bypass,
    }))
    try:
        async for raw in ws:
            msg = json.loads(raw)
            if msg["type"] == "set_gain":
                idx = int(msg["band"])
                val = float(msg["gain"])
                state.gains_db[idx] = max(-18, min(18, val))
            elif msg["type"] == "set_volume":
                state.volume = max(0, min(2, float(msg["value"])))
            elif msg["type"] == "bypass":
                state.bypass = bool(msg["value"])
            elif msg["type"] == "reset":
                state.gains_db = [0.0] * len(EQ_BANDS)
                state.volume = 1.0
                state.bypass = False
                await ws.send(json.dumps({
                    "type": "init",
                    "bands": [b[0] for b in EQ_BANDS],
                    "gains": state.gains_db,
                    "volume": state.volume,
                    "bypass": state.bypass,
                }))
    finally:
        CLIENTS.discard(ws)


async def ws_main():
    async with websockets.serve(ws_handler, "localhost", 8766):
        await vu_pusher()   # runs forever

# ─────────────────────────────────────────────────────────────────────────────
# HTTP server for the UI
# ─────────────────────────────────────────────────────────────────────────────

UI_DIR = os.path.join(os.path.dirname(__file__), "ui")


class SilentHTTPHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=UI_DIR, **kw)

    def log_message(self, *_):
        pass


def run_http():
    with socketserver.TCPServer(("localhost", 8765), SilentHTTPHandler) as httpd:
        httpd.serve_forever()

# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────


if __name__ == "__main__":
    os.makedirs(UI_DIR, exist_ok=True)

    # Audio thread
    audio_thread = threading.Thread(target=run_audio_stream, daemon=True)
    audio_thread.start()

    # HTTP thread
    http_thread = threading.Thread(target=run_http, daemon=True)
    http_thread.start()

    print("─" * 50)
    print("  🎚  Real-Time Loopback EQ  running!")
    print("  Open:  http://localhost:8765")
    print("  Ctrl+C to quit")
    print("─" * 50)

    try:
        asyncio.run(ws_main())
    except KeyboardInterrupt:
        state.active = False
        print("\nBye!")
