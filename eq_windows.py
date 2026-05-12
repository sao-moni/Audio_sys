"""
Windows System-Wide Real-Time EQ  (fixed)
==========================================
Fixes vs previous version:
  1. Host API matching — input & output must use the same host API (WASAPI/MME/etc)
     otherwise PortAudio throws PaErrorCode -9993.
  2. EQ is now peaking shelf filters (like every real EQ), NOT a bank of bandpass
     filters summed together. Bandpass-sum creates gaps and noise. Peaking filters
     apply ±dB shelves around center frequencies and the dry signal passes through
     unmodified at 0 dB — clean, gap-free, professional-sounding.

HOW IT WORKS:
  1. Install VB-Cable: https://vb-audio.com/Cable/
  2. Set "CABLE Input" as your Windows default playback device.
  3. Run this script.
  4. Open http://localhost:8765 — pick your real speakers as Output → Apply.
"""

import asyncio
import json
import threading
import time
import os
import numpy as np
from scipy.signal import sosfilt
import websockets
import http.server
import socketserver

try:
    import sounddevice as sd
    SD_AVAILABLE = True
except ImportError:
    SD_AVAILABLE = False
    print("[WARN] sounddevice not installed. Run: pip install sounddevice numpy scipy websockets")

# ─────────────────────────────────────────────────────────────────────────────
# EQ band definitions  (label, center_hz)
# ─────────────────────────────────────────────────────────────────────────────

EQ_BANDS = [
    ("32 Hz",    32),
    ("64 Hz",    64),
    ("125 Hz",  125),
    ("250 Hz",  250),
    ("500 Hz",  500),
    ("1 kHz",  1000),
    ("2 kHz",  2000),
    ("4 kHz",  4000),
    ("8 kHz",  8000),
    ("16 kHz",16000),
]

BLOCK_SIZE = 512
CHANNELS   = 2

# ─────────────────────────────────────────────────────────────────────────────
# Peaking EQ filter  (the correct way to do a graphic EQ)
# ─────────────────────────────────────────────────────────────────────────────
#
# Uses the Audio EQ Cookbook peak filter formula (Robert Bristow-Johnson).
# At 0 dB gain the filter is exactly unity — no coloration, no noise.
# At ±G dB it boosts/cuts a band around fc with quality factor Q.
#

def make_peak_sos(fc: float, gain_db: float, fs: float, Q: float = 1.4):
    A  = 10 ** (gain_db / 40.0)
    w0 = 2 * np.pi * fc / fs
    alpha = np.sin(w0) / (2 * Q)
    b0 =  1 + alpha * A
    b1 = -2 * np.cos(w0)
    b2 =  1 - alpha * A
    a0 =  1 + alpha / A
    a1 = -2 * np.cos(w0)
    a2 =  1 - alpha / A
    return np.array([[b0/a0, b1/a0, b2/a0, 1.0, a1/a0, a2/a0]])


class RealtimeEQ:
    def __init__(self, bands, fs: float, channels: int):
        self.bands    = bands
        self.fs       = fs
        self.channels = channels
        self.gains_db = [0.0] * len(bands)
        self._rebuild_all()

    def _rebuild_all(self):
        n = self.channels
        self.sos_list = []
        self.zi_list  = []
        for (_, fc), g in zip(self.bands, self.gains_db):
            fc_safe = min(fc, self.fs * 0.45)
            sos = make_peak_sos(fc_safe, g, self.fs)
            self.sos_list.append(sos)
            self.zi_list.append(np.zeros((1, 2, n)))

    def set_gain(self, band_idx: int, gain_db: float):
        self.gains_db[band_idx] = gain_db
        fc_safe = min(self.bands[band_idx][1], self.fs * 0.45)
        self.sos_list[band_idx] = make_peak_sos(fc_safe, gain_db, self.fs)
        self.zi_list[band_idx]  = np.zeros((1, 2, self.channels))

    def reset_zi(self):
        for i in range(len(self.bands)):
            self.zi_list[i] = np.zeros((1, 2, self.channels))

    def process(self, data: np.ndarray) -> np.ndarray:
        out = data.copy()
        for i, (sos, zi) in enumerate(zip(self.sos_list, self.zi_list)):
            if abs(self.gains_db[i]) < 0.05:
                continue
            for ch in range(self.channels):
                y, self.zi_list[i][:, :, ch] = sosfilt(
                    sos, out[:, ch], zi=zi[:, :, ch])
                out[:, ch] = y
        return out


eq: RealtimeEQ = None

# ─────────────────────────────────────────────────────────────────────────────
# Shared state
# ─────────────────────────────────────────────────────────────────────────────

class State:
    gains_db    = [0.0] * len(EQ_BANDS)
    volume      = 1.0
    bypass      = False
    active      = True
    peak_l      = 0.0
    peak_r      = 0.0
    latency_ms  = 0.0
    input_dev   = None
    output_dev  = None
    stream      = None
    error_msg   = ""
    sample_rate = 48000

state = State()

# ─────────────────────────────────────────────────────────────────────────────
# Audio callback
# ─────────────────────────────────────────────────────────────────────────────

def audio_callback(indata, outdata, frames, time_info, status):
    t0 = time.perf_counter()

    audio = indata[:frames].copy().astype(np.float32)

    if audio.ndim == 1:
        audio = np.column_stack([audio, audio])
    elif audio.shape[1] == 1:
        audio = np.column_stack([audio[:, 0], audio[:, 0]])
    elif audio.shape[1] > 2:
        audio = audio[:, :2]

    if state.bypass or eq is None:
        processed = audio
    else:
        processed = eq.process(audio)

    processed = processed * state.volume
    np.tanh(processed, out=processed)

    out_ch = outdata.shape[1] if outdata.ndim > 1 else 1
    if out_ch == 1:
        outdata[:, 0] = processed[:, 0]
    elif out_ch == 2:
        outdata[:] = processed
    else:
        outdata[:, :2] = processed
        outdata[:, 2:] = 0

    state.peak_l     = float(np.max(np.abs(processed[:, 0])))
    state.peak_r     = float(np.max(np.abs(processed[:, 1])))
    state.latency_ms = (time.perf_counter() - t0) * 1000

# ─────────────────────────────────────────────────────────────────────────────
# Device helpers
# ─────────────────────────────────────────────────────────────────────────────

def list_devices():
    if not SD_AVAILABLE:
        return []
    result = []
    try:
        all_devs = sd.query_devices()
        hostapis = sd.query_hostapis()
    except Exception:
        return []
    for i, d in enumerate(all_devs):
        ha_name = hostapis[d["hostapi"]]["name"] if d["hostapi"] < len(hostapis) else "?"
        result.append({
            "index":        i,
            "name":         d["name"],
            "inputs":       d["max_input_channels"],
            "outputs":      d["max_output_channels"],
            "hostapi":      d["hostapi"],
            "hostapi_name": ha_name,
            "samplerate":   int(d["default_samplerate"]),
            "is_cable_out": "cable output" in d["name"].lower(),
            "is_cable_in":  "cable input"  in d["name"].lower(),
        })
    return result


def find_compatible_output(in_hostapi: int, all_devs: list):
    candidates = [
        d for d in all_devs
        if d["outputs"] > 0
        and d["hostapi"] == in_hostapi
        and not d["is_cable_in"]
        and not d["is_cable_out"]
    ]
    return candidates[0] if candidates else None


def auto_select_devices():
    devs = list_devices()
    cable = next((d for d in devs if d["is_cable_out"] and d["inputs"] > 0), None)
    if not cable:
        cable = next((d for d in devs if d["inputs"] > 0), None)
    if not cable:
        state.error_msg = "No input device found."
        return
    state.input_dev = cable["index"]
    out = find_compatible_output(cable["hostapi"], devs)
    state.output_dev = out["index"] if out else None
    print(f"[DEVICE] Input  [{cable['index']}] {cable['name']}  ({cable['hostapi_name']})")
    print(f"[DEVICE] Output [{out['index'] if out else 'None'}] "
          f"{out['name'] if out else 'default'}  "
          f"({'same API ✓' if out else '?'})")

# ─────────────────────────────────────────────────────────────────────────────
# Stream management
# ─────────────────────────────────────────────────────────────────────────────

def stop_stream():
    if state.stream:
        try:
            state.stream.stop()
            state.stream.close()
        except Exception:
            pass
        state.stream = None


def start_stream():
    global eq

    if not SD_AVAILABLE:
        _simulate_vu()
        return

    stop_stream()

    in_idx  = state.input_dev
    out_idx = state.output_dev

    if in_idx is None:
        state.error_msg = "CABLE Output not found. Install VB-Cable: https://vb-audio.com/Cable/"
        print("[ERROR]", state.error_msg)
        return

    try:
        raw_devs = sd.query_devices()
        in_info  = raw_devs[in_idx]
        fs       = int(in_info["default_samplerate"])
        state.sample_rate = fs

        # Enforce same host API
        if out_idx is not None:
            out_info = raw_devs[out_idx]
            if in_info["hostapi"] != out_info["hostapi"]:
                all_d  = list_devices()
                compat = find_compatible_output(in_info["hostapi"], all_d)
                if compat:
                    print(f"[WARN] Output was on a different host API — "
                          f"switching to [{compat['index']}] {compat['name']}")
                    out_idx = compat["index"]
                    state.output_dev = out_idx
                else:
                    print("[WARN] No same-API output found — using system default.")
                    out_idx = None
                    state.output_dev = None

        # Build EQ at the real sample rate
        eq = RealtimeEQ(EQ_BANDS, fs, CHANNELS)
        for i, g in enumerate(state.gains_db):
            eq.set_gain(i, g)

        print(f"[AUDIO] Starting stream — in:{in_idx}  out:{out_idx}  fs:{fs}  block:{BLOCK_SIZE}")

        stream = sd.Stream(
            samplerate = fs,
            blocksize  = BLOCK_SIZE,
            dtype      = 'float32',
            channels   = CHANNELS,
            device     = (in_idx, out_idx),
            callback   = audio_callback,
            latency    = 'low',
        )
        stream.start()
        state.stream    = stream
        state.error_msg = ""
        print("[AUDIO] Stream running ✓")

    except Exception as e:
        state.error_msg = str(e)
        print(f"[ERROR] Stream failed: {e}")
        print("[TIP]  -9993 = host API mismatch. Open the UI and pick Input + Output "
              "from the same host API (same api= column in the device list above).")


def _simulate_vu():
    def _loop():
        t = 0
        while state.active:
            t += 0.05
            state.peak_l = abs(np.sin(t * 2.1)) * 0.5
            state.peak_r = abs(np.sin(t * 1.7 + 0.4)) * 0.5
            time.sleep(0.05)
    threading.Thread(target=_loop, daemon=True).start()

# ─────────────────────────────────────────────────────────────────────────────
# WebSocket
# ─────────────────────────────────────────────────────────────────────────────

CLIENTS = set()

async def broadcast(msg):
    if CLIENTS:
        data = json.dumps(msg)
        await asyncio.gather(*[c.send(data) for c in CLIENTS], return_exceptions=True)

async def vu_pusher():
    while True:
        await asyncio.sleep(0.05)
        await broadcast({
            "type":    "vu",
            "l":       round(state.peak_l, 4),
            "r":       round(state.peak_r, 4),
            "latency": round(state.latency_ms, 2),
            "error":   state.error_msg,
        })

async def ws_handler(ws):
    CLIENTS.add(ws)
    await ws.send(json.dumps({
        "type":       "init",
        "bands":      [b[0] for b in EQ_BANDS],
        "gains":      state.gains_db,
        "volume":     state.volume,
        "bypass":     state.bypass,
        "devices":    list_devices(),
        "input_dev":  state.input_dev,
        "output_dev": state.output_dev,
        "error":      state.error_msg,
    }))
    try:
        async for raw in ws:
            msg = json.loads(raw)

            if msg["type"] == "set_gain":
                i = int(msg["band"])
                g = max(-18.0, min(18.0, float(msg["gain"])))
                state.gains_db[i] = g
                if eq:
                    eq.set_gain(i, g)

            elif msg["type"] == "set_volume":
                state.volume = max(0.0, min(2.0, float(msg["value"])))

            elif msg["type"] == "bypass":
                state.bypass = bool(msg["value"])

            elif msg["type"] == "set_devices":
                state.input_dev  = msg.get("input")
                state.output_dev = msg.get("output")
                threading.Thread(target=start_stream, daemon=True).start()

            elif msg["type"] == "reset":
                state.gains_db = [0.0] * len(EQ_BANDS)
                state.volume   = 1.0
                state.bypass   = False
                if eq:
                    for i in range(len(EQ_BANDS)):
                        eq.set_gain(i, 0.0)
                await ws.send(json.dumps({
                    "type":       "init",
                    "bands":      [b[0] for b in EQ_BANDS],
                    "gains":      state.gains_db,
                    "volume":     state.volume,
                    "bypass":     state.bypass,
                    "devices":    list_devices(),
                    "input_dev":  state.input_dev,
                    "output_dev": state.output_dev,
                    "error":      state.error_msg,
                }))

    finally:
        CLIENTS.discard(ws)

async def ws_main():
    async with websockets.serve(ws_handler, "localhost", 8766):
        await vu_pusher()

# ─────────────────────────────────────────────────────────────────────────────
# HTTP
# ─────────────────────────────────────────────────────────────────────────────

UI_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")

class SilentHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=UI_DIR, **kw)
    def log_message(self, *_):
        pass

def run_http():
    with socketserver.TCPServer(("localhost", 8765), SilentHandler) as srv:
        srv.serve_forever()

# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    os.makedirs(UI_DIR, exist_ok=True)

    if SD_AVAILABLE:
        print("─" * 64)
        print("  Available audio devices:")
        for d in list_devices():
            tag = ""
            if d["is_cable_out"]: tag = "  ← use as INPUT"
            if d["is_cable_in"]:  tag = "  ← VB-Cable sink"
            print(f"  [{d['index']:2d}] {d['name'][:38]:<38} "
                  f"i={d['inputs']} o={d['outputs']} api={d['hostapi_name'][:10]}{tag}")
        print("─" * 64)
        auto_select_devices()
        threading.Thread(target=start_stream, daemon=True).start()
    else:
        print("[WARN] sounddevice not available.")

    threading.Thread(target=run_http, daemon=True).start()
    print(f"\n  Open → http://localhost:8765\n")

    try:
        asyncio.run(ws_main())
    except KeyboardInterrupt:
        stop_stream()
        state.active = False
        print("\nBye!")
