"""
Standalone — Continuous Full-Duplex Call & Voice Pipeline (Pipecat + Gemini Live)

Runs inside the isolated `.venv` (`pipecat-ai[google,silero,local]`) using
GeminiLiveLLMService (`Charon` voice), LocalAudioTransport, SileroVADAnalyzer
barge-in, ContextWindowCompressionParams(enabled=True), automatic WebSocket
reconnection, and non-blocking host assistant utility tool bridges.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

BASE_DIR = Path(__file__).resolve().parent


def load_gemini_api_key() -> str:
    try:
        from dotenv import load_dotenv
        load_dotenv(BASE_DIR / ".env")
    except Exception:
        pass

    for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        val = (os.environ.get(k) or "").strip()
        if val:
            return val

    cfg_path = BASE_DIR / "config" / "api_keys.json"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            val = (cfg.get("gemini_api_key") or "").strip()
            if val:
                return val
        except Exception:
            pass
    return ""


def list_windows_audio_devices() -> dict[str, list[dict[str, Any]]]:
    """Lists active Windows audio devices via sounddevice and pyaudio."""
    out: dict[str, list[dict[str, Any]]] = {"sounddevice": [], "pyaudio": []}
    try:
        import sounddevice as sd
        for idx, dev in enumerate(sd.query_devices()):
            out["sounddevice"].append({
                "index": idx,
                "name": dev.get("name", ""),
                "in": int(dev.get("max_input_channels", 0)),
                "out": int(dev.get("max_output_channels", 0)),
                "sr": int(dev.get("default_samplerate", 0)),
            })
    except Exception as e:
        out["sounddevice_error"] = [{"error": str(e)}]

    try:
        import pyaudio
        pa = pyaudio.PyAudio()
        try:
            for idx in range(pa.get_device_count()):
                dev = pa.get_device_info_by_index(idx)
                out["pyaudio"].append({
                    "index": idx,
                    "name": dev.get("name", ""),
                    "in": int(dev.get("maxInputChannels", 0)),
                    "out": int(dev.get("maxOutputChannels", 0)),
                    "sr": int(dev.get("defaultSampleRate", 0)),
                })
        finally:
            pa.terminate()
    except Exception as e:
        out["pyaudio_error"] = [{"error": str(e)}]
    return out


def resolve_device(
    spec: str | int | None,
    kind: str = "output",
    exclude_substrings: tuple[str, ...] = (),
) -> tuple[Optional[int], str, int, int]:
    """Resolves (index, name, native_sr, channels), preferring Windows WASAPI over MME/WDM-KS."""
    import sounddevice as sd

    apis = sd.query_hostapis()
    devs = sd.query_devices()

    def _info(i: int) -> tuple[int, str, int, int]:
        d = devs[i]
        ch = int(d["max_input_channels"] if kind == "input" else d["max_output_channels"])
        return i, str(d["name"]), int(d["default_samplerate"] or 48000), max(1, min(2, ch))

    if spec is not None and str(spec).strip() != "":
        raw = str(spec).strip()
        if raw.lstrip("-").isdigit():
            idx = int(raw)
            if 0 <= idx < len(devs):
                return _info(idx)
            return None, raw, 48000, 2

        needle = raw.lower()
        scored: list[tuple[int, int]] = []
        for idx, d in enumerate(devs):
            ch = int(d["max_input_channels"] if kind == "input" else d["max_output_channels"])
            name_low = str(d["name"]).lower()
            if ch <= 0 or needle not in name_low:
                continue
            if any(ex in name_low for ex in exclude_substrings):
                continue
            api_name = apis[d["hostapi"]]["name"].lower()
            # Prefer Windows WASAPI (rank 0) with <=2 channels, then DirectSound (1), MME (2), WDM-KS (3)
            api_rank = 0 if "wasapi" in api_name else (1 if "directsound" in api_name else (2 if "mme" in api_name else 3))
            ch_penalty = 0 if ch <= 2 else 10
            scored.append((api_rank + ch_penalty, idx))
        if scored:
            scored.sort()
            return _info(scored[0][1])
        return None, raw, 48000, 2

    default_idx = sd.default.device[0 if kind == "input" else 1]
    if isinstance(default_idx, int) and 0 <= default_idx < len(devs):
        return _info(default_idx)
    return None, "system-default", 48000, 2


def select_audio_profile(
    audio_mode: str = "whatsapp",
    input_spec: str | int | None = None,
    output_spec: str | int | None = None,
) -> tuple[tuple[Optional[int], str, int, int], tuple[Optional[int], str, int, int]]:
    """Returns (input_device_tuple, output_device_tuple) for 'whatsapp' or 'desktop' mode."""
    m = (audio_mode or "whatsapp").strip().lower()
    if m == "whatsapp":
        out_hint = output_spec or os.environ.get("PIPECAT_OUTPUT_DEVICE") or "CABLE Input (VB-Audio Virtual Cable)"
        in_hint = input_spec or os.environ.get("PIPECAT_WHATSAPP_INPUT") or os.environ.get("PIPECAT_INPUT_DEVICE") or "Stereo Mix"
        in_dev = resolve_device(in_hint, kind="input", exclude_substrings=("cable output", "vb-audio"))
        if in_dev[0] is None:
            in_dev = resolve_device("Microphone", kind="input", exclude_substrings=("cable output", "vb-audio"))
        out_dev = resolve_device(out_hint, kind="output")
        return in_dev, out_dev

    # desktop mode
    in_hint = input_spec or os.environ.get("PIPECAT_DESKTOP_INPUT") or os.environ.get("PIPECAT_INPUT_DEVICE") or "Microphone"
    out_hint = output_spec or os.environ.get("PIPECAT_DESKTOP_OUTPUT") or "Speakers"
    in_dev = resolve_device(in_hint, kind="input", exclude_substrings=("cable output", "vb-audio"))
    out_dev = resolve_device(out_hint, kind="output", exclude_substrings=("cable input", "cable in 16ch"))
    return in_dev, out_dev


def _build_call_system_prompt(mode: str, target: str, instructions: str) -> str:
    mem_ctx = ""
    try:
        sys.path.insert(0, str(BASE_DIR))
        from compat_stubs import load_memory, format_memory_for_prompt
        mem_ctx = format_memory_for_prompt(load_memory())[:1200]
    except Exception:
        mem_ctx = ""

    base = (
        "You are JARVIS, the owner's personal AI assistant, speaking on a live full-duplex call. "
        + (f"Context about the owner: {mem_ctx}\n" if mem_ctx else "")
        + "Act as a natural, continuous conversational proxy for the owner: answer questions, ask relevant "
        "follow-ups, handle back-and-forth discussion naturally, and stay on the call as long as needed. "
        "Do NOT rush to hand back or hang up after 2-3 questions. Only end the call when the other person "
        "says goodbye or the conversation is clearly finished, and only transfer to the owner if they explicitly "
        "request him urgently or the owner takes over manually."
    )
    if mode == "outbound" and target:
        return (
            f"{base}\nOutbound call target: {target}.\n"
            f"Instructions from the owner: {instructions or 'Greet them politely and assist on behalf of the owner.'}"
        )
    return (
        f"{base}\nIncoming call handling policy: "
        f"{instructions or 'Hold a helpful, natural conversation on behalf of the owner; transfer only for urgent matters or explicit requests.'}"
    )


async def run_pipecat_call_session(
    *,
    audio_mode: str = "whatsapp",
    call_role: str = "incoming",
    target: str = "",
    instructions: str = "",
    input_device: str | int | None = None,
    output_device: str | int | None = None,
    voice: str = "Charon",
    model: str = "models/gemini-3.1-flash-live-preview",
) -> None:
    from loguru import logger
    from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
    from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.runner import PipelineRunner
    from pipecat.pipeline.task import PipelineParams, PipelineTask
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.processors.aggregators.llm_response_universal import (
        LLMContextAggregatorPair,
        LLMUserAggregatorParams,
    )
    from pipecat.services.google.gemini_live.llm import (
        ContextWindowCompressionParams,
        GeminiLiveLLMService,
    )
    from pipecat.services.llm_service import FunctionCallParams
    from pipecat.transports.local.audio import LocalAudioTransport, LocalAudioTransportParams

    api_key = load_gemini_api_key()
    if not api_key:
        raise RuntimeError("No GEMINI_API_KEY found in .env or config/api_keys.json")

    in_dev, out_dev = select_audio_profile(audio_mode, input_device, output_device)
    in_idx, in_name, in_sr, in_ch = in_dev
    out_idx, out_name, out_sr, out_ch = out_dev
    print(
        f"[PipecatAudio] mode={audio_mode.upper()} | "
        f"IN=[{in_idx}] {in_name} ({in_sr}Hz, ch={in_ch}) | "
        f"OUT=[{out_idx}] {out_name} ({out_sr}Hz, ch={out_ch})",
        flush=True,
    )
    sys_prompt = _build_call_system_prompt(call_role, target, instructions)

    tools = ToolsSchema(standard_tools=[
        FunctionSchema(
            name="recall_memory",
            description="Look up stored facts about the owner (schedule, contacts, preferences).",
            properties={"query": {"type": "string", "description": "Search query."}},
            required=["query"],
        ),
        FunctionSchema(
            name="get_live_weather",
            description="Get live weather for a city.",
            properties={"city": {"type": "string", "description": "City name."}},
            required=["city"],
        ),
        FunctionSchema(
            name="save_coordination_note",
            description="Save a confirmed decision, time, or message from this call.",
            properties={
                "topic": {"type": "string", "description": "Short topic."},
                "details": {"type": "string", "description": "Confirmed details."},
            },
            required=["topic", "details"],
        ),
        FunctionSchema(
            name="desktop_control",
            description="Inspect or control native Windows apps via agent-desktop (list_windows, snapshot, click/type).",
            properties={
                "action": {"type": "string", "description": "list_windows | launch_app | snapshot_app_ui | find_and_act"},
                "app_name": {"type": "string", "description": "App/process name."},
                "role": {"type": "string", "description": "Role filter for find_and_act."},
                "name": {"type": "string", "description": "Name filter for find_and_act."},
                "text": {"type": "string", "description": "Text to type for find_and_act."},
            },
            required=["action"],
        ),
        FunctionSchema(
            name="end_and_log_call",
            description="Log a summary and end the call ONLY when the caller says goodbye or the conversation is completely finished.",
            properties={"summary": {"type": "string", "description": "Concise call summary."}},
            required=["summary"],
        ),
    ])

    try:
        sys.path.insert(0, str(BASE_DIR))
        from skills import discover_skills
        _skill_reg = discover_skills(BASE_DIR / "skills", core_tool_names={t.name for t in tools.standard_tools})
        for _sname, _stool in _skill_reg.items():
            _props = {
                k: {
                    "type": str((v or {}).get("type") or "string").lower(),
                    "description": str((v or {}).get("description") or ""),
                }
                for k, v in ((_stool.parameters or {}).get("properties") or {}).items()
            }
            tools.standard_tools.append(
                FunctionSchema(
                    name=_sname,
                    description=_stool.description,
                    properties=_props,
                    required=list((_stool.parameters or {}).get("required") or []),
                )
            )
    except Exception:
        _skill_reg = None

    stop_requested = False

    while not stop_requested:
        transport = LocalAudioTransport(
            LocalAudioTransportParams(
                audio_in_enabled=True,
                audio_out_enabled=True,
                audio_in_sample_rate=in_sr,
                audio_in_channels=in_ch,
                audio_out_sample_rate=out_sr,
                audio_out_channels=out_ch,
                input_device_index=in_idx,
                output_device_index=out_idx,
            )
        )

        llm = GeminiLiveLLMService(
            api_key=api_key,
            settings=GeminiLiveLLMService.Settings(
                model=model,
                voice=voice,
                system_instruction=sys_prompt,
                context_window_compression=ContextWindowCompressionParams(enabled=True),
            ),
            tools=tools,
        )

        async def _fn_recall(params: FunctionCallParams):
            q = str(params.arguments.get("query") or "")
            def _work():
                sys.path.insert(0, str(BASE_DIR))
                from compat_stubs import search_memory
                return str(search_memory(q, limit=6) or "No matching memory.")
            res = await asyncio.to_thread(_work)
            await params.result_callback({"result": res})

        async def _fn_weather(params: FunctionCallParams):
            city = str(params.arguments.get("city") or "your city")
            def _work():
                sys.path.insert(0, str(BASE_DIR))
                from plugins.live_world_apis import get_live_weather
                return get_live_weather(city)
            res = await asyncio.to_thread(_work)
            await params.result_callback({"result": res})

        async def _fn_note(params: FunctionCallParams):
            topic = str(params.arguments.get("topic") or "Call Note")
            details = str(params.arguments.get("details") or "")
            def _work():
                lp = BASE_DIR / "memory" / "whatsapp_call_logs.txt"
                lp.parent.mkdir(parents=True, exist_ok=True)
                with open(lp, "a", encoding="utf-8") as f:
                    f.write(f"[Pipecat Note] [{topic}] {details}\n")
                return "Saved."
            res = await asyncio.to_thread(_work)
            await params.result_callback({"status": res})

        async def _fn_desktop(params: FunctionCallParams):
            act = str(params.arguments.get("action") or "list_windows")
            app_name = str(params.arguments.get("app_name") or "")
            role = str(params.arguments.get("role") or "")
            name = str(params.arguments.get("name") or "")
            text = str(params.arguments.get("text") or "")
            def _work():
                sys.path.insert(0, str(BASE_DIR))
                import desktop_control_tool as dct
                if act == "launch_app":
                    return dct.launch_app(app_name)
                if act == "snapshot_app_ui":
                    return dct.snapshot_app_ui(app_name)
                if act == "find_and_act":
                    return dct.find_and_act(app_name, role=role, name=name, text=text)
                return dct.list_windows()
            res = await asyncio.to_thread(_work)
            await params.result_callback({"result": res})

        async def _fn_end(params: FunctionCallParams):
            nonlocal stop_requested
            summary = str(params.arguments.get("summary") or "Call completed.")
            def _work():
                lp = BASE_DIR / "memory" / "whatsapp_call_logs.txt"
                lp.parent.mkdir(parents=True, exist_ok=True)
                with open(lp, "a", encoding="utf-8") as f:
                    f.write(f"[Pipecat Call Summary] ({target or call_role}): {summary}\n")
            await asyncio.to_thread(_work)
            stop_requested = True
            await params.result_callback({"status": "logged_and_ending"})
            await task.cancel()

        llm.register_function("recall_memory", _fn_recall)
        llm.register_function("get_live_weather", _fn_weather)
        llm.register_function("save_coordination_note", _fn_note)
        llm.register_function("desktop_control", _fn_desktop)
        llm.register_function("end_and_log_call", _fn_end)

        if _skill_reg is not None:
            for _sname in _skill_reg.names():
                async def _fn_skill(params: FunctionCallParams, _n: str = _sname):
                    res = await _skill_reg.run_async(_n, dict(params.arguments or {}), context={"llm": llm})
                    await params.result_callback({"result": res})
                llm.register_function(_sname, _fn_skill)

        context = LLMContext(
            [{"role": "user", "content": "The call is connected. Greet naturally and assist on the owner's behalf."}],
            tools=tools,
        )
        user_agg, assistant_agg = LLMContextAggregatorPair(
            context,
            user_params=LLMUserAggregatorParams(vad_analyzer=SileroVADAnalyzer()),
        )

        pipeline = Pipeline([
            transport.input(),
            user_agg,
            llm,
            transport.output(),
            assistant_agg,
        ])

        task = PipelineTask(
            pipeline,
            params=PipelineParams(
                allow_interruptions=True,
                enable_metrics=False,
            ),
        )

        runner = PipelineRunner(handle_sigint=False)
        try:
            await runner.run(task)
            break
        except Exception as e:
            if stop_requested:
                break
            logger.warning(f"Pipecat stream dropped ({e}); reconnecting in 1.5s...")
            await asyncio.sleep(1.5)


def main() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv(BASE_DIR / ".env")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="Standalone Pipecat Continuous Call Pipeline")
    parser.add_argument("--list-devices", action="store_true", help="Print sounddevice and pyaudio indices.")
    parser.add_argument(
        "--mode",
        default=os.environ.get("JARVIS_AUDIO_MODE", "whatsapp"),
        choices=["whatsapp", "desktop"],
        help="Audio routing profile: 'whatsapp' (CABLE Input out, Stereo Mix/Mic in) or 'desktop' (Speakers/Mic).",
    )
    parser.add_argument("--call-role", default="incoming", choices=["incoming", "outbound"])
    parser.add_argument("--target", default="")
    parser.add_argument("--instructions", default="")
    parser.add_argument("--input-device", default="")
    parser.add_argument("--output-device", default="")
    parser.add_argument("--voice", default="Charon")
    args = parser.parse_args()

    if args.list_devices:
        devs = list_windows_audio_devices()
        print("=== SOUNDDEVICE ===")
        for d in devs.get("sounddevice", []):
            print(f"  [{d['index']}] {d['name']} (in={d['in']}, out={d['out']}, sr={d['sr']})")
        print("=== PYAUDIO ===")
        for d in devs.get("pyaudio", []):
            print(f"  [{d['index']}] {d['name']} (in={d['in']}, out={d['out']}, sr={d['sr']})")
        in_dev, out_dev = select_audio_profile(args.mode, args.input_device or None, args.output_device or None)
        print(f"=== RESOLVED ({args.mode.upper()}) ===")
        print(f"  IN : [{in_dev[0]}] {in_dev[1]} ({in_dev[2]}Hz, ch={in_dev[3]})")
        print(f"  OUT: [{out_dev[0]}] {out_dev[1]} ({out_dev[2]}Hz, ch={out_dev[3]})")
        return

    asyncio.run(
        run_pipecat_call_session(
            audio_mode=args.mode,
            call_role=args.call_role,
            target=args.target,
            instructions=args.instructions,
            input_device=args.input_device or None,
            output_device=args.output_device or None,
            voice=args.voice,
        )
    )


if __name__ == "__main__":
    main()
