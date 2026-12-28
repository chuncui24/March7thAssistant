# coding:utf-8
"""货币战争 LLM 决策叠加层与 CurrencyWars 状态机 hook 的集成单元测试。"""

import inspect
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image
import pytest

from tasks.weekly import currency_wars as task
from tasks.weekly import currency_wars_llm as cw_llm
from tasks.weekly import currency_wars_strategy as policy
from tasks.weekly import currency_wars_ui as ui
from tasks.weekly.currency_wars_ui import Frame, Label, Page

CANVAS = Image.new("RGB", (1920, 1080), (35, 30, 74))
DUMMY_KEY = "sk-test-dummy-123456"


def labels(*entries):
    return tuple(Label(text, (x, y)) for text, x, y in entries)


def page(kind, *entries, **properties):
    frame = Frame(CANVAS, labels(*entries))
    frame.__dict__.update(page=kind, **properties)
    return frame


def slot(zone, index, unit=None, *, occupied=False):
    y = {"front": 405, "back": 670, "bench": 910}[zone]
    return policy.Slot(zone, index, (735 + index * 140, y), occupied or unit is not None, unit)


def make_board(*slots, **kwargs):
    defaults = dict(
        stage="1-3", gold=16, hp=75, used=2, capacity=3, level=3, exp=(0, 4), slots=slots,
    )
    return policy.Board(**(defaults | kwargs))


@pytest.fixture
def llm_env(tmp_path, monkeypatch):
    saved = {k: v for k, v in os.environ.items() if k.startswith("M7A_CW_LLM_")}
    for key in list(saved):
        os.environ.pop(key, None)
    missing_env = tmp_path / "missing.env"
    os.environ["M7A_CW_LLM_ENV_FILE"] = str(missing_env)
    now = [100.0]
    monkeypatch.setattr(cw_llm, "_NOW", lambda: now[0])
    cw_llm.reset_runtime()

    def enable(**extra):
        values = {
            "M7A_CW_LLM_ENABLED": "1",
            "M7A_CW_LLM_BASE_URL": "https://llm.example.test/v1",
            "M7A_CW_LLM_API_KEY": DUMMY_KEY,
            "M7A_CW_LLM_MODEL": "test-model",
            "M7A_CW_LLM_MIN_INTERVAL": "0",
            "M7A_CW_LLM_COOLDOWN": "10",
            "M7A_CW_LLM_CACHE_TTL": "45",
            "M7A_CW_LLM_TIMEOUT": "6",
        }
        values.update(extra)
        for key, value in values.items():
            os.environ[key] = str(value)
        cw_llm.reset_runtime()

    yield SimpleNamespace(tmp_path=tmp_path, now=now, enable=enable)

    for key in list(os.environ):
        if key.startswith("M7A_CW_LLM_"):
            os.environ.pop(key, None)
    os.environ.update(saved)
    cw_llm.reset_runtime()


@pytest.fixture
def war(monkeypatch, llm_env):
    cfg = SimpleNamespace(
        currencywars_type="normal",
        currencywars_rank_difficulty="current",
        currencywars_fast_mode=False,
        currencywars_bonus_enable=False,
        currencywars_strategy=policy.HIGH_ANAXA,
        currencywars_investment_priority="strategy",
    )
    cfg.get_value = lambda key, default=None: getattr(cfg, key, default)
    fake_log = Mock()
    fake_log.logger = Mock()
    fake_log.logger.isEnabledFor.return_value = False
    monkeypatch.setattr(task, "cfg", cfg)
    monkeypatch.setattr(task, "log", fake_log)
    instance = task.CurrencyWars()
    instance.mode = "normal"
    instance.default_strategy = False
    instance.lineup = policy.LINEUPS[policy.HIGH_ANAXA]
    return SimpleNamespace(war=instance, cfg=cfg, log=fake_log, llm=llm_env)


class _CountingUncollectedFrame(Frame):
    def __init__(self, image, entries, columns):
        super().__init__(image, entries)
        self._columns = columns
        self.uncollected_accesses = 0

    @property
    def uncollected_investment_columns(self):
        self.uncollected_accesses += 1
        return self._columns


class _InvestmentFrame(Frame):
    def __init__(self, image, entries, *, groups=((0,), (1,), (2,)), titles=None, texts_by_index=None,
                 uncollected=frozenset()):
        super().__init__(image, entries)
        self._groups = groups
        self._titles = titles or {}
        self._texts_by_index = texts_by_index or {}
        self._uncollected = frozenset(uncollected)

    @property
    def investment_groups(self):
        return self._groups

    @property
    def uncollected_investment_columns(self):
        return self._uncollected

    def investment_card_title(self, index):
        return self._titles.get(index)

    def investment_card_texts(self, index):
        return self._texts_by_index.get(index, ())

    def investment_card_point(self, index):
        return (440 + index * 520, 480)


def test_log_llm_goal_empty_enabled_and_disabled(war):
    trace_file = war.llm.tmp_path / "goal_trace.jsonl"
    os.environ["M7A_CW_LLM_TRACE_FILE"] = str(trace_file)

    assert war.war._log_llm_goal("high_anaxa") is None
    war.log.info.assert_not_called()
    war.log.warning.assert_not_called()
    assert not trace_file.exists()

    os.environ["M7A_CW_LLM_GOAL"] = "集图鉴优先补未收录"
    goal = war.war._log_llm_goal("high_anaxa")
    assert goal.text == "集图鉴优先补未收录"
    war.log.warning.assert_called_once()
    lines = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1
    assert lines[0]["event"] == "session_goal"
    assert lines[0]["enabled"] is False

    war.log.reset_mock()
    war.llm.enable(M7A_CW_LLM_GOAL="集图鉴优先补未收录，先保利息", M7A_CW_LLM_TRACE_FILE=str(trace_file))
    goal = war.war._log_llm_goal("high_anaxa")
    assert goal.text == "集图鉴优先补未收录，先保利息"
    logged = "\n".join(call.args[0] for call in war.log.info.call_args_list)
    assert "货币战争LLM会话目标" in logged
    assert "目标解析" in logged
    assert "策略调整" in logged
    lines = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2
    assert lines[1]["event"] == "session_goal"
    assert lines[1]["enabled"] is True


def test_llm_state_fields_lazy_uncollected_history_and_extra(war):
    war.llm.enable(M7A_CW_LLM_GOAL="集图鉴优先，花火优先")
    war.cfg.currencywars_investment_priority = "catalog"
    war.war.last_result_stage = "1-2"
    front_unit = policy.Unit("那刻夏", True, False, 2, equipment=0)
    bench_unit = policy.Unit("花火", False, True, 1, equipment=0)
    war.war.last_board = make_board(
        slot("front", 0, front_unit),
        slot("bench", 0, bench_unit),
        stage="1-3", gold=22, hp=80, level=4, used=1, capacity=4,
    )
    war.war.a820_inventory = ["火炮"]
    war.war.a820_investments = {"长线利好", "头彩"}
    war.war.shop_catalog = task.ShopCatalog(
        stage="1-3",
        offers=(policy.Offer("花火", 2, (400, 900), 0), policy.Offer("星期日", 3, (600, 900), 1)),
        refresh_price=2,
        refreshes=1,
    )
    war.war._llm_history = [{"decision": f"d{i}"} for i in range(12)]

    frame = _CountingUncollectedFrame(CANVAS, (), {0, 2})
    frame.__dict__.update(choice="投资环境", stage="1-3", squad_health=77, gold=19, level=4)

    state_shop = war.war._llm_state(frame, decision="shop", extra={"gold": 99})
    assert frame.uncollected_accesses == 0
    assert state_shop["mode"] == "normal"
    assert state_shop["default_strategy"] is False
    assert state_shop["choice"] == "投资环境"
    assert state_shop["stage"] == "1-3"
    assert state_shop["squad_health"] == 77
    assert state_shop["hp"] == 80
    assert state_shop["gold"] == 99  # extra overrides board/frame gold
    assert state_shop["level"] == 4
    assert state_shop["field"] == [{"name": "那刻夏", "stars": 2, "front": True, "back": False}]
    assert state_shop["bench"] == ["花火"]
    assert state_shop["lineup"]["cores"] == list(war.war.lineup.cores)
    assert state_shop["lineup"]["a820"] is False
    assert state_shop["inventory"] == ["火炮"]
    assert state_shop["investments"] == ["头彩", "长线利好"]
    assert state_shop["goal"] == "集图鉴优先，花火优先"
    assert "catalog" in state_shop["goal_plan"]["tags"]
    assert state_shop["catalog"]["investment_priority"] == "catalog"
    assert state_shop["catalog"]["shop"]["offers"] == ["花火", "星期日"]
    assert "uncollected_investment_columns" not in state_shop["catalog"]
    assert len(state_shop["history"]) == cw_llm.HISTORY_LIMIT
    assert state_shop["history"][0]["decision"] == "d4"

    # When frame has no stage, falls back to last_result_stage
    no_stage_frame = page(Page.CHOICE, stage=None)
    assert war.war._llm_state(no_stage_frame)["stage"] == "1-2"

    # investment=False still does not access uncollected_investment_columns
    war.war._llm_state(frame, decision="investment", extra={"investment": False})
    assert frame.uncollected_accesses == 0

    # investment=True accesses lazily and outputs 1-based columns
    state_inv = war.war._llm_state(frame, decision="investment", extra={"investment": True})
    assert frame.uncollected_accesses == 1
    assert state_inv["catalog"]["uncollected_investment_columns"] == [1, 3]


def test_llm_advise_logging_dedup_history_trace_and_errors(war):
    trace_file = war.llm.tmp_path / "advice_trace.jsonl"
    os.environ["M7A_CW_LLM_TRACE_FILE"] = str(trace_file)

    assert war.war._llm_advise("shop", [{"name": "花火"}], allowed={"prefer_characters": ("花火",)}) is None

    war.llm.enable(M7A_CW_LLM_TRACE_FILE=str(trace_file))
    full_advice = cw_llm.Advice(
        prefer_characters=("花火",),
        prefer_choices=("选项A",),
        prefer_supplies=("补给A",),
        prefer_halos=("光环A",),
        prefer_emblems=("星徽A",),
        prefer_equip=("装备A",),
        plan="先拿花火保节奏",
        explanation="花火契合当前阵容",
        reason="综合最优",
    )
    frame = page(Page.CHOICE, choice="投资环境", stage="1-2", gold=12, squad_health=90, level=3)
    allowed = {"prefer_choices": ("选项A",)}

    with patch.object(cw_llm, "advise", return_value=full_advice):
        first = war.war._llm_advise("choice", [{"name": "选项A"}], allowed=allowed, frame=frame)
        second = war.war._llm_advise("choice", [{"name": "选项A"}], allowed=allowed, frame=frame)
    assert first == full_advice and second == full_advice
    assert war.log.info.call_count == 1
    msg = war.log.info.call_args.args[0]
    assert "货币战争LLM叠加[choice]" in msg
    assert "计划：先拿花火保节奏" in msg
    assert "说明：花火契合当前阵容" in msg
    assert "理由：综合最优" in msg
    assert len(war.war._llm_history) == 1
    lines = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1 and lines[0]["event"] == "advice"

    # Only plan/explanation (bool(advice) is False) still logs and records trace
    plan_only = cw_llm.Advice(plan="维持现状", explanation="暂无更优候选")
    with patch.object(cw_llm, "advise", return_value=plan_only):
        got = war.war._llm_advise("choice", [{"name": "选项A"}], allowed=allowed, frame=frame)
    assert got == plan_only
    assert war.log.info.call_count == 2
    assert len(war.war._llm_history) == 2

    # Empty Advice() is not logged
    with patch.object(cw_llm, "advise", return_value=cw_llm.Advice()):
        got = war.war._llm_advise("choice", [{"name": "选项A"}], allowed=allowed, frame=frame)
    assert got == cw_llm.Advice()
    assert war.log.info.call_count == 2
    assert len(war.war._llm_history) == 2

    # Exception falls back to None with debug log
    with patch.object(cw_llm, "advise", side_effect=RuntimeError("boom")):
        assert war.war._llm_advise("choice", [{"name": "选项A"}], allowed=allowed, frame=frame) is None
    war.log.debug.assert_called_once()


def test_llm_preferred_halos_filtering_scoring_and_fallback(war):
    base = ("稳健光环", "备选光环")
    frame = page(Page.CHOICE)
    risk_word = next(iter(ui.HALO_RISKS))
    titles = {0: "高风险光环", 1: "", 2: "强力光环", 3: "强力光环", 4: "零分光环", 5: "报错光环", 6: "备选光环"}
    effects = [
        (f"带来{risk_word}代价",),
        ("空白标题",),
        ("全队增伤提高",),
        ("重复标题",),
        ("零分效果",),
        ("异常效果",),
        ("恢复能量",),
    ]
    frame.halo_title = lambda idx: titles.get(idx)
    frame.halo_effect_texts = lambda: effects

    # Disabled returns base directly
    assert war.war._llm_preferred_halos(frame, range(7), base) == base

    war.llm.enable()

    def score_fn(title, idx):
        if title == "零分光环":
            return 0
        if title == "报错光环":
            raise ValueError("bad")
        return 10 if title == "强力光环" else 5

    target = policy.Unit("那刻夏", True, False, 3)
    captured = {}

    def fake_advise(decision, candidates, *, allowed=None, frame=None, state=None):
        captured["decision"] = decision
        captured["candidates"] = candidates
        captured["allowed"] = allowed
        captured["state"] = state
        return cw_llm.Advice(prefer_halos=("备选光环",), prefer_choices=("强力光环",))

    with patch.object(war.war, "_llm_advise", side_effect=fake_advise):
        result = war.war._llm_preferred_halos(frame, range(7), base, target=target, score_fn=score_fn)

    assert captured["decision"] == "halo"
    assert [c["name"] for c in captured["candidates"]] == ["强力光环", "备选光环"]
    assert captured["candidates"][0]["base_score"] == 10
    assert "全队增伤" in captured["candidates"][0]["effect"]
    assert captured["state"] == {"a820": False, "target": "那刻夏", "target_stars": 3}
    assert result == ("备选光环", "强力光环", "稳健光环")

    with patch.object(war.war, "_llm_advise", return_value=None):
        assert war.war._llm_preferred_halos(frame, range(7), base, target=target, score_fn=score_fn) == base


def test_a820_supply_order_filtering_bonus_and_llm_reorder(war):
    war.llm.enable()
    war.war.lineup = policy.LINEUPS[policy.A820_ANAXA]
    war.war.last_board = make_board(stage="1-4")
    layout = (300, 600, 900, 1200, 1500)
    war.war.supply_attempted = {300: (300, 566)}

    frame = page(Page.CHOICE)
    frame.supply_card_selected = lambda x: x == 600
    frame.supply_cards = lambda _layout: [
        (Label("跳过1", (300, 566)), "", False),
        (Label("跳过2", (600, 566)), "", False),
        (Label("负分卡", (900, 566)), "", False),
        (Label("花火", (1200, 566)), "装备甲", True),
        (Label("补给卡片", (1500, 566)), "装备乙", False),
    ]

    scores = {"负分卡": -5, "花火": 10, "补给卡片": 50}
    equip_scores = {"装备甲": 9, "装备乙": 12}

    with patch.object(policy, "a820_reward_recruit_score", side_effect=lambda _b, name, front=False: scores[name]), \
         patch.object(war.war, "_a820_equipment_reward_score", side_effect=lambda item: equip_scores[item]):
        # Without advice: 花火 (10 + 9//3 = 13) > 补给卡片 (0 + 12//3 = 4)
        with patch.object(war.war, "_llm_advise", return_value=None):
            ranked = war.war._a820_supply_order(frame, layout)
        assert [(s, lbl.text, item) for s, lbl, item in ranked] == [
            (13, "花火", "装备甲"),
            (4, "补给卡片", "装备乙"),
        ]

        # With advice preferring "装备乙", 补给卡片 moves first
        captured = {}

        def fake_advise(decision, candidates, *, allowed=None, frame=None, state=None):
            captured["candidates"] = candidates
            return cw_llm.Advice(prefer_supplies=("装备乙",))

        with patch.object(war.war, "_llm_advise", side_effect=fake_advise):
            ranked = war.war._a820_supply_order(frame, layout)
        assert [c["name"] for c in captured["candidates"]] == ["花火", "装备乙"]
        assert [lbl.text for _, lbl, _ in ranked] == ["补给卡片", "花火"]


def test_choice_option_supply_normal_and_a820(war):
    war.llm.enable()
    card_a = (Label("花火", (400, 566)), "推进器", True)
    card_b = (Label("星期日", (900, 566)), "推进器", True)
    frame = page(Page.CHOICE, choice="补给阶段")
    frame.supply_cards = lambda _layout: [card_a, card_b]

    with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(prefer_characters=("星期日",))):
        chosen = war.war._choice_option(frame)
    assert chosen.text == "星期日"

    with patch.object(war.war, "_llm_advise", return_value=None):
        chosen = war.war._choice_option(frame)
    assert chosen.text in ("花火", "星期日")

    # A820 delegates to _a820_supply_order
    war.war.lineup = policy.LINEUPS[policy.A820_ANAXA]
    with patch.object(war.war, "_a820_supply_order", return_value=[(10, card_b[0], "推进器")]) as mock_order:
        chosen = war.war._choice_option(frame)
    mock_order.assert_called_once()
    assert chosen.text == "星期日"


def test_choice_option_environment_llm_fallback_a820_and_uncollected(war):
    war.llm.enable()
    entries = (
        ("连击概念股", 400, 390),
        ("增发货币", 900, 390),
    )
    frame = _InvestmentFrame(
        CANVAS, labels(*entries),
        titles={0: Label("连击概念股", (400, 390)), 1: Label("增发货币", (900, 390))},
        texts_by_index={0: (Label("获得10金币", (400, 450)),), 1: (Label("获得5金币", (900, 450)),)},
    )
    frame.__dict__.update(page=Page.CHOICE, choice="投资环境")
    war.war._blacklisted_investment_columns = lambda _f: set()

    with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(prefer_choices=("增发货币",))):
        assert war.war._choice_option(frame).text == "增发货币"

    with patch.object(war.war, "_llm_advise", return_value=None):
        assert war.war._choice_option(frame).text == "连击概念股"

    # uncollected blocks early return when catalog_first=True
    war.cfg.currencywars_investment_priority = "catalog"
    frame_uncollected = _InvestmentFrame(
        CANVAS, labels(*entries),
        groups=((0,), (1,)),
        titles={0: Label("连击概念股", (400, 390)), 1: Label("增发货币", (900, 390))},
        texts_by_index={0: (Label("获得10金币", (400, 450)),), 1: (Label("获得5金币", (900, 450)),)},
        uncollected={1},
    )
    frame_uncollected.__dict__.update(page=Page.CHOICE, choice="投资环境")
    calls = []

    def track_advise(decision, *args, **kwargs):
        calls.append(decision)
        return None

    with patch.object(war.war, "_llm_advise", side_effect=track_advise):
        chosen = war.war._choice_option(frame_uncollected)
    assert calls == ["environment", "investment"]
    assert chosen.text == "增发货币"

    # A820 skips environment LLM hook
    war.cfg.currencywars_investment_priority = "strategy"
    war.war.lineup = policy.LINEUPS[policy.A820_ANAXA]
    calls.clear()
    with patch.object(war.war, "_llm_advise", side_effect=track_advise):
        war.war._choice_option(frame)
    assert "environment" not in calls


def test_choice_option_protagonist_llm_fallback_and_default_skip(war):
    war.llm.enable()
    front = war.war.lineup.front
    assert len(front) >= 2
    first_name, second_name = front[0], front[1]
    frame = page(
        Page.CHOICE,
        (first_name, 500, 400),
        (second_name, 900, 400),
        choice="请选择主角",
    )

    with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(prefer_characters=(second_name,))):
        assert war.war._choice_option(frame).text == second_name

    with patch.object(war.war, "_llm_advise", return_value=None):
        assert war.war._choice_option(frame).text == first_name

    war.war.default_strategy = True
    with patch.object(war.war, "_llm_advise") as mock_advise:
        war.war._choice_option(frame)
    mock_advise.assert_not_called()


def test_choice_option_recruit_normal_and_a820(war):
    war.llm.enable()
    recruit_title = next(iter(ui.RECRUIT_CHOICES))
    cards = (Label("白露", (400, 500)), Label("花火", (900, 500)))
    frame = page(Page.CHOICE, choice=recruit_title, recruitment_cards=cards)

    with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(prefer_characters=("花火",))):
        assert war.war._choice_option(frame).text == "花火"
    with patch.object(war.war, "_llm_advise", return_value=None):
        assert war.war._choice_option(frame).text in ("白露", "花火")

    # A820 recruit
    war.war.lineup = policy.LINEUPS[policy.A820_ANAXA]
    with patch.object(policy, "a820_reward_recruit_score", side_effect=lambda _b, name: 100 if name == "白露" else 10):
        with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(prefer_characters=("花火",))):
            assert war.war._choice_option(frame).text == "花火"
        with patch.object(war.war, "_llm_advise", return_value=None):
            assert war.war._choice_option(frame).text == "白露"


def test_choice_option_emblem_llm_and_fallback(war):
    war.llm.enable()
    emblem_a = Label("连击星徽", (400, 500))
    emblem_b = Label("击破星徽", (900, 500))
    frame = page(Page.CHOICE, choice="星徽秘典")
    frame.item_cards = lambda: (emblem_a, emblem_b)

    with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(prefer_emblems=("击破星徽",))):
        assert war.war._choice_option(frame).text == "击破星徽"
    with patch.object(war.war, "_llm_advise", return_value=None):
        assert war.war._choice_option(frame).text == "连击星徽"


def test_choice_option_reward_equip_a820_and_equipment_reward(war):
    war.llm.enable()
    # Normal EQUIPMENT_REWARD uses item_cards()
    eq_a = Label("反重力皮靴", (400, 500))
    eq_b = Label("火炮", (900, 500))
    frame_eq = page(Page.CHOICE, choice=ui.EQUIPMENT_REWARD)
    frame_eq.item_cards = lambda: (eq_a, eq_b)

    with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(prefer_equip=("火炮",))):
        assert war.war._choice_option(frame_eq).text == "火炮"
    with patch.object(war.war, "_llm_advise", return_value=None):
        chosen = war.war._choice_option(frame_eq)
    assert chosen.text == "反重力皮靴"

    # A820 ITEM_CHOICES positive-score candidates
    war.war.lineup = policy.LINEUPS[policy.A820_ANAXA]
    item_title = next(iter(ui.ITEM_CHOICES))
    frame_a820 = page(
        Page.CHOICE,
        ("装备一", 400, 500),
        ("装备二", 900, 500),
        choice=item_title,
    )
    frame_a820.item_cards = lambda: ()
    equip_scores = {"装备一": 30, "装备二": 10}
    with patch.object(war.war, "_a820_equipment_reward_score", side_effect=lambda name: equip_scores.get(name, 0)):
        with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(prefer_equip=("装备二",))):
            assert war.war._choice_option(frame_a820).text == "装备二"
        with patch.object(war.war, "_llm_advise", return_value=None):
            assert war.war._choice_option(frame_a820).text == "装备一"


def test_choice_option_generic_investment_and_choice(war):
    war.llm.enable()
    war.war._blacklisted_investment_columns = lambda _f: set()

    # Generic choice (non-investment)
    frame_choice = page(
        Page.CHOICE,
        ("选项一", 400, 420),
        ("获得5金币", 400, 500),
        ("选项二", 900, 420),
        ("伤害增幅并获得10金币", 900, 500),
        choice="未知事件",
    )
    with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(prefer_choices=("选项一",))):
        assert war.war._choice_option(frame_choice).text == "选项一"
    with patch.object(war.war, "_llm_advise", return_value=None):
        assert war.war._choice_option(frame_choice).text == "选项二"

    # Investment with catalog_scores + scores ranking
    war.cfg.currencywars_investment_priority = "catalog"
    inv_title = next(iter(ui.INVESTMENT_CHOICES))
    frame_inv = _InvestmentFrame(
        CANVAS, (),
        groups=((0,), (1,)),
        titles={0: Label("常规利好", (400, 390)), 1: Label("图鉴利好", (900, 390))},
        texts_by_index={
            0: (Label("立刻获得10金币并伤害增幅", (400, 460)),),
            1: (Label("获得3金币", (900, 460)),),
        },
        uncollected={1},
    )
    frame_inv.__dict__.update(page=Page.CHOICE, choice=inv_title)

    with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(prefer_choices=("常规利好", "图鉴利好"))):
        assert war.war._choice_option(frame_inv).text == "常规利好"
    with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(prefer_choices=("图鉴利好", "常规利好"))):
        assert war.war._choice_option(frame_inv).text == "图鉴利好"
    with patch.object(war.war, "_llm_advise", return_value=None):
        assert war.war._choice_option(frame_inv).text == "图鉴利好"


def test_shop_passes_preferred_names_and_skips_llm_on_default_strategy(war, monkeypatch):
    monkeypatch.setenv("M7A_CW_LLM_SHOP_GATE", "0")
    war.llm.enable()
    offers = (
        policy.Offer("花火", 2, (400, 900), 0, front=True),
        policy.Offer("星期日", 3, (600, 900), 1, front=False),
    )
    shop_frame = page(Page.SHOP, stage="1-3", gold=18, offers=offers, shop_refresh_price=2)
    board_frame = page(Page.BOARD, stage="1-3", gold=18)
    b = make_board(stage="1-3", gold=18, lineup=war.war.lineup)

    war.war._open_shop = Mock(return_value=shop_frame)
    war.war._settle_shop = Mock(return_value=shop_frame)
    war.war._close_shop = Mock(return_value=board_frame)
    war.war._remember_catalog = Mock()

    captured = {}

    def fake_advise(decision, candidates, *, allowed=None, frame=None, state=None):
        captured["decision"] = decision
        captured["candidates"] = candidates
        captured["allowed"] = allowed
        captured["state"] = state
        return cw_llm.Advice(prefer_characters=("星期日",))

    with patch.object(war.war, "_llm_advise", side_effect=fake_advise), \
         patch.object(policy, "shop_purchase", return_value=None) as mock_purchase, \
         patch.object(policy, "should_refresh", return_value=False):
        out_frame, refreshes, bought = war.war._shop(shop_frame, b, 0)

    assert out_frame is board_frame and refreshes == 0 and bought is False
    assert captured["decision"] == "shop"
    assert captured["state"] == {"gold": 18, "gate_reason": "gate_disabled"}
    assert captured["allowed"] == {
        "prefer_characters": ("花火", "星期日"),
        "prefer_choices": ("花火", "星期日"),
    }
    assert mock_purchase.call_args.kwargs["preferred_names"] == ("星期日",)

    # default_strategy=True skips LLM
    war.war.default_strategy = True
    with patch.object(war.war, "_llm_advise") as mock_advise, \
         patch.object(policy, "default_front_offer", return_value=None):
        war.war._shop(shop_frame, b, 0)
    mock_advise.assert_not_called()


def test_reset_match_state_clears_llm_tracking(war):
    war.war._llm_last_logged = ("shop", cw_llm.Advice(reason="x"))
    war.war._llm_history = [{"decision": "shop"}]
    war.war._llm_plan.goal = "凑5幻月游戏"
    war.war._llm_plan.gold_floor = 20
    war.war._llm_plan.record_outcome("shop_refresh", stage="2-1")
    war.war._reset_match_state()
    assert war.war._llm_last_logged is None
    assert war.war._llm_history == []
    assert war.war._llm_plan.goal == ""
    assert war.war._llm_plan.gold_floor is None
    assert war.war._llm_plan.recent_outcomes == []


def test_start_logs_llm_goal_after_setting_mode():
    source = inspect.getsource(task.CurrencyWars.start)
    mode_pos = source.index("self.mode = mode")
    goal_pos = source.index("self._log_llm_goal(active_strategy)")
    assert goal_pos > mode_pos


def test_plan_b_shop_refresh_macro_bounds_and_fallback(war):
    trace_file = war.llm.tmp_path / "macro_shop.jsonl"
    war.llm.enable(M7A_CW_LLM_TRACE_FILE=str(trace_file))
    frame = page(Page.SHOP, stage="2-1", gold=20, shop_refresh_price=2)
    b = make_board(stage="2-1", gold=20, lineup=war.war.lineup)

    # LLM can hold when built-in wants to refresh
    assert war.war._llm_should_refresh_shop(
        frame, b, 2, 0, True, advice=cw_llm.Advice(shop_refresh=False)
    ) is False

    # LLM can request refresh within cap and gold_floor
    assert war.war._llm_should_refresh_shop(
        frame, b, 2, 1, False, advice=cw_llm.Advice(shop_refresh=True, gold_floor=10)
    ) is True

    # Hard cap blocks LLM refresh when refreshes >= MAX_LLM_SHOP_REFRESHES_PER_STAGE
    assert war.war._llm_should_refresh_shop(
        frame, b, 2, cw_llm.MAX_LLM_SHOP_REFRESHES_PER_STAGE, False,
        advice=cw_llm.Advice(shop_refresh=True),
    ) is False

    # Gold floor blocks LLM refresh if gold - price < gold_floor
    assert war.war._llm_should_refresh_shop(
        frame, b, 2, 0, False, advice=cw_llm.Advice(shop_refresh=True, gold_floor=20)
    ) is False

    # Unaffordable price always returns False
    poor = make_board(stage="2-1", gold=1, lineup=war.war.lineup)
    assert war.war._llm_should_refresh_shop(
        frame, poor, 2, 0, False, advice=cw_llm.Advice(shop_refresh=True)
    ) is False

    # None advice falls back to base
    assert war.war._llm_should_refresh_shop(frame, b, 2, 0, True, advice=None) is True
    assert war.war._llm_should_refresh_shop(frame, b, 2, 0, False, advice=None) is False

    # default_strategy skips LLM
    war.war.default_strategy = True
    assert war.war._llm_should_refresh_shop(
        frame, b, 2, 0, True, advice=cw_llm.Advice(shop_refresh=False)
    ) is True

    events = [json.loads(line)["event"] for line in trace_file.read_text(encoding="utf-8").splitlines()]
    assert "macro_decision" in events


def test_plan_b_buy_exp_macro_bounds_and_fallback(war):
    war.llm.enable()
    b = make_board(stage="2-2", gold=16, level=4, exp=(0, 4), lineup=war.war.lineup)

    # LLM enables exp buy when affordable
    with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(buy_exp=True, gold_floor=10)):
        assert war.war._llm_should_buy_exp(b, 4, False) is True

    # Gold floor blocks exp buy if remaining gold < gold_floor
    with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(buy_exp=True, gold_floor=15)):
        assert war.war._llm_should_buy_exp(b, 4, False) is False

    # LLM holds exp buy
    with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(buy_exp=False)):
        assert war.war._llm_should_buy_exp(b, 4, True) is False

    # Unaffordable exp always returns False regardless of LLM
    poor = make_board(stage="2-2", gold=2, level=4, exp=(0, 4), lineup=war.war.lineup)
    with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(buy_exp=True)):
        assert war.war._llm_should_buy_exp(poor, 4, False) is False

    # LLM returns None -> 100% fallback to base
    with patch.object(war.war, "_llm_advise", return_value=None):
        assert war.war._llm_should_buy_exp(b, 4, True) is True
        assert war.war._llm_should_buy_exp(b, 4, False) is False


def test_plan_b_bench_sell_reorders_only_safe_candidates(war):
    war.llm.enable()
    u_a = policy.Unit("白露", False, True, stars=1)
    u_b = policy.Unit("寒鸦", False, True, stars=1)
    s_a = slot("bench", 0, u_a)
    s_b = slot("bench", 1, u_b)
    b = make_board(s_a, s_b, stage="2-3", gold=12, lineup=war.war.lineup)
    frame = page(Page.BOARD, stage="2-3", gold=12)

    with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(sell_bench=("寒鸦", "白露"))):
        ordered = war.war._llm_order_bench_sales(frame, b, [s_a, s_b], reason="off_roster")
    assert [s.unit.name for s in ordered] == ["寒鸦", "白露"]

    # Non-saleable / unknown names are ignored; set of slots stays identical
    with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(sell_bench=("那刻夏",))):
        ordered = war.war._llm_order_bench_sales(frame, b, [s_a, s_b], reason="off_roster")
    assert [s.unit.name for s in ordered] == ["白露", "寒鸦"]

    # None advice preserves original order
    with patch.object(war.war, "_llm_advise", return_value=None):
        ordered = war.war._llm_order_bench_sales(frame, b, [s_a, s_b], reason="off_roster")
    assert [s.unit.name for s in ordered] == ["白露", "寒鸦"]

    # Single candidate skips LLM entirely
    with patch.object(war.war, "_llm_advise") as mock_advise:
        assert war.war._llm_order_bench_sales(frame, b, [s_a], reason="off_roster") == [s_a]
    mock_advise.assert_not_called()


def test_plan_b_halo_refresh_bounds_and_plan_state_update(war):
    war.llm.enable()
    frame = page(Page.HALO, stage="2-1")
    frame.halo_title = lambda idx: ("光环甲", "光环乙")[idx]
    target = policy.Unit("那刻夏", True, False, stars=2)

    # LLM requests stop early
    with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(halo_refresh=False)):
        assert war.war._llm_should_refresh_halo(
            frame, attempt=0, refresh_limit=6, cost=2, remaining=5, gold=20, reserve=0, target=target,
        ) is False

    # LLM tunes halo_refresh_limit down to 2 -> attempt 2 stops
    with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(halo_refresh_limit=2)):
        assert war.war._llm_should_refresh_halo(
            frame, attempt=1, refresh_limit=6, cost=2, remaining=5, gold=20, reserve=0, target=target,
        ) is True
        assert war.war._llm_should_refresh_halo(
            frame, attempt=2, refresh_limit=6, cost=2, remaining=5, gold=20, reserve=0, target=target,
        ) is False

    # Hard refresh_limit cannot be exceeded even if LLM asks for 10
    with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(halo_refresh=True, halo_refresh_limit=10)):
        assert war.war._llm_should_refresh_halo(
            frame, attempt=6, refresh_limit=6, cost=2, remaining=5, gold=20, reserve=0, target=target,
        ) is False

    # Fallback to True when LLM returns None (including remaining=None for uncounted paid refreshes)
    with patch.object(war.war, "_llm_advise", return_value=None):
        assert war.war._llm_should_refresh_halo(
            frame, attempt=0, refresh_limit=6, cost=2, remaining=5, gold=20, reserve=0, target=target,
        ) is True
        assert war.war._llm_should_refresh_halo(
            frame, attempt=0, refresh_limit=6, cost=2, remaining=None, gold=20, reserve=0, target=target,
        ) is True

    # _llm_advise persists target_halos and plan_state into _llm_state
    with patch.object(cw_llm, "advise", return_value=cw_llm.Advice(
        prefer_halos=("光环甲",), plan="保留光环甲", gold_floor=15, economy_mode="save"
    )):
        war.war._llm_advise("halo", ["光环甲"], allowed={"prefer_halos": ("光环甲",)}, frame=frame)
    state = war.war._llm_state(frame)
    assert state["plan_state"]["target_halos"] == ["光环甲"]
    assert state["plan_state"]["gold_floor"] == 15
    assert state["plan_state"]["economy_mode"] == "save"


def test_plan_b_final_node_bypasses_gold_floor(war):
    war.llm.enable()
    war.war.mode = "overclock"
    war.war._llm_plan.gold_floor = 15

    # Overclock 3-5 is the final boss node: sticky gold_floor=15 must not block level-up or refresh
    boss_board = make_board(stage="3-5", gold=36, level=8, exp=(0, 36), lineup=war.war.lineup)
    boss_frame = page(Page.SHOP, stage="3-5", gold=36, shop_refresh_price=2)
    with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(plan="终局升人口")):
        assert war.war._llm_should_buy_exp(boss_board, 4, True) is True
    assert war.war._llm_should_refresh_shop(
        boss_frame, make_board(stage="3-5", gold=16, lineup=war.war.lineup), 2, 0, True,
        advice=cw_llm.Advice(plan="终局搜牌"),
    ) is True

    # Normal 3-5 is NOT final node: gold_floor still applies
    war.war.mode = "normal"
    with patch.object(war.war, "_llm_advise", return_value=cw_llm.Advice(plan="保留金币")):
        assert war.war._llm_should_buy_exp(boss_board, 4, True) is False


def test_plan_b_shop_same_page_dedupe_and_reset(war, monkeypatch):
    monkeypatch.setenv("M7A_CW_LLM_SHOP_GATE", "0")
    war.llm.enable()
    offer_a = policy.Offer("花火", 2, (470, 194), 0, front=True)
    offer_b = policy.Offer("星期日", 2, (740, 194), 1, front=True)
    b = make_board(stage="2-1", gold=20, lineup=war.war.lineup)
    frame_full = page(Page.SHOP, stage="2-1", gold=20, offers=(offer_a, offer_b), shop_refresh_price=2)
    frame_after_buy = page(Page.SHOP, stage="2-1", gold=18, offers=(offer_b,), shop_refresh_price=2)

    war.war._open_shop = lambda f: f
    war.war._settle_shop = lambda f: f
    war.war._close_shop = lambda f: page(Page.BOARD, stage="2-1", gold=f.gold)
    war.war._remember_catalog = lambda *args, **kwargs: None

    advice = cw_llm.Advice(prefer_characters=("花火", "星期日"), shop_refresh=False)
    with patch.object(war.war, "_llm_advise", return_value=advice) as mock_advise, \
         patch.object(policy, "shop_purchase", return_value=None):
        war.war._shop(frame_full, b, 0)
        war.war._shop(frame_after_buy, b, 0)
    assert mock_advise.call_count == 1

    # Different refresh index triggers a fresh LLM query
    with patch.object(war.war, "_llm_advise", return_value=advice) as mock_advise, \
         patch.object(policy, "shop_purchase", return_value=None):
        war.war._shop(frame_after_buy, b, 1)
    assert mock_advise.call_count == 1

    war.war._reset_match_state()
    assert war.war._llm_shop_page_cache is None

def test_shop_llm_gate_triggers_on_checkpoint_and_hp_anomaly(war, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.delenv("M7A_CW_LLM_SHOP_GATE", raising=False)
    monkeypatch.setenv("M7A_CW_LLM_HP_LOSS_THRESHOLD", "12")
    lineup = SimpleNamespace(search_levels=(7,), target_level=8)
    # 1) 常规回合且血量健康 -> 跳过 LLM
    b_ok = SimpleNamespace(stage="1-3", health=90, lineup=lineup)
    s_ok = SimpleNamespace(level=4, health=90)
    assert war.war._should_llm_intervene_shop(b_ok, s_ok, ()) == (False, "routine_shop_rule")
    # 2) 单回合扣血高于阈值 (90 -> 70, 扣 20 > 12) -> 触发
    b_drop = SimpleNamespace(stage="1-4", health=70, lineup=lineup)
    s_drop = SimpleNamespace(level=4, health=70)
    assert war.war._should_llm_intervene_shop(b_drop, s_drop, ()) == (True, "hp_loss:20>12")
    # 3) 低血量 (<= 40) -> 触发
    b_low = SimpleNamespace(stage="2-1", health=35, lineup=lineup)
    s_low = SimpleNamespace(level=5, health=35)
    war.war._llm_last_shop_hp = 40
    assert war.war._should_llm_intervene_shop(b_low, s_low, ()) == (True, "low_hp:35")
    # 4) 攻略检查点 (7级搜牌) -> 触发
    war.war._llm_last_shop_hp = 80
    b_ckpt = SimpleNamespace(stage="2-3", health=80, lineup=lineup)
    s_ckpt = SimpleNamespace(level=7, health=80)
    assert war.war._should_llm_intervene_shop(b_ckpt, s_ckpt, ()) == (True, "guide_checkpoint:L7")
    # 5) 显式关闭门控 -> 总是放行
    monkeypatch.setenv("M7A_CW_LLM_SHOP_GATE", "0")
    assert war.war._should_llm_intervene_shop(b_ok, s_ok, ()) == (True, "gate_disabled")

def test_llm_state_includes_guide_context_and_recent_issues(war):
    from types import SimpleNamespace
    lineup = SimpleNamespace(cores=("翡翠",), emblems=("奇兽花园星徽",), search_levels=(7,), target_level=8)
    war.war._set_guide_context(lineup, {"title": "7奇兽花园6仙舟舰队", "applied_in_game": True})
    war.war._record_action_issue("equip_recommend_not_opened", "克拉拉的装备推荐未打开", stage="3-5")
    war.war._record_action_issue("equip_recommend_not_opened", "克拉拉的装备推荐未打开(重试)", stage="3-5")
    state = war.war._llm_state(decision="shop")
    assert state["guide"]["title"] == "7奇兽花园6仙舟舰队"
    assert state["guide"]["cores"] == ["翡翠"]
    assert state["guide"]["applied_in_game"] is True
    assert len(state["recent_issues"]) == 1
    assert state["recent_issues"][0]["kind"] == "equip_recommend_not_opened"
    assert state["recent_issues"][0]["stage"] == "3-5"
