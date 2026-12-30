"""
JARVIS Plugin — WhatsApp Call Screener & Gatekeeper (Two-Way Charon Voice)

Automatic WhatsApp Desktop Call Screener & Gatekeeper:
1. set_whatsapp_call_screening(enabled=True, screening_rules=...): Arms/disarms automatic screening (persisted in config/whatsapp_screener.json, defaults to enabled=True).
2. screen_current_whatsapp_call(screening_rules=""): Answers and screens a ringing/active call immediately.
3. end_whatsapp_call(): Stops CallScreenerSession and clicks End call in WhatsApp Desktop.
4. Internal Gemini Live call-decision tools inside CallScreenerSession:
   - transfer_call_to_owner(caller_name, reason)
   - reject_and_log_call(caller_name, message)
5. Also supports reply_on_whatsapp_call, speak_on_whatsapp_call, call_whatsapp_contact, check_incoming_whatsapp_call, add_whatsapp_contact.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_DEFAULT_SCREENING_RULES = (
    "Transfer urgent calls, family, or work emergencies to the owner. "
    "Take a message and hang up for routine, unknown, or spam calls."
)

PLUGIN = {
    "name": "whatsapp_voice_bridge",
    "tier": "core",
    "brief": "WhatsApp Call Screener & Gatekeeper: auto-answer, screen callers in Charon voice, transfer or log & hang up.",
    "description": (
        "Automatic WhatsApp Desktop Call Screener & Gatekeeper in JARVIS's Charon voice. "
        "CRITICAL: Whenever the user asks to enable/disable call screening, answer or screen an incoming WhatsApp call, "
        "reply on a live call, place a call, or hang up, you MUST call this tool immediately — NEVER just reply verbally. "
        "Actions supported: "
        "1) 'make_call' (make_whatsapp_call): Places an outbound WhatsApp voice call to a contact name or phone number, waits for pickup, and speaks/converses on the owner's behalf using instructions. "
        "2) 'set_screening' (set_whatsapp_call_screening): Arms or disarms automatic hands-free screening (pass enabled='true'/'false' and optional screening_rules). "
        "3) 'screen_call' / 'answer' (screen_current_whatsapp_call): Immediately answers a ringing WhatsApp call and runs CallScreenerSession. "
        "4) 'end' / 'decline' (end_whatsapp_call): Stops CallScreenerSession and clicks End call in WhatsApp Desktop. "
        "5) 'reply' (reply_on_whatsapp_call): Injects a mid-call instruction/reply into an active call session. "
        "6) 'send_message' (send_whatsapp_message): Sends a WhatsApp text message to a contact or 'Me'. "
        "Outbound calls, messages, call actions, contact changes and screening changes require one direct HUD approval. When this tool returns CONFIRMATION_PENDING, wait for the user's decision. "
        "7) 'speak' (speak_on_whatsapp_call), 'check_incoming', 'add_contact', "
        "8) 'get_updates' (get_recent_call_updates): Read-only summary of recent WhatsApp callers and what they wanted to say. "
        "Trigger phrases: 'call on whatsapp', 'make a whatsapp call to', 'tell X on whatsapp call', 'screen whatsapp calls', "
        "'answer whatsapp call', 'end whatsapp call', 'hang up whatsapp', 'reply on call', 'updates from recent callers', 'what did callers say'."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": (
                    "Operation: 'make_call', 'set_screening', 'screen_call', 'end', 'decline', "
                    "'reply', 'send_message', 'speak', 'check_incoming', 'add_contact', or 'get_updates'."
                ),
            },
            "contact_or_number": {
                "type": "STRING",
                "description": "Contact name or phone number (e.g. '+91...') for 'make_call' or 'send_message'.",
            },
            "instructions": {
                "type": "STRING",
                "description": "What JARVIS should say/ask/accomplish on the outbound WhatsApp call.",
            },
            "notify_me_on_whatsapp": {
                "type": "BOOLEAN",
                "description": "If true on 'make_call', sends the call summary to your own 'Me (You)' WhatsApp chat after hanging up.",
            },
            "enabled": {
                "type": "STRING",
                "description": "For 'set_screening': 'true' to arm automatic call screening, 'false' to disarm.",
            },
            "screening_rules": {
                "type": "STRING",
                "description": "Custom screening policy telling JARVIS which calls to transfer to the owner vs. log & hang up.",
            },
            "message_or_instruction": {
                "type": "STRING",
                "description": "Mid-call reply or speech text for 'reply' or 'speak'.",
            },
            "contact_name": {
                "type": "STRING",
                "description": "Alias for contact_or_number or name for 'add_contact'.",
            },
            "phone_or_label": {
                "type": "STRING",
                "description": "Phone number or WhatsApp display label when calling 'add_contact'.",
            },
        },
        "required": ["action"],
    },
}


def _base_dir() -> Path:
    return Path(__file__).resolve().parent.parent


_DEBUG_LOG_LOCK = threading.Lock()


_LOGURU_READY = False
_LOGURU_LOGGER = None


def _get_rot_logger():
    global _LOGURU_READY, _LOGURU_LOGGER
    if _LOGURU_READY:
        return _LOGURU_LOGGER
    _LOGURU_READY = True
    try:
        from loguru import logger as _lg
        mem_dir = _base_dir() / "memory"
        mem_dir.mkdir(parents=True, exist_ok=True)
        log_path = mem_dir / "whatsapp_screener_debug.log"
        sub = _lg.bind(wa_bridge=True)
        sub.add(
            str(log_path),
            rotation="2 MB",
            retention=3,
            compression="zip",
            enqueue=True,
            encoding="utf-8",
            filter=lambda rec: rec["extra"].get("wa_bridge", False),
            format="[{time:YYYY-MM-DD HH:mm:ss.SSS}] {message}",
        )
        _LOGURU_LOGGER = sub
    except Exception:
        _LOGURU_LOGGER = None
    return _LOGURU_LOGGER


def _debug_log(msg: str) -> None:
    """Appends a timestamped debug line to memory/whatsapp_screener_debug.log via loguru rotation."""
    try:
        lg = _get_rot_logger()
        if lg is not None:
            lg.info(msg)
            return
        mem_dir = _base_dir() / "memory"
        mem_dir.mkdir(parents=True, exist_ok=True)
        log_path = mem_dir / "whatsapp_screener_debug.log"
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        with _DEBUG_LOG_LOCK:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"[{ts}] {msg}\n")
                f.flush()
    except Exception:
        pass


class SileroVADGuard:
    """Lightweight ONNX Silero VAD guard (16 kHz) with automatic RMS fallback."""

    def __init__(self, threshold: float = 0.45):
        import numpy as np

        self.threshold = float(threshold)
        self._sess = None
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._ctx = np.zeros((1, 64), dtype=np.float32)
        self._sr = np.array(16000, dtype=np.int64)
        self._buf = np.zeros(0, dtype=np.float32)

        model_path = _base_dir() / "tools" / "vad" / "silero_vad.onnx"
        if model_path.is_file():
            try:
                import onnxruntime as ort
                opts = ort.SessionOptions()
                opts.intra_op_num_threads = 1
                opts.inter_op_num_threads = 1
                self._sess = ort.InferenceSession(str(model_path), sess_options=opts, providers=["CPUExecutionProvider"])
            except Exception:
                self._sess = None

    def speech_prob(self, pcm16_float: Any) -> Optional[float]:
        """Returns max speech probability across 512-sample (32 ms) 16 kHz windows, or None if unavailable."""
        if self._sess is None:
            return None
        import numpy as np

        x = np.asarray(pcm16_float, dtype=np.float32).reshape(-1)
        if x.size == 0:
            return 0.0
        if np.max(np.abs(x)) > 1.5:
            x = x / 32768.0
        self._buf = np.concatenate([self._buf, x])
        max_p = 0.0
        ran = False
        while self._buf.size >= 512:
            win = self._buf[:512][None, :]
            self._buf = self._buf[512:]
            inp = np.concatenate([self._ctx, win], axis=1)
            out, new_state = self._sess.run(None, {"input": inp, "state": self._state, "sr": self._sr})
            self._state = new_state
            self._ctx = win[:, -64:]
            p = float(out[0][0])
            if p > max_p:
                max_p = p
            ran = True
        return max_p if ran else None

    def is_speech(self, pcm16_float: Any, rms: float = 0.0, threshold: Optional[float] = None) -> bool:
        thr = self.threshold if threshold is None else float(threshold)
        prob = self.speech_prob(pcm16_float)
        if prob is not None:
            return prob >= thr
        return rms >= 450.0


def _screener_config_file() -> Path:
    cfg = _base_dir() / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    return cfg / "whatsapp_screener_state.json"


def _load_screener_config() -> Dict[str, Any]:
    for fname in ("whatsapp_screener_state.json", "whatsapp_screener.json"):
        p = _base_dir() / "config" / fname
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
    return {"enabled": True, "screening_rules": _DEFAULT_SCREENING_RULES}


def _save_screener_config(enabled: bool, rules: str) -> None:
    payload = json.dumps({"enabled": bool(enabled), "screening_rules": rules}, indent=4)
    for fname in ("whatsapp_screener_state.json", "whatsapp_screener.json"):
        p = _base_dir() / "config" / fname
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(payload, encoding="utf-8")


def _contacts_file() -> Path:
    cfg = _base_dir() / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    return cfg / "whatsapp_contacts.json"


def _load_contacts() -> Dict[str, Dict[str, str]]:
    p = _contacts_file()
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def add_whatsapp_contact(name: str, phone_or_label: str) -> str:
    """Adds or updates a contact in config/whatsapp_contacts.json."""
    clean_name = (name or "").strip()
    clean_val = (phone_or_label or "").strip()
    if not clean_name or not clean_val:
        return "Sir, please provide both a contact name and a phone number or WhatsApp label."

    contacts = _load_contacts()
    contacts[clean_name.lower()] = {"name": clean_name, "phone_or_label": clean_val}
    _contacts_file().write_text(json.dumps(contacts, indent=4), encoding="utf-8")
    return f"Saved WhatsApp contact '{clean_name}' ({clean_val}) to directory."


def _resolve_contact(contact_name: str) -> str:
    q = (contact_name or "").strip()
    if not q:
        return ""
    contacts = _load_contacts()
    entry = contacts.get(q.lower())
    if entry:
        return entry.get("phone_or_label") or q
    for k, v in contacts.items():
        if q.lower() in k:
            return v.get("phone_or_label") or q
    return q


# ── UIAutomation & UIPI Helpers (Thread-Safe COM) ────────────────────────────

def _check_uipi_mismatch() -> Optional[str]:
    """Checks if WhatsApp Desktop is running elevated while this process is not."""
    try:
        import ctypes
        import psutil

        if bool(ctypes.windll.shell32.IsUserAnAdmin()):
            return None

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        TOKEN_QUERY = 0x0008
        TokenElevation = 20

        for proc in psutil.process_iter(["pid", "name"]):
            pname = (proc.info.get("name") or "").lower()
            if "whatsapp" not in pname:
                continue
            h_proc = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, proc.info["pid"])
            if not h_proc:
                return (
                    "[UIPI WARNING] WhatsApp Desktop appears to be running elevated (Administrator) "
                    "while JARVIS is not. Windows blocks UI clicks across privilege levels."
                )
            try:
                h_tok = ctypes.c_void_p()
                if ctypes.windll.advapi32.OpenProcessToken(h_proc, TOKEN_QUERY, ctypes.byref(h_tok)):
                    try:
                        elev = ctypes.c_uint(0)
                        ret_len = ctypes.c_uint(0)
                        if ctypes.windll.advapi32.GetTokenInformation(
                            h_tok, TokenElevation, ctypes.byref(elev), ctypes.sizeof(elev), ctypes.byref(ret_len)
                        ) and elev.value != 0:
                            return (
                                "[UIPI WARNING] WhatsApp Desktop is running as Administrator while JARVIS is not. "
                                "Windows blocks UI clicks across privilege levels."
                            )
                    finally:
                        ctypes.windll.kernel32.CloseHandle(h_tok)
            finally:
                ctypes.windll.kernel32.CloseHandle(h_proc)
    except Exception:
        pass
    return None


def _click_bounding_center(ctrl) -> bool:
    """Physically clicks the bounding-box center of a uiautomation control via pyautogui."""
    try:
        import pyautogui
        rect = ctrl.BoundingRectangle
        if rect and rect.right > rect.left and rect.bottom > rect.top:
            pyautogui.click((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
            return True
    except Exception:
        pass
    return False


def _find_and_invoke_button(
    patterns: Tuple[str, ...],
    window_hints: Tuple[str, ...],
    max_depth: int = 10,
    physical_click: bool = False,
    control_types: Tuple[str, ...] = ("ButtonControl",),
) -> Optional[str]:
    """
    Searches matching top-level desktop windows and Windows toast notifications via uiautomation
    for a control whose Name or AutomationId contains any pattern in `patterns`,
    triggers InvokePattern, and optionally performs a physical pyautogui.click() at its center.
    """
    import uiautomation as auto

    with auto.UIAutomationInitializerInThread():
        root = auto.GetRootControl()
        for win in root.GetChildren():
            try:
                hay = f"{win.Name or ''} {win.ClassName or ''}".lower()
                if not any(h in hay for h in window_hints):
                    continue

                queue = [(win, 0)]
                while queue:
                    ctrl, depth = queue.pop(0)
                    if depth > max_depth:
                        continue
                    try:
                        b_name = (ctrl.Name or "").strip()
                        b_aid = (ctrl.AutomationId or "").strip()
                        target_str = f"{b_name} {b_aid}".lower()
                        is_match_type = ctrl.ControlTypeName in control_types or any(
                            k in b_aid.lower() for k in ("acceptcall", "answercall", "endcall")
                        )
                        if is_match_type and target_str.strip() and any(pat in target_str for pat in patterns):
                            invoked = False
                            try:
                                inv = ctrl.GetInvokePattern()
                                if inv:
                                    inv.Invoke()
                                    invoked = True
                            except Exception:
                                pass
                            if physical_click:
                                _click_bounding_center(ctrl)
                            elif not invoked:
                                ctrl.Click(simulateMove=False)
                            return b_name or b_aid
                        if depth < max_depth:
                            for child in ctrl.GetChildren():
                                queue.append((child, depth + 1))
                    except Exception:
                        continue
            except Exception:
                continue
    return None


def _has_active_call_controls() -> bool:
    """
    Returns True if an active WhatsApp call window is open (e.g. 'Voice call' / 'Video call' without
    an Accept button, or any WhatsApp window containing End call / Mute / Hang up / Microphone controls).
    """
    import uiautomation as auto

    hints = ("applicationframewindow", "winuidesktopwin32windowclass", "popuphost", "whatsapp", "voice call", "video call")
    try:
        with auto.UIAutomationInitializerInThread():
            root = auto.GetRootControl()
            for win in root.GetChildren():
                try:
                    w_name = (win.Name or "").strip().lower()
                    w_cls = (win.ClassName or "").strip().lower()
                    hay = f"{w_name} {w_cls}"
                    if not any(h in hay for h in hints):
                        continue
                    is_call_win = ("voice call" in w_name or "video call" in w_name)
                    has_accept = False
                    has_active_btn = False
                    queue = [(win, 0)]
                    while queue:
                        ctrl, depth = queue.pop(0)
                        if depth > 14:
                            continue
                        try:
                            if ctrl.ControlTypeName == "ButtonControl":
                                label = f"{ctrl.Name or ''} {ctrl.AutomationId or ''}".lower()
                                if any(k in label for k in ("accept", "answer", "acceptcall")):
                                    has_accept = True
                                if any(k in label for k in ("end call", "mute", "leave", "endcall", "hang up", "microphone")):
                                    has_active_btn = True
                            if depth < 14:
                                for child in ctrl.GetChildren():
                                    queue.append((child, depth + 1))
                        except Exception:
                            continue
                    if has_active_btn or (is_call_win and not has_accept):
                        return True
                except Exception:
                    continue
    except Exception:
        pass
    return False


def _wait_for_active_call_controls(timeout_s: float = 8.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if _has_active_call_controls():
            return True
        time.sleep(0.3)
    return False


def _switch_whatsapp_mic(target_keywords: Tuple[str, ...]) -> bool:
    """
    Uses uiautomation on the active WhatsApp Desktop call window to open the audio/mic selector
    ('...' More or '^' next to Mute) and switch the in-call Microphone to a matching device.
    """
    call_hints = (
        "applicationframewindow", "winuidesktopwin32windowclass", "popuphost",
        "whatsapp", "voice call", "video call",
    )
    opened = _find_and_invoke_button(
        ("more", "audio", "microphone", "device", "settings", "..."),
        call_hints,
        max_depth=10,
        physical_click=True,
    )
    if opened:
        time.sleep(0.45)
        selected = _find_and_invoke_button(
            target_keywords,
            call_hints + ("popup", "menu", "flyout"),
            max_depth=12,
            physical_click=True,
            control_types=("MenuItemControl", "ListItemControl", "ButtonControl", "RadioButtonControl"),
        )
        if selected:
            return True
    return False


def _switch_whatsapp_mic_to_usb() -> bool:
    """Switches the active WhatsApp Desktop call Microphone to the physical USB Microphone."""
    return _switch_whatsapp_mic(("microphone (usb", "usb audio", "usb"))


def _switch_whatsapp_mic_to_cable() -> bool:
    """Switches the active WhatsApp Desktop call Microphone to CABLE Output (VB-Audio Virtual Cable)."""
    return _switch_whatsapp_mic(("cable output", "vb-audio"))


def check_incoming_whatsapp_call() -> str:
    """Checks Windows UI windows and toast notifications for an active ringing WhatsApp call."""
    import uiautomation as auto

    hints = ("whatsapp", "new notification", "windows.ui.core.corewindow", "applicationframewindow", "voice call")
    try:
        with auto.UIAutomationInitializerInThread():
            root = auto.GetRootControl()
            for win in root.GetChildren():
                try:
                    w_name = (win.Name or "").strip()
                    hay = f"{w_name} {win.ClassName or ''}".lower()
                    if not any(h in hay for h in hints):
                        continue

                    found_accept = False
                    texts = []
                    queue = [(win, 0)]
                    while queue:
                        ctrl, depth = queue.pop(0)
                        if depth > 7:
                            continue
                        try:
                            ct = ctrl.ControlTypeName
                            cname = (ctrl.Name or "").strip()
                            caid = (ctrl.AutomationId or "").strip()
                            if ct == "ButtonControl" and any(p in f"{cname} {caid}".lower() for p in ("accept", "answer", "acceptcall", "decline")):
                                found_accept = True
                            elif ct == "TextControl" and cname:
                                texts.append(cname)
                            if depth < 7:
                                for child in ctrl.GetChildren():
                                    queue.append((child, depth + 1))
                        except Exception:
                            continue

                    if found_accept:
                        caller = next(
                            (t for t in texts if "incoming" not in t.lower() and "whatsapp" not in t.lower() and "voice" not in t.lower()),
                            w_name or "Unknown caller",
                        )
                        return f"Incoming WhatsApp call detected from: {caller}."
                except Exception:
                    continue
        return "No incoming WhatsApp call is currently ringing."
    except Exception as e:
        return f"Sir, could not check WhatsApp call windows: {e}"


# ── Audio Device, Loopback & Synthesis Helpers ───────────────────────────────

def _find_cable_input_device() -> Tuple[Optional[int], str, float, int]:
    """
    Finds the best output device starting with 'CABLE Input (VB-Audio Virtual Cable)'
    with max_output_channels >= 2, preferring Windows WASAPI or DirectSound over WDM-KS.
    """
    import sounddevice as sd

    apis = sd.query_hostapis()
    candidates = []
    for idx, dev in enumerate(sd.query_devices()):
        out_ch = int(dev.get("max_output_channels", 0))
        name = dev.get("name", "")
        if out_ch >= 2 and name.lower().startswith("cable input"):
            api_name = apis[dev["hostapi"]]["name"].lower() if dev.get("hostapi") is not None else ""
            if "wdm-ks" in api_name:
                continue
            score = 0
            if name.startswith("CABLE Input (VB-Audio Virtual Cable)"):
                score += 100
            if "wasapi" in api_name:
                score += 60
            elif "directsound" in api_name:
                score += 50
            elif "mme" in api_name:
                score += 30
            if out_ch == 2:
                score += 20
            if float(dev.get("default_samplerate", 44100.0)) == 48000.0:
                score += 10
            candidates.append((score, idx, name, float(dev.get("default_samplerate", 48000.0)), out_ch))

    if not candidates:
        return None, "", 48000.0, 2

    candidates.sort(key=lambda x: x[0], reverse=True)
    _, idx, name, sr, ch = candidates[0]
    return idx, name, sr, ch


def _get_wasapi_loopback_device(p) -> Dict[str, Any]:
    """
    Finds the WASAPI host API defaultOutputDevice (physical Speakers/Headphones)
    and matches it in PyAudioWPatch's get_loopback_device_info_generator().
    NEVER selects CABLE Input as the loopback source.
    """
    import pyaudiowpatch as pyaudio

    wasapi_info = p.get_host_api_info_by_type(pyaudio.paWASAPI)
    default_out = p.get_device_info_by_index(wasapi_info["defaultOutputDevice"])
    out_name = default_out.get("name", "")

    non_cable_lbs = []
    for lb in p.get_loopback_device_info_generator():
        lb_name = lb.get("name", "")
        if "cable" in lb_name.lower():
            continue
        non_cable_lbs.append(lb)
        if out_name and "cable" not in out_name.lower() and out_name in lb_name:
            return lb

    if non_cable_lbs:
        return non_cable_lbs[0]
    raise RuntimeError("No physical WASAPI [Loopback] speaker/headphone device found (only CABLE devices present).")


def _get_caller_capture_device(p) -> Tuple[Dict[str, Any], str]:
    """
    Supports both:
    1) Optional second virtual cable input if installed (e.g. CABLE-B Output / Virtual Cable 2 / Voicemeeter).
    2) Default single VB-CABLE + physical WASAPI [Loopback] speaker/headphone capture.
    NEVER selects primary CABLE Input or primary CABLE Output (used for WhatsApp Mic).
    """
    secondary_hints = ("cable-b output", "vb-audio cable b", "cable output 2", "virtual cable 2", "voicemeeter out")
    for idx in range(p.get_device_count()):
        try:
            dev = p.get_device_info_by_index(idx)
            name = (dev.get("name") or "").lower()
            if int(dev.get("maxInputChannels", 0)) > 0 and any(h in name for h in secondary_hints):
                return dev, "secondary_virtual_cable"
        except Exception:
            continue

    return _get_wasapi_loopback_device(p), "wasapi_loopback"


def _get_gemini_key_and_live_model() -> Tuple[str, str]:
    api_key = ""
    cfg_path = _base_dir() / "config" / "api_keys.json"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            api_key = (cfg.get("gemini_api_key") or "").strip()
        except Exception:
            pass
    live_model = "models/gemini-3.1-flash-live-preview"
    try:
        from core import gemini as _gemini
        live_model = _gemini.live_model() or live_model
    except Exception:
        pass
    return api_key, live_model


def _synthesize_speech_pcm(text: str) -> Tuple[Any, int]:
    """Synthesizes speech as float32 mono numpy array + sample rate (Charon -> edge-tts en-GB -> SAPI)."""
    import numpy as np

    api_key, _ = _get_gemini_key_and_live_model()
    try:
        from compat_stubs import get_voice
        voice_name = (get_voice() or "Charon").strip() or "Charon"
    except Exception:
        voice_name = "Charon"

    try:
        from providers.tts_gemini import GeminiTTS
        tts = GeminiTTS({"api_key": api_key, "voice": voice_name, "fallback_voice": "en-GB-RyanNeural"})
        pcm = tts._synth_gemini_blocking(text, voice_name)
        if pcm:
            return np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0, 24000
    except Exception:
        pass

    try:
        import edge_tts
        from providers.tts_gemini import _decode_mp3

        async def _run_edge():
            comm = edge_tts.Communicate(text, "en-GB-RyanNeural")
            buf = bytearray()
            async for chunk in comm.stream():
                if chunk.get("type") == "audio":
                    buf.extend(chunk["data"])
            return bytes(buf)

        mp3_bytes = asyncio.run(_run_edge())
        if mp3_bytes:
            pcm = _decode_mp3(mp3_bytes)
            return np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0, 24000
    except Exception:
        pass

    import soundfile as sf
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        wav_path = tf.name
    try:
        ps_safe = text.replace("'", "''")
        ps_cmd = (
            f"Add-Type -AssemblyName System.Speech; "
            f"$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            f"$s.SetOutputToWaveFile('{wav_path}'); "
            f"$s.Speak('{ps_safe}'); $s.Dispose()"
        )
        subprocess.run(["powershell", "-NoProfile", "-Command", ps_cmd], check=True, timeout=20)
        data, sr = sf.read(wav_path, dtype="float32")
        if data.ndim > 1:
            data = data.mean(axis=1)
        return data, int(sr)
    finally:
        try:
            os.remove(wav_path)
        except Exception:
            pass


def speak_on_whatsapp_call(message_to_say: str) -> str:
    """
    Synthesizes message_to_say in Charon voice, resamples to 48000 Hz via scipy.signal.resample_poly,
    peak-normalizes to -3 dBFS (0.70), and plays stereo audio ONLY to CABLE Input.
    """
    import numpy as np
    import sounddevice as sd
    from scipy.signal import resample_poly

    msg = (message_to_say or "").strip()
    if not msg:
        return "Sir, please provide a message for me to say on the WhatsApp call."

    cable_idx, cable_name, native_sr, out_ch = _find_cable_input_device()
    if cable_idx is None:
        return "Sir, 'CABLE Input (VB-Audio Virtual Cable)' was not found in Windows audio devices."

    target_sr = 48000 if int(native_sr) == 48000 else int(native_sr)
    audio_mono, src_sr = _synthesize_speech_pcm(msg)
    if audio_mono is None or len(audio_mono) == 0:
        return "Sir, speech synthesis produced empty audio."

    if int(src_sr) != target_sr:
        frac = Fraction(target_sr, int(src_sr)).limit_denominator(100)
        cable_mono = resample_poly(audio_mono, frac.numerator, frac.denominator).astype(np.float32)
    else:
        cable_mono = audio_mono.astype(np.float32)

    peak = float(np.max(np.abs(cable_mono)))
    if peak > 1e-6:
        cable_mono = (cable_mono * (0.70 / peak)).astype(np.float32)

    if out_ch >= 2:
        cable_audio = np.column_stack([cable_mono, cable_mono]) if out_ch == 2 else np.column_stack(
            [cable_mono, cable_mono] + [np.zeros_like(cable_mono)] * (out_ch - 2)
        )
    else:
        cable_audio = cable_mono

    sd.play(cable_audio, samplerate=target_sr, device=cable_idx, blocking=True)
    return f"Spoke on WhatsApp call via '{cable_name}' ({target_sr} Hz, -3 dBFS stereo): \"{msg}\""


def _play_alert_and_announce(caller_name: str, reason: str) -> None:
    """Plays a brief alert chime + TTS announcement on default PC speakers for the owner."""
    import numpy as np
    import sounddevice as sd

    try:
        sr = 24000
        t1 = np.linspace(0, 0.11, int(sr * 0.11), endpoint=False)
        t2 = np.linspace(0, 0.14, int(sr * 0.14), endpoint=False)
        chime = np.concatenate([
            0.35 * np.sin(2 * np.pi * 880.0 * t1),
            0.35 * np.sin(2 * np.pi * 1320.0 * t2),
        ]).astype(np.float32)
        sd.play(chime, samplerate=sr, blocking=True)

        announcement = f"Owner, {caller_name} is on the WhatsApp call regarding {reason}."
        pcm, speech_sr = _synthesize_speech_pcm(announcement)
        if pcm is not None and len(pcm) > 0:
            sd.play(pcm, samplerate=speech_sr, blocking=True)
    except Exception:
        pass


def _append_call_log_line(line: str) -> None:
    try:
        mem_dir = _base_dir() / "memory"
        mem_dir.mkdir(parents=True, exist_ok=True)
        log_path = mem_dir / "whatsapp_call_logs.txt"
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {line}\n")
    except Exception:
        pass


def merge_transcript_turns(raw_lines: List[str]) -> List[Tuple[str, str]]:
    """Collapse fragmented streaming transcription chunks into clean (speaker, text) turns."""
    turns: List[Tuple[str, str]] = []
    for line in raw_lines or []:
        s = str(line or "").strip()
        if not s:
            continue
        if ":" in s:
            spk, txt = s.split(":", 1)
            spk = spk.strip()
            txt = txt.strip()
        else:
            spk, txt = "Note", s
        if not txt:
            continue
        if turns and turns[-1][0].lower() == spk.lower():
            prev = turns[-1][1]
            sep = "" if (txt[:1] in ",.!?;:" or prev.endswith("-")) else " "
            turns[-1] = (turns[-1][0], f"{prev}{sep}{txt}".strip())
        else:
            turns.append((spk, txt))
    return turns


def summarize_caller_transcript(raw_lines: List[str], max_chars: int = 380) -> str:
    """Extract a clean summary strictly prioritizing what the caller said (never JARVIS's greeting)."""
    turns = merge_transcript_turns(raw_lines)
    caller_parts = [txt for spk, txt in turns if spk.lower().startswith("caller")]
    if caller_parts:
        joined = " | ".join(caller_parts)
        return joined[:max_chars] + ("..." if len(joined) > max_chars else "")
    other_parts = [txt for spk, txt in turns if not spk.lower().startswith("jarvis") and not spk.lower().startswith("[owner")]
    if other_parts:
        joined = " | ".join(other_parts)
        return joined[:max_chars] + ("..." if len(joined) > max_chars else "")
    return "Caller disconnected without leaving a spoken message."


def _announce_call_finished_to_owner(
    player,
    caller: str,
    summary: str,
    outcome: str = "call_ended",
    delay_s: float = 0.9,
) -> None:
    """Automatically update the owner out loud via LiveBrain once a WhatsApp call finishes."""
    caller_clean = (caller or "Unknown caller").strip()
    summary_clean = (summary or "").strip()
    if not summary_clean:
        return
    def _deliver() -> None:
        if delay_s > 0:
            time.sleep(delay_s)
        if not player:
            return
        try:
            if hasattr(player, "write_log"):
                player.write_log(f"JARVIS (Call Update): {caller_clean} [{outcome}] — {summary_clean}")
        except Exception:
            pass
        if hasattr(player, "request_say"):
            try:
                if outcome == "transferred":
                    instr = (
                        f"Tell the owner in one short sentence: you just transferred a WhatsApp call from "
                        f"{caller_clean}. Reason: {summary_clean}"
                    )
                elif outcome == "outbound_complete":
                    instr = (
                        f"Tell the owner in one brief natural sentence that the outbound WhatsApp call to "
                        f"{caller_clean} has ended and what they said: {summary_clean}"
                    )
                else:
                    instr = (
                        f"The WhatsApp call from {caller_clean} just ended. Update the owner right now in "
                        f"1-2 natural concise sentences on what the caller said: {summary_clean}"
                    )
                player.request_say(instr)
            except Exception as e:
                _debug_log(f"[CallUpdate] request_say failed: {e}")

    threading.Thread(target=_deliver, daemon=True, name="wa-post-call-update").start()


def _record_caller_update(caller: str, message: str, outcome: str = "message_taken") -> None:
    """Persist structured caller message to whatsapp_call_updates.json, call_memory.db, and episodic memory."""
    caller_clean = (caller or "Unknown").strip()
    msg_clean = (message or "").strip()
    if not msg_clean:
        return
    try:
        from zoneinfo import ZoneInfo
        ts_ist = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d %I:%M %p IST")
    except Exception:
        ts_ist = datetime.now().strftime("%Y-%m-%d %H:%M")

    try:
        mem_dir = _base_dir() / "memory"
        mem_dir.mkdir(parents=True, exist_ok=True)
        updates_path = mem_dir / "whatsapp_call_updates.json"
        items = []
        if updates_path.exists():
            raw = json.loads(updates_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                items = raw
        items.append({
            "ts": ts_ist,
            "caller": caller_clean,
            "message": msg_clean[:500],
            "outcome": outcome,
        })
        updates_path.write_text(
            json.dumps(items[-50:], indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception as e:
        _debug_log(f"[CallUpdates] JSON save error: {e}")

    try:
        from skills.call_memory import log_call_note
        log_call_note(caller_clean, f"[{outcome}] {msg_clean[:400]}")
    except Exception as e:
        _debug_log(f"[CallUpdates] call_memory save error: {e}")

    try:
        from compat_stubs import save_episodic_event
        save_episodic_event(f"whatsapp_call_{caller_clean}", f"{caller_clean} ({ts_ist}): {msg_clean}")
    except Exception as e:
        _debug_log(f"[CallUpdates] Episodic save error: {e}")


def get_recent_call_updates(limit: int = 5) -> str:
    """Return a clean summary of recent WhatsApp callers and what they wanted to convey."""
    mem_dir = _base_dir() / "memory"
    updates_path = mem_dir / "whatsapp_call_updates.json"
    if updates_path.exists():
        try:
            items = json.loads(updates_path.read_text(encoding="utf-8"))
            if isinstance(items, list) and items:
                recent = list(reversed(items[-max(1, limit):]))
                lines = [
                    f"- {it.get('caller', 'Unknown')} ({it.get('ts', '')}, {it.get('outcome', 'call')}): {it.get('message', '')}"
                    for it in recent
                ]
                return "Recent WhatsApp caller updates:\n" + "\n".join(lines)
        except Exception:
            pass

    log_path = mem_dir / "whatsapp_call_logs.txt"
    if log_path.exists():
        try:
            lines = [ln.strip() for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if lines:
                return "Recent WhatsApp call log entries:\n" + "\n".join(lines[-max(1, limit):])
        except Exception:
            pass
    return "No recent WhatsApp caller messages have been recorded yet."


def _send_call_toast(caller: str, summary: str) -> None:
    """Fires a lightweight Windows 10 Action Center toast notification via winotify."""
    try:
        from winotify import Notification

        toast = Notification(
            app_id="JARVIS",
            title=f"WhatsApp Call Summary — {caller}",
            msg=(summary or "Call completed.")[:240],
            duration="short",
        )
        toast.show()
    except Exception as e:
        _debug_log(f"[Toast] winotify skipped: {e}")


def _send_whatsapp_message_now(contact_or_number: str, message: str) -> str:
    """Perform the WhatsApp send after the HUD has approved its exact content."""
    import pyautogui
    import pyperclip

    target = (contact_or_number or "").strip() or "Me"
    body = (message or "").strip()
    if not body:
        return "Sir, please provide a message to send on WhatsApp."

    _ensure_whatsapp_desktop_running()
    resolved = _resolve_contact(target)
    digits = re.sub(r"[\s\-()]", "", resolved)
    is_phone = digits.lstrip("+").isdigit() and len(digits.lstrip("+")) >= 10

    if is_phone:
        os.startfile(f"whatsapp://send?phone={digits.lstrip('+')}")
        time.sleep(1.4)
    else:
        if not _focus_whatsapp_window():
            try:
                os.startfile("whatsapp:")
                time.sleep(1.6)
            except Exception:
                pass
            _focus_whatsapp_window()
        time.sleep(0.3)
        pyautogui.hotkey("ctrl", "f")
        time.sleep(0.25)
        pyautogui.hotkey("ctrl", "a")
        pyautogui.press("backspace")
        pyperclip.copy("You" if target.lower() in ("me", "myself", "self") else resolved)
        pyautogui.hotkey("ctrl", "v")
        time.sleep(0.9)
        pyautogui.press("down")
        time.sleep(0.2)
        pyautogui.press("enter")
        time.sleep(0.5)

    pyperclip.copy(body)
    pyautogui.hotkey("ctrl", "v")
    time.sleep(0.15)
    pyautogui.press("enter")
    _debug_log(f"[Message] Sent WhatsApp message to '{target}': {body[:120]}")
    return f"Sent WhatsApp message to {target}."


def send_whatsapp_message(contact_or_number: str, message: str) -> str:
    """Require a one-action HUD approval before sending a WhatsApp message."""
    from core import confirm

    target = (contact_or_number or "").strip() or "Me"
    body = (message or "").strip()
    if not body:
        return "Sir, please provide a message to send on WhatsApp."
    if len(body) > 4000 or len(target) > 500:
        return "This WhatsApp message is too long to review safely in one confirmation. Please shorten it."
    if confirm.pending_title():
        return "Another action is already waiting for your confirmation. Please resolve it before sending this WhatsApp message."

    detail = f"Platform: WhatsApp\nRecipient: {target}\n\nMessage (exact text):\n{body}"
    return confirm.request(
        key="send-whatsapp-message",
        title=f"Send WhatsApp message to {target}?",
        detail=detail,
        run=lambda: _send_whatsapp_message_now(target, body),
    )


def _append_csv_call_log(caller_number: str, mode_used: str, greeting_used: str) -> None:
    """Append (time, caller number, mode used, greeting used) to logs/call-log.csv."""
    import csv
    try:
        log_dir = _base_dir() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        csv_path = log_dir / "call-log.csv"
        new_file = not csv_path.exists()
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(csv_path, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            if new_file:
                writer.writerow(["time", "caller_number", "mode_used", "greeting_used"])
            writer.writerow([ts, caller_number or "Unknown", mode_used, greeting_used])
    except Exception as e:
        _debug_log(f"[CallLogCSV] Write error: {e}")


def prepare_incoming_whatsapp_call_context(caller_number: str = "Unknown") -> tuple[str, str, str]:
    """Read whatsapp_mode fresh, load isolated bundle, and log to logs/call-log.csv."""
    from compat_stubs import build_whatsapp_prompt_block, get_whatsapp_greeting, get_whatsapp_mode

    mode = get_whatsapp_mode()
    prompt_block = build_whatsapp_prompt_block()
    greeting_txt = get_whatsapp_greeting()
    _append_csv_call_log(caller_number or "Unknown", mode, greeting_txt)
    return mode, prompt_block, greeting_txt


# ── WhatsApp Call Screener & Gatekeeper Session ──────────────────────────────

class CallScreenerSession:
    """
    Two-way WhatsApp Call Screener powered by Gemini Live (Charon voice),
    PyAudioWPatch WASAPI loopback caller capture, VB-Cable 48 kHz stereo output,
    and internal transfer_call_to_owner / reject_and_log_call decision tools.
    """

    def __init__(
        self,
        screening_rules: str = _DEFAULT_SCREENING_RULES,
        player=None,
        skip_initial_greeting: bool = False,
        outbound_target: str = "",
        outbound_instructions: str = "",
        notify_me_on_whatsapp: bool = False,
        caller_number: str = "Unknown",
    ):
        self.screening_rules = (screening_rules or _DEFAULT_SCREENING_RULES).strip()
        self.player = player
        self.skip_initial_greeting = skip_initial_greeting
        self.outbound_target = (outbound_target or "").strip()
        self.outbound_instructions = (outbound_instructions or "").strip()
        self.notify_me_on_whatsapp = bool(notify_me_on_whatsapp)
        self.caller_number = (caller_number or "Unknown").strip()
        self.is_jarvis_speaking = False
        self._mute_until = 0.0
        self._stop_event = threading.Event()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._session = None
        self._thread: Optional[threading.Thread] = None
        self._transcript: List[str] = []
        self._decision_taken = False
        self._update_announced = False
        self._resume_handle: Optional[str] = None

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop_event.is_set()

    def start(self) -> None:
        if self.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_thread, daemon=True, name="WhatsAppCallScreener")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def inject_reply(self, text: str) -> bool:
        if not self._loop or not self._session or not self.is_alive():
            return False
        fut = asyncio.run_coroutine_threadsafe(
            self._session.send_client_content(
                turns={"role": "user", "parts": [{"text": text}]},
                turn_complete=True,
            ),
            self._loop,
        )
        fut.result(timeout=5.0)
        self._transcript.append(f"[Owner Steer]: {text}")
        return True

    def _run_thread(self) -> None:
        import traceback
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._async_main())
        except Exception as e:
            tb = traceback.format_exc()
            _debug_log(f"[Screener] CallScreenerSession error: {e}\n{tb}")
            if self.player:
                try:
                    self.player.write_log(f"SYS: CallScreenerSession error: {e}")
                except Exception:
                    pass
        finally:
            if not self._decision_taken and self._transcript:
                caller_lbl = self.outbound_target or (self.caller_number if self.caller_number != "Unknown" else "Recent Caller")
                summary_txt = summarize_caller_transcript(self._transcript)
                _append_call_log_line(f"Call ended ({caller_lbl}): {summary_txt}")
                _record_caller_update(caller_lbl, summary_txt, outcome="call_summary")
                _send_call_toast(caller_lbl, summary_txt)
                if not self._update_announced:
                    self._update_announced = True
                    _announce_call_finished_to_owner(
                        self.player,
                        caller_lbl,
                        summary_txt,
                        outcome="outbound_complete" if self.outbound_target else "call_summary",
                    )
            try:
                _switch_whatsapp_mic_to_usb()
            except Exception:
                pass
            self._session = None
            try:
                self._loop.close()
            except Exception:
                pass

    async def _async_main(self) -> None:
        import traceback
        from google import genai
        from google.genai import types

        api_key, live_model = _get_gemini_key_and_live_model()
        client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})

        if self.outbound_target:
            mem_ctx = ""
            try:
                from compat_stubs import load_memory, format_memory_for_prompt
                mem_ctx = format_memory_for_prompt(load_memory())[:1200]
            except Exception:
                mem_ctx = ""
            sys_prompt = (
                f"You are JARVIS, the owner's personal AI assistant, making an outbound WhatsApp call to "
                f"{self.outbound_target} on the owner's behalf. Your instructions from the owner: {self.outbound_instructions}. "
                + (f"Relevant context about the owner: {mem_ctx} " if mem_ctx else "")
                + "Speak first immediately when the call connects, introduce yourself politely as the owner's assistant JARVIS, "
                "coordinate back-and-forth naturally to fulfill the owner's goal, use recall_memory_for_call if you need a stored detail, "
                "use save_coordination_note whenever an agreement/time/detail is confirmed, and once the conversation is "
                "finished or they say goodbye, call end_and_log_outbound_call(summary)."
            )
            screener_decls = [
                {
                    "name": "recall_memory_for_call",
                    "description": "Look up a stored fact about the owner (schedule, preferences, contacts) during the call.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "query": {"type": "STRING", "description": "Search query for memory lookup."},
                        },
                        "required": ["query"],
                    },
                },
                {
                    "name": "save_coordination_note",
                    "description": "Record a confirmed time, decision, or action item agreed during the call.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "topic": {"type": "STRING", "description": "Short topic or agenda item."},
                            "details": {"type": "STRING", "description": "Confirmed details, time, or decision."},
                        },
                        "required": ["topic", "details"],
                    },
                },
                {
                    "name": "end_and_log_outbound_call",
                    "description": "Ends the outbound WhatsApp call and logs a concise summary once the conversation is finished or the recipient says goodbye.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "summary": {"type": "STRING", "description": "Concise summary of the outbound call outcome and any reply."},
                        },
                        "required": ["summary"],
                    },
                },
            ]
            first_greeting_prompt = (
                f"The outbound WhatsApp call to {self.outbound_target} just connected. "
                "Speak first right now: introduce yourself politely as the owner's assistant JARVIS and begin your instructions."
            )
        else:
            mode_now, prompt_block, greeting_txt = prepare_incoming_whatsapp_call_context(self.caller_number)
            if mode_now == "CLIENT":
                sys_prompt = (
                    prompt_block
                    + "Use lookup_business_service to verify prices/timings and book_business_appointment "
                    "only after collecting both the caller's name and phone number."
                )
                screener_decls = [
                    {
                        "name": "lookup_business_service",
                        "description": "Look up exact clinic services, prices, and timings. Never invent prices.",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {"service": {"type": "STRING", "description": "Service name or 'all'"}},
                            "required": ["service"],
                        },
                    },
                    {
                        "name": "book_business_appointment",
                        "description": "Book clinic appointment after asking name and phone. Marks severe pain urgent.",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "name": {"type": "STRING", "description": "Caller's name"},
                                "phone": {"type": "STRING", "description": "Caller's phone number"},
                                "service": {"type": "STRING", "description": "Requested service"},
                                "urgency": {"type": "STRING", "description": "'normal' or 'urgent'"},
                                "notes": {"type": "STRING", "description": "Pain or symptom notes"},
                            },
                            "required": ["name", "phone", "service"],
                        },
                    },
                ]
                first_greeting_prompt = f"The call just connected. Say exactly this greeting: {greeting_txt}"
                if self.player and hasattr(self.player, "write_whatsapp_log"):
                    try:
                        self.player.write_whatsapp_log(
                            "SYS: Monitoring Smile Care call. Jarvis is speaking as Smile Care Assistant."
                        )
                    except Exception:
                        pass
            else:
                past_ctx = ""
                if self.caller_number and self.caller_number != "Unknown":
                    try:
                        from skills.call_memory import recall_caller_history
                        rec = recall_caller_history(self.caller_number, limit=3)
                        if "Call history:" in rec:
                            past_ctx = f" Prior history with {self.caller_number}: {rec[:450]} "
                    except Exception:
                        past_ctx = ""
                sys_prompt = (
                    prompt_block
                    + past_ctx
                    + f"Call handling policy: {self.screening_rules} "
                    "Speak naturally in a calm, concise British executive tone, answer questions, ask helpful follow-ups, and stay on the call as "
                    "long as the caller wants to talk. Do NOT rush to hand back or hang up after 2-3 questions. "
                    "Only call transfer_call_to_owner(caller_name, reason) if the caller explicitly requests "
                    "the owner urgently, and only call reject_and_log_call(caller_name, message) once the caller "
                    "says goodbye or the conversation is completely finished."
                )
                screener_decls = [
                    {
                        "name": "transfer_call_to_owner",
                        "description": "Transfer the live WhatsApp call to the owner when the caller is family, a known friend, urgent work, or matches the transfer rules.",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "caller_name": {"type": "STRING", "description": "Name of the caller."},
                                "reason": {"type": "STRING", "description": "Concise reason for the call."},
                            },
                            "required": ["caller_name", "reason"],
                        },
                    },
                    {
                        "name": "reject_and_log_call",
                        "description": "Take a message, log it, and hang up when the call is spam, sales, non-urgent, or the owner is holding all calls.",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "caller_name": {"type": "STRING", "description": "Name of the caller (or 'Unknown')."},
                                "message": {"type": "STRING", "description": "Message or summary left by the caller."},
                            },
                            "required": ["caller_name", "message"],
                        },
                    },
                ]
                first_greeting_prompt = f"The WhatsApp call is now connected. Say this greeting: {greeting_txt}"

        greet_sent = False
        try:
            from compat_stubs import get_voice
            voice_name = (get_voice() or "Charon").strip() or "Charon"
        except Exception:
            voice_name = "Charon"
        use_lang_code = True
        while not self._stop_event.is_set():
            speech_kwargs = {
                "voice_config": types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_name)
                )
            }
            if use_lang_code:
                speech_kwargs["language_code"] = "en-GB"
            config = types.LiveConnectConfig(
                response_modalities=["AUDIO"],
                output_audio_transcription={},
                input_audio_transcription={},
                system_instruction=sys_prompt,
                tools=[{"function_declarations": screener_decls}],
                session_resumption=types.SessionResumptionConfig(
                    handle=self._resume_handle,
                ),
                context_window_compression=types.ContextWindowCompressionConfig(
                    sliding_window=types.SlidingWindow(),
                ),
                speech_config=types.SpeechConfig(**speech_kwargs),
                realtime_input_config=types.RealtimeInputConfig(
                    automatic_activity_detection=types.AutomaticActivityDetection(
                        silence_duration_ms=750,
                    )
                ),
            )

            try:
                async with client.aio.live.connect(model=live_model, config=config) as session:
                    self._session = session
                    _debug_log(
                        f"[Screener] Connected to Gemini Live model={live_model} "
                        f"voice={voice_name} lang={speech_kwargs.get('language_code', 'default')} "
                        f"(resume={bool(self._resume_handle)})"
                    )
                    if not self.skip_initial_greeting and not greet_sent:
                        greet_sent = True
                        await session.send_client_content(
                            turns={
                                "role": "user",
                                "parts": [{"text": first_greeting_prompt}],
                            },
                            turn_complete=True,
                        )

                    results = await asyncio.gather(
                        self._capture_loopback_task(session),
                        self._receive_and_play_task(session),
                        self._monitor_call_end_task(),
                        return_exceptions=True,
                    )
                    for r in results:
                        if isinstance(r, Exception):
                            _debug_log(f"[Screener] Task exception: {r}")
            except Exception as e:
                low_e = str(e).lower()
                if use_lang_code and any(k in low_e for k in ("language_code", "language code", "speech_config")):
                    use_lang_code = False
                    _debug_log(f"[Screener] language_code unsupported on {live_model} — retrying with {voice_name} only.")
                    continue
                _debug_log(f"[Screener] Gemini Live connect error: {e}\n{traceback.format_exc()}")
                if not self._stop_event.is_set():
                    await asyncio.sleep(0.5)

    async def _capture_loopback_task(self, session) -> None:
        import traceback
        import numpy as np
        import pyaudiowpatch as pyaudio
        from google.genai import types
        from scipy.signal import resample_poly

        with _PORTAUDIO_LOCK:
            p = pyaudio.PyAudio()
        stream = None
        last_rms_log = 0.0
        try:
            with _PORTAUDIO_LOCK:
                lb, cap_mode = _get_caller_capture_device(p)
                src_sr = int(lb["defaultSampleRate"])
                src_ch = max(1, int(lb["maxInputChannels"]))
                chunk_frames = max(256, int(src_sr * 0.05))
                frac = Fraction(16000, src_sr).limit_denominator(100)
                stream = p.open(
                    format=pyaudio.paInt16,
                    channels=src_ch,
                    rate=src_sr,
                    frames_per_buffer=chunk_frames,
                    input=True,
                    input_device_index=lb["index"],
                )
            _debug_log(f"[Screener] Caller capture ({cap_mode}) started on idx={lb['index']} ({lb['name']}) sr={src_sr} ch={src_ch}")
            vad_guard = SileroVADGuard(threshold=0.45)

            while not self._stop_event.is_set():
                raw = await asyncio.to_thread(stream.read, chunk_frames, False)
                arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
                if src_ch > 1:
                    arr = arr.reshape(-1, src_ch).mean(axis=1)

                rms = float(np.sqrt(np.mean(arr ** 2))) if len(arr) > 0 else 0.0
                if src_sr != 16000:
                    arr = resample_poly(arr, frac.numerator, frac.denominator)

                if self.is_jarvis_speaking or time.monotonic() < self._mute_until:
                    if rms < 600.0 or not vad_guard.is_speech(arr, rms=rms, threshold=0.50):
                        continue

                now = time.time()
                if rms > 120.0 and (now - last_rms_log) >= 2.0:
                    last_rms_log = now
                    _debug_log(f"[Screener] Caller audio RMS={int(rms)}")

                pcm16 = np.clip(arr, -32768, 32767).astype(np.int16).tobytes()
                await session.send_realtime_input(
                    audio=types.Blob(data=pcm16, mime_type="audio/pcm;rate=16000")
                )
        except Exception as e:
            low = str(e).lower()
            if "1008" in low or "inactivity" in low or "connectionclosed" in type(e).__name__.lower():
                _debug_log(f"[Screener] Loopback session closed cleanly ({e}).")
                self._stop_event.set()
            else:
                _debug_log(f"[Screener] Loopback capture error: {e}\n{traceback.format_exc()}")
        finally:
            with _PORTAUDIO_LOCK:
                if stream is not None:
                    try:
                        stream.stop_stream()
                        stream.close()
                    except Exception:
                        pass
                try:
                    p.terminate()
                except Exception:
                    pass

    async def _handle_tool_call(self, session, tool_call) -> None:
        from google.genai import types

        responses = []
        for fc in (getattr(tool_call, "function_calls", None) or []):
            fname = getattr(fc, "name", "")
            args = dict(getattr(fc, "args", {}) or {})
            fid = getattr(fc, "id", None)

            if fname == "transfer_call_to_owner":
                self._decision_taken = True
                caller = str(args.get("caller_name") or "Caller").strip()
                reason = str(args.get("reason") or "urgent matter").strip()

                await asyncio.to_thread(
                    speak_on_whatsapp_call,
                    "Please hold on while I connect you to the owner.",
                )
                await asyncio.to_thread(_switch_whatsapp_mic_to_usb)
                _append_call_log_line(f"TRANSFERRED {caller}: {reason}")
                _record_caller_update(caller, reason, outcome="transferred")
                _send_call_toast(caller, f"Transferred to you: {reason}")
                self._update_announced = True
                _announce_call_finished_to_owner(self.player, caller, reason, outcome="transferred", delay_s=0.4)
                if self.player:
                    try:
                        self.player.write_log(f"JARVIS: Transferred WhatsApp call from {caller} ({reason}).")
                    except Exception:
                        pass
                threading.Thread(
                    target=_play_alert_and_announce,
                    args=(caller, reason),
                    daemon=True,
                ).start()
                responses.append(
                    types.FunctionResponse(id=fid, name=fname, response={"status": "transferred"})
                )
                self._stop_event.set()

            elif fname == "recall_memory_for_call":
                q = str(args.get("query") or "").strip()
                try:
                    from compat_stubs import search_memory
                    found = str(search_memory(q, limit=6) or "No matching memory found.")
                except Exception as e:
                    found = f"Memory lookup failed: {e}"
                responses.append(
                    types.FunctionResponse(id=fid, name=fname, response={"result": found})
                )

            elif fname == "save_coordination_note":
                topic = str(args.get("topic") or "Coordination").strip()
                details = str(args.get("details") or "").strip()
                _append_call_log_line(f"COORDINATION ({self.outbound_target}) [{topic}]: {details}")
                if self.player:
                    try:
                        self.player.write_log(f"JARVIS: Noted from {self.outbound_target} ({topic}): {details}")
                    except Exception:
                        pass
                responses.append(
                    types.FunctionResponse(id=fid, name=fname, response={"status": "saved"})
                )

            elif fname == "end_and_log_outbound_call":
                self._decision_taken = True
                summary = str(args.get("summary") or "Outbound call completed.").strip()
                await asyncio.to_thread(
                    speak_on_whatsapp_call,
                    "Thank you for your time. Have a great day, goodbye.",
                )
                _append_call_log_line(f"Outbound to {self.outbound_target}: {summary}")
                _record_caller_update(self.outbound_target, summary, outcome="outbound_complete")
                _send_call_toast(self.outbound_target, summary)
                self._update_announced = True
                _announce_call_finished_to_owner(self.player, self.outbound_target, summary, outcome="outbound_complete")
                if self.player:
                    try:
                        self.player.write_log(f"JARVIS: Outbound call to {self.outbound_target} complete: {summary}")
                    except Exception:
                        pass
                await asyncio.to_thread(_click_end_call_only)
                if self.notify_me_on_whatsapp:
                    await asyncio.to_thread(
                        send_whatsapp_message,
                        "Me",
                        f"WhatsApp Call Summary ({self.outbound_target}): {summary}",
                    )
                responses.append(
                    types.FunctionResponse(id=fid, name=fname, response={"status": "outbound_logged_and_ended"})
                )
                self._stop_event.set()

            elif fname == "reject_and_log_call":
                self._decision_taken = True
                caller = str(args.get("caller_name") or "Unknown").strip()
                msg = str(args.get("message") or "No message left").strip()

                await asyncio.to_thread(
                    speak_on_whatsapp_call,
                    "The owner is unavailable right now. Your message has been noted and he will follow up soon. Goodbye.",
                )
                _append_call_log_line(f"{caller}: {msg}")
                _record_caller_update(caller, msg, outcome="message_taken")
                _send_call_toast(caller, msg)
                self._update_announced = True
                _announce_call_finished_to_owner(self.player, caller, msg, outcome="message_taken")
                if self.player:
                    try:
                        self.player.write_log(f"JARVIS: Logged & ended call from {caller}: {msg}")
                    except Exception:
                        pass
                await asyncio.to_thread(_click_end_call_only)
                responses.append(
                    types.FunctionResponse(id=fid, name=fname, response={"status": "logged_and_ended"})
                )
                self._stop_event.set()

            elif fname == "lookup_business_service":
                from compat_stubs import lookup_business_service
                res = await asyncio.to_thread(lookup_business_service, str(args.get("service") or "all"))
                responses.append(types.FunctionResponse(id=fid, name=fname, response={"result": res}))

            elif fname == "book_business_appointment":
                from compat_stubs import book_business_appointment
                b_name = str(args.get("name") or "")
                b_phone = str(args.get("phone") or "")
                b_svc = str(args.get("service") or "")
                b_urg = str(args.get("urgency") or "normal")
                b_notes = str(args.get("notes") or "")
                res = await asyncio.to_thread(book_business_appointment, b_name, b_phone, b_svc, b_urg, b_notes)
                if res.startswith("Booked"):
                    _record_caller_update(b_name, f"Appointment: {b_svc} ({b_phone}) {b_notes}".strip(), outcome="appointment_booked")
                responses.append(types.FunctionResponse(id=fid, name=fname, response={"result": res}))

        if responses:
            try:
                await session.send_tool_response(function_responses=responses)
            except Exception:
                pass

    async def _receive_and_play_task(self, session) -> None:
        import collections
        import traceback
        import numpy as np
        import sounddevice as sd

        cable_idx, cable_name, native_sr, out_ch = _find_cable_input_device()
        if cable_idx is None:
            _debug_log("[Screener] CABLE Input device not found; stopping session.")
            self._stop_event.set()
            return

        target_sr = 48000
        play_ch = 2 if out_ch >= 2 else 1
        block_frames = 2048
        bytes_per_frame = play_ch * 4  # float32
        # Pre-buffer 180 ms at start of turn (8,640 stereo frames) to prevent jitter cuts
        prime_bytes = int(0.18 * target_sr) * bytes_per_frame

        ring_buf = bytearray()
        play_log_q: collections.deque = collections.deque()
        q_lock = threading.Lock()
        primed = False
        turn_done = False
        hist = np.zeros(3, dtype=np.float32)

        def _audio_callback(outdata, frames, time_info, status) -> None:
            nonlocal primed, turn_done
            try:
                need_bytes = frames * bytes_per_frame
                with q_lock:
                    avail = len(ring_buf)
                    if not primed:
                        if avail >= prime_bytes or (turn_done and avail > 0):
                            primed = True
                        else:
                            outdata.fill(0)
                            return

                    if avail >= need_bytes:
                        chunk = bytes(ring_buf[:need_bytes])
                        del ring_buf[:need_bytes]
                        arr = np.frombuffer(chunk, dtype=np.float32).reshape(frames, play_ch)
                        outdata[:] = arr
                        play_log_q.append((need_bytes, float(np.sqrt(np.mean(arr ** 2)))))
                    elif avail > 0:
                        n_frames = avail // bytes_per_frame
                        if n_frames > 0:
                            used = n_frames * bytes_per_frame
                            chunk = bytes(ring_buf[:used])
                            del ring_buf[:used]
                            arr = np.frombuffer(chunk, dtype=np.float32).reshape(n_frames, play_ch)
                            outdata[:n_frames] = arr
                            play_log_q.append((used, float(np.sqrt(np.mean(arr ** 2)))))
                        if n_frames < frames:
                            outdata[n_frames:].fill(0)
                        if turn_done:
                            primed = False
                    else:
                        outdata.fill(0)
                        if turn_done:
                            primed = False
            except Exception:
                outdata.fill(0)

        out_stream = sd.OutputStream(
            samplerate=target_sr,
            device=cable_idx,
            channels=play_ch,
            dtype="float32",
            blocksize=block_frames,
            latency="high",
            callback=_audio_callback,
        )
        out_stream.start()
        _debug_log(f"[Screener] Persistent OutputStream opened on CABLE Input index={cable_idx} ({cable_name}) sr={target_sr} ch={play_ch} blocksize={block_frames}")
        try:
            switched = await asyncio.to_thread(_switch_whatsapp_mic_to_cable)
            _debug_log(f"[Screener] Ensure WhatsApp in-call mic -> CABLE Output: {switched}")
        except Exception as _mic_err:
            _debug_log(f"[Screener] WhatsApp in-call mic switch skipped: {_mic_err}")

        async def _tail_watcher() -> None:
            nonlocal turn_done
            last_bridge_log = 0.0
            while not self._stop_event.is_set():
                if play_log_q:
                    total_bytes = 0
                    max_rms = 0.0
                    while play_log_q:
                        nb, rv = play_log_q.popleft()
                        total_bytes += nb
                        if rv > max_rms:
                            max_rms = rv
                    now = time.monotonic()
                    if total_bytes > 0 and (now - last_bridge_log >= 0.25 or max_rms > 0.01):
                        last_bridge_log = now
                        _debug_log(f"[Bridge] Playing {total_bytes} bytes to CABLE Input (device={cable_idx}, rms={max_rms:.4f})")

                if self.is_jarvis_speaking and turn_done:
                    with q_lock:
                        empty = (len(ring_buf) == 0)
                    if empty:
                        turn_done = False
                        self._mute_until = time.monotonic() + 0.35
                        await asyncio.sleep(0.35)
                        self.is_jarvis_speaking = False
                await asyncio.sleep(0.03)

        tail_task = asyncio.create_task(_tail_watcher())
        try:
            while not self._stop_event.is_set():
                async for resp in session.receive():
                    if self._stop_event.is_set():
                        break

                    sru = getattr(resp, "session_resumption_update", None)
                    if sru and getattr(sru, "new_handle", None) and getattr(sru, "resumable", True):
                        self._resume_handle = sru.new_handle

                    if getattr(resp, "go_away", None) is not None:
                        _debug_log("[Screener] Server go_away received; reconnecting with resume handle...")
                        raise ConnectionResetError("server go_away")

                    tc = getattr(resp, "tool_call", None)
                    if tc:
                        await self._handle_tool_call(session, tc)
                        if self._stop_event.is_set():
                            break

                    sc = getattr(resp, "server_content", None)
                    if not sc:
                        continue

                    if getattr(sc, "interrupted", False):
                        with q_lock:
                            ring_buf.clear()
                            primed = False
                            turn_done = False
                        hist[:] = 0.0
                        self.is_jarvis_speaking = False
                        _debug_log("[Screener] Caller barged in (interrupted); cleared ring-buffer.")
                        continue

                    in_tr = getattr(sc, "input_transcription", None)
                    if in_tr and getattr(in_tr, "text", None):
                        t_in = in_tr.text.strip()
                        self._transcript.append(f"Caller: {t_in}")
                        if self.player and hasattr(self.player, "write_whatsapp_log"):
                            try:
                                self.player.write_whatsapp_log(f"CALLER: {t_in}")
                            except Exception:
                                pass

                    out_tr = getattr(sc, "output_transcription", None)
                    if out_tr and getattr(out_tr, "text", None):
                        t_out = out_tr.text.strip()
                        self._transcript.append(f"JARVIS: {t_out}")
                        if self.player and hasattr(self.player, "write_whatsapp_log"):
                            try:
                                self.player.write_whatsapp_log(f"WA: {t_out}")
                            except Exception:
                                pass

                    mt = getattr(sc, "model_turn", None)
                    if mt and getattr(mt, "parts", None):
                        for part in mt.parts:
                            idata = getattr(part, "inline_data", None)
                            if idata and getattr(idata, "data", None):
                                raw_bytes = idata.data
                                mono = np.frombuffer(raw_bytes, dtype=np.int16).astype(np.float32) / 32768.0
                                n = len(mono)
                                if n == 0:
                                    continue
                                # Catmull-Rom 4-point cubic 2x upsample (24000 Hz -> 48000 Hz) with zero boundary clicks
                                ext = np.empty(n + 3, dtype=np.float32)
                                ext[:3] = hist
                                ext[3:] = mono
                                hist[:] = ext[-3:]
                                p0 = ext[:-3]
                                p1 = ext[1:-2]
                                p2 = ext[2:-1]
                                p3 = ext[3:]
                                mid = (-0.0625 * p0) + (0.5625 * p1) + (0.5625 * p2) - (0.0625 * p3)
                                up = np.empty(n * 2, dtype=np.float32)
                                up[0::2] = p1
                                up[1::2] = mid
                                # Consistent fixed gain (no per-chunk AGC pumping)
                                up = np.clip(up * 0.85, -0.95, 0.95).astype(np.float32)
                                stereo = np.column_stack([up, up]).astype(np.float32) if play_ch == 2 else up.reshape(-1, 1)
                                with q_lock:
                                    self.is_jarvis_speaking = True
                                    turn_done = False
                                    ring_buf.extend(stereo.tobytes())

                    if getattr(sc, "turn_complete", False):
                        with q_lock:
                            turn_done = True
        except Exception as e:
            low = str(e).lower()
            if "1008" in low or "inactivity" in low or "connectionclosed" in type(e).__name__.lower():
                _debug_log(f"[Screener] Gemini Live session closed due to inactivity/hangup ({e}); finalizing.")
                self._stop_event.set()
            else:
                _debug_log(f"[Screener] Receive/play error: {e}\n{traceback.format_exc()}")
        finally:
            tail_task.cancel()
            with q_lock:
                ring_buf.clear()
            self.is_jarvis_speaking = False
            try:
                out_stream.stop()
                out_stream.close()
            except Exception:
                pass

    async def _monitor_call_end_task(self) -> None:
        await asyncio.sleep(4.0)
        miss_count = 0
        while not self._stop_event.is_set():
            if await asyncio.to_thread(_has_active_call_controls):
                miss_count = 0
            else:
                miss_count += 1
                if miss_count >= 3:
                    _debug_log("[Screener] Call controls gone for 3 consecutive checks; ending session.")
                    self._stop_event.set()
                    break
            await asyncio.sleep(1.0)


# Process-wide singleton state stored on `sys` so plugin reloads via importlib
# never spawn duplicate watcher threads or concurrent PortAudio initializations
# (which caused 0xc0000005 in _portaudiowpatch and 0xc0000374 heap corruption).
def _wa_shared_state() -> dict:
    import sys
    st = getattr(sys, "_jarvis_wa_bridge_state", None)
    if not isinstance(st, dict):
        st = {
            "session_lock": threading.Lock(),
            "watcher_lock": threading.Lock(),
            "portaudio_lock": threading.Lock(),
            "active_session": None,
            "watcher_thread": None,
        }
        setattr(sys, "_jarvis_wa_bridge_state", st)
    return st


_WA_STATE = _wa_shared_state()
_SESSION_LOCK = _WA_STATE["session_lock"]
_WATCHER_LOCK = _WA_STATE["watcher_lock"]
_PORTAUDIO_LOCK = _WA_STATE["portaudio_lock"]
_ACTIVE_SESSION: Optional[CallScreenerSession] = _WA_STATE["active_session"]
_SCREENING_ENABLED = True
_SCREENING_RULES = _DEFAULT_SCREENING_RULES
_AUTO_SCREEN_THREAD: Optional[threading.Thread] = _WA_STATE["watcher_thread"]


def start_pipecat_call_pipeline(
    mode: str = "incoming",
    target: str = "",
    instructions: str = "",
    input_device: str = "",
    output_device: str = "CABLE Input",
):
    """Launches pipecat_call_pipeline.py inside the isolated .venv when JARVIS_USE_PIPECAT_CALL=1."""
    venv_py = _base_dir() / ".venv" / "Scripts" / "python.exe"
    script = _base_dir() / "pipecat_call_pipeline.py"
    if not venv_py.is_file() or not script.is_file():
        return None
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    cmd = [
        str(venv_py),
        str(script),
        "--mode",
        "whatsapp",
        "--call-role",
        mode,
        "--target",
        target,
        "--instructions",
        instructions,
        "--output-device",
        output_device,
    ]
    if input_device:
        cmd.extend(["--input-device", input_device])
    return subprocess.Popen(cmd, cwd=str(_base_dir()), creationflags=flags)


def _use_pipecat_mode() -> bool:
    raw = (os.environ.get("JARVIS_USE_PIPECAT_CALL") or "0").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _start_screener_session(rules: str, player=None, skip_initial_greeting: bool = False, caller_label: str = "") -> CallScreenerSession | None:
    global _ACTIVE_SESSION
    with _SESSION_LOCK:
        cur = _WA_STATE.get("active_session") or _ACTIVE_SESSION
        if cur is not None and cur.is_alive():
            _debug_log("[Screener] CallScreenerSession already active; skipping duplicate start.")
            return cur
        if _use_pipecat_mode():
            proc = start_pipecat_call_pipeline(mode="incoming", instructions=rules or _SCREENING_RULES)
            if proc is not None:
                _debug_log(f"[Screener] Started Pipecat call pipeline pid={proc.pid}")
                return None
        sess = CallScreenerSession(
            screening_rules=rules or _SCREENING_RULES,
            player=player,
            skip_initial_greeting=skip_initial_greeting,
            caller_number=caller_label or "Unknown",
        )
        _ACTIVE_SESSION = sess
        _WA_STATE["active_session"] = sess
        sess.start()
        return sess


def _play_instant_pickup_greeting(sess: CallScreenerSession) -> None:
    """Plays an immediate spoken greeting to CABLE Input using the active mode's greeting."""
    try:
        from compat_stubs import get_whatsapp_greeting
        greeting_txt = get_whatsapp_greeting() or "Hello, how can I help you today?"
        sess.is_jarvis_speaking = True
        _debug_log("[Screener] Playing instant pickup greeting to CABLE Input...")
        res = speak_on_whatsapp_call(greeting_txt)
        _debug_log(f"[Screener] Instant pickup greeting finished: {res}")
    except Exception as e:
        _debug_log(f"[Screener] Instant pickup greeting error: {e}")
    finally:
        sess._mute_until = time.time() + 0.25
        sess.is_jarvis_speaking = False


def _click_end_call_only() -> str:
    import pyautogui

    hints = ("whatsapp", "voice call", "video call", "new notification", "applicationframewindow")
    clicked = _find_and_invoke_button(("end call", "leave", "decline", "hang up", "reject"), hints, physical_click=True)
    if clicked:
        return f"Ended WhatsApp call (clicked '{clicked}')."
    try:
        pyautogui.hotkey("ctrl", "shift", "d")
        return "Sent end/decline call shortcut (Ctrl+Shift+D) to WhatsApp."
    except Exception as e:
        return f"Could not end WhatsApp call window: {e}"


# ── Exposed Gatekeeper & Call Control Tools ───────────────────────────────────

def screen_current_whatsapp_call(screening_rules: str = "", player=None) -> str:
    """Answers a ringing WhatsApp Desktop call (or attaches to an active one) and runs CallScreenerSession."""
    import pyautogui

    uipi_warn = _check_uipi_mismatch()
    warn_prefix = f"{uipi_warn} " if uipi_warn else ""
    rules = (screening_rules or _SCREENING_RULES).strip()

    if _has_active_call_controls():
        _start_screener_session(rules, player=player)
        return f"{warn_prefix}Call already active; launched CallScreenerSession (Charon voice)."

    call_window_hints = (
        "applicationframewindow", "winuidesktopwin32windowclass", "popuphost",
        "whatsapp", "voice call", "video call",
    )
    toast_hints = ("windows.ui.core.corewindow", "new notification", "notification")
    accept_patterns = ("accept", "answer", "acceptcall", "voice call")

    clicked = _find_and_invoke_button(accept_patterns, call_window_hints + toast_hints, physical_click=True)
    if clicked:
        answered_msg = f"{warn_prefix}Answered incoming WhatsApp call (clicked '{clicked}')."
    else:
        try:
            pyautogui.hotkey("win", "shift", "v")
            time.sleep(0.4)
            clicked2 = _find_and_invoke_button(accept_patterns, toast_hints + call_window_hints, physical_click=True)
            if clicked2:
                answered_msg = f"{warn_prefix}Focused notification and answered call (clicked '{clicked2}')."
            else:
                pyautogui.press("tab")
                time.sleep(0.1)
                pyautogui.press("enter")
                answered_msg = f"{warn_prefix}Triggered Win+Shift+V and Tab+Enter to answer incoming call."
        except Exception as e:
            return f"{warn_prefix}Sir, failed to answer incoming WhatsApp call: {e}"

    _wait_for_active_call_controls(timeout_s=8.0)
    _start_screener_session(rules, player=player, skip_initial_greeting=False)
    return f"{answered_msg} WhatsApp Call Screener (Charon voice) is now live."


_LAST_CANDIDATE_SIG = ""


def _scan_and_accept_incoming_call() -> bool:
    """
    Scans top-level Windows 10 Notification Toasts (depth 12) and WhatsApp Desktop windows (depth 15)
    for Accept/Answer buttons, logs candidate windows and click coordinates, focuses, invokes,
    and physically clicks center coordinates. Returns True if an incoming call was accepted.
    """
    global _LAST_CANDIDATE_SIG
    import pyautogui
    import uiautomation as auto

    candidates_seen: List[str] = []
    with auto.UIAutomationInitializerInThread():
        root = auto.GetRootControl()
        for win in root.GetChildren():
            try:
                w_name = (win.Name or "").strip()
                w_cls = (win.ClassName or "").strip()
                w_pid = getattr(win, "ProcessId", 0)

                is_toast = (w_cls == "Windows.UI.Core.CoreWindow" or w_name == "New notification")
                is_wa = (
                    "whatsapp" in w_name.lower()
                    or "voice call" in w_name.lower()
                    or w_cls in ("ApplicationFrameWindow", "WinUIDesktopWin32WindowClass", "PopupHost")
                )
                if not (is_toast or is_wa):
                    continue

                candidates_seen.append(f"Name={w_name!r} ClassName={w_cls!r} PID={w_pid}")
                max_depth = 12 if is_toast else 15

                queue = [(win, 0)]
                while queue:
                    ctrl, depth = queue.pop(0)
                    if depth > max_depth:
                        continue
                    try:
                        c_name = (ctrl.Name or "").strip()
                        c_aid = (ctrl.AutomationId or "").strip()
                        c_type = ctrl.ControlTypeName
                        hay = f"{c_name} {c_aid}".lower()

                        is_accept = (
                            (c_type == "ButtonControl" or not is_toast)
                            and hay.strip()
                            and any(k in hay for k in ("accept", "answer", "acceptcall"))
                            and "decline" not in hay
                            and "end" not in hay
                        )
                        if is_accept:
                            rect = ctrl.BoundingRectangle
                            cx = (rect.left + rect.right) // 2 if rect and rect.right > rect.left else 0
                            cy = (rect.top + rect.bottom) // 2 if rect and rect.bottom > rect.top else 0
                            _debug_log(
                                f"INCOMING CALL MATCHED in window [Name={w_name!r}, Class={w_cls!r}, PID={w_pid}] -> "
                                f"Control(type={c_type}, Name={c_name!r}, AutomationId={c_aid!r}) at ({cx}, {cy})"
                            )
                            if is_wa:
                                try:
                                    win.SetFocus()
                                except Exception:
                                    pass
                            try:
                                inv = ctrl.GetInvokePattern()
                                if inv:
                                    inv.Invoke()
                            except Exception:
                                pass
                            if cx > 0 and cy > 0:
                                pyautogui.click(cx, cy)
                            return True

                        if depth < max_depth:
                            for child in ctrl.GetChildren():
                                queue.append((child, depth + 1))
                    except Exception:
                        continue
            except Exception:
                continue

    if candidates_seen:
        sig = " | ".join(candidates_seen)
        if sig != _LAST_CANDIDATE_SIG:
            _LAST_CANDIDATE_SIG = sig
            _debug_log(f"Candidate windows scanned (no Accept button yet): {sig}")
    return False


def _auto_screener_loop() -> None:
    import sys
    import traceback
    import uiautomation as auto

    _debug_log(f"Watcher thread alive | python={sys.executable} | enabled={_SCREENING_ENABLED}")
    with auto.UIAutomationInitializerInThread():
        while _SCREENING_ENABLED:
            try:
                with _SESSION_LOCK:
                    cur = _WA_STATE.get("active_session") or _ACTIVE_SESSION
                    busy = cur is not None and cur.is_alive()
                if not busy:
                    if _scan_and_accept_incoming_call():
                        _debug_log("Accept triggered; waiting for End call / Mute controls...")
                        connected = _wait_for_active_call_controls(timeout_s=8.0)
                        _debug_log(f"Active call controls detected={connected}; starting CallScreenerSession.")
                        _start_screener_session(_SCREENING_RULES, skip_initial_greeting=False)
                        time.sleep(5.0)
            except Exception as e:
                _debug_log(f"Watcher loop error: {e}\n{traceback.format_exc()}")
            time.sleep(0.35)


def _ensure_auto_screener_thread() -> None:
    global _AUTO_SCREEN_THREAD
    with _WATCHER_LOCK:
        existing = _WA_STATE.get("watcher_thread")
        if _SCREENING_ENABLED and (existing is None or not existing.is_alive()):
            t = threading.Thread(target=_auto_screener_loop, daemon=True, name="WhatsAppCallGatekeeper")
            _WA_STATE["watcher_thread"] = t
            _AUTO_SCREEN_THREAD = t
            t.start()
        else:
            _AUTO_SCREEN_THREAD = existing


def set_whatsapp_call_screening(
    enabled: bool = True,
    screening_rules: str = _DEFAULT_SCREENING_RULES,
) -> str:
    """Arms or disarms automatic hands-free WhatsApp call screening and persists config."""
    global _SCREENING_ENABLED, _SCREENING_RULES

    _SCREENING_ENABLED = bool(enabled)
    if (screening_rules or "").strip():
        _SCREENING_RULES = screening_rules.strip()

    _save_screener_config(_SCREENING_ENABLED, _SCREENING_RULES)

    if _SCREENING_ENABLED:
        _ensure_auto_screener_thread()
        return f"WhatsApp Call Screener & Gatekeeper ARMED. Rules: \"{_SCREENING_RULES}\""

    return "WhatsApp Call Screener & Gatekeeper DISARMED."


def reply_on_whatsapp_call(message_or_instruction: str, player=None) -> str:
    """Injects mid-call instruction/reply into an active CallScreenerSession, or starts one immediately."""
    text = (message_or_instruction or "").strip()
    if not text:
        return "Sir, please provide the reply or instruction for the active WhatsApp call."

    with _SESSION_LOCK:
        sess = _ACTIVE_SESSION
    if sess is not None and sess.is_alive():
        try:
            if sess.inject_reply(text):
                return f"Sent mid-call instruction to CallScreenerSession: \"{text}\""
        except Exception as e:
            return f"Sir, could not inject mid-call reply: {e}"

    _start_screener_session(f"Immediately tell the caller: {text}. Then continue screening.", player=player)
    return f"Started CallScreenerSession and instructed JARVIS to say: \"{text}\""


def _ensure_whatsapp_desktop_running() -> None:
    """Ensures WhatsApp Desktop UWP/WinUI app is running, launching via shell:AppsFolder if needed."""
    import psutil

    running = any("whatsapp" in (p.info.get("name") or "").lower() for p in psutil.process_iter(["name"]))
    if not running:
        try:
            subprocess.Popen(
                ["explorer.exe", r"shell:AppsFolder\5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App"],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            time.sleep(2.5)
        except Exception:
            try:
                os.startfile("whatsapp:")
                time.sleep(2.5)
            except Exception:
                pass


def _wait_for_outbound_live_timer(timeout_s: float = 40.0) -> str:
    """
    Polls the WhatsApp call window for up to `timeout_s` seconds until 'Calling'/'Ringing'
    disappears AND either a live call timer (\\d{1,2}:\\d{2}) or 'Mute' appears alongside 'End call'.
    Returns 'connected', 'declined', or 'timeout'.
    """
    import uiautomation as auto

    timer_re = re.compile(r"\b\d{1,2}:\d{2}\b")
    hints = ("whatsapp", "voice call", "video call", "applicationframewindow", "winuidesktopwin32windowclass", "popuphost")
    started = time.monotonic()
    deadline = time.time() + timeout_s
    saw_call_window = False

    with auto.UIAutomationInitializerInThread():
        while time.time() < deadline:
            found_any_call_win = False
            has_end_call = False
            has_mute = False
            has_calling_or_ringing = False
            has_timer = False

            root = auto.GetRootControl()
            for win in root.GetChildren():
                try:
                    w_name = (win.Name or "").strip().lower()
                    w_cls = (win.ClassName or "").strip().lower()
                    hay = f"{w_name} {w_cls}"
                    if not any(h in hay for h in hints):
                        continue
                    if "voice call" in w_name or "video call" in w_name:
                        found_any_call_win = True
                        saw_call_window = True

                    queue = [(win, 0)]
                    while queue:
                        ctrl, depth = queue.pop(0)
                        if depth > 14:
                            continue
                        try:
                            ct = ctrl.ControlTypeName
                            cname = (ctrl.Name or "").strip()
                            caid = (ctrl.AutomationId or "").strip()
                            low = f"{cname} {caid}".lower()
                            if ct == "ButtonControl" and any(k in low for k in ("end call", "endcall", "leave", "hang up")):
                                has_end_call = True
                                found_any_call_win = True
                                saw_call_window = True
                            elif ct == "ButtonControl" and "mute" in low:
                                has_mute = True
                            if cname:
                                if any(k in cname.lower() for k in ("calling", "ringing", "connecting")):
                                    has_calling_or_ringing = True
                                if timer_re.search(cname):
                                    has_timer = True
                            if depth < 14:
                                for child in ctrl.GetChildren():
                                    queue.append((child, depth + 1))
                        except Exception:
                            continue
                except Exception:
                    continue

            elapsed = time.monotonic() - started
            if has_end_call and not has_calling_or_ringing and (has_timer or (elapsed >= 2.0 and has_mute)):
                return "connected"
            if saw_call_window and not found_any_call_win:
                return "declined"
            time.sleep(0.5)

    return "timeout"


def _focus_whatsapp_window() -> bool:
    import ctypes
    import uiautomation as auto

    with auto.UIAutomationInitializerInThread():
        root = auto.GetRootControl()
        for win in root.GetChildren():
            try:
                if "whatsapp" in (win.Name or "").lower():
                    hwnd = getattr(win, "NativeWindowHandle", 0)
                    if hwnd:
                        ctypes.windll.user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                        ctypes.windll.user32.SetForegroundWindow(hwnd)
                    win.SetFocus()
                    return True
            except Exception:
                continue
    return False


def _find_voice_call_button_and_click() -> Optional[str]:
    """Searches WhatsApp Desktop up to depth 26 for the Voice/Audio Call button."""
    import pyautogui
    import uiautomation as auto

    hints = ("whatsapp", "applicationframewindow", "winuidesktopwin32windowclass")
    good_pats = ("voice call", "audio call", "voicecall", "audiocall", "start voice call", "start audio call")
    bad_pats = ("video", "end call", "hang up", "decline", "accept", "missed", "calls", "history")
    seen_buttons: list[str] = []

    with auto.UIAutomationInitializerInThread():
        root = auto.GetRootControl()
        for win in root.GetChildren():
            try:
                hay = f"{win.Name or ''} {win.ClassName or ''}".lower()
                if not any(h in hay for h in hints):
                    continue
                q = [(win, 0)]
                best_exact = None
                while q:
                    ctrl, depth = q.pop(0)
                    if depth > 26:
                        continue
                    try:
                        ct = ctrl.ControlTypeName
                        b_name = (ctrl.Name or "").strip()
                        b_aid = (ctrl.AutomationId or "").strip()
                        target_str = f"{b_name} {b_aid}".lower()
                        if ct in ("ButtonControl", "SplitButtonControl", "MenuItemControl") and target_str.strip():
                            if b_name and len(seen_buttons) < 40:
                                seen_buttons.append(f"{b_name}({b_aid})@d{depth}")
                            if not any(bp in target_str for bp in bad_pats):
                                if any(gp in target_str for gp in good_pats):
                                    best_exact = (ctrl, b_name or b_aid or "Voice call")
                                    break
                                if b_name.lower() in ("call", "voice", "audio"):
                                    best_exact = (ctrl, b_name)
                        if depth < 26:
                            for ch in ctrl.GetChildren():
                                q.append((ch, depth + 1))
                    except Exception:
                        continue

                if best_exact is not None:
                    ctrl, label = best_exact
                    try:
                        rect = ctrl.BoundingRectangle
                        if rect and rect.width() > 0 and rect.height() > 0:
                            cx = (rect.left + rect.right) // 2
                            cy = (rect.top + rect.bottom) // 2
                            pyautogui.click(cx, cy)
                            return label
                    except Exception:
                        pass
                    try:
                        ctrl.GetInvokePattern().Invoke()
                        return label
                    except Exception:
                        pass
            except Exception:
                continue

    if seen_buttons:
        _debug_log(f"[Outbound] Voice Call button not matched; buttons seen: {', '.join(seen_buttons[:25])}")
    return None


def make_whatsapp_call(
    contact_or_number: str,
    instructions: str = "",
    player=None,
    notify_me_on_whatsapp: bool = False,
) -> str:
    """
    Places an outbound WhatsApp Desktop voice call to `contact_or_number`, waits asynchronously
    for pickup (live timer / Mute + End call), and runs a two-way Gemini Live (Charon voice)
    conversation on the owner's behalf following `instructions`.
    """
    global _ACTIVE_SESSION
    import pyautogui
    import pyperclip

    target = (contact_or_number or "").strip()
    if not target:
        return "Sir, please specify a contact name or phone number to call on WhatsApp."

    instr = (instructions or "Deliver the owner's greeting and ask how they are doing.").strip()
    _ensure_whatsapp_desktop_running()

    resolved = _resolve_contact(target)
    digits = re.sub(r"[\s\-()]", "", resolved)
    is_phone = digits.lstrip("+").isdigit() and len(digits.lstrip("+")) >= 10

    if is_phone:
        os.startfile(f"whatsapp://send?phone={digits.lstrip('+')}")
        time.sleep(1.5)
    else:
        if not _focus_whatsapp_window():
            try:
                os.startfile("whatsapp:")
                time.sleep(1.8)
            except Exception:
                pass
            _focus_whatsapp_window()
        time.sleep(0.35)
        pyautogui.hotkey("ctrl", "f")
        time.sleep(0.25)
        pyautogui.hotkey("ctrl", "a")
        pyautogui.press("backspace")
        pyperclip.copy(resolved)
        pyautogui.hotkey("ctrl", "v")
        time.sleep(1.0)
        pyautogui.press("down")
        time.sleep(0.2)
        pyautogui.press("enter")
        time.sleep(0.8)

    clicked = _find_voice_call_button_and_click()
    if not clicked:
        time.sleep(0.7)
        clicked = _find_voice_call_button_and_click()
    if not clicked:
        _debug_log(f"[Outbound] Could not find Voice Call button for '{target}'.")
        return f"Opened WhatsApp chat for '{target}', but could not find the Voice Call button."

    _debug_log(f"[Outbound] Placed call to '{target}' (clicked '{clicked}'); waiting asynchronously for pickup...")

    def _finalize_outbound_call() -> None:
        global _ACTIVE_SESSION
        conn_state = _wait_for_outbound_live_timer(timeout_s=40.0)
        if conn_state != "connected":
            _click_end_call_only()
            _debug_log(f"[Outbound] Call to '{target}' did not connect (state={conn_state}).")
            if player:
                try:
                    player.write_log(f"JARVIS: Outbound WhatsApp call to {target} did not connect ({conn_state}).")
                except Exception:
                    pass
            return

        _debug_log(f"[Outbound] Call connected for '{target}'; starting Gemini Live outbound session.")
        with _SESSION_LOCK:
            cur = _WA_STATE.get("active_session") or _ACTIVE_SESSION
            if cur is not None and cur.is_alive():
                cur.stop()
            sess = CallScreenerSession(
                player=player,
                skip_initial_greeting=False,
                outbound_target=target,
                outbound_instructions=instr,
                notify_me_on_whatsapp=notify_me_on_whatsapp,
            )
            _ACTIVE_SESSION = sess
            _WA_STATE["active_session"] = sess
            sess.start()
        if player:
            try:
                player.write_log(f"JARVIS: Connected outbound WhatsApp call to {target} (Charon voice active).")
            except Exception:
                pass

    threading.Thread(target=_finalize_outbound_call, daemon=True, name="wa-outbound-connect").start()
    return f"Dialing {target} on WhatsApp now. I'll speak on your behalf (Charon voice) as soon as they pick up."


def call_whatsapp_contact(contact_name: str, message_to_say: str = "", player=None) -> str:
    """Backwards-compatible alias delegating to make_whatsapp_call."""
    return make_whatsapp_call(contact_name, message_to_say, player=player)


def end_whatsapp_call() -> str:
    """Stops CallScreenerSession and clicks End call / Leave / Decline in WhatsApp Desktop."""
    global _ACTIVE_SESSION
    with _SESSION_LOCK:
        cur = _WA_STATE.get("active_session") or _ACTIVE_SESSION
        if cur is not None:
            cur.stop()
        _ACTIVE_SESSION = None
        _WA_STATE["active_session"] = None

    return "Stopped CallScreenerSession. " + _click_end_call_only()


# Auto-arm gatekeeper at plugin load if configured (skip under headless unit tests)
try:
    import sys as _sys
    _init_cfg = _load_screener_config()
    _SCREENING_ENABLED = bool(_init_cfg.get("enabled", True))
    _SCREENING_RULES = str(_init_cfg.get("screening_rules") or _DEFAULT_SCREENING_RULES)
    _in_test = (os.environ.get("QT_QPA_PLATFORM") == "offscreen") or ("unittest" in _sys.modules)
    if _SCREENING_ENABLED and not _in_test:
        _ensure_auto_screener_thread()
except Exception:
    pass


# ── Plugin Dispatch ──────────────────────────────────────────────────────────

def _run_now(parameters: dict, player=None, session_memory=None) -> str:
    action = (parameters.get("action") or "").strip().lower()
    enabled_raw = str(parameters.get("enabled") or "true").strip().lower()
    enabled = enabled_raw in ("true", "1", "yes", "on", "enable")
    screening_rules = (parameters.get("screening_rules") or "").strip()
    msg_or_instr = (parameters.get("message_or_instruction") or "").strip()
    contact_or_number = (parameters.get("contact_or_number") or parameters.get("contact_name") or "").strip()
    instructions = (parameters.get("instructions") or msg_or_instr or screening_rules).strip()
    phone_or_label = (parameters.get("phone_or_label") or "").strip()

    notify_me_raw = str(parameters.get("notify_me_on_whatsapp") or "false").strip().lower()
    notify_me = notify_me_raw in ("true", "1", "yes", "on")

    try:
        if action in ("make_call", "make_whatsapp_call", "call", "dial", "ring", "outbound"):
            res = make_whatsapp_call(
                contact_or_number,
                instructions=instructions,
                player=player,
                notify_me_on_whatsapp=notify_me,
            )
        elif action in ("send_message", "message", "text_me", "whatsapp_message"):
            res = send_whatsapp_message(contact_or_number or "Me", msg_or_instr or instructions)
        elif action in ("set_screening", "auto_reply", "auto_screen", "screening"):
            res = set_whatsapp_call_screening(enabled=enabled, screening_rules=screening_rules or _SCREENING_RULES)
        elif action in ("screen_call", "screen", "answer_and_reply", "answer", "receive", "accept", "pickup"):
            res = screen_current_whatsapp_call(screening_rules or msg_or_instr, player=player)
        elif action in ("end", "decline", "hangup", "reject", "leave"):
            res = end_whatsapp_call()
        elif action in ("reply", "steer", "tell"):
            res = reply_on_whatsapp_call(msg_or_instr or screening_rules, player=player)
        elif action in ("speak", "say", "talk"):
            res = speak_on_whatsapp_call(msg_or_instr or screening_rules)
        elif action in ("check_incoming", "check", "ringing"):
            res = check_incoming_whatsapp_call()
        elif action in ("add_contact", "save_contact"):
            res = add_whatsapp_contact(contact_or_number, phone_or_label)
        elif action in ("get_updates", "recent_calls", "call_updates", "get_call_updates", "updates"):
            res = get_recent_call_updates()
        else:
            res = (
                f"Sir, unknown WhatsApp Voice Bridge action '{action}'. "
                "Supported: 'make_call', 'set_screening', 'screen_call', 'end', 'decline', 'reply', 'speak', 'check_incoming', 'add_contact'."
            )
    except Exception as e:
        res = f"Sir, WhatsApp Call Screener encountered an error: {e}"

    if player:
        try:
            player.write_log(f"JARVIS: {res}")
        except Exception:
            pass

    return res


def run(parameters: dict, player=None, session_memory=None) -> str:
    """Require direct HUD approval for consequential WhatsApp operations."""
    params = dict(parameters or {})
    action = str(params.get("action") or "").strip().lower()
    sensitive = {
        "make_call", "make_whatsapp_call", "call", "dial", "ring", "outbound",
        "set_screening", "auto_reply", "auto_screen", "screening",
        "screen_call", "screen", "answer_and_reply", "answer", "receive",
        "accept", "pickup", "end", "decline", "hangup", "reject", "leave",
        "reply", "steer", "tell", "speak", "say", "talk", "add_contact",
        "save_contact",
    }
    if action not in sensitive:
        return _run_now(params, player=player, session_memory=session_memory)

    from core import confirm

    contact = str(params.get("contact_or_number") or params.get("contact_name") or "").strip()
    rules = str(params.get("screening_rules") or "").strip()
    message = str(params.get("message_or_instruction") or "").strip()
    instructions = str(params.get("instructions") or message or rules).strip()
    phone = str(params.get("phone_or_label") or "").strip()
    if max(len(contact), len(rules), len(message), len(instructions), len(phone)) > 4000:
        return "That WhatsApp operation is too long to review safely in one confirmation."

    details = [f"WhatsApp action: {action}"]
    if contact:
        details.append(f"Contact: {contact}")
    if phone:
        details.append(f"Phone or label: {phone}")
    if action in ("make_call", "make_whatsapp_call", "call", "dial", "ring", "outbound"):
        details.append(f"Call instructions (exact):\n{instructions or '(none)'}")
    if rules:
        details.append(f"Screening rules (exact):\n{rules}")
    if action in ("screen_call", "screen", "answer_and_reply", "answer",
                  "receive", "accept", "pickup"):
        details.append(f"Instructions for this call (exact):\n{rules or message or '(none)'}")
    if action in ("reply", "steer", "tell", "speak", "say", "talk"):
        details.append(f"Words to communicate (exact):\n{message or rules or '(none)'}")
    if action in ("set_screening", "auto_reply", "auto_screen", "screening"):
        details.append(f"Enable screening: {str(params.get('enabled') or 'true')}")
    detail = "\n\n".join(details)
    if len(detail) > 5500:
        return "That WhatsApp operation is too long to review safely in one confirmation."

    return confirm.request(
        key="whatsapp-operation",
        title=f"Approve WhatsApp action: {action.replace('_', ' ')}?",
        detail=detail,
        run=lambda: _run_now(params, player=player,
                             session_memory=session_memory),
    )
