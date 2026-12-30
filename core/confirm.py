"""
core/confirm.py — a confirmation the model cannot forge.

THE PROBLEM WITH THE OLD GATE
    computer_settings guarded shutdown and restart like this:

        confirmed = str(params.get("confirmed", "")).lower()
        if confirmed not in ("yes", "true", "1", "confirm"):
            return "Please confirm by calling again with confirmed=yes."

    `confirmed` is a tool parameter, which means the *model* writes it. Nothing
    stops it from sending confirmed=yes on the first call, and nothing checks
    that a human was ever involved. It is a convention, not a gate — and its
    coverage was two actions, so deleting files and switching off the WiFi the
    assistant is talking over went through with no gate at all.

THE DESIGN HERE
    The confirmation token is issued by the *interface*, never by the model:

      1. An action calls `request(...)` with a callable that does the real work.
      2. This module hands the UI a banner with CONFIRM / CANCEL and returns
         IMMEDIATELY with a sentence for the model to say out loud.
      3. If — and only if — the user presses CONFIRM, the UI calls `resolve()`,
         which runs the stored callable off the Qt thread.

    Nothing blocks. The model keeps talking while the banner is up, so this
    costs no latency at all; in fact it is cheaper than the old gate, which
    burned two tool round trips (reject, then re-call) on every shutdown.

WHAT BELONGS HERE AND WHAT DOES NOT
    Only genuinely irreversible things. Anything that can be reversed should be
    done at once and pushed onto core/undo.py instead — undo is faster than a
    question, and an assistant that asks before every action is one nobody uses.
"""

from __future__ import annotations

import asyncio
from collections import deque
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

# Interactive confirmations never silently self-expire while waiting on the user.
TIMEOUT_SECONDS: Optional[float] = None

# Tools registered as Tier 2 require interactive Approve/Reject on the HUD
# before execution proceeds.
TIER2_TOOLS: set[str] = set()


def register_tier2(tool_name: str) -> None:
    if tool_name:
        TIER2_TOOLS.add(str(tool_name).strip())


def requires_tier2(tool_name: str, args: dict | None = None) -> bool:
    """True if tool requires real HUD approval. Never trusts model-supplied confirm flags."""
    if str(tool_name).strip() in TIER2_TOOLS:
        return True
    name = str(tool_name or '').strip().lower()
    if name in ('send_message', 'call_owner', 'whatsapp_call', 'make_call', 'shutdown', 'restart'):
        return True
    act = str((args or {}).get('action') or '').strip().lower()
    return act in ('make_call', 'send', 'delete', 'shutdown', 'restart')


@dataclass
class _Pending:
    key:     str
    title:   str
    detail:  str
    run:     Optional[Callable[[], str]]
    at:      float
    future:  Optional[asyncio.Future] = None
    loop:    Optional[asyncio.AbstractEventLoop] = None


_pending: Optional[_Pending] = None
_pending_queue: deque[_Pending] = deque()
_lock = threading.Lock()

# Set once at startup by main.py. Signature: (title, detail) -> None for show,
# and () -> None for hide. Both are marshalled onto the Qt thread by the UI.
_show_cb: Optional[Callable[[str, str], None]] = None
_hide_cb: Optional[Callable[[], None]] = None
_log_cb:  Optional[Callable[[str], None]] = None


def bind(show, hide, log=None) -> None:
    """Wire this module to the HUD. Called once from main.py at startup."""
    global _show_cb, _hide_cb, _log_cb
    _show_cb, _hide_cb, _log_cb = show, hide, log


def _log(msg: str) -> None:
    if _log_cb:
        try:
            _log_cb(msg)
        except Exception:
            pass


def request(key: str, title: str, detail: str, run: Callable[[], str]) -> str:
    """Park an irreversible action behind the on-screen gate.

    Returns the sentence the tool should hand back to the model — phrased as an
    instruction so the assistant asks the user out loud in their own language,
    rather than reading an English string verbatim."""
    global _pending

    if _show_cb is None:
        # No interface bound (headless, or a very early call). Refuse rather
        # than silently performing something irreversible.
        return (f"I cannot confirm '{title}' right now because the interface is "
                f"not available, so I have not done it.")

    now = time.monotonic()
    pending = _Pending(key=key, title=title, detail=detail,
                       run=run, at=now)
    with _lock:
        if _pending is not None:
            if _pending.key == key and _pending.title == title:
                return (
                    f"[CONFIRMATION_PENDING] Confirmation already open on screen for: {title}. "
                    f"Wait for the user to click APPROVE or REJECT."
                )
            _pending_queue.append(pending)
            return (
                f"[CONFIRMATION_QUEUED] Queued confirmation for: {title}. "
                f"It will appear right after the current confirmation is resolved."
            )
        _pending = pending

    try:
        _show_cb(title, detail)
    except Exception as e:
        with _lock:
            if _pending is pending:
                _pending = None
        return f"Could not ask for confirmation: {e}. Nothing was done."

    _log(f"SYS: Awaiting confirmation — {title}")
    return (
        f"[CONFIRMATION_PENDING] I have put a confirmation on screen for: {title}. "
        f"Say ONE short sentence in the user's own language telling them you need "
        f"them to confirm it on the HUD before you do it. Do not claim it is done."
    )


async def request_async(
    key: str,
    title: str,
    detail: str = "",
    timeout: Optional[float] = TIMEOUT_SECONDS,
) -> bool:
    """Await user Approve/Reject on the HUD without silently dropping pending items."""
    global _pending
    if _show_cb is None:
        return False

    loop = asyncio.get_running_loop()
    fut: asyncio.Future[bool] = loop.create_future()
    now = time.monotonic()
    pending = _Pending(key=key, title=title, detail=detail, run=None, at=now, future=fut, loop=loop)

    queued_behind = False
    with _lock:
        if _pending is not None:
            _pending_queue.append(pending)
            queued_behind = True
        else:
            _pending = pending

    if not queued_behind:
        try:
            _show_cb(title, detail)
        except Exception:
            with _lock:
                if _pending is pending:
                    _pending = None
            return False

    _log(f"SYS: Tier 2 confirmation requested — {title}")
    try:
        if timeout is None:
            return bool(await fut)
        return bool(await asyncio.wait_for(fut, timeout=max(5.0, float(timeout))))
    except asyncio.CancelledError:
        with _lock:
            if _pending is pending:
                _pending = None
                next_p = _pending_queue.popleft() if _pending_queue else None
                if next_p is not None:
                    _pending = next_p
            else:
                next_p = None
                if pending in _pending_queue:
                    _pending_queue.remove(pending)
        if not queued_behind:
            if next_p is not None and _show_cb:
                try:
                    _show_cb(next_p.title, next_p.detail)
                except Exception:
                    pass
            elif _hide_cb:
                try:
                    _hide_cb()
                except Exception:
                    pass
        _log(f"SYS: Tier 2 confirmation cancelled — {title}")
        raise
    except asyncio.TimeoutError:
        with _lock:
            if _pending is pending:
                _pending = None
            elif pending in _pending_queue:
                _pending_queue.remove(pending)
        if not queued_behind and _hide_cb:
            try:
                _hide_cb()
            except Exception:
                pass
        _log(f"SYS: Tier 2 confirmation timed out — {title}")
        return False


def resolve(accepted: bool) -> None:
    """Called by the UI when the user presses APPROVE or REJECT."""
    global _pending

    with _lock:
        p, _pending = _pending, None
        next_p = _pending_queue.popleft() if _pending_queue else None
        if next_p is not None:
            _pending = next_p

    if next_p is not None and _show_cb:
        try:
            _show_cb(next_p.title, next_p.detail)
        except Exception:
            pass
    elif _hide_cb:
        try:
            _hide_cb()
        except Exception:
            pass

    if p is None:
        return

    if p.future is not None and p.loop is not None:
        res = bool(accepted)
        try:
            if not p.future.done():
                p.loop.call_soon_threadsafe(p.future.set_result, res)
        except Exception:
            pass
        _log(f"SYS: Tier 2 {'approved' if res else 'rejected'} — {p.title}")
        return

    if not accepted:
        _log(f"SYS: Cancelled — {p.title}")
        return

    if p.run is None:
        return

    def _worker():
        try:
            result = p.run() or "Done."
            _log(f"SYS: Confirmed — {p.title}. {result}")
        except Exception as e:
            _log(f"ERR: {p.title} failed — {e}")

    threading.Thread(target=_worker, daemon=True,
                     name=f"confirm-{p.key}").start()


def pending_title() -> str:
    """'' when nothing is waiting. Lets an action avoid stacking two banners."""
    with _lock:
        if _pending is None:
            return ""
        return _pending.title
