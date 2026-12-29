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


def _serialize_frame(
    frame: Any,
    *,
    screenshot_path: str | None = None,
    war: Any = None,
    board_obj: Any = None,
) -> dict[str, Any]:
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
    ocr_items = []
    raw_texts = getattr(frame, "texts", None)
    if callable(raw_texts):
        try:
            raw_texts = raw_texts()
        except Exception:
            raw_texts = []
    for item in raw_texts or []:
        t = ""
        coord = ""
        if isinstance(item, (tuple, list)) and item:
            t = str(item[0] or "")
            if len(item) >= 2 and isinstance(item[1], (tuple, list)) and len(item[1]) >= 2:
                try:
                    coord = f"@{int(item[1][0])},{int(item[1][1])}"
                except Exception:
                    coord = ""
        else:
            t = str(getattr(item, "text", item) or "")
            box = getattr(item, "box", None) or getattr(item, "rect", None) or getattr(item, "point", None)
            if isinstance(box, (tuple, list)) and len(box) >= 2:
                try:
                    if len(box) == 4 and all(isinstance(v, (int, float)) for v in box):
                        cx = int(box[0] + box[2] / 2) if box[2] < 800 else int((box[0] + box[2]) / 2)
                        cy = int(box[1] + box[3] / 2) if box[3] < 800 else int((box[1] + box[3]) / 2)
                        coord = f"@{cx},{cy}"
                    elif all(isinstance(v, (int, float)) for v in box[:2]):
                        coord = f"@{int(box[0])},{int(box[1])}"
                except Exception:
                    coord = ""
        if t:
            texts.append(t)
            ocr_items.append(f"{t}{coord}")
        if len(texts) >= 120:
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
    unit_by_key: dict[tuple[str, int], dict[str, Any]] = {}
    if board_obj is not None:
        for bslot in getattr(board_obj, "slots", ()) or ():
            unit = getattr(bslot, "unit", None)
            if unit is not None and getattr(bslot, "index", None) is not None:
                unit_by_key[(getattr(bslot, "zone", ""), int(bslot.index))] = {
                    "unit_name": getattr(unit, "name", "") or "",
                    "star": getattr(unit, "stars", None),
                    "equipment": getattr(unit, "equipment", None),
                    "has_halo": bool(getattr(unit, "has_halo", False)),
                }
    elif war is not None and page_str in ("备战", "备战席已满", "备战席溢出"):
        last_board = getattr(war, "last_board", None)
        last_stage = getattr(last_board, "stage", "") if last_board is not None else ""
        cur_stage = getattr(frame, "stage", "") or ""
        if last_board is not None and last_stage and cur_stage and last_stage == cur_stage:
            for bslot in getattr(last_board, "slots", ()) or ():
                unit = getattr(bslot, "unit", None)
                if unit is not None and getattr(bslot, "index", None) is not None:
                    unit_by_key[(getattr(bslot, "zone", ""), int(bslot.index))] = {
                        "unit_name": getattr(unit, "name", "") or "",
                        "star": getattr(unit, "stars", None),
                        "equipment": getattr(unit, "equipment", None),
                        "has_halo": bool(getattr(unit, "has_halo", False)),
                    }
        raw_slots = []
        try:
            raw_slots = list(frame.slots() if hasattr(frame, "slots") else ()) or list(
                frame.bench_slots() if hasattr(frame, "bench_slots") else ()
            )
        except Exception:
            raw_slots = []
        for slot in raw_slots:
            if not getattr(slot, "occupied", False) or getattr(slot, "index", None) is None:
                continue
            key = (getattr(slot, "zone", ""), int(slot.index))
            try:
                cached = war._cached_identity(frame, slot) if hasattr(war, "_cached_identity") else None
                if cached is not None and len(cached) >= 2 and cached[1]:
                    entry = unit_by_key.setdefault(key, {})
                    entry["unit_name"] = str(cached[1])
            except Exception:
                pass
            if key in unit_by_key and unit_by_key[key].get("star") is None:
                try:
                    star = war._card_stars(frame, slot) if hasattr(war, "_card_stars") else None
                    if star is not None:
                        unit_by_key[key]["star"] = star
                except Exception:
                    pass

    for item in (*board, *bench):
        idx = item.get("index")
        if idx is not None:
            meta = unit_by_key.get((item.get("zone", ""), int(idx)))
            if meta:
                item.update(meta)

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

    orbs: list[str] = []
    if page_str in ("备战", "备战席已满", "备战席溢出"):
        try:
            raw_orbs = list(frame.reward_orbs() if hasattr(frame, "reward_orbs") else ())
            if not raw_orbs and hasattr(frame, "opening_orbs"):
                raw_orbs = list(frame.opening_orbs() or ())
            for orb in raw_orbs:
                pt = getattr(orb, "point", orb)
                if isinstance(pt, (tuple, list)) and len(pt) >= 2:
                    orbs.append(f"{int(pt[0])},{int(pt[1])}")
        except Exception:
            pass

    warnings: list[str] = []
    if page_str in ("unknown", ""):
        warnings.append("unknown_page")
    if orbs:
        warnings.append("orbs_available")
    if page_str in ("备战席已满", "备战席溢出"):
        warnings.append("bench_full")
    if "orbs_available" in warnings and "bench_full" not in warnings:
        warnings.append("collect_orbs_now")
    stage_str = getattr(frame, "stage", "") or ""
    gold_val = getattr(frame, "gold", None)
    if stage_str in ("3-6", "3-7") and isinstance(gold_val, (int, float)) and gold_val >= 10:
        warnings.append("all_in_endgame")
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
        "orbs": orbs,
        "warnings": warnings,
        "ocr_items": ocr_items,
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


def _build_suggestions(board: Any, orbs: list[str] | tuple[str, ...] = ()) -> dict[str, Any]:
    if board is None or getattr(board, "lineup", None) is None:
        return {"available": False, "reason": "board_not_scanned"}
    from tasks.weekly import currency_wars_strategy as cw_strategy

    sales_out: list[dict[str, Any]] = []
    if getattr(board, "a820", False):
        for slot, reason in cw_strategy.a820_preparation_sales(board)[:8]:
            sales_out.append({
                "index": slot.index,
                "name": slot.unit.name if slot.unit else "",
                "reason": reason,
            })
    else:
        for slot in cw_strategy.off_roster_bench(board)[:8]:
            sales_out.append({
                "index": slot.index,
                "name": slot.unit.name if slot.unit else "",
                "reason": "off_roster",
            })

    moves_out: list[dict[str, Any]] = []
    for src, dst in cw_strategy.deployment(board)[:8]:
        moves_out.append({
            "from": f"{src.zone}:{src.index}",
            "unit": src.unit.name if src.unit else "",
            "to": f"{dst.zone}:{dst.index}",
        })

    is_a820 = bool(getattr(board, "a820", False))
    return {
        "available": True,
        "stage": getattr(board, "stage", "") or "",
        "a820": is_a820,
        "orbs_count": len(orbs),
        "sales": sales_out,
        "moves": moves_out,
        "should_buy_exp": bool(cw_strategy.should_buy_exp(board, 4)),
        "interest_reserve": int(cw_strategy.a820_interest_reserve(board)) if is_a820 else 0,
        "under_pressure": bool(cw_strategy.a820_under_pressure(board)) if is_a820 else False,
    }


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

    def _ensure_strategy(self, war: Any, strategy_name: str | None = None) -> str:
        if getattr(war, "lineup", None) is not None and not strategy_name:
            return str(getattr(war, "active_strategy", "") or "configured")
        from tasks.weekly import currency_wars_strategy as cw_strategy

        if strategy_name and strategy_name in cw_strategy.LINEUPS:
            war.lineup = cw_strategy.LINEUPS[strategy_name]
            war.default_strategy = False
            return strategy_name
        if hasattr(war, "_set_strategy_for_mode"):
            try:
                war._set_strategy_for_mode("normal")
            except Exception:
                pass
        if getattr(war, "lineup", None) is None:
            war.lineup = cw_strategy.LINEUPS[cw_strategy.A820_ANAXA]
            war.default_strategy = False
            return cw_strategy.A820_ANAXA
        return str(getattr(war, "active_strategy", "") or cw_strategy.A820_ANAXA)

    def suggest(self, *, scan: bool = False, strategy_name: str | None = None) -> dict[str, Any]:
        with self._lock:
            if self._mock_mode:
                return {"ok": True, "mock": True, "suggestions": {"available": False, "reason": "mock"}}
            war = self._ensure_war()
            self._ensure_strategy(war, strategy_name)
            frame = war._observe() if hasattr(war, "_observe") else getattr(war, "frame", None)
            board_obj = None
            page_str = _safe_str(getattr(frame, "page", "")) if frame is not None else ""
            if scan and frame is not None and page_str in ("备战", "备战席已满", "备战席溢出") and hasattr(war, "_read_board"):
                try:
                    frame, board_obj = war._read_board(frame)
                except Exception:
                    board_obj = None
            elif frame is not None:
                last_board = getattr(war, "last_board", None)
                if last_board is not None and getattr(last_board, "stage", "") == (getattr(frame, "stage", "") or ""):
                    board_obj = last_board
            state = _serialize_frame(frame, war=war, board_obj=board_obj)
            return {
                "ok": True,
                "suggestions": _build_suggestions(board_obj, state.get("orbs") or ()),
                "state": state,
            }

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

    def observe(
        self,
        *,
        screenshot: bool = False,
        save_as: str | None = None,
        scan: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            return self._observe_unlocked(screenshot=screenshot, save_as=save_as, scan=scan)

    def _observe_unlocked(
        self,
        *,
        screenshot: bool = False,
        save_as: str | None = None,
        scan: bool = False,
    ) -> dict[str, Any]:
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
        board_obj = None
        if scan and frame is not None and _safe_str(getattr(frame, "page", "")) in ("备战", "备战席已满", "备战席溢出"):
            if hasattr(war, "_read_board"):
                try:
                    frame, board_obj = war._read_board(frame)
                except Exception:
                    board_obj = None
        state = _serialize_frame(frame, screenshot_path=shot, war=war, board_obj=board_obj)
        # Auto-capture spotlight UI once when detected so we can verify against spotlights.json
        if not shot and (
            state.get("page") == "主角光环"
            or any("选择一个角色获得主角光环" in t for t in state.get("ocr_text") or [])
        ):
            stage_tag = (state.get("stage") or "unknown").replace("/", "-")
            auto_name = f"spotlight_{stage_tag}_{int(time.time())}.png"
            state["screenshot_path"] = self._capture_screenshot(save_as=auto_name)
            state.setdefault("warnings", []).append("spotlight_auto_captured")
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
                    raw_orbs = list(frame.reward_orbs() if hasattr(frame, "reward_orbs") else ())
                    if not raw_orbs and hasattr(frame, "opening_orbs"):
                        raw_orbs = list(frame.opening_orbs() or ())
                    if raw_orbs:
                        for orb in raw_orbs[:6]:
                            pt = getattr(orb, "point", orb)
                            if isinstance(pt, (tuple, list)) and len(pt) >= 2:
                                x, y = int(pt[0]), int(pt[1])
                                war._drag(frame, (max(0, x - 35), y), (x + 35, y), page=frame.page)
                                time.sleep(0.18)
                                frame = war._observe()
                    else:
                        # Fallback sweep across the right-side crystal orb zone
                        war._drag(frame, (1450, 420), (1680, 320), page=frame.page)
                        time.sleep(0.25)
                        frame = war._observe()
                        war._drag(frame, (1680, 460), (1450, 360), page=frame.page)
                elif action == "read_hp_breakdown":
                    war = self._ensure_war()
                    frame = war._observe()
                    war._tap(frame, (1040, 680))
                    time.sleep(0.45)
                elif action == "scan_board":
                    state = self._observe_unlocked(screenshot=bool(payload.get("screenshot")), scan=True)
                    return {"ok": True, "action": action, "state": state}
                elif action == "auto_prep":
                    war = self._ensure_war()
                    self._ensure_strategy(war, payload.get("strategy"))
                    frame = war._observe() if hasattr(war, "_observe") else getattr(war, "frame", None)
                    page_str = _safe_str(getattr(frame, "page", "")) if frame is not None else ""
                    if page_str not in ("备战", "备战席已满", "备战席溢出"):
                        state = _serialize_frame(frame, war=war)
                        return {
                            "ok": False,
                            "action": action,
                            "error": f"not on prep page: {page_str}",
                            "state": state,
                        }
                    steps: list[str] = []
                    do_orbs = bool(payload.get("collect_orbs", True))
                    do_sell = bool(payload.get("sell", True))
                    max_sales = max(0, min(8, int(payload.get("max_sales", 4))))
                    do_deploy = bool(payload.get("deploy", True))
                    max_moves = max(0, min(10, int(payload.get("max_moves", 6))))
                    do_equip = bool(payload.get("equip", True))

                    # 1. 收晶矿
                    if do_orbs:
                        try:
                            raw_orbs = list(frame.reward_orbs() if hasattr(frame, "reward_orbs") else ())
                            if not raw_orbs and hasattr(frame, "opening_orbs"):
                                raw_orbs = list(frame.opening_orbs() or ())
                            for orb in raw_orbs[:6]:
                                pt = getattr(orb, "point", orb)
                                if isinstance(pt, (tuple, list)) and len(pt) >= 2:
                                    x, y = int(pt[0]), int(pt[1])
                                    war._drag(frame, (max(0, x - 35), y), (x + 35, y), page=frame.page)
                                    time.sleep(0.18)
                                    frame = war._observe()
                            if raw_orbs:
                                steps.append(f"collect_orbs:{min(len(raw_orbs), 6)}")
                        except Exception as exc:
                            steps.append(f"orbs_error:{type(exc).__name__}")

                    # 2. 扫盘（单步容错，失败不中断）
                    board = None
                    if hasattr(war, "_read_board"):
                        try:
                            frame, board = war._read_board(frame)
                        except Exception as exc:
                            steps.append(f"scan_board_error:{type(exc).__name__}")
                            board = getattr(war, "last_board", None)
                            if board is not None and getattr(board, "stage", None) != getattr(frame, "stage", None):
                                board = None
                    if board is None:
                        steps.append("scan_board:none")
                        state = _serialize_frame(frame, war=war)
                        return {"ok": True, "action": action, "steps": steps, "suggestions": {"available": False, "reason": "board_not_scanned"}, "state": state}

                    from tasks.weekly import currency_wars_strategy as cw_strategy

                    # 3. 卖确定性废牌
                    if do_sell and max_sales > 0:
                        for _ in range(max_sales):
                            if getattr(board, "a820", False):
                                sale_items = cw_strategy.a820_preparation_sales(board)
                                slot = sale_items[0][0] if sale_items else None
                            else:
                                sale_slots = cw_strategy.off_roster_bench(board)
                                slot = sale_slots[0] if sale_slots else None
                            if slot is None:
                                break
                            name = slot.unit.name if slot.unit else ""
                            try:
                                if hasattr(war, "_sell_reserve"):
                                    frame = war._sell_reserve(frame, slot, identified=True)
                                else:
                                    war._tap(frame, slot.point)
                                    time.sleep(0.35)
                                    detail = war._observe()
                                    war._tap(detail, (1750, 915))
                                    time.sleep(0.35)
                                    frame = war._observe()
                                steps.append(f"sell:{name}@{slot.index}")
                                if hasattr(war, "_read_board"):
                                    frame, board = war._read_board(frame)
                                    if board is None:
                                        break
                            except Exception as exc:
                                steps.append(f"sell_error:{type(exc).__name__}")
                                break

                    # 4. 部署与错排纠正
                    if do_deploy and max_moves > 0 and board is not None:
                        for _ in range(max_moves):
                            moves = cw_strategy.deployment(board)
                            if not moves:
                                break
                            src, dst = moves[0]
                            src_name = src.unit.name if src.unit else ""
                            before_sig = tuple((s.zone, s.index, s.occupied, s.unit.name if s.unit else "") for s in board.slots)
                            try:
                                if hasattr(war, "_move"):
                                    res_move = war._move(frame, board, src, dst)
                                    if res_move is not None:
                                        frame = res_move
                                else:
                                    war._drag(frame, src.point, dst.point, page=frame.page)
                                    time.sleep(0.35)
                                    frame = war._observe()
                                steps.append(f"move:{src_name}:{src.zone}:{src.index}->{dst.zone}:{dst.index}")
                                if hasattr(war, "_read_board"):
                                    frame, new_board = war._read_board(frame)
                                    if new_board is None:
                                        break
                                    board = new_board
                                    after_sig = tuple((s.zone, s.index, s.occupied, s.unit.name if s.unit else "") for s in board.slots)
                                    if after_sig == before_sig:
                                        break
                            except Exception as exc:
                                steps.append(f"deploy_error:{type(exc).__name__}")
                                break

                    # 5. 推荐合装/穿装
                    if do_equip and board is not None and hasattr(war, "_equip"):
                        try:
                            frame = war._equip(frame, board)
                            steps.append("equip:done")
                        except Exception as exc:
                            steps.append(f"equip_error:{type(exc).__name__}")

                    shot = self._capture_screenshot() if bool(payload.get("screenshot")) else None
                    state = _serialize_frame(frame, screenshot_path=shot, war=war, board_obj=board)
                    return {
                        "ok": True,
                        "action": action,
                        "steps": steps,
                        "suggestions": _build_suggestions(board, state.get("orbs") or ()),
                        "state": state,
                    }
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
                scan = qs.get("scan", ["0"])[0] in ("1", "true", "yes")
                self._send_json(200, bridge.observe(screenshot=shot, save_as=save_as, scan=scan))
                return
            if parsed.path == "/suggest":
                scan = qs.get("scan", ["0"])[0] in ("1", "true", "yes")
                strat = qs.get("strategy", [None])[0]
                self._send_json(200, bridge.suggest(scan=scan, strategy_name=strat))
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
