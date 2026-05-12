# 🎚️ Real-Time Loopback EQ

Captures your system audio output, applies a **10-band parametric EQ in real-time**, and plays it back — with a slick browser-based control panel.

---

## Quick Start

### 1. Install dependencies

```bash
pip install sounddevice numpy scipy websockets
```

> On Windows you also need the WASAPI driver (comes with sounddevice).  
> On Linux, PulseAudio or PipeWire is used via the monitor source.  
> On macOS, install [BlackHole](https://existential.audio/blackhole/) virtual audio driver.

### 2. Run the app

```bash
python equalizer.py
```

### 3. Open the UI

Go to **http://localhost:8765** in your browser.

---

## Platform Setup

### Windows
sounddevice automatically finds WASAPI loopback devices. If it can't, open Sound Settings → Recording → enable "Stereo Mix" or use WASAPI loopback in the device list.

### Linux (PulseAudio)
```bash
# Find your monitor source name
pactl list sources | grep -A2 monitor

# Set it as default input (replace with your source name)
pactl set-default-source alsa_output.pci-0000_00_1f.3.analog-stereo.monitor
```

### macOS
1. Install BlackHole: https://existential.audio/blackhole/
2. Create a Multi-Output Device in Audio MIDI Setup
3. Set it as your system output + use it as input in the app

---

## Features

| Feature | Details |
|---|---|
| **10-band EQ** | 32 Hz → 16 kHz with ±18 dB per band |
| **Real-time curve** | Visual EQ curve updates as you drag |
| **VU meters** | L/R peak meters with dBFS readout |
| **Latency display** | Live processing latency in ms |
| **Bypass** | Instantly A/B compare with/without EQ |
| **Presets** | Flat, Bass Boost, Vocal, Treble Boost, Loudness, Soft |
| **Master volume** | 0–200% with soft saturation clip protection |
| **WebSocket control** | Browser UI → Python engine via ws://localhost:8766 |

---

## Architecture

```
System Audio Output
       │
   [WASAPI/PulseAudio loopback capture]
       │
   sounddevice Stream callback  ─────────────────┐
       │                                          │
   RealtimeEQ.process()                   WebSocket server
   (10-band IIR filters, stateful zi)     (ws://localhost:8766)
       │                                          │
   Master volume + soft clip               Browser UI
       │                                  (http://localhost:8765)
   Output Device playback
```

---

## Troubleshooting

**No audio / silent output**  
- On Windows: run as administrator, check WASAPI loopback devices
- On Linux: check `pactl list sources` and set correct monitor  
- On macOS: ensure BlackHole is configured in Audio MIDI Setup

**High latency**  
- Reduce `BLOCK_SIZE` in equalizer.py (try 512 or 256)
- Use a lower latency audio device

**Feedback loop / echo**  
- If monitoring through speakers while capturing loopback, you may get feedback. Use headphones.
