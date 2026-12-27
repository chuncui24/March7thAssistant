# -*- coding: utf-8 -*-
"""dynamic_guide 热门攻略按羁绊/角色筛选与 CurrencyWars 接线单测。"""

from unittest.mock import MagicMock, patch

import pytest

import dynamic_guide as dg
from tasks.weekly import currency_wars as cw


def _poly(x1, y1, x2, y2):
    return ((x1, y1), (x2, y1), (x2, y2), (x1, y2))


def test_parse_guide_filter():
    f1 = dg.parse_guide_filter("bond", "5幻月游戏")
    assert f1 == dg.GuideFilter(kind="bond", name="幻月游戏", target_count=5)
    assert f1.tab_label == "羁绊"
    assert f1.summary() == "羁绊:5幻月游戏"

    f2 = dg.parse_guide_filter("羁绊", "  仙舟舰队  ")
    assert f2 == dg.GuideFilter(kind="bond", name="仙舟舰队", target_count=None)

    f3 = dg.parse_guide_filter("char", "景元")
    assert f3 == dg.GuideFilter(kind="character", name="景元", target_count=None)
    assert f3.tab_label == "角色"

    for bad in (
        (None, "幻月游戏"),
        ("bond", ""),
        ("bond", "   "),
        ("bond", "5\x01幻月游戏"),
        ("unknown", "幻月游戏"),
    ):
        assert dg.parse_guide_filter(*bad) is None


def test_find_lower_hot_tab_disambiguates_top_bar_and_subtab():
    texts = [
        ("热门攻略", _poly(650, 125, 860, 160)),   # 顶栏大 tab
        ("推荐攻略", _poly(80, 185, 220, 212)),    # 第二层子 tab 1
        ("热门攻略", _poly(360, 185, 480, 212)),   # 第二层子 tab 2
        ("收藏(1/20)", _poly(620, 185, 760, 212)),
    ]
    rect = dg._find_lower_hot_tab(texts)
    assert rect == (360.0, 185.0, 480.0, 212.0)

    # 无「推荐攻略」时仍能按 y > 165 命中下层 tab
    only_hot = [
        ("热门攻略", _poly(650, 125, 860, 160)),
        ("热门攻略", _poly(360, 185, 480, 212)),
    ]
    assert dg._find_lower_hot_tab(only_hot) == (360.0, 185.0, 480.0, 212.0)


def test_find_filter_button_anchors_to_recent_hot():
    texts = [("近期热门", _poly(120, 948, 260, 980))]
    rect = dg._find_filter_button(texts)
    assert rect[0] < 120 and rect[2] <= 105
    assert 935 <= rect[1] <= 948

    assert dg._find_filter_button([]) == dg.FILTER_BUTTON


def test_pick_guide_title_prefers_exact_tier_and_ignores_right_drawer():
    texts = [
        ("【3幻月游戏4追击】常规过渡 | 6级搜牌", _poly(70, 260, 620, 295)),
        ("【5幻月游戏2连击】幻月满羁绊 | 速升9级", _poly(70, 520, 620, 555)),
        ("【5幻月游戏】干扰文本在右侧", _poly(1350, 260, 1800, 295)),
    ]
    filt = dg.parse_guide_filter("bond", "5幻月游戏")
    title, rect = dg._pick_guide_title(texts, filt)
    assert title == "【5幻月游戏2连击】幻月满羁绊 | 速升9级"
    assert rect == (70.0, 520.0, 620.0, 555.0)

    # 无筛选时保持原行为：直接选第一条
    first_title, _ = dg._pick_guide_title(texts, None)
    assert first_title == "【3幻月游戏4追击】常规过渡 | 6级搜牌"

    # 不指定层级时，同分按热度（靠前）优先
    filt_any = dg.parse_guide_filter("bond", "幻月游戏")
    any_title, _ = dg._pick_guide_title(texts, filt_any)
    assert any_title == "【3幻月游戏4追击】常规过渡 | 6级搜牌"


def test_apply_hot_filter_scrolls_drawer_and_selects_target():
    auto = MagicMock()
    auto.screenshot_pos = (0, 0)
    auto.screenshot_scale_factor = 1.0
    auto.click_element_with_pos.return_value = True
    logger = MagicMock()

    initial = [
        ("热门攻略", _poly(650, 125, 860, 160)),
        ("推荐攻略", _poly(80, 185, 220, 212)),
        ("热门攻略", _poly(360, 185, 480, 212)),
    ]
    frames = iter([
        [("近期热门", _poly(120, 948, 260, 980))],
        [("当前已筛选条目82", _poly(1360, 80, 1650, 110)),
         ("角色", _poly(1400, 145, 1520, 175)),
         ("羁绊", _poly(1680, 145, 1800, 175))],
        [("仙舟舰队", _poly(1360, 260, 1540, 310))],  # 首次未见目标，触发滚动
        [("幻月游戏", _poly(1360, 340, 1540, 390))],  # 滚动后找到目标
        [("【5幻月游戏2连击】测试攻略", _poly(70, 260, 620, 295))],
    ])

    filt = dg.parse_guide_filter("bond", "5幻月游戏")
    with patch.object(dg, "_texts", side_effect=lambda _a: next(frames)), \
         patch.object(dg.time, "sleep"):
        result = dg._apply_hot_filter(auto, logger, initial, filt)

    assert result is not None
    assert any("5幻月游戏" in t for t, _ in result)
    assert auto.mouse_scroll.call_count == 1


def test_apply_hot_filter_returns_none_when_target_missing():
    auto = MagicMock()
    auto.screenshot_pos = (0, 0)
    auto.screenshot_scale_factor = 1.0
    auto.click_element_with_pos.return_value = True
    logger = MagicMock()

    initial = [
        ("推荐攻略", _poly(80, 185, 220, 212)),
        ("热门攻略", _poly(360, 185, 480, 212)),
    ]
    drawer_without_target = [
        ("当前已筛选条目82", _poly(1360, 80, 1650, 110)),
        ("角色", _poly(1400, 145, 1520, 175)),
        ("羁绊", _poly(1680, 145, 1800, 175)),
        ("仙舟舰队", _poly(1360, 260, 1540, 310)),
    ]
    frames = iter([
        [("近期热门", _poly(120, 948, 260, 980))],
        drawer_without_target,
        drawer_without_target,
        drawer_without_target,
        drawer_without_target,
        drawer_without_target,
        drawer_without_target,
    ])
    filt = dg.parse_guide_filter("bond", "不存在的羁绊")
    with patch.object(dg, "_texts", side_effect=lambda _a: next(frames)), \
         patch.object(dg.time, "sleep"):
        result = dg._apply_hot_filter(auto, logger, initial, filt)

    assert result is None


def test_currency_wars_inmatch_guide_filter_and_auto_enable(monkeypatch):
    monkeypatch.delenv("M7A_INMATCH_GUIDE", raising=False)
    monkeypatch.delenv("M7A_INMATCH_GUIDE_BOND", raising=False)
    monkeypatch.delenv("M7A_INMATCH_GUIDE_CHAR", raising=False)

    with patch.object(cw.cfg, "get_value", side_effect=lambda k, d=None: d):
        assert cw.CurrencyWars._inmatch_guide_filter() is None
        assert cw.CurrencyWars._inmatch_guide_enabled() is False

        monkeypatch.setenv("M7A_INMATCH_GUIDE_BOND", "5幻月游戏")
        filt = cw.CurrencyWars._inmatch_guide_filter()
        assert filt == dg.GuideFilter(kind="bond", name="幻月游戏", target_count=5)
        assert cw.CurrencyWars._inmatch_guide_enabled() is True

        # 显式 M7A_INMATCH_GUIDE=0 仍可强制关闭
        monkeypatch.setenv("M7A_INMATCH_GUIDE", "0")
        assert cw.CurrencyWars._inmatch_guide_enabled() is False

        monkeypatch.delenv("M7A_INMATCH_GUIDE")
        monkeypatch.delenv("M7A_INMATCH_GUIDE_BOND")
        monkeypatch.setenv("M7A_INMATCH_GUIDE_CHAR", "景元")
        assert cw.CurrencyWars._inmatch_guide_filter() == dg.GuideFilter(kind="character", name="景元")
        assert cw.CurrencyWars._inmatch_guide_enabled() is True


def test_apply_hot_filter_polls_lower_hot_tab_when_first_frame_misses():
    """复现 19:45:18 首帧漏字「热门攻略」、0.56s 后恢复的实机场景。"""
    auto = MagicMock()
    auto.screenshot_pos = (0, 0)
    auto.screenshot_scale_factor = 1.0
    auto.click_element_with_pos.return_value = True
    logger = MagicMock()

    initial_missing_hot = [
        ("货币战争", _poly(80, 40, 220, 80)),
        ("推荐攻略", _poly(80, 185, 220, 212)),
        ("收藏（1/20）", _poly(620, 185, 760, 212)),
        ("【6连击3奇兽花园】常规推荐", _poly(70, 260, 620, 295)),
    ]
    frames = iter([
        [
            ("热门攻略", _poly(650, 125, 860, 160)),
            ("推荐攻略", _poly(80, 185, 220, 212)),
            ("热门攻略", _poly(360, 185, 480, 212)),
            ("收藏（1/20）", _poly(620, 185, 760, 212)),
        ],
        [("近期热门", _poly(120, 948, 260, 980))],
        [("当前已筛选条目82", _poly(1360, 80, 1650, 110)),
         ("角色", _poly(1400, 145, 1520, 175)),
         ("羁绊", _poly(1680, 145, 1800, 175))],
        [("幻月游戏", _poly(1360, 340, 1540, 390))],
        [("【5幻月游戏2连击】测试攻略", _poly(70, 260, 620, 295))],
    ])

    filt = dg.parse_guide_filter("bond", "5幻月游戏")
    with patch.object(dg, "_texts", side_effect=lambda _a: next(frames)), \
         patch.object(dg.time, "sleep"):
        result = dg._apply_hot_filter(auto, logger, initial_missing_hot, filt)

    assert result is not None
    assert any("5幻月游戏" in t for t, _ in result)


def test_fallback_lower_hot_tab_geometry():
    texts_both = [
        ("推荐攻略", _poly(80, 185, 220, 212)),
        ("收藏（1/20）", _poly(620, 185, 760, 212)),
    ]
    rect = dg._fallback_lower_hot_tab(texts_both)
    assert rect is not None
    mid_x = (rect[0] + rect[2]) / 2.0
    assert 380 <= mid_x <= 460
    assert rect[1] == 185.0 and rect[3] == 212.0

    texts_rec_only = [("推荐攻略", _poly(80, 185, 220, 212))]
    rect2 = dg._fallback_lower_hot_tab(texts_rec_only)
    assert rect2 == (340.0, 185.0, 480.0, 212.0)

    assert dg._fallback_lower_hot_tab([]) is None


def test_explicit_guide_filter_allows_1_1_resume_trigger():
    import inspect
    source = inspect.getsource(cw.CurrencyWars.start)
    assert "self._start_match_sent or guide_filter is not None" in source


def test_find_apply_button_and_confirm_button():
    texts = [
        ("攻略详情", _poly(80, 40, 220, 80)),
        ("使用", _poly(1200, 900, 1280, 940)),
        ("应用攻略", _poly(1580, 950, 1760, 1000)),
    ]
    label, rect = dg._find_apply_button(texts)
    assert label == "应用攻略"
    assert rect == (1580.0, 950.0, 1760.0, 1000.0)

    already = [("已应用", _poly(1580, 950, 1760, 1000))]
    assert dg._find_apply_button(already)[0] == "already_applied"
    assert dg._find_apply_button([("无按钮", _poly(10, 10, 50, 30))]) == (None, None)

    # 非弹窗画面不误点「确认」
    assert dg._find_confirm_button([("确认", _poly(900, 600, 1020, 650))]) is None
    modal = [
        ("是否覆盖当前已应用的攻略？", _poly(680, 440, 1240, 490)),
        ("取消", _poly(760, 600, 880, 650)),
        ("确定", _poly(1040, 600, 1160, 650)),
    ]
    assert dg._find_confirm_button(modal) == (1040.0, 600.0, 1160.0, 650.0)


def test_apply_guide_in_game_handles_confirm_popup_and_already_applied():
    auto = MagicMock()
    logger = MagicMock()

    # 已应用则不点击
    assert dg._apply_guide_in_game(auto, logger, [("已应用", _poly(1580, 950, 1760, 1000))]) is True
    auto.click_element_with_pos.assert_not_called()

    # 点击「应用攻略」后出现确认弹窗，点击「确定」
    detail = [("应用攻略", _poly(1580, 950, 1760, 1000))]
    modal = [
        ("是否覆盖当前攻略？", _poly(700, 440, 1220, 490)),
        ("取消", _poly(760, 600, 880, 650)),
        ("确定", _poly(1040, 600, 1160, 650)),
    ]
    with patch.object(dg, "_click", return_value=True) as mock_click, \
         patch.object(dg, "_texts", return_value=modal), \
         patch.object(dg.time, "sleep"):
        assert dg._apply_guide_in_game(auto, logger, detail) is True
    assert mock_click.call_count == 2
    assert mock_click.call_args_list[0].args[1][0] == 1575.0
    assert mock_click.call_args_list[1].args[1][0] == 1035.0

    # 找不到按钮仅返回 False，不抛异常
    assert dg._apply_guide_in_game(auto, logger, [("攻略详情", _poly(80, 40, 220, 80))]) is False


def test_apply_guide_in_game_closes_equip_track_modal():
    auto = MagicMock()
    logger = MagicMock()
    detail = [("应用攻略", _poly(1620, 970, 1880, 1030))]
    equip_modal = [
        ("装备追踪", _poly(553, 252, 687, 289)),
        ("追踪", _poly(1235, 437, 1287, 466)),
        ("追踪", _poly(1235, 557, 1287, 586)),
    ]
    after_close = [("取消应用", _poly(1708, 978, 1798, 1005))]
    frames = iter([equip_modal, after_close])

    with patch.object(dg, "_click", return_value=True) as mock_click, \
         patch.object(dg, "_texts", side_effect=lambda _a: next(frames)), \
         patch.object(dg.time, "sleep"):
        assert dg._apply_guide_in_game(auto, logger, detail) is True

    # 1 次点「应用攻略」+ 2 次点「追踪」+ 1 次点右上角 X 关闭
    assert mock_click.call_count == 4
    assert mock_click.call_args_list[1].args[1] == (1225.0, 427.0, 1297.0, 476.0)
    assert mock_click.call_args_list[2].args[1] == (1225.0, 547.0, 1297.0, 596.0)
    assert mock_click.call_args_list[3].args[1] == dg.EQUIP_TRACK_CLOSE
    auto.press_key.assert_not_called()

    # 若 X 未关闭弹窗，兜底按 Esc
    auto2 = MagicMock()
    frames2 = iter([equip_modal, equip_modal, after_close])
    with patch.object(dg, "_click", return_value=True), \
         patch.object(dg, "_texts", side_effect=lambda _a: next(frames2)), \
         patch.object(dg.time, "sleep"):
        assert dg._apply_guide_in_game(auto2, logger, detail, track_equip=False) is True
    auto2.press_key.assert_called_once_with("esc")

    # 备战页右上角「装备追踪中」状态条绝不能被误判为「装备追踪」弹窗
    battle_with_tracking = [
        ("备战阶段", _poly(246, 58, 335, 84)),
        ("装备追踪中", _poly(1716, 115, 1783, 140)),
        ("商店", _poly(1600, 960, 1650, 995)),
    ]
    assert dg._is_equip_track_modal(battle_with_tracking) is False
    assert dg._is_equip_track_modal(equip_modal) is True


def test_derive_guide_emblems_and_parse_operation():
    bonds = [
        {"name": "欢愉", "target": 6, "thresholds": [3, 5, 6, 8]},
        {"name": "幻月游戏·经验", "target": 5, "thresholds": [3, 5, 7, 10]},
        {"name": "星核猎手", "target": 0, "thresholds": [2, 3, 5, 7]},
    ]
    filt = dg.parse_guide_filter("bond", "5幻月游戏")
    assert dg._derive_guide_emblems(bonds, guide_filter=filt) == (
        "幻月游戏星徽", "欢愉星徽", "星核猎手星徽",
    )
    assert dg._derive_guide_emblems(bonds, guide_filter=None) == (
        "欢愉星徽", "幻月游戏星徽", "星核猎手星徽",
    )

    texts = [
        ("速升8级", _poly(625, 123, 718, 151)),
        ("运营思路", _poly(910, 740, 1010, 765)),
        ("开局找幻月游戏和欢愉卡，然后卡利息上七开始搜银狼", _poly(70, 790, 1800, 825)),
        ("菜，无限扩大羁绊数", _poly(70, 830, 350, 860)),
        ("主角光环推荐", _poly(880, 910, 1040, 940)),
    ]
    op_text = dg._extract_operation_text(texts)
    assert "无限扩大羁绊数" in op_text and "速升8级" in op_text
    assert dg._parse_operation(op_text)["three_star_level"] == 7
    assert dg._parse_operation("速升8级 正常过渡")["three_star_level"] == 8


def test_inmatch_guide_apply_enabled_env_and_auto_enable(monkeypatch):
    monkeypatch.delenv("M7A_INMATCH_GUIDE", raising=False)
    monkeypatch.delenv("M7A_INMATCH_GUIDE_BOND", raising=False)
    monkeypatch.delenv("M7A_INMATCH_GUIDE_CHAR", raising=False)
    monkeypatch.delenv("M7A_INMATCH_GUIDE_APPLY", raising=False)
    assert cw.CurrencyWars._inmatch_guide_apply_enabled() is False

    for truthy in ("1", "true", "yes", "on"):
        monkeypatch.setenv("M7A_INMATCH_GUIDE_APPLY", truthy)
        assert cw.CurrencyWars._inmatch_guide_apply_enabled() is True
        assert cw.CurrencyWars._inmatch_guide_enabled() is True

    for falsy in ("", "0", "false", "no", "off"):
        monkeypatch.setenv("M7A_INMATCH_GUIDE_APPLY", falsy)
        assert cw.CurrencyWars._inmatch_guide_apply_enabled() is False

    # 显式 M7A_INMATCH_GUIDE=0 仍优先关闭
    monkeypatch.setenv("M7A_INMATCH_GUIDE_APPLY", "1")
    monkeypatch.setenv("M7A_INMATCH_GUIDE", "0")
    assert cw.CurrencyWars._inmatch_guide_enabled() is False


def test_offer_recommended_hsv_detection_and_quadrant_symmetry():
    import numpy as np
    from PIL import Image
    from tasks.weekly import currency_wars_ui as ui

    canvas = np.full((1080, 1920, 3), 180, dtype=np.uint8)
    x3 = 367 + 269 * 3
    # 第 4 栏左上角：四象限深色圆底 + 高饱和橙色书标
    canvas[61:114, x3 + 7:x3 + 60] = (30, 30, 30)
    canvas[72:102, x3 + 18:x3 + 48] = (255, 130, 15)

    # 第 2 栏左上角：只有单侧亮橙色头发（无四象限深底），不应误报
    x1 = 367 + 269 * 1
    canvas[61:114, x1 + 7:x1 + 60] = (255, 130, 15)

    frame = ui.Frame(Image.fromarray(canvas), None)
    assert frame.offer_recommended(x3) is True
    assert frame.offer_recommended(x1) is False
    assert frame.offer_recommended(367) is False
    assert frame.recommended_offer_columns == frozenset({3})


def test_inventory_column_detects_partial_tracking_banner():
    import numpy as np
    from PIL import Image
    from tasks.weekly import currency_wars_ui as ui

    canvas = np.zeros((1080, 1920, 3), dtype=np.uint8)
    # 在 y=271（追踪条下移后的第 1 格）画清晰上下水平边框
    canvas[271 - 35:271 - 32, 1815:1874] = 220
    canvas[271 + 34:271 + 37, 1815:1874] = 220

    frame = ui.Frame(Image.fromarray(canvas), None)
    frame.__dict__["labels"] = (ui.Label("追踪中", (1750, 128)),)
    assert frame.inventory_items() == ((1844, 271),)


def test_absorb_native_recommended_offers_integrates_with_shop_and_off_roster():
    from tasks.weekly import currency_wars_strategy as strategy

    base_lineup = strategy.Lineup(
        cores=("银狼LV.999",),
        front=("银狼LV.999", "花火"),
        back=("真珠",),
        stars=(("银狼LV.999", 3),),
        compatible_front=frozenset(("银狼LV.999", "花火")),
        guide_front=frozenset(("银狼LV.999", "花火")),
        combo=frozenset(("银狼LV.999", "花火", "真珠")),
    )
    war = cw.CurrencyWars()
    war.lineup = base_lineup
    war.default_strategy = False

    slots = (
        strategy.Slot("front", 0, (735, 405), True, strategy.Unit("银狼LV.999", 1, True, True)),
        strategy.Slot("front", 1, (875, 405), False, None),
        strategy.Slot("back", 0, (735, 670), False, None),
        strategy.Slot("bench", 0, (389, 910), False, None),
        strategy.Slot("bench", 1, (513, 910), False, None),
    )
    board = strategy.Board(
        stage="1-2", gold=17, hp=100, used=1, capacity=4, level=4, exp=(2, 6),
        slots=slots, lineup=base_lineup,
    )
    offers = (
        strategy.Offer("三月七", 1, (473, 194), 0, False, True),
        strategy.Offer("绯英", 2, (1280, 194), 3, True, True),
    )
    fake_frame = MagicMock()
    fake_frame.recommended_offer_columns = frozenset({3})

    updated_board, updated_shop = war._absorb_native_recommended_offers(fake_frame, board, board, offers)
    assert "绯英" in war.lineup.preferences
    assert "绯英" in updated_shop.lineup.front
    assert "绯英" in updated_shop.lineup.key_supports

    # 统一由 shop_purchase 决定购买（遵守金币/备战位规则）
    chosen = strategy.shop_purchase(updated_shop, offers)
    assert chosen is not None and chosen.name == "绯英"

    # 买入后在备战席不会被 off_roster_bench 误卖
    after_buy = strategy.Board(
        stage="1-2", gold=15, hp=100, used=1, capacity=4, level=4, exp=(2, 6),
        slots=(
            *slots[:3],
            strategy.Slot("bench", 0, (389, 910), True, strategy.Unit("绯英", 1, True, True, equipment=0)),
            slots[4],
        ),
        lineup=war.lineup,
    )
    assert strategy.off_roster_bench(after_buy) == ()

    # 备战席满且不能合成时，shop_purchase 仍安全拒绝（不会强买报错）
    full_bench = strategy.Board(
        stage="1-2", gold=17, hp=100, used=4, capacity=4, level=4, exp=(2, 6),
        slots=(
            strategy.Slot("front", 0, (735, 405), True, strategy.Unit("银狼LV.999", 1, True, True)),
            strategy.Slot("bench", 0, (389, 910), True, strategy.Unit("花火", 1, True, True)),
        ),
        lineup=war.lineup,
    )
    assert strategy.shop_purchase(full_bench, offers) is None


def test_parse_guide_filter_code_and_mine():
    fc = dg.parse_guide_filter("code", "【7奇兽花园】##abc123==##")
    assert fc == dg.GuideFilter(kind="code", name="【7奇兽花园】##abc123==##", target_count=None)
    assert fc.summary() == "攻略码:【7奇兽花园】##abc123==##"

    fm_idx = dg.parse_guide_filter("mine", "2")
    assert fm_idx == dg.GuideFilter(kind="mine", name="2", target_count=2)
    assert fm_idx.summary() == "我的阵容:2"

    fm_kw = dg.parse_guide_filter("我的阵容", "幻月游戏")
    assert fm_kw == dg.GuideFilter(kind="mine", name="幻月游戏", target_count=None)
    assert fm_kw.summary() == "我的阵容:幻月游戏"

    assert dg.parse_guide_filter("code", "   ") is None
    assert dg.parse_guide_filter("mine", "bad\x01name") is None


def test_import_guide_code_success_and_invalid_toast():
    auto = MagicMock()
    auto.click_element.return_value = True
    auto.screenshot.copy.return_value = "DETAIL_IMG"
    logger = MagicMock()
    fake_ctrl = MagicMock()
    fake_ctrl.copy.return_value = True

    initial = [
        ("热门攻略", _poly(650, 125, 860, 160)),
        ("输入攻略码", _poly(1380, 950, 1560, 1000)),
    ]
    modal = [
        ("输入攻略码", _poly(860, 300, 1060, 345)),
        ("取消", _poly(560, 720, 760, 770)),
        ("确认", _poly(1020, 720, 1220, 770)),
    ]
    detail = [
        ("攻略详情", _poly(106, 66, 206, 93)),
        ("应用攻略", _poly(1620, 970, 1880, 1030)),
    ]

    # 成功路径
    frames_ok = iter([modal, modal, detail])
    with patch("module.game.get_game_controller", return_value=fake_ctrl), \
         patch.object(dg, "_click", return_value=True) as mock_click, \
         patch.object(dg, "_texts", side_effect=lambda _a: next(frames_ok)), \
         patch.object(dg.time, "sleep"):
        result = dg._import_guide_code(auto, logger, initial, "CODE_OK")
    assert result is not None and result[1] == "DETAIL_IMG"
    fake_ctrl.copy.assert_called_once_with("CODE_OK")
    assert mock_click.call_count == 2

    # 失败路径：游戏弹出「无法识别攻略码，请确认后重试」→ 点取消并返回 None
    invalid_toast = [
        ("无法识别攻略码，请确认后重试", _poly(760, 260, 1160, 295)),
        ("输入攻略码", _poly(860, 300, 1060, 345)),
        ("取消", _poly(560, 720, 760, 770)),
        ("确认", _poly(1020, 720, 1220, 770)),
    ]
    frames_bad = iter([modal, modal, invalid_toast])
    with patch("module.game.get_game_controller", return_value=fake_ctrl), \
         patch.object(dg, "_click", return_value=True) as mock_click2, \
         patch.object(dg, "_texts", side_effect=lambda _a: next(frames_bad)), \
         patch.object(dg.time, "sleep"):
        result_bad = dg._import_guide_code(auto, logger, initial, "CODE_BAD")
    assert result_bad is None
    logger.error.assert_called_once()
    assert mock_click2.call_args_list[-1].args[1] == (555.0, 715.0, 765.0, 775.0)


def test_pick_my_lineup_action_by_index_and_keyword():
    texts = [
        ("【7奇兽花园6仙舟舰队】逃课图鉴", _poly(120, 210, 620, 245)),
        ("应用中", _poly(1680, 210, 1800, 245)),
        ("取消应用", _poly(1640, 290, 1820, 330)),
        ("【1巡海游侠7幻月游戏】七幻月游戏", _poly(120, 420, 620, 455)),
        ("应用阵容", _poly(1640, 490, 1820, 530)),
    ]
    f1 = dg.parse_guide_filter("mine", "1")
    assert dg._pick_my_lineup_action(texts, f1)[0] == "already_applied"

    f2 = dg.parse_guide_filter("mine", "幻月游戏")
    status, rect = dg._pick_my_lineup_action(texts, f2)
    assert status == "apply"
    assert rect == (1640.0, 490.0, 1820.0, 530.0)

    f_miss = dg.parse_guide_filter("mine", "不存在")
    assert dg._pick_my_lineup_action(texts, f_miss) == (None, None)

def test_trailblazer_nickname_excluded_and_path_hook_reserved(monkeypatch):
    from tasks.weekly import currency_wars_strategy as strategy
    monkeypatch.setenv("M7A_CW_TRAILBLAZER_NAME", "TestTB,AltTB")
    monkeypatch.setenv("M7A_CW_TRAILBLAZER_PATH", "记忆")
    monkeypatch.setenv("M7A_CW_MARCH7TH_PATH", "巡猎")
    base_lineup = strategy.Lineup(
        cores=("绯英",), front=("绯英",), back=(), stars=(("绯英", 3),),
        compatible_front=frozenset(("绯英",)), guide_front=frozenset(("绯英",)),
        combo=frozenset(("绯英",)),
    )
    war = cw.CurrencyWars()
    war.lineup = base_lineup
    war.default_strategy = False
    assert war._is_excluded_trailblazer_name("TestTB") is True
    assert war._is_excluded_trailblazer_name("绯英") is False
    assert war._role_path_overrides() == {"开拓者": "记忆", "三月七": "巡猎"}
    slots = (strategy.Slot("bench", 0, (389, 910), False, None),)
    board = strategy.Board(stage="1-2", gold=20, hp=100, used=0, capacity=4, level=4, exp=(2, 6), slots=slots, lineup=base_lineup)
    offers = (strategy.Offer("TestTB", 2, (1280, 194), 3, True, True),)
    fake_frame = MagicMock()
    fake_frame.recommended_offer_columns = frozenset({3})
    _, updated_shop = war._absorb_native_recommended_offers(fake_frame, board, board, offers)
    assert "TestTB" not in updated_shop.lineup.preferences


def test_apply_inmatch_guide_mine_refreshes_lineup(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setenv("M7A_INMATCH_GUIDE_MINE", "2")
    for k in ("M7A_INMATCH_GUIDE_CODE", "M7A_INMATCH_GUIDE_BOND", "M7A_INMATCH_GUIDE_CHAR"): 
        monkeypatch.delenv(k, raising=False)
    war = cw.CurrencyWars()
    war.default_strategy = True
    war.slot_cache["old"] = "x"
    war.equipment_checks["old"] = "y"
    war.equipment_focus = "那刻夏"
    fresh_lineup = SimpleNamespace(cores=("翡翠",), emblems=())
    fake_frame = MagicMock()
    war._observe = MagicMock(return_value=fake_frame)
    with patch("dynamic_guide.apply_my_lineup", return_value=True) as mock_apply, \
         patch("dynamic_guide.read_and_build_lineup", return_value=(fresh_lineup, {"title": "我的阵容2"})) as mock_read:
        out = war._apply_inmatch_guide(fake_frame)
    assert out is fake_frame
    assert mock_apply.call_count == 1
    mock_read.assert_called_once()
    assert war.lineup is fresh_lineup
    assert war.default_strategy is False
    assert war.slot_cache == {}
    assert war.equipment_checks == {}
    assert war.equipment_focus is None
