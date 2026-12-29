"""货币战争本地轻量 RAG 检索器（纯标准库，可选叠加）。

读取 Phase 1 离线索引（roles / traits / items / buffs / augments / spotlights），
按当前决策点与可见候选执行确定性检索、三级名称匹配和羁绊进度计算。
索引缺失、损坏或禁用时一律静默降级返回空上下文，不影响现有流程。
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ENABLED_ENV = "M7A_CW_RAG_ENABLED"
DIR_ENV = "M7A_CW_RAG_DIR"
MAX_CHARS_ENV = "M7A_CW_RAG_MAX_CHARS"
TRAILBLAZER_NAME_ENV = "M7A_CW_TRAILBLAZER_NAME"

DEFAULT_MAX_CHARS = 900
MIN_MAX_CHARS = 200
MAX_MAX_CHARS = 2400
MINIMAL_DECISION_MAX_CHARS = 250
FUZZY_THRESHOLD = 0.80
FUZZY_MIN_LEN = 2

INDEX_FILES = (
    "manifest.json",
    "roles.json",
    "traits.json",
    "items.json",
    "buffs.json",
    "augments.json",
    "spotlights.json",
)
OPTIONAL_INDEX_FILES = ("aliases.json", "strategy_notes.json")
DATA_TABLES = ("roles", "traits", "items", "buffs", "augments", "spotlights")
TRAILBLAZER_CANONICAL = "开拓者"
TRAILBLAZER_PLACEHOLDER = "{NICKNAME}"

# 保留 '+' 以区分投资策略的常规与强化版（如“特战资金”与“特战资金+”）。
_PUNCT_RE = re.compile(r"[\s·•・★☆.,，。!！?？:：;；\"'“”‘’()（）\[\]【】{}《》<>—–\-_/\\&|]+")

_LOCK = threading.Lock()
_CACHED_DIR: str | None = None
_CACHED_FP: tuple[tuple[str, int, int], ...] | None = None
_CACHED_INDEX: "_Index | None" = None


@dataclass(frozen=True)
class _Lookup:
    exact: dict[str, list[dict[str, Any]]]
    norm: dict[str, list[dict[str, Any]]]
    alias: dict[str, list[dict[str, Any]]]
    keys: tuple[str, ...]
    key_to_entries: dict[str, list[dict[str, Any]]]


@dataclass(frozen=True)
class _Index:
    version: str
    roles: _Lookup
    traits: _Lookup
    items: _Lookup
    buffs: _Lookup
    augments: _Lookup
    spotlights: _Lookup
    traits_by_name: dict[str, dict[str, Any]]
    emblems_by_trait: dict[str, list[dict[str, Any]]]
    strategy_notes_by_id: dict[str, str]


def reset_cache() -> None:
    """清空进程内索引缓存（测试或热更新索引时调用）。"""
    global _CACHED_DIR, _CACHED_FP, _CACHED_INDEX
    with _LOCK:
        _CACHED_DIR = None
        _CACHED_FP = None
        _CACHED_INDEX = None


def _is_enabled() -> bool:
    raw = os.environ.get(ENABLED_ENV, "1").strip().lower()
    if not raw:
        return True
    return raw not in ("0", "false", "no", "off", "disable", "disabled")


def _parse_max_chars(override: int | None = None) -> int:
    if override is not None:
        try:
            value = int(override)
        except (TypeError, ValueError):
            value = DEFAULT_MAX_CHARS
        return max(MIN_MAX_CHARS, min(MAX_MAX_CHARS, value))
    raw = os.environ.get(MAX_CHARS_ENV, "").strip()
    if not raw:
        return DEFAULT_MAX_CHARS
    try:
        value = int(float(raw))
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_MAX_CHARS
    return max(MIN_MAX_CHARS, min(MAX_MAX_CHARS, value))


def _trailblazer_aliases() -> frozenset[str]:
    raw = os.environ.get(TRAILBLAZER_NAME_ENV, "")
    if not raw:
        return frozenset()
    items = (
        item.strip()
        for item in raw.replace("，", ",").split(",")
        if item.strip()
    )
    return frozenset(items)


def _resolve_index_dir() -> Path:
    explicit = os.environ.get(DIR_ENV, "").strip()
    if explicit:
        return Path(explicit).expanduser()
    try:
        from utils import paths
        candidate = Path(paths.data_dir()) / "cw_rag"
        if candidate.is_dir():
            return candidate
    except Exception:
        pass
    return Path(__file__).resolve().parents[2] / "userdata" / "cw_rag"


def _normalize_name(text: Any) -> str:
    if text is None:
        return ""
    cleaned = _PUNCT_RE.sub("", str(text).strip().lower())
    return cleaned


def _compute_fingerprint(directory: Path) -> tuple[tuple[str, int, int], ...] | None:
    if not directory.is_dir():
        return None
    parts: list[tuple[str, int, int]] = []
    for filename in INDEX_FILES:
        path = directory / filename
        try:
            stat = path.stat()
        except OSError:
            return None
        parts.append((filename, stat.st_mtime_ns, stat.st_size))
    for filename in OPTIONAL_INDEX_FILES:
        path = directory / filename
        try:
            stat = path.stat()
        except OSError:
            continue
        parts.append((filename, stat.st_mtime_ns, stat.st_size))
    return tuple(parts)


def _build_lookup(entries: list[dict[str, Any]], *, is_roles: bool = False) -> _Lookup:
    exact: dict[str, list[dict[str, Any]]] = {}
    norm: dict[str, list[dict[str, Any]]] = {}
    alias: dict[str, list[dict[str, Any]]] = {}
    key_to_entries: dict[str, list[dict[str, Any]]] = {}

    def _add(mapping: dict[str, list[dict[str, Any]]], key: str, item: dict[str, Any]) -> None:
        if key:
            mapping.setdefault(key, []).append(item)

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw_name = str(entry.get("name", "")).strip()
        if not raw_name:
            continue
        _add(exact, raw_name, entry)
        norm_name = _normalize_name(raw_name)
        if norm_name:
            _add(norm, norm_name, entry)
            if len(norm_name) >= FUZZY_MIN_LEN and raw_name != TRAILBLAZER_PLACEHOLDER:
                _add(key_to_entries, norm_name, entry)
        for alias_name in entry.get("aliases") or ():
            alias_str = str(alias_name).strip()
            if not alias_str:
                continue
            alias_norm = _normalize_name(alias_str)
            if alias_norm:
                _add(alias, alias_norm, entry)
                if len(alias_norm) >= FUZZY_MIN_LEN:
                    _add(key_to_entries, alias_norm, entry)
        if is_roles and raw_name == TRAILBLAZER_PLACEHOLDER:
            tb_norm = _normalize_name(TRAILBLAZER_CANONICAL)
            _add(exact, TRAILBLAZER_CANONICAL, entry)
            _add(alias, tb_norm, entry)
            _add(key_to_entries, tb_norm, entry)

    return _Lookup(
        exact=exact,
        norm=norm,
        alias=alias,
        keys=tuple(key_to_entries.keys()),
        key_to_entries=key_to_entries,
    )


def _compute_version(manifest: dict[str, Any], fp: tuple[tuple[str, int, int], ...]) -> str:
    summary = {
        "game_version": manifest.get("game_version", ""),
        "season": manifest.get("season", ""),
        "updated_at": manifest.get("updated_at", ""),
        "counts": manifest.get("counts", {}),
        "fp": fp,
    }
    raw = json.dumps(summary, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    ver = str(manifest.get("game_version") or "").strip()
    season = str(manifest.get("season") or "").strip()
    prefix = "-".join(part for part in (ver, season) if part)
    return f"{prefix}:{digest}" if prefix else digest


def _load_index() -> tuple[_Index | None, str]:
    global _CACHED_DIR, _CACHED_FP, _CACHED_INDEX
    directory = _resolve_index_dir()
    dir_key = str(directory.resolve(strict=False))
    fp = _compute_fingerprint(directory)
    if fp is None:
        return None, "index_missing"
    with _LOCK:
        if _CACHED_INDEX is not None and _CACHED_DIR == dir_key and _CACHED_FP == fp:
            return _CACHED_INDEX, "ok"
    try:
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            return None, "index_corrupt"
        raw_tables: dict[str, list[dict[str, Any]]] = {}
        for table_name in DATA_TABLES:
            loaded = json.loads((directory / f"{table_name}.json").read_text(encoding="utf-8"))
            if not isinstance(loaded, list):
                return None, "index_corrupt"
            raw_tables[table_name] = loaded
    except (OSError, ValueError, TypeError):
        return None, "index_corrupt"

    traits_by_name: dict[str, dict[str, Any]] = {}
    for entry in raw_tables["traits"]:
        if isinstance(entry, dict):
            name = str(entry.get("name", "")).strip()
            if name:
                traits_by_name[name] = entry

    emblems_by_trait: dict[str, list[dict[str, Any]]] = {}
    for entry in raw_tables["items"]:
        if isinstance(entry, dict):
            trait = str(entry.get("grants_trait", "")).strip()
            if trait:
                emblems_by_trait.setdefault(trait, []).append(entry)

    # 可选挂载 aliases.json 到 roles / items 查找表（缺失或损坏时静默跳过）
    roles_lookup = _build_lookup(raw_tables["roles"], is_roles=True)
    items_lookup = _build_lookup(raw_tables["items"])
    aliases_path = directory / "aliases.json"
    if aliases_path.is_file():
        try:
            aliases_data = json.loads(aliases_path.read_text(encoding="utf-8"))
            rows = aliases_data.get("aliases", []) if isinstance(aliases_data, dict) else []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                alias = str(row.get("alias", "")).strip()
                canonical = str(row.get("canonical", "")).strip()
                kind = str(row.get("type", "")).strip().lower()
                if not alias or not canonical or kind not in ("role", "item"):
                    continue
                target_lookup = roles_lookup if kind == "role" else items_lookup
                matched, _ = _match_lookup(canonical, target_lookup, is_role=(kind == "role"))
                if matched is None:
                    continue
                alias_norm = _normalize_name(alias)
                if alias_norm:
                    target_lookup.alias.setdefault(alias_norm, []).append(matched)
                    if len(alias_norm) >= FUZZY_MIN_LEN:
                        target_lookup.key_to_entries.setdefault(alias_norm, []).append(matched)
            roles_lookup = _Lookup(
                exact=roles_lookup.exact,
                norm=roles_lookup.norm,
                alias=roles_lookup.alias,
                keys=tuple(roles_lookup.key_to_entries.keys()),
                key_to_entries=roles_lookup.key_to_entries,
            )
            items_lookup = _Lookup(
                exact=items_lookup.exact,
                norm=items_lookup.norm,
                alias=items_lookup.alias,
                keys=tuple(items_lookup.key_to_entries.keys()),
                key_to_entries=items_lookup.key_to_entries,
            )
        except (OSError, ValueError, TypeError):
            pass

    # 可选加载 strategy_notes.json（缺失或损坏时静默跳过）
    strategy_notes_by_id: dict[str, str] = {}
    notes_path = directory / "strategy_notes.json"
    if notes_path.is_file():
        try:
            notes_data = json.loads(notes_path.read_text(encoding="utf-8"))
            if isinstance(notes_data, dict):
                for section in ("general_rules", "s2_notes"):
                    for note in notes_data.get(section) or ():
                        if isinstance(note, dict):
                            nid = str(note.get("id", "")).strip()
                            rule = str(note.get("rule", "")).strip()
                            if nid and rule:
                                strategy_notes_by_id[nid] = rule
        except (OSError, ValueError, TypeError):
            pass

    index = _Index(
        version=_compute_version(manifest, fp),
        roles=roles_lookup,
        traits=_build_lookup(raw_tables["traits"]),
        items=items_lookup,
        buffs=_build_lookup(raw_tables["buffs"]),
        augments=_build_lookup(raw_tables["augments"]),
        spotlights=_build_lookup(raw_tables["spotlights"]),
        traits_by_name=traits_by_name,
        emblems_by_trait=emblems_by_trait,
        strategy_notes_by_id=strategy_notes_by_id,
    )
    with _LOCK:
        _CACHED_DIR = dir_key
        _CACHED_FP = fp
        _CACHED_INDEX = index
    return index, "ok"


def index_version() -> str:
    """返回当前索引版本摘要，用于 LLM 缓存 key。"""
    if not _is_enabled():
        return "disabled"
    index, _ = _load_index()
    return index.version if index is not None else "unavailable"


def _merge_role_entries(entries: list[dict[str, Any]], display_name: str = "") -> dict[str, Any]:
    if not entries:
        return {}
    first = entries[0]
    if len(entries) == 1:
        merged = dict(first)
        if display_name:
            merged["name"] = display_name
        elif merged.get("name") == TRAILBLAZER_PLACEHOLDER:
            merged["name"] = TRAILBLAZER_CANONICAL
        return merged

    positions = list(dict.fromkeys(str(e.get("position", "")).strip() for e in entries if e.get("position")))
    traits = list(dict.fromkeys(t for e in entries for t in (e.get("traits") or ()) if t))
    rec_spots = list(dict.fromkeys(s for e in entries for s in (e.get("rec_spotlights") or ()) if s))
    rec_items = list(dict.fromkeys(i for e in entries for i in (e.get("rec_items") or ()) if i))
    merged = dict(first)
    merged["name"] = (
        display_name
        if display_name
        else (TRAILBLAZER_CANONICAL if first.get("name") == TRAILBLAZER_PLACEHOLDER else first.get("name", ""))
    )
    merged["position"] = "/".join(positions)
    merged["traits"] = traits
    merged["rec_spotlights"] = rec_spots
    merged["rec_items"] = rec_items
    return merged


def _match_lookup(
    name: str,
    lookup: _Lookup,
    *,
    is_role: bool = False,
    tb_aliases: frozenset[str] = frozenset(),
) -> tuple[dict[str, Any] | None, str]:
    query = str(name or "").strip()
    if not query:
        return None, "miss"

    forced_display = ""
    if is_role and tb_aliases:
        norm_aliases = {_normalize_name(a) for a in tb_aliases if a}
        if query in tb_aliases or _normalize_name(query) in norm_aliases:
            query = TRAILBLAZER_CANONICAL
            forced_display = TRAILBLAZER_CANONICAL

    # 1. 精确匹配
    hits = lookup.exact.get(query)
    if hits:
        entry = _merge_role_entries(hits, forced_display) if is_role else hits[0]
        return entry, ("alias" if forced_display else "exact")

    # 2. 归一化匹配
    norm_q = _normalize_name(query)
    if not norm_q:
        return None, "miss"
    hits = lookup.norm.get(norm_q)
    if hits:
        entry = _merge_role_entries(hits, forced_display) if is_role else hits[0]
        return entry, "normalized"

    # 3a. 别名匹配
    hits = lookup.alias.get(norm_q)
    if hits:
        entry = _merge_role_entries(hits, forced_display) if is_role else hits[0]
        return entry, "alias"

    # 3b. 模糊匹配（SequenceMatcher >= 0.80 且长度 >= 2）
    if len(norm_q) < FUZZY_MIN_LEN:
        return None, "miss"
    best_key = ""
    best_score = 0.0
    best_len_diff = 10**9
    for candidate_key in lookup.keys:
        if len(candidate_key) < FUZZY_MIN_LEN:
            continue
        score = difflib.SequenceMatcher(None, norm_q, candidate_key).ratio()
        if score >= FUZZY_THRESHOLD:
            len_diff = abs(len(candidate_key) - len(norm_q))
            if score > best_score or (score == best_score and len_diff < best_len_diff):
                best_score = score
                best_key = candidate_key
                best_len_diff = len_diff
    if best_key:
        hits = lookup.key_to_entries[best_key]
        entry = _merge_role_entries(hits, forced_display) if is_role else hits[0]
        return entry, "fuzzy"
    return None, "miss"


def _candidate_name(candidate: Any) -> str:
    if isinstance(candidate, dict):
        return str(candidate.get("name", "")).strip()
    if isinstance(candidate, str):
        return candidate.strip()
    return ""


def _extract_field_names(state: dict[str, Any]) -> list[str]:
    raw_field = state.get("field") or ()
    names: list[str] = []
    for entry in raw_field:
        if isinstance(entry, dict):
            name = str(entry.get("name", "")).strip()
        elif isinstance(entry, str):
            name = entry.strip()
        else:
            continue
        if name:
            names.append(name)
    return names


def _resolve_field_roles(
    index: _Index,
    state: dict[str, Any],
    tb_aliases: frozenset[str],
) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    """返回 (canonical_name -> role_entry, trait -> distinct_role_count)。"""
    roles_by_name: dict[str, dict[str, Any]] = {}
    for raw_name in _extract_field_names(state):
        entry, _ = _match_lookup(raw_name, index.roles, is_role=True, tb_aliases=tb_aliases)
        if entry is None:
            continue
        canonical = str(entry.get("name", raw_name)).strip()
        if canonical and canonical not in roles_by_name:
            roles_by_name[canonical] = entry

    trait_counts: dict[str, int] = {}
    for entry in roles_by_name.values():
        for trait in entry.get("traits") or ():
            trait_counts[trait] = trait_counts.get(trait, 0) + 1
    return roles_by_name, trait_counts


def _active_tier(count: int, thresholds: list[int]) -> int | None:
    active: int | None = None
    for t in thresholds:
        if count >= t:
            active = t
        else:
            break
    return active


def _next_threshold(count: int, thresholds: list[int]) -> int | None:
    for t in thresholds:
        if t > count:
            return t
    return None


def _format_trait_progress(name: str, count: int, thresholds: list[int]) -> str:
    nxt = _next_threshold(count, thresholds)
    active = _active_tier(count, thresholds)
    if nxt is not None:
        gap = nxt - count
        if gap == 1:
            return f"{name}:{count}/{nxt}(差1)"
        if active is not None:
            return f"{name}:{count}/{nxt}"
        return f"{name}:{count}/{nxt}(差{gap})"
    if active is not None:
        return f"{name}:{count}(满)"
    return f"{name}:{count}"


def _compute_trait_progress(
    index: _Index,
    trait_counts: dict[str, int],
    *,
    only_gaps: bool = False,
) -> list[str]:
    items: list[tuple[int, int, str]] = []
    for trait_name, count in trait_counts.items():
        if count <= 0:
            continue
        meta = index.traits_by_name.get(trait_name)
        thresholds = sorted(int(t) for t in (meta.get("thresholds") or ()) if isinstance(t, (int, float))) if meta else []
        if not thresholds:
            continue
        active = _active_tier(count, thresholds)
        nxt = _next_threshold(count, thresholds)
        is_gap1 = nxt is not None and (nxt - count) == 1
        if only_gaps:
            if not is_gap1:
                continue
        elif active is None and not is_gap1:
            continue
        priority = 0 if is_gap1 else 1
        items.append((priority, -count, _format_trait_progress(trait_name, count, thresholds)))
    items.sort()
    return [text for _, _, text in items]


def _main_roles_for_recs(
    index: _Index,
    state: dict[str, Any],
    field_roles: dict[str, dict[str, Any]],
    tb_aliases: frozenset[str],
) -> dict[str, dict[str, Any]]:
    """优先使用阵容核心角色；若无核心则在场上角色中检索推荐光环/装备交集。"""
    main: dict[str, dict[str, Any]] = {}
    lineup = state.get("lineup")
    cores = lineup.get("cores") if isinstance(lineup, dict) else ()
    for raw_name in cores or ():
        entry, _ = _match_lookup(str(raw_name), index.roles, is_role=True, tb_aliases=tb_aliases)
        if entry is not None:
            canonical = str(entry.get("name", raw_name)).strip()
            if canonical:
                main[canonical] = entry
    for canonical, entry in field_roles.items():
        main.setdefault(canonical, entry)
    return main


def _short_text(text: Any, limit: int = 96) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)] + "…"


def _serialized_len(data: Any) -> int:
    return len(json.dumps(data, ensure_ascii=False, separators=(",", ":")))


def _trim_to_budget(context: dict[str, Any], max_chars: int) -> dict[str, Any]:
    if not context:
        return {}
    if _serialized_len(context) <= max_chars:
        return context

    working = json.loads(json.dumps(context, ensure_ascii=False))

    # 1. 逐级缩短描述文本
    for text_limit in (80, 52, 32):
        for list_key in ("candidates", "items"):
            entries = working.get(list_key)
            if not isinstance(entries, list):
                continue
            for item in entries:
                if not isinstance(item, dict):
                    continue
                for field in ("effect", "passive"):
                    if isinstance(item.get(field), str) and len(item[field]) > text_limit:
                        item[field] = _short_text(item[field], text_limit)
        if _serialized_len(working) <= max_chars:
            return working

    # 2. 移除次要辅助字段
    for drop_field in ("recipe", "tags", "rec_roles", "passive", "synergy"):
        for list_key in ("candidates", "items"):
            entries = working.get(list_key)
            if not isinstance(entries, list):
                continue
            for item in entries:
                if isinstance(item, dict):
                    item.pop(drop_field, None)
        if _serialized_len(working) <= max_chars:
            return working

    # 3. 缩减羁绊摘要与候选条目数量
    for list_key in ("active_traits", "trait_progress", "trait_gaps"):
        entries = working.get(list_key)
        while isinstance(entries, list) and entries and _serialized_len(working) > max_chars:
            entries.pop()
            if not entries:
                working.pop(list_key, None)
                break
        if _serialized_len(working) <= max_chars:
            return working

    for list_key in ("candidates", "items"):
        entries = working.get(list_key)
        while isinstance(entries, list) and entries and _serialized_len(working) > max_chars:
            entries.pop()
            if not entries:
                working.pop(list_key, None)
                break
        if _serialized_len(working) <= max_chars:
            return working

    return {} if _serialized_len(working) > max_chars else working


def _route_halo(
    index: _Index,
    state: dict[str, Any],
    names: list[str],
    tb_aliases: frozenset[str],
) -> tuple[dict[str, Any], int, int]:
    field_roles, _ = _resolve_field_roles(index, state, tb_aliases)
    main_roles = _main_roles_for_recs(index, state, field_roles, tb_aliases)
    hits = misses = 0
    items: list[dict[str, Any]] = []
    for name in names:
        entry, _ = _match_lookup(name, index.spotlights)
        if entry is None:
            misses += 1
            continue
        hits += 1
        canonical = str(entry.get("name", name))
        spotlight_rec_roles = set(entry.get("rec_roles") or ())
        matched_main = [
            role_name
            for role_name, role in main_roles.items()
            if canonical in (role.get("rec_spotlights") or ()) or role_name in spotlight_rec_roles
        ]
        item: dict[str, Any] = {
            "name": name,
            "effect": _short_text(entry.get("effect", ""), 110),
        }
        if entry.get("enemy_buff"):
            item["enemy_buff"] = entry["enemy_buff"]
        if matched_main:
            item["rec_for"] = matched_main[:4]
        items.append(item)
    return ({"candidates": items} if items else {}), hits, misses


def _route_environment(
    index: _Index,
    names: list[str],
) -> tuple[dict[str, Any], int, int]:
    hits = misses = 0
    items: list[dict[str, Any]] = []
    for name in names:
        entry, _ = _match_lookup(name, index.buffs)
        if entry is None:
            misses += 1
            continue
        hits += 1
        item: dict[str, Any] = {
            "name": name,
            "effect": _short_text(entry.get("effect", ""), 110),
        }
        if entry.get("synergy_traits"):
            item["synergy"] = list(entry["synergy_traits"])
        items.append(item)
    return ({"candidates": items} if items else {}), hits, misses


def _route_investment(
    index: _Index,
    state: dict[str, Any],
    names: list[str],
    tb_aliases: frozenset[str],
) -> tuple[dict[str, Any], int, int]:
    _, trait_counts = _resolve_field_roles(index, state, tb_aliases)
    active_traits = _compute_trait_progress(index, trait_counts, only_gaps=False)
    hits = misses = 0
    items: list[dict[str, Any]] = []
    for name in names:
        entry, _ = _match_lookup(name, index.augments)
        kind = "augment"
        if entry is None:
            # 综合选择/投资环境名可能落在 buffs.json（如“连击概念股”“增发货币”“长线利好”）
            entry, _ = _match_lookup(name, index.buffs)
            kind = "buff"
        if entry is None:
            misses += 1
            continue
        hits += 1
        item: dict[str, Any] = {
            "name": name,
            "kind": kind,
            "effect": _short_text(entry.get("effect", ""), 100),
        }
        if kind == "augment" and entry.get("tier"):
            item["tier"] = entry["tier"]
        if entry.get("synergy_traits"):
            item["synergy"] = list(entry["synergy_traits"])
        items.append(item)
    ctx: dict[str, Any] = {}
    if items:
        ctx["candidates"] = items
    if active_traits:
        ctx["active_traits"] = active_traits[:8]
    return ctx, hits, misses


def _route_roles(
    index: _Index,
    state: dict[str, Any],
    names: list[str],
    tb_aliases: frozenset[str],
) -> tuple[dict[str, Any], int, int]:
    _, trait_counts = _resolve_field_roles(index, state, tb_aliases)
    progress = _compute_trait_progress(index, trait_counts, only_gaps=False)
    hits = misses = 0
    items: list[dict[str, Any]] = []
    for name in names:
        entry, _ = _match_lookup(name, index.roles, is_role=True, tb_aliases=tb_aliases)
        if entry is None:
            misses += 1
            continue
        hits += 1
        item: dict[str, Any] = {
            "name": name,
            "cost": entry.get("cost"),
            "pos": entry.get("position", ""),
            "traits": list(entry.get("traits") or ()),
        }
        passive = _short_text(entry.get("passive_summary", ""), 64)
        if passive:
            item["passive"] = passive
        items.append(item)
    ctx: dict[str, Any] = {}
    if items:
        ctx["candidates"] = items
    if progress:
        ctx["trait_progress"] = progress[:8]
    return ctx, hits, misses


def _route_bench_sell(
    index: _Index,
    state: dict[str, Any],
    names: list[str],
    tb_aliases: frozenset[str],
) -> tuple[dict[str, Any], int, int]:
    field_roles, trait_counts = _resolve_field_roles(index, state, tb_aliases)
    hits = misses = 0
    items: list[dict[str, Any]] = []
    for name in names:
        entry, _ = _match_lookup(name, index.roles, is_role=True, tb_aliases=tb_aliases)
        if entry is None:
            misses += 1
            continue
        hits += 1
        canonical = str(entry.get("name", name))
        traits = list(entry.get("traits") or ())
        on_field = canonical in field_roles
        impacts: list[str] = []
        for trait in traits:
            meta = index.traits_by_name.get(trait)
            thresholds = sorted(int(t) for t in (meta.get("thresholds") or ()) if isinstance(t, (int, float))) if meta else []
            if not thresholds:
                continue
            cur = trait_counts.get(trait, 0)
            if cur <= 0:
                continue
            if on_field:
                after = cur - 1
                if _active_tier(after, thresholds) != _active_tier(cur, thresholds):
                    impacts.append(f"{trait}:{cur}->{after}(掉档)")
            else:
                nxt = _next_threshold(cur, thresholds)
                if nxt is not None and (nxt - cur) == 1:
                    impacts.append(f"{trait}:{cur}/{nxt}(潜在+1)")
        item: dict[str, Any] = {
            "name": name,
            "cost": entry.get("cost"),
            "traits": traits,
            "on_field": on_field,
        }
        if impacts:
            item["trait_impact"] = impacts
        else:
            item["trait_impact"] = "不影响当前羁绊档位"
        items.append(item)
    return ({"candidates": items} if items else {}), hits, misses


def _route_items(
    index: _Index,
    state: dict[str, Any],
    names: list[str],
    tb_aliases: frozenset[str],
) -> tuple[dict[str, Any], int, int]:
    field_roles, _ = _resolve_field_roles(index, state, tb_aliases)
    main_roles = _main_roles_for_recs(index, state, field_roles, tb_aliases)
    hits = misses = 0
    items: list[dict[str, Any]] = []
    for name in names:
        entry, _ = _match_lookup(name, index.items)
        if entry is None:
            misses += 1
            continue
        hits += 1
        canonical = str(entry.get("name", name))
        matched_main = [
            role_name
            for role_name, role in main_roles.items()
            if canonical in (role.get("rec_items") or ())
        ]
        item: dict[str, Any] = {
            "name": name,
            "kind": entry.get("kind", ""),
            "effect": _short_text(entry.get("effect", ""), 100),
        }
        if entry.get("recipe"):
            item["recipe"] = list(entry["recipe"])
        if entry.get("grants_trait"):
            item["grants_trait"] = entry["grants_trait"]
        if matched_main:
            item["rec_for"] = matched_main[:4]
        items.append(item)
    return ({"candidates": items} if items else {}), hits, misses


def _route_emblem(
    index: _Index,
    state: dict[str, Any],
    names: list[str],
    tb_aliases: frozenset[str],
) -> tuple[dict[str, Any], int, int]:
    _, trait_counts = _resolve_field_roles(index, state, tb_aliases)
    hits = misses = 0
    items: list[dict[str, Any]] = []
    for name in names:
        entry, _ = _match_lookup(name, index.items)
        grants_trait = str(entry.get("grants_trait", "")).strip() if entry is not None else ""
        if not grants_trait:
            # 容错：候选项可能直接传入“连击”或“连击星徽”
            base = name[:-2] if name.endswith("星徽") else name
            trait_entry, _ = _match_lookup(base, index.traits)
            if trait_entry is not None:
                grants_trait = str(trait_entry.get("name", "")).strip()
        if not grants_trait:
            misses += 1
            continue
        hits += 1
        count = trait_counts.get(grants_trait, 0)
        trait_meta = index.traits_by_name.get(grants_trait)
        thresholds = (
            sorted(int(t) for t in (trait_meta.get("thresholds") or ()) if isinstance(t, (int, float)))
            if trait_meta
            else []
        )
        progress = _format_trait_progress(grants_trait, count, thresholds) if thresholds else f"{grants_trait}:{count}"
        items.append({
            "name": name,
            "grants_trait": grants_trait,
            "count": count,
            "next_threshold": _next_threshold(count, thresholds) if thresholds else None,
            "progress": progress,
        })
    return ({"candidates": items} if items else {}), hits, misses


def _route_minimal(
    index: _Index,
    state: dict[str, Any],
    tb_aliases: frozenset[str],
) -> tuple[dict[str, Any], int, int]:
    _, trait_counts = _resolve_field_roles(index, state, tb_aliases)
    gaps = _compute_trait_progress(index, trait_counts, only_gaps=True)
    if not gaps:
        return {}, 0, 0
    return {"trait_gaps": gaps[:6]}, len(gaps[:6]), 0


def retrieve(
    decision: str,
    state: dict[str, Any] | None,
    candidates: list[dict[str, Any]] | list[str] | None,
    *,
    goal: Any = None,
    max_chars: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """按决策点与当前候选检索轻量本地知识上下文。

    返回 `(rag_context, stats)`，绝不抛出异常。
    """
    del goal  # 预留接口，后续可按会话目标加权排序
    started = time.perf_counter()

    def _finish(ctx: dict[str, Any], *, enabled: bool, hits: int, misses: int,
                reason: str = "") -> tuple[dict[str, Any], dict[str, Any]]:
        chars = _serialized_len(ctx) if ctx else 0
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
        stats: dict[str, Any] = {
            "enabled": enabled,
            "hits": hits,
            "misses": misses,
            "chars": chars,
            "elapsed_ms": elapsed_ms,
        }
        if reason:
            stats["reason"] = reason
        return ctx, stats

    try:
        if not _is_enabled():
            return _finish({}, enabled=False, hits=0, misses=0, reason="disabled")

        index, status = _load_index()
        if index is None:
            return _finish({}, enabled=False, hits=0, misses=0, reason=status)

        dec = str(decision or "").strip().lower()
        safe_state = state if isinstance(state, dict) else {}
        names = [n for n in (_candidate_name(c) for c in (candidates or ())) if n]
        tb_aliases = _trailblazer_aliases()
        cap = _parse_max_chars(max_chars)

        if dec in ("halo", "halo_refresh"):
            ctx, hits, misses = _route_halo(index, safe_state, names, tb_aliases)
        elif dec == "environment":
            ctx, hits, misses = _route_environment(index, names)
        elif dec in ("investment", "choice"):
            ctx, hits, misses = _route_investment(index, safe_state, names, tb_aliases)
        elif dec in ("shop", "recruit", "protagonist"):
            ctx, hits, misses = _route_roles(index, safe_state, names, tb_aliases)
        elif dec == "bench_sell":
            ctx, hits, misses = _route_bench_sell(index, safe_state, names, tb_aliases)
        elif dec in ("supply", "reward_equip"):
            ctx, hits, misses = _route_items(index, safe_state, names, tb_aliases)
        elif dec == "emblem":
            ctx, hits, misses = _route_emblem(index, safe_state, names, tb_aliases)
        elif dec in ("shop_refresh", "buy_exp"):
            cap = min(cap, MINIMAL_DECISION_MAX_CHARS)
            ctx, hits, misses = _route_minimal(index, safe_state, tb_aliases)
        else:
            ctx, hits, misses = {}, 0, 0

        if ctx:
            ctx = _trim_to_budget(ctx, cap)
        if index.strategy_notes_by_id and (ctx or dec in ("shop_refresh", "buy_exp")):
            if dec in ("halo", "halo_refresh"):
                tip_ids = ("spotlight_match_check",)
            elif dec in ("shop", "shop_refresh", "buy_exp"):
                tip_ids = ("hp_over_interest", "no_blind_reroll_1_1") if safe_state.get("stage") == "1-1" else ("hp_over_interest", "s2_tempo")
            elif dec == "bench_sell":
                tip_ids = ("bench_headroom",)
            elif dec in ("supply", "reward_equip"):
                tip_ids = ("slam_items_early",)
            elif dec == "recruit":
                tip_ids = ("s2_immediate_deploy",)
            else:
                tip_ids = ()
            tips = [index.strategy_notes_by_id[tid] for tid in tip_ids if tid in index.strategy_notes_by_id]
            if tips:
                candidate_ctx = dict(ctx)
                candidate_ctx["strategy_tips"] = tips
                if _serialized_len(candidate_ctx) <= cap:
                    ctx = candidate_ctx
                else:
                    candidate_ctx["strategy_tips"] = tips[:1]
                    if _serialized_len(candidate_ctx) <= cap:
                        ctx = candidate_ctx
        return _finish(ctx, enabled=True, hits=hits, misses=misses)
    except Exception:
        return _finish({}, enabled=False, hits=0, misses=0, reason="error")
