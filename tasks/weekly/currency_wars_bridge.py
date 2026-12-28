r"""Currency Wars local HTTP bridge for agent-driven control.

Endpoints (127.0.0.1 only):
- GET  /health
- GET  /observe[?screenshot=1]
- GET  /wait_event[?timeout=30&poll=1.5&screenshot=0]
- POST /act   JSON body: {"action": "...", ...}

Run (inside Session 4 / game desktop):
    .\.venv\Scripts\python.exe -m tasks.weekly.currency_wars_bridge --port 18765
Stop:
    Ctrl+C (or Stop-Process on the python process)
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18765
SCREENSHOT_PATH = Path("userdata/logs/screenshots/bridge_latest.png")
ALLOWED_KEYS = {"esc", "escape"}
MAX_WAIT_SECONDS = 120.0
MIN_POLL_SECONDS = 0.5
ROLES_RAG_PATH = Path("userdata/cw_rag/roles.json")
SHOP_SLOT_POINTS = [(500, 180), (770, 180), (1030, 180), (1290, 180), (1550, 180)]
_ROLE_INFO_CACHE: dict[str, dict[str, Any]] | None = None


def _load_role_info() -> dict[str, dict[str, Any]]:
    global _ROLE_INFO_CACHE
    if _ROLE_INFO_CACHE is not None:
        return _ROLE_INFO_CACHE
    info: dict[str, dict[str, Any]] = {}
    if ROLES_RAG_PATH.is_file():
        try:
            rows = json.loads(ROLES_RAG_PATH.read_text(encoding="utf-8"))
            if isinstance(rows, list):
                for row in rows:
                    pos = str(row.get("position") or "")
                    pref = "both" if "前" in pos and "后" in pos else ("front" if "前" in pos else ("back" if "后" in pos else ""))
                    entry = {
                        "name": row.get("name", ""),
                        "cost": row.get("cost"),
                        "traits": row.get("traits") or [],
                        "preferred_row": pref,
                    }
                    if entry["name"]:
                        info[entry["name"]] = entry
                    for alias in row.get("aliases") or []:
                        if alias:
                            info[str(alias)] = entry
        except Exception:
            pass
    _ROLE_INFO_CACHE = info
    return info


def _safe_str(value: Any) -> str:
    if value is None:
        return ""
    return str(getattr(value, "value", value))


def _serialize_frame(frame: Any, *, screenshot_path: str | None = None) -> dict[str, Any]:
    if frame is None:
        return {
            "page": "unknown",
            "stage": "",
            "hp": None,
            "gold": None,
            "level": None,
            "capacity": None,
            "ocr_text": [],
            "screenshot_path": screenshot_path,
        }

    texts = []
    raw_texts = getattr(frame, "texts", None)
    if callable(raw_texts):
        try:
            raw_texts = raw_texts()
        except Exception:
            raw_texts = []
    for item in raw_texts or []:
        t = item[0] if isinstance(item, (tuple, list)) and item else getattr(item, "text", str(item))
        if t:
            texts.append(str(t))
        if len(texts) >= 40:
            break

    board: list[dict[str, Any]] = []
    bench: list[dict[str, Any]] = []
    shop_offers: list[dict[str, Any]] = []

    try:
        for slot in (frame.slots() if hasattr(frame, "slots") else ()) or ():
            pt = getattr(slot, "point", None)
            item = {
                "zone": getattr(slot, "zone", ""),
                "index": getattr(slot, "index", None),
                "point": list(pt) if pt is not None else None,
                "occupied": bool(getattr(slot, "occupied", False)),
                "blocked": bool(getattr(slot, "blocked", False)),
            }
            if item["zone"] == "bench":
                bench.append(item)
            else:
                board.append(item)
    except Exception:
        pass

    if not bench:
        try:
            for slot in (frame.bench_slots() if hasattr(frame, "bench_slots") else ()) or ():
                pt = getattr(slot, "point", None)
                bench.append({
                    "zone": "bench",
                    "index": getattr(slot, "index", None),
                    "point": list(pt) if pt is not None else None,
                    "occupied": bool(getattr(slot, "occupied", False)),
                })
        except Exception:
            pass

    role_info = _load_role_info()
    try:
        for i, offer in enumerate((frame.offers() if hasattr(frame, "offers") else ()) or ()):
            pt = getattr(offer, "point", None)
            name = getattr(offer, "name", "") or ""
            ri = role_info.get(name) or {}
            shop_offers.append({
                "index": i,
                "name": name,
                "cost": getattr(offer, "price", None) if getattr(offer, "price", None) is not None else ri.get("cost"),
                "traits": ri.get("traits", []),
                "preferred_row": ri.get("preferred_row", ""),
                "point": list(pt) if pt is not None else (list(SHOP_SLOT_POINTS[i]) if i < len(SHOP_SLOT_POINTS) else None),
                "sold": bool(getattr(offer, "sold", False)),
                "is_trial": bool(getattr(offer, "trial", False)),
                "recommended": bool(getattr(offer, "recommended", False)),
            })
    except Exception:
        pass

    page_str = _safe_str(getattr(frame, "page", "unknown"))
    if not shop_offers and page_str == "商店" and texts and role_info:
        seen: list[str] = []
        for t in texts:
            if t in role_info and role_info[t]["name"] not in seen:
                seen.append(role_info[t]["name"])
                if len(seen) >= 5:
                    break
        for i, name in enumerate(seen):
            ri = role_info.get(name) or {}
            shop_offers.append({
                "index": i,
                "name": name,
                "cost": ri.get("cost"),
                "traits": ri.get("traits", []),
                "preferred_row": ri.get("preferred_row", ""),
                "point": list(SHOP_SLOT_POINTS[i]) if i < len(SHOP_SLOT_POINTS) else None,
                "sold": False,
                "is_trial": False,
                "recommended": False,
            })

    hp = getattr(frame, "squad_health", None)
    if hp is None:
        hp = getattr(frame, "hp", None)
    hp_delta = None
    hp_breakdown: dict[str, int] = {}
    if texts:
        joined = " ".join(texts)
        if hp is None:
            m = re.search(r"小队生命值\s*(\d+)", joined)
            if m:
                hp = int(m.group(1))
        if "挑战结束" in joined or "小队生命值结算说明" in joined:
            md = re.search(r"(-\d+)", joined)
            if md:
                hp_delta = int(md.group(1))
        if "小队生命值结算说明" in joined:
            for label, val in re.findall(r"(基础伤害|未完成进度伤害|长线作战|连败保护|[\u4e00-\u9fa5]{2,10})\s*([+-]\d+)", joined):
                hp_breakdown[label] = int(val)

    warnings: list[str] = []
    if page_str in ("unknown", ""):
        warnings.append("unknown_page")
    if page_str in ("备战席已满", "备战席溢出"):
        warnings.append("bench_full")
    if bench:
        occ = sum(1 for s in bench if s.get("occupied"))
        if occ >= len(bench):
            if "bench_full" not in warnings:
                warnings.append("bench_full")
        elif occ >= max(1, len(bench) - 2):
            warnings.append("bench_nearly_full")

    def _compact_slot(s: dict[str, Any]) -> str:
        pt = s.get("point") or []
        coord = f"{pt[0]},{pt[1]}" if len(pt) >= 2 else ""
        flag = "!" if s.get("blocked") else ("*" if s.get("occupied") else "")
        unit_name = s.get("unit_name") or ""
        if unit_name:
            ri = role_info.get(unit_name) or {}
            star = f"/{s['star']}★" if s.get("star") else ""
            pref = f"/{ri['preferred_row']}" if ri.get("preferred_row") else ""
            return f"{s.get('index')}:{coord}{flag}{unit_name}{star}{pref}"
        return f"{s.get('index')}:{coord}{flag}"

    compact_board = {
        "front": [_compact_slot(s) for s in board if s.get("zone") == "front"],
        "back": [_compact_slot(s) for s in board if s.get("zone") == "back"],
    }
    compact_bench = [_compact_slot(s) for s in bench]

    return {
        "page": page_str,
        "stage": getattr(frame, "stage", "") or "",
        "hp": hp,
        "hp_delta": hp_delta,
        "hp_breakdown": hp_breakdown,
        "gold": getattr(frame, "gold", None),
        "level": getattr(frame, "level", None),
        "capacity": getattr(frame, "capacity", None),
        "board": compact_board,
        "bench": compact_bench,
        "shop_offers": shop_offers,
        "warnings": warnings,
        "ocr_text": texts,
        "screenshot_path": screenshot_path,
    }


def _event_signature(state: dict[str, Any]) -> tuple[Any, ...]:
    return (
        state.get("page"),
        state.get("stage"),
        state.get("hp"),
        state.get("gold"),
        state.get("level"),
        state.get("capacity"),
    )


class CurrencyWarsBridge:
    def __init__(self, *, mock_mode: bool = False) -> None:
        self._lock = threading.Lock()
        self._mock_mode = mock_mode
        self._war: Any = None
        self._last_sig: tuple[Any, ...] | None = None

    def _ensure_war(self) -> Any:
        if self._mock_mode:
            return None
        if self._war is None:
            from tasks.weekly.currency_wars import CurrencyWars

            self._war = CurrencyWars()
        return self._war

    def _capture_screenshot(self, save_as: str | None = None) -> str | None:
        if self._mock_mode:
            return None
        try:
            from module.automation.screenshot import Screenshot

            target = SCREENSHOT_PATH
            if save_as:
                safe_name = Path(save_as).name
                if safe_name and safe_name.endswith(".png"):
                    target = SCREENSHOT_PATH.parent / safe_name
            target.parent.mkdir(parents=True, exist_ok=True)
            img, _, _ = Screenshot.take_screenshot("崩坏：星穹铁道")
            if img is None:
                return None
            img.save(str(target))
            return str(target.resolve())
        except Exception:
            return None

    def observe(self, *, screenshot: bool = False, save_as: str | None = None) -> dict[str, Any]:
        with self._lock:
            return self._observe_unlocked(screenshot=screenshot, save_as=save_as)

    def _observe_unlocked(self, *, screenshot: bool = False, save_as: str | None = None) -> dict[str, Any]:
        shot = self._capture_screenshot(save_as=save_as) if screenshot else None
        if self._mock_mode:
            state = {
                "page": "mock_board",
                "stage": "1-1",
                "hp": 100,
                "gold": 10,
                "level": 3,
                "capacity": 3,
                "ocr_text": ["mock mode"],
                "screenshot_path": shot,
            }
            self._last_sig = _event_signature(state)
            return state

        war = self._ensure_war()
        frame = war._observe() if hasattr(war, "_observe") else getattr(war, "frame", None)
        state = _serialize_frame(frame, screenshot_path=shot)
        self._last_sig = _event_signature(state)
        return state

    def wait_event(
        self,
        *,
        timeout: float = 30.0,
        poll: float = 1.5,
        screenshot: bool = False,
    ) -> dict[str, Any]:
        timeout = max(0.0, min(float(timeout), MAX_WAIT_SECONDS))
        poll = max(MIN_POLL_SECONDS, float(poll))
        deadline = time.monotonic() + timeout
        prev_sig = self._last_sig

        while True:
            state = self.observe(screenshot=screenshot)
            sig = _event_signature(state)
            changed = prev_sig is not None and sig != prev_sig
            if changed or prev_sig is None:
                return {"changed": True, "reason": "state_changed" if changed else "initial", "state": state}
            if time.monotonic() >= deadline:
                return {"changed": False, "reason": "timeout", "state": state}
            time.sleep(min(poll, max(0.1, deadline - time.monotonic())))

    def act(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action") or "").strip()
        if not action:
            return {"ok": False, "action": action, "error": "missing action"}

        with self._lock:
            if self._mock_mode:
                state = self._observe_unlocked(screenshot=bool(payload.get("screenshot")))
                return {"ok": True, "action": action, "mock": True, "state": state}

            try:
                from module.automation import auto

                if action == "wait":
                    secs = max(0.1, min(float(payload.get("seconds", 1.0)), 10.0))
                    time.sleep(secs)
                elif action == "click":
                    war = self._ensure_war()
                    frame = war._observe()
                    x = int(payload["x"])
                    y = int(payload["y"])
                    war._tap(frame, (x, y))
                elif action == "drag":
                    war = self._ensure_war()
                    frame = war._observe()
                    x1 = int(payload["from_x"])
                    y1 = int(payload["from_y"])
                    x2 = int(payload["to_x"])
                    y2 = int(payload["to_y"])
                    war._drag(frame, (x1, y1), (x2, y2), page=frame.page)
                elif action == "key":
                    name = str(payload.get("name") or "").lower()
                    if name not in ALLOWED_KEYS:
                        return {"ok": False, "action": action, "error": f"key not allowed: {name}"}
                    auto.press_key("esc" if name == "escape" else name)
                elif action == "buy_exp":
                    auto.press_key("f")
                elif action == "refresh_shop":
                    auto.press_key("d")
                elif action == "sell_bench":
                    war = self._ensure_war()
                    frame = war._observe()
                    idx = int(payload["index"])
                    bench_slots = list(frame.bench_slots()) if hasattr(frame, "bench_slots") else []
                    slot = next((s for s in bench_slots if getattr(s, "index", None) == idx), None)
                    if slot is None:
                        return {"ok": False, "action": action, "error": f"bench slot {idx} not found"}
                    war._tap(frame, slot.point)
                    time.sleep(0.45)
                    detail = war._observe()
                    war._tap(detail, (1750, 915))
                elif action == "collect_orbs":
                    war = self._ensure_war()
                    frame = war._observe()
                    # Sweep across the right-side crystal orb zone
                    war._drag(frame, (1450, 420), (1680, 320), page=frame.page)
                    time.sleep(0.25)
                    frame = war._observe()
                    war._drag(frame, (1680, 460), (1450, 360), page=frame.page)
                elif action == "read_hp_breakdown":
                    war = self._ensure_war()
                    frame = war._observe()
                    war._tap(frame, (1040, 680))
                    time.sleep(0.45)
                elif action in ("buy_shop", "start_battle"):
                    war = self._ensure_war()
                    frame = war._observe() if hasattr(war, "_observe") else getattr(war, "frame", None)
                    if action == "start_battle":
                        war._tap(frame, (1612, 742))
                    else:
                        return {
                            "ok": False,
                            "action": action,
                            "error": f"{action} requires frame-level coordinate mapping; use click/drag for now",
                            "state": _serialize_frame(frame),
                        }
                else:
                    return {"ok": False, "action": action, "error": f"unknown action: {action}"}

                time.sleep(0.4)
                state = self._observe_unlocked(screenshot=bool(payload.get("screenshot")))
                return {"ok": True, "action": action, "state": state}
            except Exception as exc:
                return {"ok": False, "action": action, "error": str(exc)}


def _make_handler(bridge: CurrencyWarsBridge):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if parsed.path == "/health":
                self._send_json(200, {"ok": True, "running": True})
                return
            if parsed.path == "/observe":
                delay = max(0.0, min(float(qs.get("delay", ["0"])[0]), 15.0))
                if delay > 0:
                    time.sleep(delay)
                shot = qs.get("screenshot", ["0"])[0] in ("1", "true", "yes")
                save_as = qs.get("save_as", [None])[0]
                self._send_json(200, bridge.observe(screenshot=shot, save_as=save_as))
                return
            if parsed.path == "/wait_event":
                timeout = float(qs.get("timeout", ["30"])[0])
                poll = float(qs.get("poll", ["1.5"])[0])
                shot = qs.get("screenshot", ["0"])[0] in ("1", "true", "yes")
                self._send_json(200, bridge.wait_event(timeout=timeout, poll=poll, screenshot=shot))
                return
            self._send_json(404, {"ok": False, "error": f"not found: {parsed.path}"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path != "/act":
                self._send_json(404, {"ok": False, "error": f"not found: {parsed.path}"})
                return
            length = int(self.headers.get("Content-Length") or "0")
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": f"invalid json: {exc}"})
                return
            res = bridge.act(payload if isinstance(payload, dict) else {})
            self._send_json(200 if res.get("ok") else 400, res)

    return Handler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Currency Wars local HTTP bridge")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--mock", action="store_true", help="Run without touching game/OCR (for smoke tests)")
    args = parser.parse_args(argv)

    bridge = CurrencyWarsBridge(mock_mode=args.mock)
    server = ThreadingHTTPServer((args.host, args.port), _make_handler(bridge))
    print(f"Currency Wars bridge listening on http://{args.host}:{args.port} (mock={args.mock})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
