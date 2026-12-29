"""Tests for Currency Wars HTTP bridge unit_name/star backfill and scan_board."""

from types import SimpleNamespace

from tasks.weekly.currency_wars_bridge import CurrencyWarsBridge, _serialize_frame


def _make_frame(page="备战", stage="1-4", slots=()):
    return SimpleNamespace(
        page=page,
        stage=stage,
        squad_health=80,
        gold=20,
        level=4,
        capacity=4,
        texts=lambda: [],
        slots=lambda: slots,
        bench_slots=lambda: [s for s in slots if s.zone == "bench"],
        offers=lambda: [],
        reward_orbs=lambda: [],
    )


def test_serialize_frame_backfills_from_board_obj():
    raw_slots = [
        SimpleNamespace(zone="front", index=0, point=(745, 405), occupied=True, blocked=False),
        SimpleNamespace(zone="bench", index=0, point=(440, 912), occupied=True, blocked=False),
    ]
    board_obj = SimpleNamespace(
        stage="1-4",
        slots=[
            SimpleNamespace(zone="front", index=0, unit=SimpleNamespace(name="那刻夏", stars=2, equipment=1, has_halo=False)),
            SimpleNamespace(zone="bench", index=0, unit=SimpleNamespace(name="花火", stars=1, equipment=0, has_halo=False)),
        ],
    )
    state = _serialize_frame(_make_frame(slots=raw_slots), board_obj=board_obj)
    assert state["board"]["front"][0].startswith("0:745,405*那刻夏/2★")
    assert state["bench"][0].startswith("0:440,912*花火/1★")


def test_serialize_frame_backfills_from_readonly_war_cache():
    raw_slots = [
        SimpleNamespace(zone="front", index=0, point=(745, 405), occupied=True, blocked=False),
    ]
    war = SimpleNamespace(
        last_board=None,
        _cached_identity=lambda _f, _s: (None, "那刻夏", True),
        _card_stars=lambda _f, _s: 3,
    )
    state = _serialize_frame(_make_frame(slots=raw_slots), war=war)
    assert state["board"]["front"][0].startswith("0:745,405*那刻夏/3★")


def test_bridge_scan_board_action_calls_read_board():
    raw_slots = [
        SimpleNamespace(zone="front", index=0, point=(745, 405), occupied=True, blocked=False),
    ]
    frame = _make_frame(slots=raw_slots)
    board_obj = SimpleNamespace(
        stage="1-4",
        slots=[
            SimpleNamespace(zone="front", index=0, unit=SimpleNamespace(name="刻律德菈", stars=2, equipment=0, has_halo=False)),
        ],
    )
    called = []

    def fake_read_board(f):
        called.append(f)
        return f, board_obj

    war = SimpleNamespace(
        _observe=lambda: frame,
        _read_board=fake_read_board,
    )
    bridge = CurrencyWarsBridge(mock_mode=False)
    bridge._war = war
    res = bridge.act({"action": "scan_board"})
    assert res["ok"] is True
    assert res["action"] == "scan_board"
    assert len(called) == 1
    assert res["state"]["board"]["front"][0].startswith("0:745,405*刻律德菈/2★")


def test_bridge_suggest_returns_deterministic_sales_moves_and_economy():
    from tasks.weekly import currency_wars_strategy as cw_strategy

    lineup = cw_strategy.LINEUPS[cw_strategy.A820_ANAXA]
    board_obj = cw_strategy.Board(
        stage="2-1",
        gold=35,
        hp=75,
        used=2,
        capacity=3,
        level=4,
        exp=(0, 4),
        slots=(
            cw_strategy.Slot("front", 0, (745, 405), True, cw_strategy.Unit("那刻夏", True, False, 2, output=True, equipment=1)),
            cw_strategy.Slot("back", 0, (745, 620), True, cw_strategy.Unit("白露", False, True, 1, equipment=0)),
            cw_strategy.Slot("front", 1, (900, 405), False, None),
            cw_strategy.Slot("bench", 0, (440, 912), True, cw_strategy.Unit("花火", True, True, 1, equipment=0)),
            cw_strategy.Slot("bench", 1, (560, 912), False, None),
        ),
        lineup=lineup,
        final_node="3-7",
    )
    frame = _make_frame(page="备战", stage="2-1", slots=board_obj.slots)
    war = SimpleNamespace(
        lineup=lineup,
        default_strategy=False,
        last_board=board_obj,
        _observe=lambda: frame,
    )
    bridge = CurrencyWarsBridge(mock_mode=False)
    bridge._war = war
    res = bridge.suggest(scan=False)
    assert res["ok"] is True
    sug = res["suggestions"]
    assert sug["available"] is True
    assert sug["moves"] and sug["moves"][0]["unit"] == "花火"
    assert isinstance(sug["interest_reserve"], int)
    assert isinstance(sug["should_buy_exp"], bool)


def test_bridge_auto_prep_executes_orbs_sell_deploy_and_equip_in_order():
    from tasks.weekly import currency_wars_strategy as cw_strategy

    lineup = cw_strategy.LINEUPS[cw_strategy.A820_ANAXA]
    events = []
    initial_board = cw_strategy.Board(
        stage="2-1",
        gold=30,
        hp=80,
        used=1,
        capacity=2,
        level=4,
        exp=(0, 4),
        slots=(
            cw_strategy.Slot("front", 0, (745, 405), True, cw_strategy.Unit("那刻夏", True, False, 2, output=True, equipment=1)),
            cw_strategy.Slot("front", 1, (900, 405), False, None),
            cw_strategy.Slot("bench", 0, (440, 912), True, cw_strategy.Unit("花火", True, True, 1, equipment=0)),
            cw_strategy.Slot("bench", 1, (560, 912), False, None),
        ),
        lineup=lineup,
        final_node="3-7",
    )
    deployed_board = cw_strategy.Board(
        stage="2-1",
        gold=30,
        hp=80,
        used=2,
        capacity=2,
        level=4,
        exp=(0, 4),
        slots=(
            cw_strategy.Slot("front", 0, (745, 405), True, cw_strategy.Unit("那刻夏", True, False, 2, output=True, equipment=1)),
            cw_strategy.Slot("front", 1, (900, 405), True, cw_strategy.Unit("花火", True, True, 1, equipment=0)),
            cw_strategy.Slot("bench", 0, (440, 912), False, None),
            cw_strategy.Slot("bench", 1, (560, 912), False, None),
        ),
        lineup=lineup,
        final_node="3-7",
    )
    state_holder = {"board": initial_board}

    def make_cur_frame():
        f = _make_frame(page="备战", stage="2-1", slots=state_holder["board"].slots)
        f.reward_orbs = lambda: [(1500, 380)]
        return f

    def fake_drag(_f, _p1, _p2, **_kw):
        events.append("drag_orb")

    def fake_read_board(f):
        return f, state_holder["board"]

    def fake_move(f, _b, src, dst):
        events.append(f"move:{src.unit.name}")
        state_holder["board"] = deployed_board
        return f

    def fake_equip(f, _b):
        events.append("equip")
        return f

    war = SimpleNamespace(
        lineup=lineup,
        default_strategy=False,
        _observe=make_cur_frame,
        _drag=fake_drag,
        _read_board=fake_read_board,
        _move=fake_move,
        _equip=fake_equip,
    )
    bridge = CurrencyWarsBridge(mock_mode=False)
    bridge._war = war
    res = bridge.act({"action": "auto_prep"})
    assert res["ok"] is True
    assert events == ["drag_orb", "move:花火", "equip"]
    assert any(s.startswith("collect_orbs:") for s in res["steps"])
    assert any(s.startswith("move:花火:") for s in res["steps"])
    assert "equip:done" in res["steps"]

    # 非备战页安全拒绝
    war._observe = lambda: _make_frame(page="商店", stage="2-1")
    res_bad = bridge.act({"action": "auto_prep"})
    assert res_bad["ok"] is False
    assert "not on prep page" in res_bad["error"]
