# Jarvis WhatsApp Call Plugin

Standalone Windows plugin providing **WhatsApp Desktop voice call bridging**, **AI call screening**, **VB-Audio Virtual Cable routing**, **Windows UI Automation helpers**, and **Tier-2 outgoing-call confirmation**.

> **Credit:** Standalone plugin designed to work alongside [FatihMakes' Jarvis](https://github.com/FatihMakes/Mark-LVII) plugin architecture (no core framework files are bundled in this repository).

## Features
- **VB-Audio Virtual Cable Routing (`core/audio_devices.py`)** — routes AI TTS audio cleanly into WhatsApp Desktop's microphone and captures caller audio without acoustic feedback.
- **WhatsApp Desktop UI Automation (`core/ui_grounding.py`)** — inspects windows and call controls via Windows UI Automation (no brittle hardcoded screen coordinates).
- **Voice Call Screening & Outbound Calls (`plugins/whatsapp_voice_bridge.py`, `pipecat_call_pipeline.py`)** — answers or places WhatsApp calls via Gemini Live, screens spam/non-urgent callers, logs concise call summaries, and transfers urgent calls to the owner.
- **Caller History Helper (`skills/call_memory.py`)** — lightweight local call memory helper.
- **Tier-2 Confirmation Hook (`core/confirm.py`)** — prevents the model from forging `confirmed=yes` for outgoing calls; requires real UI/user approval.

## Repository Layout
```text
├── plugins/
│   └── whatsapp_voice_bridge.py   # Main WhatsApp Desktop call bridge & screener
├── skills/
│   └── call_memory.py             # Lightweight caller history helper
├── core/
│   ├── audio_devices.py           # Windows audio endpoint & VB-Audio helpers
│   ├── ui_grounding.py            # Windows UI Automation element inspector
│   └── confirm.py                 # Tier-2 confirmation gate (anti-forgery)
├── pipecat_call_pipeline.py       # Optional continuous full-duplex call pipeline
├── compat_stubs.py                # Minimal standalone config/stub shims
├── config.example.json            # Sanitized example configuration
├── .env.example                   # Environment variable template
├── requirements.txt               # Lightweight Windows pip deps (no PyTorch/CUDA)
├── LICENSE                        # MIT License
└── README.md
```

## Windows Setup (Step-by-Step)

### 1. Install VB-Audio Virtual Cable
1. Download and install **VB-Audio Virtual Cable** on Windows.
2. Reboot once if Windows does not immediately show `CABLE Input` and `CABLE Output`.

### 2. Wire the Audio Routing
```text
AI TTS Output      ──►  CABLE Input  (VB-Audio Virtual Cable)
CABLE Output       ──►  WhatsApp Desktop Microphone
Caller Audio       ──►  WhatsApp Desktop Speaker  ──►  AI Capture Input
```
1. Open **WhatsApp Desktop → Settings → Video & Voice**.
2. Set **Microphone** to **`CABLE Output (VB-Audio Virtual Cable)`**.
3. Keep your physical **Speakers / Headphones** as the default Windows playback device so the owner hears alert chimes and transferred calls.

### 3. Install Python Dependencies
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 4. Configure Environment & Policy
```powershell
copy .env.example .env
copy config.example.json config.json
```
Edit `.env` and `config.json` with your own `GEMINI_API_KEY`, `OWNER_NAME`, `ASSISTANT_NAME`, and `screening_rules`. Never commit `.env` or `config.json`.

### 5. Plug Into Your Host Assistant
- Drop `plugins/whatsapp_voice_bridge.py` and `skills/call_memory.py` into your Jarvis-compatible plugin/skill loader (alongside `core/audio_devices.py`, `core/ui_grounding.py`, and `core/confirm.py`).
- Register your HUD confirmation callbacks via `core.confirm.bind(show=..., hide=..., log=...)`.

## Safety & Privacy Notes
- Outgoing WhatsApp calls and external messages should always stay behind Tier-2 user confirmation (`core/confirm.py`).
- This repository contains **zero** API keys, tokens, phone numbers, personal logs, SQLite databases, or host framework core files.
- Example phone numbers use the placeholder `+91XXXXXXXXXX`.

## License
MIT © 2026 Anish Lokhande (`@anishbuildsjarvis`)
