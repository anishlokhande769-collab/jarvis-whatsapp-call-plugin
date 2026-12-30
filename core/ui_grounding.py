"""core/ui_grounding.py — Universal Windows UI Automation & Grid Grounding Engine.

Inspects the foreground window's live Windows UI Automation accessibility tree
(`Button`, `Slider`, `Edit`, `TabItem`, `MenuItem`, `CheckBox`, `ComboBox`, etc.)
within a tight <150 ms budget, returning up to ~60 indexed interactive elements
with exact screen center coordinates `(x, y)` and current values.

Falls back to local OCR (if available) or a labeled coordinate grid over the
foreground window rect for custom-rendered surfaces (timelines, canvases, games).
"""
from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass
import re
import sys
import threading
import time
from typing import Any, Optional

_INTERACTIVE_TYPES = {
    "Button",
    "ButtonControl",
    "Slider",
    "SliderControl",
    "Edit",
    "EditControl",
    "TabItem",
    "TabItemControl",
    "MenuItem",
    "MenuItemControl",
    "CheckBox",
    "CheckBoxControl",
    "ComboBox",
    "ComboBoxControl",
    "RadioButton",
    "RadioButtonControl",
    "Hyperlink",
    "HyperlinkControl",
    "ListItem",
    "ListItemControl",
    "SplitButton",
    "SplitButtonControl",
    "TreeItem",
    "TreeItemControl",
    "DataItem",
    "DataItemControl",
    "ScrollBar",
    "ScrollBarControl",
}

_SHORT_TYPE = {
    "ButtonControl": "Button",
    "SliderControl": "Slider",
    "EditControl": "Edit",
    "TabItemControl": "TabItem",
    "MenuItemControl": "MenuItem",
    "CheckBoxControl": "CheckBox",
    "ComboBoxControl": "ComboBox",
    "RadioButtonControl": "RadioButton",
    "HyperlinkControl": "Hyperlink",
    "ListItemControl": "ListItem",
    "SplitButtonControl": "SplitButton",
    "TreeItemControl": "TreeItem",
    "DataItemControl": "DataItem",
    "ScrollBarControl": "ScrollBar",
}

_VALUE_PROBE_TYPES = frozenset({"Edit", "Slider", "ComboBox", "CheckBox", "RadioButton", "ScrollBar"})

_ROLE_STOPWORDS: dict[str, set[str]] = {
    "button": {"Button", "SplitButton"},
    "btn": {"Button", "SplitButton"},
    "link": {"Hyperlink"},
    "hyperlink": {"Hyperlink"},
    "tab": {"TabItem"},
    "menu": {"MenuItem"},
    "menuitem": {"MenuItem"},
    "checkbox": {"CheckBox"},
    "check": {"CheckBox"},
    "toggle": {"CheckBox", "Button"},
    "slider": {"Slider"},
    "dropdown": {"ComboBox"},
    "combobox": {"ComboBox"},
    "select": {"ComboBox"},
    "input": {"Edit", "ComboBox"},
    "field": {"Edit", "ComboBox"},
    "box": {"Edit", "ComboBox"},
    "bar": {"Edit", "ComboBox"},
    "textbox": {"Edit"},
    "edit": {"Edit"},
    "searchbox": {"Edit", "ComboBox"},
    "searchbar": {"Edit", "ComboBox"},
}

_NOISE_WORDS = frozenset({"the", "a", "an", "on", "in", "of", "to", "for", "at", "click", "press", "select"})
_TOKEN_RE = re.compile(r"[a-z0-9]+")

_LOCK = threading.RLock()
_LAST_ELEMENTS: dict[int, "UIElement"] = {}
_LAST_WINDOW_TITLE: str = ""
_LAST_PROC_NAME: str = ""
_LAST_HWND: int = 0
_LAST_TS: float = 0.0
_DPI_READY: bool = False
_WINRT_OCR_ENGINE: Any = None


@dataclass(frozen=True)
class UIElement:
    eid: int
    control_type: str
    name: str
    value: str
    center: tuple[int, int]
    rect: tuple[int, int, int, int]
    is_password: bool = False

    def format_line(self) -> str:
        val_part = f' value="{self.value}"' if self.value else ""
        nm = (self.name or "(unnamed)").replace('"', "'")[:70]
        return f'[{self.eid}] {self.control_type} "{nm}"{val_part} center={self.center}'


def get_foreground_window_meta() -> tuple[str, str, int, tuple[int, int, int, int]]:
    """Return (title, process_name, hwnd, (left, top, right, bottom)). Never raises."""
    global _DPI_READY
    if sys.platform != "win32":
        return "", "", 0, (0, 0, 1920, 1080)
    try:
        import ctypes
        from ctypes import wintypes

        if not _DPI_READY:
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)
            except Exception:
                try:
                    ctypes.windll.user32.SetProcessDPIAware()
                except Exception:
                    pass
            _DPI_READY = True

        user32 = ctypes.windll.user32
        hwnd = int(user32.GetForegroundWindow() or 0)
        title = ""
        proc_name = ""
        rect_tuple = (0, 0, 1920, 1080)
        if hwnd:
            ln = user32.GetWindowTextLengthW(hwnd)
            if ln > 0:
                buf = ctypes.create_unicode_buffer(ln + 1)
                user32.GetWindowTextW(hwnd, buf, ln + 1)
                title = buf.value.strip()
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value:
                try:
                    import psutil
                    proc_name = psutil.Process(int(pid.value)).name()
                except Exception:
                    proc_name = ""
            r = wintypes.RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(r)) and r.right > r.left and r.bottom > r.top:
                rect_tuple = (int(r.left), int(r.top), int(r.right), int(r.bottom))
        return title, proc_name, hwnd, rect_tuple
    except Exception:
        return "", "", 0, (0, 0, 1920, 1080)


def _extract_value_uia(ctrl: Any, ctype: str = "") -> str:
    """Best-effort current value read without stalling."""
    if ctype and ctype not in _VALUE_PROBE_TYPES:
        return ""
    try:
        vp = ctrl.GetValuePattern()
        if vp is not None:
            v = str(vp.Value or "").strip()
            if v:
                return v[:80]
    except Exception:
        pass
    if ctype in ("Slider", "ScrollBar"):
        try:
            rp = ctrl.GetRangeValuePattern()
            if rp is not None:
                return f"{rp.Value:.2f}"
        except Exception:
            pass
    if ctype in ("CheckBox", "RadioButton"):
        try:
            tp = ctrl.GetTogglePattern()
            if tp is not None:
                return "checked" if int(tp.ToggleState) == 1 else "unchecked"
        except Exception:
            pass
    return ""


def _walk_uia_tree(
    hwnd: int,
    filter_text: Optional[str] = None,
    max_elements: int = 60,
    budget_s: float = 0.25,
) -> list[UIElement]:
    """Bounded BFS walk over foreground window controls via uiautomation."""
    if not hwnd or sys.platform != "win32":
        return []
    try:
        import uiautomation as uia
    except ImportError:
        return []

    needle = (filter_text or "").strip().lower()
    deadline = time.monotonic() + max(0.05, float(budget_s))
    found: list[UIElement] = []
    seen: set[tuple[str, str, int, int]] = set()

    with uia.UIAutomationInitializerInThread():
        root = uia.ControlFromHandle(hwnd)
        if root is None:
            return []
        queue: deque[tuple[Any, int]] = deque([(root, 0)])
        visited = 0
        while queue and len(found) < max_elements:
            if time.monotonic() >= deadline or visited > 1200:
                break
            ctrl, depth = queue.popleft()
            visited += 1
            offscreen = False
            try:
                ctype_raw = str(getattr(ctrl, "ControlTypeName", "") or "")
                ctype = _SHORT_TYPE.get(ctype_raw, ctype_raw.removesuffix("Control"))
                offscreen = bool(getattr(ctrl, "IsOffscreen", False)) if depth > 1 else False
                rect = getattr(ctrl, "BoundingRectangle", None)
                if depth > 0 and not offscreen and ctype_raw in _INTERACTIVE_TYPES and rect is not None:
                    w = int(rect.right - rect.left)
                    h = int(rect.bottom - rect.top)
                    if w >= 4 and h >= 4:
                        name = str(getattr(ctrl, "Name", "") or "").strip()
                        is_pw = bool(getattr(ctrl, "IsPassword", False))
                        val = "[PROTECTED]" if is_pw else _extract_value_uia(ctrl, ctype)
                        cx = int((rect.left + rect.right) // 2)
                        cy = int((rect.top + rect.bottom) // 2)
                        dedup_key = (ctype, name.lower()[:40], cx // 4, cy // 4)
                        if dedup_key not in seen and (
                            not needle or needle in name.lower() or needle in ctype.lower() or needle in val.lower()
                        ):
                            seen.add(dedup_key)
                            found.append(UIElement(
                                eid=len(found) + 1,
                                control_type=ctype or "Control",
                                name=name,
                                value=val,
                                center=(cx, cy),
                                rect=(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
                                is_password=is_pw,
                            ))
            except Exception:
                pass

            if depth < 18 and not offscreen:
                try:
                    for ch in ctrl.GetChildren():
                        queue.append((ch, depth + 1))
                except Exception:
                    pass
    return found


def build_grid_fallback(
    win_rect: tuple[int, int, int, int],
    rows: int = 4,
    cols: int = 6,
    start_eid: int = 1,
) -> list[UIElement]:
    """Generate labeled grid center coordinates for custom-rendered surfaces."""
    l, t, r, b = win_rect
    w = max(100, r - l)
    h = max(100, b - t)
    elements: list[UIElement] = []
    eid = start_eid
    for row in range(rows):
        row_lbl = chr(ord("A") + row)
        for col in range(cols):
            cl = int(l + (col / cols) * w)
            cr = int(l + ((col + 1) / cols) * w)
            ct = int(t + (row / rows) * h)
            cb = int(t + ((row + 1) / rows) * h)
            elements.append(UIElement(
                eid=eid,
                control_type="GridCell",
                name=f"Grid {row_lbl}{col + 1}",
                value="",
                center=((cl + cr) // 2, (ct + cb) // 2),
                rect=(cl, ct, cr, cb),
            ))
            eid += 1
    return elements


def _get_winrt_ocr_engine():
    global _WINRT_OCR_ENGINE
    if _WINRT_OCR_ENGINE is not None:
        return _WINRT_OCR_ENGINE
    from winsdk.windows.media.ocr import OcrEngine
    _WINRT_OCR_ENGINE = OcrEngine.try_create_from_user_profile_languages()
    return _WINRT_OCR_ENGINE


def _winrt_ocr_fallback(win_rect: tuple[int, int, int, int], start_eid: int = 1) -> list[UIElement]:
    """Local Windows.Media.Ocr fallback returning clickable line bounding boxes."""
    if sys.platform != "win32":
        return []
    try:
        import asyncio
        import concurrent.futures
        import mss
        from winsdk.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
        from winsdk.windows.security.cryptography import CryptographicBuffer
    except ImportError:
        return []

    l, t, r, b = win_rect
    w, h = int(r - l), int(b - t)
    if w < 16 or h < 16:
        return []

    try:
        engine = _get_winrt_ocr_engine()
        if engine is None:
            return []
        ctor = getattr(mss, "MSS", mss.mss)
        with ctor() as sct:
            shot = sct.grab({"left": int(l), "top": int(t), "width": w, "height": h})
            bgra, sw, sh = shot.bgra, shot.width, shot.height

        async def _recognize():
            ibuf = CryptographicBuffer.create_from_byte_array(bgra)
            bmp = SoftwareBitmap.create_copy_from_buffer(
                ibuf, BitmapPixelFormat.BGRA8, int(sw), int(sh), BitmapAlphaMode.PREMULTIPLIED,
            )
            return await engine.recognize_async(bmp)

        try:
            asyncio.get_running_loop()
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
                res = ex.submit(asyncio.run, _recognize()).result(timeout=2.5)
        except RuntimeError:
            res = asyncio.run(_recognize())

        out: list[UIElement] = []
        for line in (getattr(res, "lines", None) or []):
            txt = str(getattr(line, "text", "") or "").strip()
            words = list(getattr(line, "words", None) or [])
            if not txt or not words:
                continue
            xs0, ys0, xs1, ys1 = [], [], [], []
            for wd in words:
                br = getattr(wd, "bounding_rect", None)
                if br is None:
                    continue
                xs0.append(int(br.x))
                ys0.append(int(br.y))
                xs1.append(int(br.x + br.width))
                ys1.append(int(br.y + br.height))
            if not xs0:
                continue
            rl, rt, rr, rb = l + min(xs0), t + min(ys0), l + max(xs1), t + max(ys1)
            out.append(UIElement(
                eid=start_eid + len(out),
                control_type="OCRText",
                name=txt[:70],
                value="",
                center=((rl + rr) // 2, (rt + rb) // 2),
                rect=(rl, rt, rr, rb),
            ))
            if len(out) >= 45:
                break
        return out
    except Exception:
        return []


def _ocr_fallback(win_rect: tuple[int, int, int, int], start_eid: int = 1) -> list[UIElement]:
    """Local OCR fallback: prefers built-in WinRT OCR, then rapidocr if installed."""
    winrt_els = _winrt_ocr_fallback(win_rect, start_eid=start_eid)
    if winrt_els:
        return winrt_els
    try:
        from rapidocr_onnxruntime import RapidOCR
        from PIL import ImageGrab
        import numpy as np
    except ImportError:
        return []
    try:
        img = ImageGrab.grab(bbox=win_rect, all_screens=True).convert("RGB")
        ocr = RapidOCR()
        result, _ = ocr(np.array(img))
        if not result:
            return []
        l, t, _, _ = win_rect
        out: list[UIElement] = []
        for box, txt, conf in result[:40]:
            if float(conf or 0.0) < 0.5 or not str(txt).strip():
                continue
            xs = [int(pt[0]) + l for pt in box]
            ys = [int(pt[1]) + t for pt in box]
            cx = (min(xs) + max(xs)) // 2
            cy = (min(ys) + max(ys)) // 2
            out.append(UIElement(
                eid=start_eid + len(out),
                control_type="OCRText",
                name=str(txt).strip()[:60],
                value="",
                center=(cx, cy),
                rect=(min(xs), min(ys), max(xs), max(ys)),
            ))
        return out
    except Exception:
        return []


def score_element(query: str, el: UIElement) -> float:
    """Score how well a UIElement matches a natural-language navigation query."""
    q_low = (query or "").strip().lower()
    if not q_low:
        return 0.0
    tokens = [t for t in _TOKEN_RE.findall(q_low) if t not in _NOISE_WORDS]
    if not tokens:
        return 0.0

    preferred_types: set[str] = set()
    content_tokens: list[str] = []
    for tok in tokens:
        if tok in _ROLE_STOPWORDS:
            preferred_types.update(_ROLE_STOPWORDS[tok])
        else:
            content_tokens.append(tok)
    if "search" in content_tokens and "Edit" in preferred_types:
        preferred_types.update({"Edit", "ComboBox"})

    name_low = (el.name or "").lower()
    val_low = (el.value or "").lower()
    ctype = el.control_type or ""
    hay = f"{name_low} {val_low} {ctype.lower()}".strip()
    if not hay:
        return 0.0

    score = 0.0
    role_match = ctype in preferred_types
    if role_match:
        score += 18.0

    if content_tokens:
        clean_q = " ".join(content_tokens)
        if name_low == clean_q or name_low == q_low:
            score += 100.0
        elif clean_q in name_low or q_low in name_low:
            score += 65.0
        elif clean_q in val_low:
            score += 35.0
        matched = 0
        for tok in content_tokens:
            if tok in name_low:
                matched += 1
            elif tok in val_low:
                matched += 0.5
        if matched == 0 and not (role_match and content_tokens == ["search"] and "search" in hay):
            return 0.0
        score += 50.0 * (matched / len(content_tokens))
        if matched == len(content_tokens):
            score += 12.0
    elif role_match:
        score += 20.0
    else:
        return 0.0

    # Slightly prefer smaller interactive targets over huge container labels on ties
    w = max(1, el.rect[2] - el.rect[0])
    h = max(1, el.rect[3] - el.rect[1])
    if w * h < 40_000:
        score += 2.0
    if ctype == "OCRText":
        score -= 4.0
    return score


def find_element(
    query: str,
    *,
    prefer_roles: tuple[str, ...] | None = None,
    refresh: bool = True,
    min_score: float = 24.0,
    max_elements: int = 80,
    budget_s: float = 0.45,
) -> Optional[UIElement]:
    """Resolve a natural-language UI target locally via UIA + OCR fallback scoring."""
    q = (query or "").strip()
    if not q:
        return None
    if refresh or is_cache_stale()[0]:
        res = inspect_foreground_window(max_elements=max_elements, budget_s=budget_s)
        els = list(res.get("elements") or [])
        win_rect = res.get("rect")
    else:
        with _LOCK:
            els = list(_LAST_ELEMENTS.values())
        win_rect = None

    def _pick_best(candidates: list[UIElement]) -> tuple[Optional[UIElement], float]:
        role_set = set(prefer_roles or ())
        best_el: Optional[UIElement] = None
        best_score = 0.0
        for el in candidates:
            sc = score_element(q, el)
            if sc <= 0.0:
                continue
            if role_set and el.control_type in role_set:
                sc += 10.0
            if sc > best_score:
                best_score = sc
                best_el = el
        return best_el, best_score

    best_el, best_score = _pick_best(els)
    if best_el is not None and best_score >= min_score:
        return best_el

    # Chrome/Edge expose ~15 toolbar UIA nodes even when page accessibility is off,
    # so inspect_foreground_window skips OCR; fall back to OCR here when UIA misses.
    if refresh and not any(el.control_type == "OCRText" for el in els):
        if win_rect is None:
            _t, _p, _h, win_rect = get_foreground_window_meta()
        ocr_els = _ocr_fallback(win_rect, start_eid=len(els) + 1)
        if ocr_els:
            ocr_best, ocr_score = _pick_best(ocr_els)
            if ocr_best is not None and ocr_score >= min_score:
                with _LOCK:
                    _LAST_ELEMENTS[ocr_best.eid] = ocr_best
                return ocr_best
    return None


def inspect_foreground_window(
    filter_text: Optional[str] = None,
    max_elements: int = 60,
    budget_s: float = 0.25,
) -> dict[str, Any]:
    """Inspect active window UIA tree (with OCR/grid fallback) and cache element IDs."""
    global _LAST_WINDOW_TITLE, _LAST_PROC_NAME, _LAST_HWND, _LAST_TS

    t0 = time.monotonic()
    title, proc, hwnd, win_rect = get_foreground_window_meta()
    elements = _walk_uia_tree(hwnd, filter_text=filter_text, max_elements=max_elements, budget_s=budget_s)
    source = "uia"

    if len(elements) < 3 and not filter_text:
        ocr_els = _ocr_fallback(win_rect, start_eid=len(elements) + 1)
        if ocr_els:
            elements.extend(ocr_els)
            source = "uia+ocr"
        else:
            elements.extend(build_grid_fallback(win_rect, start_eid=len(elements) + 1))
            source = "uia+grid" if elements else "grid"
    elif not elements and filter_text:
        ocr_els = _ocr_fallback(win_rect, start_eid=1)
        scored = sorted(
            ((score_element(filter_text, el), el) for el in ocr_els),
            key=lambda item: item[0],
            reverse=True,
        )
        matched = [
            UIElement(i + 1, el.control_type, el.name, el.value, el.center, el.rect, el.is_password)
            for i, (sc, el) in enumerate(scored)
            if sc >= 24.0
        ]
        if matched:
            elements = matched
            source = "ocr"

    elements = elements[:max_elements]
    with _LOCK:
        _LAST_ELEMENTS.clear()
        for el in elements:
            _LAST_ELEMENTS[el.eid] = el
        _LAST_WINDOW_TITLE = title
        _LAST_PROC_NAME = proc
        _LAST_HWND = int(hwnd or 0)
        _LAST_TS = time.monotonic()

    elapsed_ms = (time.monotonic() - t0) * 1000.0
    return {
        "window_title": title or "(No Foreground Window)",
        "process": proc or "unknown",
        "hwnd": hwnd,
        "rect": win_rect,
        "source": source,
        "elapsed_ms": round(elapsed_ms, 1),
        "elements": elements,
    }


def is_cache_stale(max_age_s: float = 15.0) -> tuple[bool, str]:
    """Return (stale, reason) if cached element IDs are empty, old, or from another window."""
    with _LOCK:
        if not _LAST_ELEMENTS:
            return True, "cache empty"
        last_hwnd = _LAST_HWND
        last_ts = _LAST_TS
        last_title = _LAST_WINDOW_TITLE
    if last_ts > 0.0 and (time.monotonic() - last_ts) > max(1.0, float(max_age_s)):
        return True, f"cache older than {int(max_age_s)}s"
    if last_hwnd:
        cur_title, _proc, cur_hwnd, _rect = get_foreground_window_meta()
        if cur_hwnd and cur_hwnd != last_hwnd:
            return True, f"foreground window changed ('{last_title}' -> '{cur_title}')"
    return False, ""


def get_element_by_id(eid: int) -> Optional[UIElement]:
    with _LOCK:
        return _LAST_ELEMENTS.get(int(eid))


def format_grounding_report(result: dict[str, Any]) -> str:
    els: list[UIElement] = result.get("elements") or []
    header = (
        f'Foreground Window: "{result.get("window_title")}" '
        f'(process={result.get("process")}, source={result.get("source")}, '
        f'{len(els)} elements in {result.get("elapsed_ms")}ms)'
    )
    if not els:
        return header + "\n(No matching interactive controls found.)"
    return header + "\n" + "\n".join(el.format_line() for el in els)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Jarvis Universal UI Grounding self-test")
    parser.add_argument("--self-test", action="store_true", help="Inspect active window and print controls")
    parser.add_argument("--filter", default=None, help="Optional filter substring")
    args = parser.parse_args(argv)
    if args.self_test:
        res = inspect_foreground_window(filter_text=args.filter)
        print(format_grounding_report(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
