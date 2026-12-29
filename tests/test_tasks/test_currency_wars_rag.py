"""货币战争轻量本地 RAG 检索器与 LLM 叠加层裁剪的单元测试。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tasks.weekly import currency_wars_llm as cw_llm
from tasks.weekly import currency_wars_rag as cw_rag


REAL_INDEX_DIR = ROOT / "userdata" / "cw_rag"
SECRET = "sk-test-rag-dummy-0001"


class CurrencyWarsRagTests(unittest.TestCase):
    def setUp(self):
        self._saved_env = {
            k: v
            for k, v in os.environ.items()
            if k.startswith("M7A_CW_RAG_")
            or k.startswith("M7A_CW_LLM_")
            or k == "M7A_CW_TRAILBLAZER_NAME"
        }
        for key in list(self._saved_env):
            os.environ.pop(key, None)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        os.environ["M7A_CW_LLM_ENV_FILE"] = str(Path(self._tmp.name) / ".env")
        if REAL_INDEX_DIR.is_dir():
            os.environ["M7A_CW_RAG_DIR"] = str(REAL_INDEX_DIR)
        cw_rag.reset_cache()
        cw_llm.reset_runtime()
        self.addCleanup(self._restore)

    def _restore(self):
        cw_rag.reset_cache()
        cw_llm.reset_runtime()
        for key in list(os.environ):
            if (
                key.startswith("M7A_CW_RAG_")
                or key.startswith("M7A_CW_LLM_")
                or key == "M7A_CW_TRAILBLAZER_NAME"
            ):
                os.environ.pop(key, None)
        os.environ.update(self._saved_env)

    def _require_real_index(self):
        if not REAL_INDEX_DIR.is_dir():
            self.skipTest("userdata/cw_rag 索引不存在")

    def test_disabled_missing_and_corrupt_index_degrade_silently(self):
        # 显式关闭
        os.environ["M7A_CW_RAG_ENABLED"] = "0"
        ctx, stats = cw_rag.retrieve("shop", {}, [{"name": "那刻夏"}])
        self.assertEqual(ctx, {})
        self.assertFalse(stats["enabled"])
        self.assertEqual(stats["reason"], "disabled")
        self.assertEqual(cw_rag.index_version(), "disabled")

        # 目录缺失
        os.environ["M7A_CW_RAG_ENABLED"] = "1"
        os.environ["M7A_CW_RAG_DIR"] = str(Path(self._tmp.name) / "nonexistent")
        cw_rag.reset_cache()
        ctx, stats = cw_rag.retrieve("shop", {}, [{"name": "那刻夏"}])
        self.assertEqual(ctx, {})
        self.assertFalse(stats["enabled"])
        self.assertEqual(stats["reason"], "index_missing")
        self.assertEqual(cw_rag.index_version(), "unavailable")

        # JSON 损坏
        corrupt_dir = Path(self._tmp.name) / "corrupt"
        corrupt_dir.mkdir()
        for filename in cw_rag.INDEX_FILES:
            (corrupt_dir / filename).write_text("{broken json", encoding="utf-8")
        os.environ["M7A_CW_RAG_DIR"] = str(corrupt_dir)
        cw_rag.reset_cache()
        ctx, stats = cw_rag.retrieve("shop", {}, [{"name": "那刻夏"}])
        self.assertEqual(ctx, {})
        self.assertFalse(stats["enabled"])
        self.assertEqual(stats["reason"], "index_corrupt")

    def test_index_load_and_version(self):
        self._require_real_index()
        ver1 = cw_rag.index_version()
        ver2 = cw_rag.index_version()
        self.assertTrue(ver1.startswith("4.8.51-S2:"))
        self.assertEqual(ver1, ver2)

    def test_three_tier_matching_and_ocr_fuzzy(self):
        self._require_real_index()
        # 精确、归一化（· -> •）、模糊（知更鸟·晴哥 -> 知更鸟•晴歌，ratio=0.80）
        ctx, stats = cw_rag.retrieve(
            "shop",
            {},
            [
                {"name": "那刻夏"},
                {"name": "丹恒 · 饮月"},
                {"name": "知更鸟·晴哥"},
                {"name": "未知角色XYZ"},
            ],
        )
        self.assertTrue(stats["enabled"])
        self.assertEqual(stats["hits"], 3)
        self.assertEqual(stats["misses"], 1)
        names = [c["name"] for c in ctx["candidates"]]
        self.assertEqual(names, ["那刻夏", "丹恒 · 饮月", "知更鸟·晴哥"])
        # 模糊命中与精确条目一致（知更鸟•晴歌：2费、含能量）
        self.assertEqual(ctx["candidates"][2]["cost"], 2)
        self.assertIn("能量", ctx["candidates"][2]["traits"])

        # 保留 '+' 以区分常规版与强化版
        aug_ctx, aug_stats = cw_rag.retrieve(
            "investment",
            {},
            [{"name": "特战资金"}, {"name": "特战资金+"}],
        )
        self.assertEqual(aug_stats["hits"], 2)
        effects = {c["name"]: c["effect"] for c in aug_ctx["candidates"]}
        self.assertIn("7", effects["特战资金"])
        self.assertIn("11", effects["特战资金+"])

        # 短未知串不会误触发模糊匹配
        short_ctx, short_stats = cw_rag.retrieve("shop", {}, [{"name": "甲"}])
        self.assertEqual(short_ctx, {})
        self.assertEqual(short_stats["hits"], 0)
        self.assertEqual(short_stats["misses"], 1)

    def test_trailblazer_alias_env_and_fallback(self):
        self._require_real_index()
        # 未设置自定义昵称时，字面“开拓者”可匹配，自定义名忽略不报错
        ctx_unset, stats_unset = cw_rag.retrieve(
            "shop",
            {},
            [{"name": "开拓者"}, {"name": "测试玩家甲"}],
        )
        self.assertEqual(stats_unset["hits"], 1)
        self.assertEqual(stats_unset["misses"], 1)
        self.assertEqual(ctx_unset["candidates"][0]["cost"], 3)
        self.assertIn("开拓银轨", ctx_unset["candidates"][0]["traits"])
        self.assertIn("能量", ctx_unset["candidates"][0]["traits"])

        # 显式设置 M7A_CW_TRAILBLAZER_NAME（支持逗号分隔）
        os.environ["M7A_CW_TRAILBLAZER_NAME"] = "测试玩家甲，测试玩家乙"
        ctx_set, stats_set = cw_rag.retrieve(
            "protagonist",
            {"field": [{"name": "测试玩家甲"}, {"name": "藿藿"}]},
            [{"name": "测试玩家乙"}],
        )
        self.assertEqual(stats_set["hits"], 1)
        self.assertEqual(ctx_set["candidates"][0]["pos"], "后/前")
        # 能量阈值 [2, 4, 6]，2 人已激活且显示 2/4
        self.assertTrue(any(p.startswith("能量:2/4") for p in ctx_set.get("trait_progress", [])))

    def test_all_14_decision_routes(self):
        self._require_real_index()
        field_combo5 = {
            "field": [
                {"name": "白露"},
                {"name": "寒鸦"},
                {"name": "星期日"},
                {"name": "阿格莱雅"},
                {"name": "那刻夏"},
                {"name": "那刻夏"},  # 重复角色不应重复计入羁绊人数
            ],
            "lineup": {"cores": ["那刻夏"]},
        }

        # 1-2: halo / halo_refresh
        for dec in ("halo", "halo_refresh"):
            ctx, stats = cw_rag.retrieve(dec, field_combo5, [{"name": "灵魂打击者"}, {"name": "三项冠军"}])
            self.assertTrue(stats["enabled"])
            self.assertEqual(stats["hits"], 2)
            by_name = {c["name"]: c for c in ctx["candidates"]}
            self.assertTrue(by_name["灵魂打击者"].get("enemy_buff"))
            self.assertIn("那刻夏", by_name["灵魂打击者"].get("rec_for", []))

        # 3: environment
        env_ctx, env_stats = cw_rag.retrieve("environment", {}, [{"name": "火药味"}, {"name": "连击概念股"}])
        self.assertEqual(env_stats["hits"], 2)
        self.assertTrue(all("effect" in c for c in env_ctx["candidates"]))

        # 4-5: investment / choice（支持 augments + buffs 回退）
        for dec in ("investment", "choice"):
            inv_ctx, inv_stats = cw_rag.retrieve(
                dec, field_combo5,
                [{"name": "特战资金"}, {"name": "连击概念股"}, {"name": "增发货币"}],
            )
            self.assertEqual(inv_stats["hits"], 3)
            kinds = {c["name"]: c["kind"] for c in inv_ctx["candidates"]}
            self.assertEqual(kinds["特战资金"], "augment")
            self.assertEqual(kinds["连击概念股"], "buff")
            self.assertIn("连击:5/6(差1)", inv_ctx.get("active_traits", []))

        # 6-8: shop / recruit / protagonist
        for dec in ("shop", "recruit", "protagonist"):
            role_ctx, role_stats = cw_rag.retrieve(dec, field_combo5, [{"name": "刻律德菈"}])
            self.assertEqual(role_stats["hits"], 1)
            self.assertIn("连击:5/6(差1)", role_ctx.get("trait_progress", []))
            self.assertEqual(role_ctx["candidates"][0]["name"], "刻律德菈")

        # 9: bench_sell（区分不掉档、掉档与潜在+1）
        sell_ctx, sell_stats = cw_rag.retrieve(
            "bench_sell", field_combo5,
            [{"name": "白露"}, {"name": "刻律德菈"}, {"name": "娜塔莎"}, {"name": "卡芙卡"}],
        )
        self.assertEqual(sell_stats["hits"], 4)
        by_name = {c["name"]: c for c in sell_ctx["candidates"]}
        self.assertTrue(by_name["白露"]["on_field"])
        # 连击阈值 [2, 4, 6, 8]：5 -> 4 仍在 4 档
        self.assertEqual(by_name["白露"]["trait_impact"], "不影响当前羁绊档位")
        self.assertFalse(by_name["刻律德菈"]["on_field"])
        self.assertIn("连击:5/6(潜在+1)", by_name["刻律德菈"]["trait_impact"])
        self.assertIn("治疗:1/2(潜在+1)", by_name["娜塔莎"]["trait_impact"])
        self.assertEqual(by_name["卡芙卡"]["trait_impact"], "不影响当前羁绊档位")

        field_combo4 = {"field": [{"name": "白露"}, {"name": "寒鸦"}, {"name": "星期日"}, {"name": "阿格莱雅"}]}
        sell_drop_ctx, _ = cw_rag.retrieve("bench_sell", field_combo4, [{"name": "白露"}])
        self.assertIn("连击:4->3(掉档)", sell_drop_ctx["candidates"][0]["trait_impact"])

        # 10-11: supply / reward_equip
        for dec in ("supply", "reward_equip"):
            item_ctx, item_stats = cw_rag.retrieve(
                dec, field_combo5,
                [{"name": "高周波电锯"}, {"name": "财富宝钻"}],
            )
            self.assertEqual(item_stats["hits"], 2)
            by_name = {c["name"]: c for c in item_ctx["candidates"]}
            self.assertIn("那刻夏", by_name["高周波电锯"].get("rec_for", []))
            self.assertEqual(by_name["财富宝钻"]["recipe"], ["红钻", "红钻"])

        # 12: emblem
        emb_ctx, emb_stats = cw_rag.retrieve("emblem", field_combo5, [{"name": "连击星徽"}])
        self.assertEqual(emb_stats["hits"], 1)
        emb = emb_ctx["candidates"][0]
        self.assertEqual(emb["grants_trait"], "连击")
        self.assertEqual(emb["count"], 5)
        self.assertEqual(emb["next_threshold"], 6)
        self.assertEqual(emb["progress"], "连击:5/6(差1)")

        # 13-14: shop_refresh / buy_exp（极简摘要 <= 250 字符）
        for dec in ("shop_refresh", "buy_exp"):
            min_ctx, min_stats = cw_rag.retrieve(dec, field_combo5, [{"name": "白露"}])
            self.assertTrue(min_stats["enabled"])
            self.assertLessEqual(min_stats["chars"], 250)
            self.assertIn("连击:5/6(差1)", min_ctx.get("trait_gaps", []))

    def test_char_budget_clamping_and_hard_truncation(self):
        self._require_real_index()
        candidates = [
            {"name": "瓦尔特"}, {"name": "卡芙卡"}, {"name": "希露瓦"},
            {"name": "娜塔莎"}, {"name": "克拉拉"}, {"name": "托帕&账账"},
            {"name": "罗刹"}, {"name": "景元"}, {"name": "刃"},
            {"name": "符玄"}, {"name": "桂乃芬"}, {"name": "白露"},
        ]
        # 传入小于下限 200 的预算会被钳制到 200
        ctx_small, stats_small = cw_rag.retrieve("shop", {}, candidates, max_chars=50)
        self.assertLessEqual(stats_small["chars"], 200)
        self.assertEqual(
            stats_small["chars"],
            len(json.dumps(ctx_small, ensure_ascii=False, separators=(",", ":"))),
        )

        # 环境变量 M7A_CW_RAG_MAX_CHARS 同样生效
        os.environ["M7A_CW_RAG_MAX_CHARS"] = "360"
        ctx_env, stats_env = cw_rag.retrieve("shop", {}, candidates)
        self.assertLessEqual(stats_env["chars"], 360)
        self.assertTrue(ctx_env)

    def test_trim_corpus_for_decision(self):
        full = cw_llm.build_corpus({
            "supply_items": ["高周波电锯"],
            "a820_supply_items": ["财富宝钻"],
            "emblem_preferences": ["连击星徽"],
            "a820_emblem_preferences": ["奇兽花园星徽"],
            "neutral_environments": ["增发货币"],
            "investment_whitelist": ["特战资金"],
            "investment_blacklist": ["危险投资"],
            "investment_restrictions": ["限制"],
            "event_risks": ["风险"],
            "safe_benefits": ["收益"],
        })
        self.assertIs(cw_llm.trim_corpus_for_decision("shop", full, rag_active=False), full)

        bulky = ("lineups", "costs", "a820_costs", "a820_environments", "a820_late_recruits", "strategy_names")
        cases = {
            "halo": {"a820_unsafe_halos"},
            "halo_refresh": {"a820_unsafe_halos"},
            "investment": {"investment_whitelist", "investment_blacklist", "investment_restrictions", "event_risks", "safe_benefits"},
            "choice": {"investment_whitelist", "investment_blacklist", "investment_restrictions", "event_risks", "safe_benefits"},
            "environment": {"neutral_environments"},
            "supply": {"supply_items", "a820_supply_items"},
            "reward_equip": {"supply_items", "a820_supply_items"},
            "emblem": {"emblem_preferences", "a820_emblem_preferences"},
            "shop": {"healers", "sustain", "special"},
            "recruit": {"healers", "sustain", "special"},
            "bench_sell": {"healers", "sustain", "special"},
        }
        for dec, expected_keys in cases.items():
            trimmed = cw_llm.trim_corpus_for_decision(dec, full, rag_active=True)
            self.assertEqual(set(trimmed.keys()), expected_keys, msg=dec)
            for key in bulky:
                self.assertNotIn(key, trimmed, msg=f"{dec}:{key}")

    def test_llm_advise_integration_payload_reduction_cache_and_fallback(self):
        self._require_real_index()
        os.environ.update({
            "M7A_CW_LLM_ENABLED": "1",
            "M7A_CW_LLM_BASE_URL": "https://llm.example.test/v1",
            "M7A_CW_LLM_API_KEY": SECRET,
            "M7A_CW_LLM_MODEL": "test-model",
            "M7A_CW_LLM_MIN_INTERVAL": "0",
            "M7A_CW_LLM_COOLDOWN": "10",
            "M7A_CW_LLM_CACHE_TTL": "60",
        })
        corpus = cw_llm.build_corpus({
            "investment_whitelist": ["特战资金"],
            "investment_blacklist": [],
            "investment_restrictions": [],
            "event_risks": [],
            "safe_benefits": [],
        })
        candidates = [{"name": "连击概念股"}, {"name": "增发货币"}, {"name": "长线利好"}]
        state = {"field": [{"name": "白露"}, {"name": "寒鸦"}, {"name": "星期日"}, {"name": "阿格莱雅"}, {"name": "那刻夏"}]}
        fake_resp = {"choices": [{"message": {"content": '{"prefer_choices":["连击概念股"]}'}}]}

        # RAG 开启
        os.environ["M7A_CW_RAG_ENABLED"] = "1"
        with patch.object(cw_llm, "_http_post_json", return_value=fake_resp) as post:
            adv_on = cw_llm.advise("choice", state=state, candidates=candidates, corpus=corpus)
        self.assertIsNotNone(adv_on)
        on_user = json.loads(post.call_args.args[1]["messages"][1]["content"])
        on_len = len(post.call_args.args[1]["messages"][1]["content"])
        self.assertIn("rag_context", on_user)
        self.assertNotIn("lineups", on_user["corpus"])
        self.assertIn("investment_whitelist", on_user["corpus"])
        self.assertTrue(cw_llm.last_rag_stats()["enabled"])

        # RAG 关闭应使用不同缓存 key，且保留全量 corpus、不含 rag_context
        os.environ["M7A_CW_RAG_ENABLED"] = "0"
        with patch.object(cw_llm, "_http_post_json", return_value=fake_resp) as post_off:
            adv_off = cw_llm.advise("choice", state=state, candidates=candidates, corpus=corpus)
        self.assertIsNotNone(adv_off)
        post_off.assert_called_once()
        off_user = json.loads(post_off.call_args.args[1]["messages"][1]["content"])
        off_len = len(post_off.call_args.args[1]["messages"][1]["content"])
        self.assertNotIn("rag_context", off_user)
        self.assertIn("lineups", off_user["corpus"])
        self.assertLess(on_len, off_len)

        # RAG 版本变化应失效缓存
        os.environ["M7A_CW_RAG_ENABLED"] = "1"
        with patch.object(cw_rag, "index_version", return_value="9.9.9-S9:changed"), \
                patch.object(cw_llm, "_http_post_json", return_value=fake_resp) as post_ver:
            cw_llm.advise("choice", state=state, candidates=candidates, corpus=corpus)
        post_ver.assert_called_once()

        # RAG 抛出异常时静默降级到全量 corpus，不中断 advise
        cw_llm.reset_runtime()
        with patch.object(cw_rag, "retrieve", side_effect=RuntimeError("boom")), \
                patch.object(cw_llm, "_http_post_json", return_value=fake_resp) as post_err:
            adv_err = cw_llm.advise("choice", state=state, candidates=candidates, corpus=corpus)
        self.assertIsNotNone(adv_err)
        err_user = json.loads(post_err.call_args.args[1]["messages"][1]["content"])
        self.assertNotIn("rag_context", err_user)
        self.assertIn("lineups", err_user["corpus"])
        self.assertFalse(cw_llm.last_rag_stats()["enabled"])

    def test_optional_aliases_and_strategy_notes(self):
        # 实时索引目录包含 aliases.json 与 strategy_notes.json
        ctx_role, stats_role = cw_rag.retrieve("shop", {"stage": "1-1"}, [{"name": "水鸟"}])
        self.assertTrue(stats_role["enabled"])
        self.assertGreaterEqual(stats_role["hits"], 1)
        self.assertIn("strategy_tips", ctx_role)
        self.assertLessEqual(stats_role["chars"], 900)

        ctx_item, stats_item = cw_rag.retrieve("supply", {"stage": "1-4"}, [{"name": "花环"}])
        self.assertTrue(stats_item["enabled"])
        self.assertGreaterEqual(stats_item["hits"], 1)
        self.assertIn("strategy_tips", ctx_item)

        ctx_halo, stats_halo = cw_rag.retrieve("halo", {"stage": "1-9"}, [{"name": "逐日"}])
        self.assertTrue(stats_halo["enabled"])
        self.assertIn("strategy_tips", ctx_halo)

        # shop_refresh 仍须遵守 MINIMAL_DECISION_MAX_CHARS (250)
        _, stats_min = cw_rag.retrieve("shop_refresh", {"stage": "1-1"}, [])
        self.assertTrue(stats_min["enabled"])
        self.assertLessEqual(stats_min["chars"], cw_rag.MINIMAL_DECISION_MAX_CHARS)


if __name__ == "__main__":
    unittest.main()
