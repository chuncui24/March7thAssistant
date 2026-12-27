"""货币战争 LLM 策略叠加层（本地独立分支，可选）。

只负责把当前可见候选与策略语料发给 OpenAI 兼容接口，返回可校验的优先顺序。
这里不操作游戏输入，也不改变原有安全过滤；网络异常、超时、限流或格式错误一律
返回 None，由调用方沿用内置策略。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from module.logger import log
from tasks.weekly import currency_wars_rag as cw_rag
from tasks.weekly import currency_wars_strategy as strategy

ADVICE_FIELDS = (
    "prefer_characters",
    "prefer_choices",
    "prefer_supplies",
    "prefer_halos",
    "prefer_emblems",
    "prefer_equip",
)
FIELD_LIMIT = 8
CANDIDATE_LIMIT = 12
REASON_LIMIT = 160
PLAN_LIMIT = 180
EXPLANATION_LIMIT = 200
GOAL_LIMIT = 500
TRACE_TEXT_LIMIT = 240
TRACE_LIST_LIMIT = 16
HISTORY_LIMIT = 8
TRACE_ENV = "M7A_CW_LLM_TRACE"
TRACE_FILE_ENV = "M7A_CW_LLM_TRACE_FILE"
TRACE_FILE_NAME = "currency_wars_llm_trace.jsonl"
DEFAULT_TIMEOUT = 20.0
MAX_TIMEOUT = 60.0
DEFAULT_MAX_TOKENS = 1600
MAX_TOKENS_LIMIT = 8192
DEFAULT_MIN_INTERVAL = 8.0
DEFAULT_COOLDOWN = 30.0
DEFAULT_CACHE_TTL = 45.0
MAX_GOLD_FLOOR = 50
MAX_LLM_SHOP_REFRESHES_PER_STAGE = 4
MAX_LLM_EXP_BUYS_PER_STAGE = 4
MAX_LLM_HALO_REFRESHES = 10
OUTCOME_LIMIT = 8
ECONOMY_MODES = frozenset({"save", "balanced", "roll", "level"})
PLAN_PHASES = frozenset({"early", "mid", "late", "endgame"})

_LOCK = threading.Lock()
_CACHE: dict[str, tuple[float, "Advice"]] = {}
_LAST_CALL_AT: float | None = None
_COOLDOWN_UNTIL: float = 0.0
_LAST_RAG_STATS: dict[str, Any] = {}
_ENV_CACHE: dict[str, tuple[int, int, tuple[tuple[str, str], ...]]] = {}
_NOW = time.monotonic

SYSTEM_PROMPT = """你是《崩坏：星穹铁道》货币战争模式的辅助决策器。
根据用户给出的当前状态、跨步计划（plan_state）、可见候选列表、可选的实时检索数据（rag_context）和策略语料，给出“叠加在现有策略之上的优先顺序与受限宏观建议”。
你只做建议，不执行操作，不创造候选列表之外的名称，不给出绕过安全规则或硬性上限的选项。
如果提供了 rag_context，其中是按当前候选检索到的官方实时数值与羁绊进度，请在遵守安全规则的前提下优先参考。
只输出一个严格 JSON 对象，不要输出 Markdown 或解释文字。
基础字段为：
{"prefer_characters":[],"prefer_choices":[],"prefer_supplies":[],"prefer_halos":[],"prefer_emblems":[],"prefer_equip":[],"plan":"","explanation":"","reason":""}
可选的受限宏观字段（仅在对应场景需要调整时提供，否则省略或设为 null）：
- shop_refresh: true/false（是否刷新商店）
- buy_exp: true/false（是否购买经验）
- gold_floor: 0~50 的整数（保留金币下限）
- sell_bench: 字符串数组（仅可从 allowed.sell_bench 中按优先出售顺序选择）
- halo_refresh: true/false（是否继续刷新主角光环）
- halo_refresh_limit: 0~10 的整数（本轮光环最多刷新次数，不会超过硬上限）
- economy_mode: "save"|"balanced"|"roll"|"level"
每个偏好字段都是按优先级从高到低的字符串数组，只能从对应的可见候选中选择。
没有偏好时返回空数组。
plan 用一句话说明本步计划或策略调整（不超过80字）；
explanation 用一句话说明具体操作或排序依据（不超过100字）；
reason 用一句话概括主要判断依据（不超过80字）。
如果用户目标与安全规则或可见候选冲突，以安全规则和可见候选为准。"""


_REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high"})


@dataclass(frozen=True)
class Settings:
    enabled: bool = False
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    timeout: float = DEFAULT_TIMEOUT
    min_interval: float = DEFAULT_MIN_INTERVAL
    cooldown: float = DEFAULT_COOLDOWN
    cache_ttl: float = DEFAULT_CACHE_TTL
    temperature: float = 0.1
    max_tokens: int = DEFAULT_MAX_TOKENS
    goal: str = ""
    thinking: str = ""
    reasoning_effort: str = ""


@dataclass(frozen=True)
class Advice:
    prefer_characters: tuple[str, ...] = ()
    prefer_choices: tuple[str, ...] = ()
    prefer_supplies: tuple[str, ...] = ()
    prefer_halos: tuple[str, ...] = ()
    prefer_emblems: tuple[str, ...] = ()
    prefer_equip: tuple[str, ...] = ()
    plan: str = ""
    explanation: str = ""
    reason: str = ""
    shop_refresh: bool | None = None
    buy_exp: bool | None = None
    gold_floor: int | None = None
    sell_bench: tuple[str, ...] = ()
    halo_refresh: bool | None = None
    halo_refresh_limit: int | None = None
    economy_mode: str = ""

    def __bool__(self) -> bool:
        return any(getattr(self, field) for field in ADVICE_FIELDS)

    @property
    def has_macro(self) -> bool:
        return any((
            self.shop_refresh is not None,
            self.buy_exp is not None,
            self.gold_floor is not None,
            bool(self.sell_bench),
            self.halo_refresh is not None,
            self.halo_refresh_limit is not None,
            bool(self.economy_mode),
        ))

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {field: list(getattr(self, field)) for field in ADVICE_FIELDS}
        data["plan"] = self.plan
        data["explanation"] = self.explanation
        data["reason"] = self.reason
        if self.shop_refresh is not None:
            data["shop_refresh"] = self.shop_refresh
        if self.buy_exp is not None:
            data["buy_exp"] = self.buy_exp
        if self.gold_floor is not None:
            data["gold_floor"] = self.gold_floor
        if self.sell_bench:
            data["sell_bench"] = list(self.sell_bench)
        if self.halo_refresh is not None:
            data["halo_refresh"] = self.halo_refresh
        if self.halo_refresh_limit is not None:
            data["halo_refresh_limit"] = self.halo_refresh_limit
        if self.economy_mode:
            data["economy_mode"] = self.economy_mode
        return data


def reset_runtime() -> None:
    """清空缓存与限流状态（测试或开新局时使用）。"""
    global _LAST_CALL_AT, _COOLDOWN_UNTIL, _LAST_RAG_STATS
    with _LOCK:
        _CACHE.clear()
        _LAST_CALL_AT = None
        _COOLDOWN_UNTIL = 0.0
        _LAST_RAG_STATS = {}
    _ENV_CACHE.clear()


def last_rag_stats() -> dict[str, Any]:
    """返回最近一次 advise 调用的 RAG 检索统计副本。"""
    with _LOCK:
        return dict(_LAST_RAG_STATS)


def redact(text: Any, api_key: str = "") -> str:
    result = str(text)
    if api_key:
        result = result.replace(api_key, "***")
    result = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{4,}", r"\1***", result)
    result = re.sub(r"\bsk-[A-Za-z0-9_\-]{4,}", "sk-***", result)
    result = re.sub(r"(?i)((?:api[_-]?key|authorization|access[_-]?token)\s*[:=]\s*)[^\s,;\"']+", r"\1***", result)
    result = re.sub(r"(?i)([?&](?:api_?key|key|token)=)[^&\s]+", r"\1***", result)
    return result


_TAG_KEYWORDS = (
    ("catalog", ("图鉴", "未收录", "收录", "收集", "新卡", "点亮")),
    ("economy", ("利息", "存钱", "攒钱", "经济", "省钱", "金币")),
    ("survival", ("稳", "生存", "保血", "苟", "别死", "血量", "生命值", "容错")),
    ("tempo", ("冲分", "连胜", "速攻", "激进", "进攻", "快节奏", "提速", "上分")),
    ("bond", ("羁绊", "阵营", "链路", "凑齐")),
)
_TAG_LABELS = {
    "catalog": "图鉴收集",
    "economy": "经济运营",
    "survival": "稳健生存",
    "tempo": "提速冲分",
    "bond": "羁绊链路",
}
_TAG_ADJUSTMENTS = {
    "catalog": "遇到未收录图鉴项时优先考虑（仍需通过原有安全过滤）",
    "economy": "注意金币运营与利息阈值，控制刷新和消费节奏",
    "survival": "优先维持小队生命值与阵容容错",
    "tempo": "在阵容允许时偏向即时战力和提速",
    "bond": "优先朝目标羁绊/阵营凑齐方向排序（仍需遵守安全过滤）",
}
_CONSTRAINT_KEYWORDS = (
    ("save_interest", ("利息", "存钱", "攒钱", "存金币", "别乱花", "少花", "省钱", "留钱")),
    ("keep_core", ("别卖", "不卖", "保留", "留住", "别换", "不换")),
    ("avoid_risk", ("别选", "不要选", "避免", "别碰", "别冒险", "保守", "稳一点", "稳妥")),
    ("catalog_first", ("图鉴优先", "优先图鉴", "必拿图鉴", "未收录优先", "优先未收录", "点亮图鉴")),
)
_CONSTRAINT_LABELS = {
    "save_interest": "保留利息/少花钱",
    "keep_core": "保留核心角色",
    "avoid_risk": "规避风险选项",
    "catalog_first": "图鉴优先",
}
_CONSTRAINT_ADJUSTMENTS = {
    "save_interest": "减少非必要的刷新和消费，避免无谓花费",
    "keep_core": "不主动建议出售或替换阵容核心角色",
    "avoid_risk": "避开带负面代价或高风险的候选",
    "catalog_first": "未收录图鉴候选优先于常规评分",
}
_GOAL_CHOICE_NAMES = tuple(sorted({
    *strategy.A820_ENVIRONMENT_SCORES,
    "连击概念股", "增发货币", "能量概念股", "人身意外险", "蓝钻贵族",
    "人才下沉", "青梅牛马", "银·金·彩", "头彩", "长线利好",
}, key=lambda name: (-len(name), name)))


def _known_bond_names() -> tuple[str, ...]:
    names: set[str] = {
        "幻月游戏", "奇兽花园", "仙舟舰队", "开拓银轨", "星核猎手",
        "银河学者", "公司员工", "匹诺康尼", "黑塔空间站", "贝洛伯格",
        "量子共振", "持续伤害", "双龙吟", "黄金裔", "昼之半神", "夜之半神",
    }
    for lineup in strategy.LINEUPS.values():
        dragon = getattr(lineup, "dragon_bond", None)
        if isinstance(dragon, str) and len(dragon) >= 3:
            names.add(dragon)
        for emblem in getattr(lineup, "emblems", ()):
            if isinstance(emblem, str):
                base = emblem[:-2] if emblem.endswith("星徽") else emblem
                if len(base) >= 3:
                    names.add(base)
    return tuple(sorted(names, key=lambda name: (-len(name), name)))


_BOND_NAMES = _known_bond_names()


@dataclass(frozen=True)
class SessionGoal:
    """运行前用户目标的结构化解析，用于偏向候选排序、跨步计划与解释说明。"""
    text: str = ""
    tags: tuple[str, ...] = ()
    prefer_characters: tuple[str, ...] = ()
    prefer_choices: tuple[str, ...] = ()
    prefer_bonds: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()
    adjustments: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        data = {
            "text": self.text,
            "tags": list(self.tags),
            "prefer_characters": list(self.prefer_characters),
            "prefer_choices": list(self.prefer_choices),
            "constraints": list(self.constraints),
            "adjustments": list(self.adjustments),
        }
        if self.prefer_bonds:
            data["prefer_bonds"] = list(self.prefer_bonds)
        return data

    def summary(self) -> str:
        if not self.text:
            return "未设置额外目标，沿用内置策略"
        parts = []
        if self.tags:
            parts.append("标签=" + "/".join(_TAG_LABELS.get(tag, tag) for tag in self.tags))
        if self.prefer_bonds:
            parts.append("偏好羁绊=" + "/".join(self.prefer_bonds))
        if self.prefer_characters:
            parts.append("偏好角色=" + "/".join(self.prefer_characters))
        if self.prefer_choices:
            parts.append("偏好选择=" + "/".join(self.prefer_choices))
        if self.constraints:
            parts.append("约束=" + "/".join(_CONSTRAINT_LABELS.get(item, item) for item in self.constraints))
        if not parts:
            parts.append("自由文本目标")
        return "；".join(parts)


@dataclass
class PlanState:
    """单局跨步计划状态，随决策推进更新，在开新局时重置。"""
    goal: str = ""
    prefer_bonds: tuple[str, ...] = ()
    phase: str = "early"
    economy_mode: str = "balanced"
    gold_floor: int | None = None
    target_halos: tuple[str, ...] = ()
    active_plan: str = ""
    shop_refreshes_used: int = 0
    exp_buys_used: int = 0
    bench_sells_used: int = 0
    halo_refreshes_used: int = 0
    last_stage: str = ""
    recent_outcomes: list[dict[str, Any]] = field(default_factory=list)

    @staticmethod
    def infer_phase(stage: Any, *, mode: Any = None) -> str:
        text = str(stage or "").strip()
        match = re.match(r"^(\d+)-(\d+)", text)
        if not match:
            return "early"
        plane, node = int(match.group(1)), int(match.group(2))
        if plane <= 1:
            return "early"
        if plane == 2:
            return "mid"
        mode_text = str(mode or "").strip().lower()
        if plane == 3:
            if (mode_text == "overclock" and node >= 5) or node >= 6:
                return "endgame"
            return "late"
        return "endgame"

    def reset(self) -> None:
        self.goal = ""
        self.prefer_bonds = ()
        self.phase = "early"
        self.economy_mode = "balanced"
        self.gold_floor = None
        self.target_halos = ()
        self.active_plan = ""
        self.shop_refreshes_used = 0
        self.exp_buys_used = 0
        self.bench_sells_used = 0
        self.halo_refreshes_used = 0
        self.last_stage = ""
        self.recent_outcomes.clear()

    def seed_goal(self, goal: SessionGoal) -> None:
        self.goal = goal.text
        self.prefer_bonds = goal.prefer_bonds
        if "save_interest" in goal.constraints and self.economy_mode == "balanced":
            self.economy_mode = "save"

    def sync_stage(self, stage: Any, *, mode: Any = None) -> None:
        text = str(stage or "").strip()
        if not text:
            return
        self.phase = self.infer_phase(text, mode=mode)
        if text != self.last_stage:
            self.last_stage = text
            self.shop_refreshes_used = 0
            self.exp_buys_used = 0

    def apply_advice(self, advice: Advice, *, stage: Any = None, mode: Any = None) -> None:
        if stage:
            self.sync_stage(stage, mode=mode)
        if advice.plan:
            self.active_plan = advice.plan[:PLAN_LIMIT]
        if advice.economy_mode in ECONOMY_MODES:
            self.economy_mode = advice.economy_mode
        if advice.gold_floor is not None:
            self.gold_floor = max(0, min(MAX_GOLD_FLOOR, int(advice.gold_floor)))
        if advice.prefer_halos:
            self.target_halos = merge_preferences(advice.prefer_halos, self.target_halos)[:FIELD_LIMIT]

    def record_outcome(self, action: str, *, stage: Any = None, mode: Any = None,
                       detail: str = "", ok: bool = True) -> None:
        if stage:
            self.sync_stage(stage, mode=mode)
        entry: dict[str, Any] = {
            "action": _clean_text_field(action, 40),
            "ok": bool(ok),
        }
        if stage:
            entry["stage"] = _clean_text_field(str(stage), 20)
        if detail:
            entry["detail"] = _clean_text_field(detail, 120)
        self.recent_outcomes.append(entry)
        if len(self.recent_outcomes) > OUTCOME_LIMIT:
            del self.recent_outcomes[:-OUTCOME_LIMIT]

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "phase": self.phase,
            "economy_mode": self.economy_mode,
            "counters": {
                "shop_refreshes": self.shop_refreshes_used,
                "exp_buys": self.exp_buys_used,
                "bench_sells": self.bench_sells_used,
                "halo_refreshes": self.halo_refreshes_used,
            },
        }
        if self.goal:
            data["goal"] = self.goal
        if self.prefer_bonds:
            data["prefer_bonds"] = list(self.prefer_bonds)
        if self.gold_floor is not None:
            data["gold_floor"] = self.gold_floor
        if self.target_halos:
            data["target_halos"] = list(self.target_halos)
        if self.active_plan:
            data["active_plan"] = self.active_plan
        if self.last_stage:
            data["stage"] = self.last_stage
        if self.recent_outcomes:
            data["recent_outcomes"] = [dict(item) for item in self.recent_outcomes[-OUTCOME_LIMIT:]]
        return data


def _known_character_names() -> tuple[str, ...]:
    names: set[str] = set()
    for collection in (
        strategy.COSTS, strategy.A820_COSTS, strategy.HEALERS, strategy.SUSTAIN,
        strategy.HIGH_HEALERS, strategy.HIGH_SUSTAIN, strategy.SPECIAL,
        strategy.A820_LATE_RECRUITS, strategy.A820_ENDGAME, strategy.COMBO_SUPPORT,
        strategy.COMBO_MEMBERS, strategy.A820_GARDEN, strategy.A820_GARDEN_COMPANIONS.values(),
        strategy.A820_EARLY_FRONT_DAMAGE, strategy.REAR_SUPPORT, strategy.FRONT_SUPPORT,
        strategy.ANAXA_FRONT, strategy.ANAXA_BACK,
    ):
        names.update(str(name) for name in collection if isinstance(name, str))
    for lineup in strategy.LINEUPS.values():
        names.update(getattr(lineup, "cores", ()))
        names.update(getattr(lineup, "front", ()))
        names.update(getattr(lineup, "back", ()))
        names.update(getattr(lineup, "key_supports", ()))
        names.update(getattr(lineup, "settle_with", ()))
        names.update(name for name, _ in getattr(lineup, "stars", ()))
    return tuple(sorted((name for name in names if len(name) >= 2), key=lambda name: (-len(name), name)))


_CHARACTER_NAMES = _known_character_names()


def _extract_names(text: str, names: tuple[str, ...]) -> tuple[str, ...]:
    remaining = text
    matches: list[tuple[int, str]] = []
    for name in names:
        index = remaining.find(name)
        if index >= 0:
            matches.append((index, name))
            remaining = remaining[:index] + " " * len(name) + remaining[index + len(name):]
    return tuple(name for _, name in sorted(matches))


def normalize_goal(text: Any, *, limit: int = GOAL_LIMIT) -> str:
    """把目标文本归一化为单行并脱敏；空输入返回空字符串。"""
    if text is None:
        return ""
    raw = redact(str(text))
    cleaned = re.sub(r"[\s\x00-\x1f\x7f]+", " ", raw).strip()
    return cleaned[:limit].strip()


def validate_goal_input(text: Any, *, limit: int = GOAL_LIMIT) -> str:
    """校验命令行目标输入；空、含控制字符或超长时抛出 ValueError。"""
    raw = "" if text is None else str(text)
    if any((ord(ch) < 32 and ch not in "\t\n\r") or ord(ch) == 127 for ch in raw):
        raise ValueError("包含不可用控制字符")
    cleaned = re.sub(r"\s+", " ", redact(raw)).strip()
    if not cleaned:
        raise ValueError("不能为空")
    if len(cleaned) > limit:
        raise ValueError(f"不能超过 {limit} 个字符")
    return cleaned


def parse_session_goal(text: Any) -> SessionGoal:
    cleaned = normalize_goal(text)
    if not cleaned:
        return SessionGoal()
    tags_list = [tag for tag, keywords in _TAG_KEYWORDS if any(word in cleaned for word in keywords)]
    constraints = tuple(
        name for name, keywords in _CONSTRAINT_KEYWORDS if any(word in cleaned for word in keywords)
    )
    characters = _extract_names(cleaned, _CHARACTER_NAMES)
    choices = _extract_names(cleaned, _GOAL_CHOICE_NAMES)
    bonds = _extract_names(cleaned, _BOND_NAMES)
    if bonds and "bond" not in tags_list:
        tags_list.append("bond")
    tags = tuple(tags_list)
    adjustments: list[str] = []
    for tag in tags:
        note = _TAG_ADJUSTMENTS[tag]
        if note not in adjustments:
            adjustments.append(note)
    for constraint in constraints:
        note = _CONSTRAINT_ADJUSTMENTS[constraint]
        if note not in adjustments:
            adjustments.append(note)
    if not adjustments:
        adjustments.append("将目标作为自由文本交给 LLM 理解，仅用于候选排序偏好")
    return SessionGoal(
        text=cleaned,
        tags=tags,
        prefer_characters=characters,
        prefer_choices=choices,
        prefer_bonds=bonds,
        constraints=constraints,
        adjustments=tuple(adjustments),
    )


def chat_session_goal(*, input_fn=None, print_fn=None, current_goal: str = "") -> str | None:
    """运行前 CLI 交互输入目标；返回确认后的目标文本，取消返回 None。"""
    input_fn = input if input_fn is None else input_fn
    print_fn = print if print_fn is None else print_fn
    current = normalize_goal(current_goal)

    def emit(text: str = "") -> None:
        print_fn(text)

    emit("=== 货币战争 LLM 叠加层：运行前目标输入 ===")
    if current:
        emit(f"当前目标：{current}")
        emit(f"当前解析：{parse_session_goal(current).summary()}")
    emit("请输入本次运行目标（例如：集图鉴优先补未收录，或 先保利息稳血）；")
    emit("直接回车沿用当前目标，输入 q/exit 取消。")
    try:
        raw = input_fn("目标> ")
    except (EOFError, KeyboardInterrupt):
        emit("未读取到输入，已取消目标输入。")
        return None
    raw = (raw or "").strip()
    if raw.lower() in ("q", "quit", "exit", "取消"):
        emit("已取消目标输入。")
        return None
    if not raw or not normalize_goal(raw):
        if current:
            emit(f"沿用当前目标：{current}")
        else:
            emit("未输入额外目标，将沿用内置策略。")
        return current
    try:
        goal_text = validate_goal_input(raw)
    except ValueError as error:
        emit(f"目标无效：{error}。将沿用当前目标。")
        return current
    goal = parse_session_goal(goal_text)
    emit(f"运行前目标：{goal.text}")
    emit(f"目标解析：{goal.summary()}")
    for line in goal.adjustments:
        emit(f"  · 策略调整：{line}")
    emit("以上调整只影响候选排序和说明，不改变硬性安全规则与宏观策略。")
    try:
        answer = input_fn("确认使用该目标？[Y/n] ")
    except (EOFError, KeyboardInterrupt):
        emit("已取消目标输入。")
        return None
    answer = (answer or "").strip().lower()
    if answer in ("n", "no", "q", "quit", "exit", "取消", "否"):
        emit("已取消目标输入。")
        return None
    return goal_text


def _dotenv_path() -> Path | None:
    configured = os.environ.get("M7A_CW_LLM_ENV_FILE")
    if configured:
        path = Path(configured).expanduser()
        return path if path.is_file() else None
    candidates = (Path.cwd() / ".env", Path(__file__).resolve().parents[2] / ".env")
    seen: set[str] = set()
    for path in candidates:
        key = str(path.resolve(strict=False)).lower()
        if key in seen:
            continue
        seen.add(key)
        if path.is_file():
            return path
    return None


def load_env_file(path: str | Path | None = None, *, use_cache: bool = True) -> dict[str, str]:
    target = Path(path).expanduser() if path is not None else _dotenv_path()
    if target is None or not target.is_file():
        return {}
    stat = target.stat()
    key = str(target.resolve(strict=False)).lower()
    if use_cache:
        cached = _ENV_CACHE.get(key)
        if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
            return dict(cached[2])
    values: dict[str, str] = {}
    try:
        lines = target.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return {}
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            quote = value[0]
            value = value[1:-1]
            if quote == '"':
                value = value.replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"')
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        values[name] = value
    if use_cache:
        _ENV_CACHE[key] = (stat.st_mtime_ns, stat.st_size, tuple(values.items()))
    return values


def _read(name: str, default: str = "") -> str:
    if name in os.environ:
        return os.environ[name]
    return load_env_file().get(name, default)


def _flag(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")


def _number(name: str, default: float, low: float, high: float) -> float:
    raw = _read(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return default
    if value != value or value in (float("inf"), float("-inf")):
        return default
    return max(low, min(high, value))


def _integer(name: str, default: int, low: int, high: int) -> int:
    return int(_number(name, float(default), float(low), float(high)))


def _normalize_thinking(value: str) -> str:
    raw = value.strip().lower()
    if raw in ("0", "false", "no", "off", "disable", "disabled"):
        return "disabled"
    if raw in ("1", "true", "yes", "on", "enable", "enabled"):
        return "enabled"
    return ""


def _normalize_reasoning_effort(value: str) -> str:
    raw = value.strip().lower()
    return raw if raw in _REASONING_EFFORTS else ""


def get_settings() -> Settings:
    return Settings(
        enabled=_flag(_read("M7A_CW_LLM_ENABLED", "0")),
        base_url=_read("M7A_CW_LLM_BASE_URL", "").strip(),
        api_key=_read("M7A_CW_LLM_API_KEY", "").strip(),
        model=_read("M7A_CW_LLM_MODEL", "").strip(),
        timeout=_number("M7A_CW_LLM_TIMEOUT", DEFAULT_TIMEOUT, 2.0, MAX_TIMEOUT),
        min_interval=_number("M7A_CW_LLM_MIN_INTERVAL", DEFAULT_MIN_INTERVAL, 0.0, 300.0),
        cooldown=_number("M7A_CW_LLM_COOLDOWN", DEFAULT_COOLDOWN, 1.0, 600.0),
        cache_ttl=_number("M7A_CW_LLM_CACHE_TTL", DEFAULT_CACHE_TTL, 0.0, 600.0),
        temperature=_number("M7A_CW_LLM_TEMPERATURE", 0.1, 0.0, 2.0),
        max_tokens=_integer("M7A_CW_LLM_MAX_TOKENS", DEFAULT_MAX_TOKENS, 64, MAX_TOKENS_LIMIT),
        goal=_read("M7A_CW_LLM_GOAL", "").strip(),
        thinking=_normalize_thinking(_read("M7A_CW_LLM_THINKING", "")),
        reasoning_effort=_normalize_reasoning_effort(_read("M7A_CW_LLM_REASONING_EFFORT", "")),
    )


def is_enabled(settings: Settings | None = None) -> bool:
    current = settings or get_settings()
    return bool(current.enabled and current.base_url and current.model
                and current.base_url.lower().startswith(("http://", "https://")))


def trace_enabled() -> bool:
    return _flag(_read(TRACE_ENV, "0"))


def trace_path() -> Path | None:
    """返回决策轨迹 JSONL 路径；未启用且未显式指定文件时返回 None。"""
    explicit = _read(TRACE_FILE_ENV, "").strip()
    if explicit:
        return Path(explicit).expanduser()
    if not trace_enabled():
        return None
    try:
        from utils import paths
        return Path(paths.logs_dir()) / TRACE_FILE_NAME
    except Exception:
        return None


def _sanitize_trace_value(value: Any, api_key: str) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return re.sub(r"\s+", " ", redact(value, api_key)).strip()[:TRACE_TEXT_LIMIT]
    if isinstance(value, dict):
        return {
            str(key)[:60]: _sanitize_trace_value(item, api_key)
            for key, item in list(value.items())[:TRACE_LIST_LIMIT]
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        if isinstance(value, (set, frozenset)):
            try:
                value = sorted(value, key=str)
            except Exception:
                value = list(value)
        return [_sanitize_trace_value(item, api_key) for item in list(value)[:TRACE_LIST_LIMIT]]
    return re.sub(r"\s+", " ", redact(str(value), api_key)).strip()[:TRACE_TEXT_LIMIT]


def sanitize_trace(entry: Any, *, api_key: str = "") -> Any:
    if not api_key:
        api_key = _read("M7A_CW_LLM_API_KEY", "").strip()
    return _sanitize_trace_value(entry, api_key)


def append_trace(entry: dict[str, Any], *, api_key: str = "") -> dict[str, Any]:
    """脱敏后追加一条 JSONL 决策轨迹；未启用轨迹时只返回脱敏结果。"""
    data = dict(entry) if isinstance(entry, dict) else {"entry": entry}
    data.setdefault("ts", round(time.time(), 3))
    sanitized = sanitize_trace(data, api_key=api_key)
    path = trace_path()
    if path is not None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(sanitized, ensure_ascii=False, separators=(",", ":")) + "\n")
        except OSError as error:
            log.debug(f"货币战争LLM轨迹写入失败：{type(error).__name__}")
    return sanitized


def chat_completions_url(base_url: str) -> str:
    url = base_url.strip().rstrip("/")
    if url.endswith("/chat/completions"):
        return url
    if url.endswith("/v1"):
        return f"{url}/chat/completions"
    if "/v1/" in url:
        return f"{url}/chat/completions"
    return f"{url}/v1/chat/completions"


def merge_preferences(*groups: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(str(name).strip() for group in groups for name in group if str(name).strip()))


def preference_rank(name: str, preferred: tuple[str, ...] | list[str]) -> int | None:
    try:
        return list(preferred).index(name)
    except ValueError:
        return None


def reorder_by_preference(items, preferred, *, name_of=lambda item: item):
    """把 preferred 中出现的条目按 LLM 顺序提到前面，其余条目保持原顺序。"""
    entries = list(items)
    preferred = tuple(preferred or ())
    if not entries or not preferred:
        return entries
    lookup: dict[str, int] = {}
    for index, item in enumerate(entries):
        lookup.setdefault(name_of(item), index)
    used: set[int] = set()
    ordered = []
    for name in preferred:
        index = lookup.get(name)
        if index is not None and index not in used:
            used.add(index)
            ordered.append(entries[index])
    ordered.extend(item for index, item in enumerate(entries) if index not in used)
    return ordered


def build_corpus(extra: dict[str, Any] | None = None) -> dict[str, Any]:
    corpus: dict[str, Any] = {
        "core": strategy.CORE,
        "back_lead": strategy.BACK_LEAD,
        "costs": strategy.COSTS,
        "a820_costs": strategy.A820_COSTS,
        "healers": sorted(strategy.HEALERS),
        "sustain": sorted(strategy.SUSTAIN),
        "special": sorted(strategy.SPECIAL),
        "a820_endgame": sorted(strategy.A820_ENDGAME),
        "a820_unsafe_halos": sorted(strategy.A820_UNSAFE_HALOS),
        "a820_environments": strategy.A820_ENVIRONMENT_SCORES,
        "a820_late_recruits": {name: list(value) for name, value in strategy.A820_LATE_RECRUITS.items()},
        "strategy_names": strategy.STRATEGY_NAMES,
        "lineups": {
            name: {
                "cores": list(lineup.cores),
                "front": list(lineup.front),
                "back": list(lineup.back),
                "halos": list(lineup.halos),
                "emblems": list(lineup.emblems),
                "a820": lineup.a820,
            }
            for name, lineup in strategy.LINEUPS.items()
        },
    }
    if extra:
        corpus.update(extra)
    return corpus


def _normalize_candidates(candidates) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for candidate in candidates or ():
        if isinstance(candidate, str):
            name = candidate.strip()
            detail: dict[str, Any] = {"name": name}
        elif isinstance(candidate, dict):
            name = str(candidate.get("name", "")).strip()
            detail = dict(candidate)
            detail["name"] = name
        else:
            continue
        if not name or name in seen or len(name) > 60 or "\n" in name or "\r" in name:
            continue
        seen.add(name)
        result.append(detail)
        if len(result) >= CANDIDATE_LIMIT:
            break
    return result


def _normalize_allowed(allowed, candidates: list[dict[str, Any]]) -> dict[str, tuple[str, ...]]:
    names = tuple(item["name"] for item in candidates)
    visible = set(names)
    if allowed is None:
        return {"prefer_choices": names}
    result: dict[str, tuple[str, ...]] = {}
    fields = list(ADVICE_FIELDS)
    if isinstance(allowed, dict) and "sell_bench" in allowed:
        fields.append("sell_bench")
    for field in fields:
        raw = allowed.get(field) if isinstance(allowed, dict) else None
        if raw is None:
            result[field] = ()
            continue
        if isinstance(raw, str):
            raw = (raw,)
        result[field] = tuple(
            name for name in merge_preferences(
                [entry.strip() for entry in raw if isinstance(entry, str) and entry.strip()]
            ) if name in visible
        )
    return result


def _clean_text_field(value: Any, limit: int, api_key: str = "") -> str:
    if isinstance(value, (list, tuple)):
        value = "；".join(entry for entry in value if isinstance(entry, str) and entry.strip())
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", redact(value, api_key)).strip()[:limit]


def _parse_optional_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _parse_optional_int(value: Any, low: int, high: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return max(low, min(high, value))


def _parse_economy_mode(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    mode = value.strip().lower()
    return mode if mode in ECONOMY_MODES else ""


def _parse_name_list(raw: Any, allowed_names: tuple[str, ...] | None) -> tuple[str, ...]:
    values: list[str] = []
    if isinstance(raw, list):
        for entry in raw:
            if not isinstance(entry, str):
                continue
            name = entry.strip()
            if not name or len(name) > 60 or "\n" in name or "\r" in name:
                continue
            if allowed_names is not None and name not in allowed_names:
                continue
            if name not in values:
                values.append(name)
            if len(values) >= FIELD_LIMIT:
                break
    return tuple(values)


def parse_advice(payload: Any, allowed: dict[str, tuple[str, ...]] | None = None, *,
                 api_key: str = "") -> Advice:
    if not isinstance(payload, dict):
        raise ValueError("根节点不是 JSON 对象")
    result: dict[str, tuple[str, ...]] = {}
    for field in ADVICE_FIELDS:
        allowed_names = allowed.get(field, ()) if isinstance(allowed, dict) else None
        result[field] = _parse_name_list(payload.get(field), allowed_names)
    sell_allowed = allowed.get("sell_bench", ()) if isinstance(allowed, dict) else None
    sell_bench = _parse_name_list(payload.get("sell_bench"), sell_allowed)
    plan = _clean_text_field(payload.get("plan", ""), PLAN_LIMIT, api_key)
    explanation = _clean_text_field(payload.get("explanation", ""), EXPLANATION_LIMIT, api_key)
    reason = _clean_text_field(payload.get("reason", ""), REASON_LIMIT, api_key)
    return Advice(
        plan=plan,
        explanation=explanation,
        reason=reason,
        shop_refresh=_parse_optional_bool(payload.get("shop_refresh")),
        buy_exp=_parse_optional_bool(payload.get("buy_exp")),
        gold_floor=_parse_optional_int(payload.get("gold_floor"), 0, MAX_GOLD_FLOOR),
        sell_bench=sell_bench,
        halo_refresh=_parse_optional_bool(payload.get("halo_refresh")),
        halo_refresh_limit=_parse_optional_int(payload.get("halo_refresh_limit"), 0, MAX_LLM_HALO_REFRESHES),
        economy_mode=_parse_economy_mode(payload.get("economy_mode")),
        **result,
    )


def _extract_content(response: Any) -> str:
    if isinstance(response, str):
        if not response.strip():
            raise ValueError("接口返回空内容")
        return response
    if not isinstance(response, dict):
        raise ValueError("接口返回不是 JSON 对象")
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("接口返回缺少 choices")
    first = choices[0] if isinstance(choices[0], dict) else {}
    message = first.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
            elif isinstance(part, str):
                parts.append(part)
        content = "".join(parts)
    if not isinstance(content, str) or not content.strip():
        reasoning = (message.get("reasoning_content") or message.get("reasoning") or "") if isinstance(message, dict) else ""
        if isinstance(reasoning, str) and reasoning.strip():
            if first.get("finish_reason") == "length":
                raise ValueError("接口返回缺少 message.content（思考 reasoning_content 耗尽 max_tokens，可关闭思考或调大 M7A_CW_LLM_MAX_TOKENS）")
            raise ValueError("接口返回缺少 message.content（仅返回 reasoning_content，请检查模型思考配置）")
        raise ValueError("接口返回缺少 message.content")
    return content


def _extract_json(content: str) -> dict[str, Any]:
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("接口输出不是 JSON")
        data = json.loads(text[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("接口输出根节点不是 JSON 对象")
    return data


def _http_post_json(url: str, payload: dict[str, Any], *, api_key: str, timeout: float) -> Any:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read(2_000_000)
    return json.loads(raw.decode("utf-8"))


_RAG_CORPUS_KEEP_KEYS: dict[str, tuple[str, ...]] = {
    "halo": ("a820_unsafe_halos",),
    "halo_refresh": ("a820_unsafe_halos",),
    "investment": (
        "investment_whitelist",
        "investment_blacklist",
        "investment_restrictions",
        "event_risks",
        "safe_benefits",
    ),
    "choice": (
        "investment_whitelist",
        "investment_blacklist",
        "investment_restrictions",
        "event_risks",
        "safe_benefits",
    ),
    "environment": ("neutral_environments",),
    "supply": ("supply_items", "a820_supply_items"),
    "reward_equip": ("supply_items", "a820_supply_items"),
    "emblem": ("emblem_preferences", "a820_emblem_preferences"),
    "shop": ("healers", "sustain", "special"),
    "recruit": ("healers", "sustain", "special"),
    "bench_sell": ("healers", "sustain", "special"),
    "protagonist": ("healers", "sustain", "special"),
}


def trim_corpus_for_decision(
    decision: str,
    corpus: dict[str, Any],
    *,
    rag_active: bool,
) -> dict[str, Any]:
    """在 RAG 生效时按决策点裁剪语料，仅保留必需的安全/约束字段。"""
    if not rag_active:
        return corpus
    keep_keys = _RAG_CORPUS_KEEP_KEYS.get(str(decision or "").strip().lower(), ())
    return {key: corpus[key] for key in keep_keys if key in corpus}


def _build_payload(decision: str, state: dict[str, Any], candidates: list[dict[str, Any]],
                   allowed: dict[str, tuple[str, ...]], corpus: dict[str, Any],
                   settings: Settings,
                   rag_context: dict[str, Any] | None = None) -> dict[str, Any]:
    goal = parse_session_goal(settings.goal)
    user_data: dict[str, Any] = {
        "decision": decision,
        "goal": goal.text or "在保证阵容成型和生存的前提下，选择当前最有价值的选项。",
        "goal_plan": goal.as_dict() if goal.text else {},
        "allowed": {field: list(values) for field, values in allowed.items() if values},
        "candidates": candidates,
        "state": state,
        "corpus": corpus,
        "rules": [
            "只能返回 allowed 中对应字段出现的候选名称。",
            "prefer_choices 用于投资/环境/综合选择；prefer_characters 用于招募、商店和主角；"
            "prefer_supplies 用于补给与装备物品；prefer_halos 用于主角光环；prefer_emblems 用于星徽；sell_bench 用于可安全出售备战席排序。",
            "已有安全过滤、金币预算和刷新硬上限不可被覆盖，不要推荐不在候选中的名称。",
            "受限宏观字段（shop_refresh/buy_exp/gold_floor/sell_bench/halo_refresh/halo_refresh_limit/economy_mode）仅在需要调整时填写，最终执行仍受硬安全规则约束。",
            "plan 说明本步策略调整，explanation 说明具体操作或排序依据；plan_state 记录跨步计划与近期执行结果。",
            "goal_plan 是用户运行前输入目标的结构化解析；与安全规则冲突时以安全规则和 allowed 可见候选为准。",
            "如果存在 rag_context，其内容为按当前候选检索到的官方实时数值与羁绊进度，优先参考。",
        ],
    }
    if rag_context:
        user_data["rag_context"] = rag_context
    payload: dict[str, Any] = {
        "model": settings.model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(user_data, ensure_ascii=False, separators=(",", ":"))},
        ],
        "temperature": settings.temperature,
        "max_tokens": settings.max_tokens,
        "stream": False,
    }
    if settings.thinking:
        payload["thinking"] = {"type": settings.thinking}
    if settings.reasoning_effort:
        payload["reasoning_effort"] = settings.reasoning_effort
    return payload


def advise(decision: str, *, state: dict[str, Any] | None, candidates,
           allowed: dict[str, tuple[str, ...]] | None = None,
           corpus: dict[str, Any] | None = None) -> Advice | None:
    """请求一次 LLM 叠加建议；失败、冷却或未启用时返回 None。"""
    global _LAST_CALL_AT, _COOLDOWN_UNTIL, _LAST_RAG_STATS
    settings = get_settings()
    if not is_enabled(settings):
        return None
    normalized = _normalize_candidates(candidates)
    if not normalized:
        return None
    allowed_map = _normalize_allowed(allowed, normalized)
    if not any(allowed_map.values()):
        return None
    corpus_data = corpus if corpus is not None else build_corpus()
    goal_obj = parse_session_goal(settings.goal)
    rag_context: dict[str, Any] = {}
    rag_stats: dict[str, Any] = {"enabled": False, "hits": 0, "misses": 0, "chars": 0, "elapsed_ms": 0.0}
    rag_ver = "unavailable"
    try:
        rag_context, rag_stats = cw_rag.retrieve(decision, state or {}, normalized, goal=goal_obj)
        rag_ver = cw_rag.index_version()
    except Exception:  # noqa: BLE001 - RAG 故障必须静默降级
        rag_context = {}
        rag_stats = {"enabled": False, "hits": 0, "misses": 0, "chars": 0, "elapsed_ms": 0.0, "reason": "error"}
        rag_ver = "error"
    rag_active = bool(rag_stats.get("enabled"))
    trimmed_corpus = trim_corpus_for_decision(decision, corpus_data, rag_active=rag_active)
    with _LOCK:
        _LAST_RAG_STATS = dict(rag_stats)
    cache_state = {
        k: v for k, v in (state or {}).items()
        if k not in ("history", "plan_state")
    }
    key_source = json.dumps(
        {"decision": decision, "state": cache_state, "candidates": normalized,
         "allowed": allowed_map, "model": settings.model, "goal": settings.goal,
         "thinking": settings.thinking, "reasoning_effort": settings.reasoning_effort,
         "rag_enabled": rag_active, "rag_version": rag_ver},
        ensure_ascii=False, sort_keys=True, default=str,
    )
    cache_key = hashlib.sha256(key_source.encode("utf-8")).hexdigest()
    now = _NOW()
    with _LOCK:
        cached = _CACHE.get(cache_key)
        if cached is not None and now < cached[0]:
            return cached[1]
        if now < _COOLDOWN_UNTIL:
            return None
        if _LAST_CALL_AT is not None and now - _LAST_CALL_AT < settings.min_interval:
            return None
        _LAST_CALL_AT = now
    try:
        payload = _build_payload(
            decision, state or {}, normalized, allowed_map, trimmed_corpus, settings,
            rag_context=rag_context if rag_active else None,
        )
        response = _http_post_json(
            chat_completions_url(settings.base_url), payload,
            api_key=settings.api_key, timeout=settings.timeout,
        )
        content = _extract_content(response)
        data = _extract_json(content)
        advice = parse_advice(data, allowed_map, api_key=settings.api_key)
    except Exception as error:  # noqa: BLE001 - 叠加层不能中断游戏流程
        with _LOCK:
            _COOLDOWN_UNTIL = max(_COOLDOWN_UNTIL, _NOW() + settings.cooldown)
        message = redact(f"{type(error).__name__}: {error}", settings.api_key)
        log.warning(f"货币战争LLM决策已跳过（{decision}）：{message[:200]}")
        return None
    with _LOCK:
        if settings.cache_ttl > 0:
            if len(_CACHE) > 512:
                expired = [key for key, (expires, _) in _CACHE.items() if expires <= now]
                for key in expired:
                    _CACHE.pop(key, None)
                if len(_CACHE) > 512:
                    _CACHE.clear()
            _CACHE[cache_key] = (now + settings.cache_ttl, advice)
    log.debug(f"货币战争LLM决策[{decision}]：{advice.as_dict()}")
    return advice
