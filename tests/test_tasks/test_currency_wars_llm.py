"""货币战争 LLM 策略叠加层与策略优先级的单元测试。"""

from __future__ import annotations

import inspect
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tasks.weekly import currency_wars_llm as cw_llm
from tasks.weekly import currency_wars_strategy as strategy

SECRET = "sk-test-dummy-123456"


def _slot(zone: str, index: int, unit=None):
    return strategy.Slot(
        zone,
        index,
        (735 + index * 140, {"front": 405, "back": 670, "bench": 910}[zone]),
        unit is not None,
        unit,
    )


class CurrencyWarsLlmTests(unittest.TestCase):
    def setUp(self):
        self._saved_env = {k: v for k, v in os.environ.items() if k.startswith("M7A_CW_LLM_")}
        for key in list(os.environ):
            if key.startswith("M7A_CW_LLM_"):
                del os.environ[key]
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.env_file = Path(self._tmp.name) / ".env"
        os.environ["M7A_CW_LLM_ENV_FILE"] = str(self.env_file)
        self.now = 100.0
        self._saved_now = cw_llm._NOW
        cw_llm._NOW = lambda: self.now
        cw_llm.reset_runtime()
        self.addCleanup(self._restore)

    def _restore(self):
        cw_llm._NOW = self._saved_now
        cw_llm.reset_runtime()
        for key in list(os.environ):
            if key.startswith("M7A_CW_LLM_"):
                del os.environ[key]
        os.environ.update(self._saved_env)

    def _enable(self, **overrides):
        values = {
            "M7A_CW_LLM_ENABLED": "1",
            "M7A_CW_LLM_BASE_URL": "https://llm.example.test/v1",
            "M7A_CW_LLM_API_KEY": SECRET,
            "M7A_CW_LLM_MODEL": "test-model",
            "M7A_CW_LLM_MIN_INTERVAL": "0",
            "M7A_CW_LLM_COOLDOWN": "10",
            "M7A_CW_LLM_CACHE_TTL": "45",
            "M7A_CW_LLM_TIMEOUT": "6",
        }
        values.update(overrides)
        os.environ.update(values)

    @staticmethod
    def _response(content):
        return {"choices": [{"message": {"content": content}}]}

    def test_default_config_is_disabled_and_never_calls_http(self):
        self.assertFalse(cw_llm.is_enabled())
        with patch.object(cw_llm, "_http_post_json") as post:
            result = cw_llm.advise("shop", state={"gold": 10}, candidates=["花火", "星期日"])
        self.assertIsNone(result)
        post.assert_not_called()

    def test_unsafe_or_incomplete_config_is_disabled(self):
        cases = (
            {"M7A_CW_LLM_ENABLED": "1", "M7A_CW_LLM_BASE_URL": "https://llm.example.test", "M7A_CW_LLM_MODEL": ""},
            {"M7A_CW_LLM_ENABLED": "1", "M7A_CW_LLM_BASE_URL": "", "M7A_CW_LLM_MODEL": "m"},
            {"M7A_CW_LLM_ENABLED": "1", "M7A_CW_LLM_BASE_URL": "file:///etc/passwd", "M7A_CW_LLM_MODEL": "m"},
            {"M7A_CW_LLM_ENABLED": "1", "M7A_CW_LLM_BASE_URL": "ftp://example.com/v1", "M7A_CW_LLM_MODEL": "m"},
            {"M7A_CW_LLM_ENABLED": "0", "M7A_CW_LLM_BASE_URL": "https://llm.example.test/v1", "M7A_CW_LLM_MODEL": "m"},
            {"M7A_CW_LLM_ENABLED": "false", "M7A_CW_LLM_BASE_URL": "https://llm.example.test/v1", "M7A_CW_LLM_MODEL": "m"},
        )
        for values in cases:
            with self.subTest(values=values):
                os.environ.update(values)
                self.assertFalse(cw_llm.is_enabled())

    def test_env_file_parsing_and_environment_precedence(self):
        self.env_file.write_text(
            "\ufeff# comment\n"
            "M7A_CW_LLM_ENABLED=1\n"
            'export M7A_CW_LLM_BASE_URL="https://api.example.test/v1"\n'
            "M7A_CW_LLM_MODEL = file-model # trailing comment\n"
            "M7A_CW_LLM_API_KEY='sk-file-secret#not-comment'\n"
            'M7A_CW_LLM_GOAL="冲分\\n第二行"\n'
            "M7A_CW_LLM_TIMEOUT=abc\n"
            "M7A_CW_LLM_MAX_TOKENS=9999\n"
            "INVALID LINE\n"
            "1BAD=value\n"
            "NO_EQUALS\n",
            encoding="utf-8",
        )
        values = cw_llm.load_env_file(self.env_file, use_cache=False)
        self.assertEqual(values["M7A_CW_LLM_BASE_URL"], "https://api.example.test/v1")
        self.assertEqual(values["M7A_CW_LLM_MODEL"], "file-model")
        self.assertEqual(values["M7A_CW_LLM_API_KEY"], "sk-file-secret#not-comment")
        self.assertNotIn("INVALID LINE", values)
        self.assertNotIn("1BAD", values)

        settings = cw_llm.get_settings()
        self.assertTrue(cw_llm.is_enabled(settings))
        self.assertEqual(settings.model, "file-model")
        self.assertEqual(settings.goal, "冲分\n第二行")
        self.assertEqual(settings.timeout, cw_llm.DEFAULT_TIMEOUT)
        self.assertEqual(settings.max_tokens, cw_llm.MAX_TOKENS_LIMIT)

        os.environ["M7A_CW_LLM_MODEL"] = "env-model"
        os.environ["M7A_CW_LLM_ENABLED"] = "0"
        settings = cw_llm.get_settings()
        self.assertEqual(settings.model, "env-model")
        self.assertFalse(cw_llm.is_enabled(settings))

    def test_number_settings_are_clamped_or_fall_back(self):
        cases = (
            {"M7A_CW_LLM_TIMEOUT": "1"},
            {"M7A_CW_LLM_TIMEOUT": "999"},
            {"M7A_CW_LLM_TIMEOUT": "nan"},
            {"M7A_CW_LLM_TIMEOUT": "inf"},
            {"M7A_CW_LLM_MAX_TOKENS": "10"},
            {"M7A_CW_LLM_TEMPERATURE": "5"},
            {"M7A_CW_LLM_MIN_INTERVAL": "-1"},
            {"M7A_CW_LLM_COOLDOWN": "9999"},
            {"M7A_CW_LLM_CACHE_TTL": "9999"},
        )
        expected = (
            ("timeout", 2.0),
            ("timeout", cw_llm.MAX_TIMEOUT),
            ("timeout", cw_llm.DEFAULT_TIMEOUT),
            ("timeout", cw_llm.DEFAULT_TIMEOUT),
            ("max_tokens", 64),
            ("temperature", 2.0),
            ("min_interval", 0.0),
            ("cooldown", 600.0),
            ("cache_ttl", 600.0),
        )
        for values, (field, want) in zip(cases, expected):
            with self.subTest(values=values):
                for key in list(os.environ):
                    if key.startswith("M7A_CW_LLM_") and key != "M7A_CW_LLM_ENV_FILE":
                        del os.environ[key]
                os.environ.update(values)
                self.assertEqual(getattr(cw_llm.get_settings(), field), want)

    def test_missing_env_file_returns_empty(self):
        self.assertEqual(cw_llm.load_env_file(self.env_file, use_cache=False), {})
        self.assertIsNone(cw_llm._dotenv_path())

    def test_chat_completions_url(self):
        cases = {
            "https://api.example.com": "https://api.example.com/v1/chat/completions",
            "https://api.example.com/": "https://api.example.com/v1/chat/completions",
            "https://api.example.com/v1": "https://api.example.com/v1/chat/completions",
            "https://api.example.com/v1/": "https://api.example.com/v1/chat/completions",
            "https://api.example.com/v1/chat/completions": "https://api.example.com/v1/chat/completions",
            "https://api.example.com/v1/chat/completions/": "https://api.example.com/v1/chat/completions",
            "https://openrouter.ai/api/v1": "https://openrouter.ai/api/v1/chat/completions",
            "https://proxy.example.com/openai/v1": "https://proxy.example.com/openai/v1/chat/completions",
        }
        for base, expected in cases.items():
            with self.subTest(base=base):
                self.assertEqual(cw_llm.chat_completions_url(base), expected)

    def test_redact_removes_secrets(self):
        text = (
            f"failed {SECRET} Bearer abcdef123 "
            "api_key=mysecret access_token:tok456 "
            "https://x.test/?key=querykey&token=querytoken"
        )
        redacted = cw_llm.redact(text, SECRET)
        for secret in (SECRET, "abcdef123", "mysecret", "tok456", "querykey", "querytoken"):
            self.assertNotIn(secret, redacted)
        self.assertIn("***", redacted)
        self.assertIn("NO SECRET", cw_llm.redact("NO SECRET", SECRET))

    def test_parse_advice_filters_and_sanitizes(self):
        allowed = {
            "prefer_characters": ("花火", "星期日", "知更鸟"),
            "prefer_choices": ("选项A",),
        }
        payload = {
            "prefer_characters": [
                "花火", "花火", "不存在", 123, "", "  ", "a\nb", "x" * 61, "星期日",
                "知更鸟", "花火", "星期日", "知更鸟", "花火", "星期日", "知更鸟", "花火",
            ],
            "prefer_choices": ["选项A", "不在候选中的投资"],
            "prefer_supplies": ["补给"],
            "prefer_halos": ["光环"],
            "prefer_emblems": ["星徽"],
            "prefer_equip": ["装备"],
            "reason": f"  理由   {SECRET}\n\t共  两行  " + "长" * 300,
        }
        advice = cw_llm.parse_advice(payload, allowed, api_key=SECRET)
        self.assertEqual(advice.prefer_characters, ("花火", "星期日", "知更鸟"))
        self.assertEqual(advice.prefer_choices, ("选项A",))
        self.assertEqual(advice.prefer_supplies, ())
        self.assertEqual(advice.prefer_halos, ())
        self.assertNotIn(SECRET, advice.reason)
        self.assertNotIn("  ", advice.reason)
        self.assertLessEqual(len(advice.reason), cw_llm.REASON_LIMIT)
        self.assertTrue(advice)
        self.assertEqual(advice.as_dict()["reason"], advice.reason)

        empty = cw_llm.parse_advice({"reason": "没建议"}, allowed)
        self.assertFalse(empty)
        self.assertEqual(empty.reason, "没建议")

        with self.assertRaises(ValueError):
            cw_llm.parse_advice(["not", "a", "dict"], allowed)

    def test_normalize_candidates_and_allowed(self):
        normalized = cw_llm._normalize_candidates([
            " 花火 ", {"name": " 星期日 ", "cost": 2}, "花火", "", None, "a\nb",
            "x" * 61, *[f"C{i}" for i in range(20)],
        ])
        self.assertEqual(len(normalized), cw_llm.CANDIDATE_LIMIT)
        self.assertEqual(normalized[0], {"name": "花火"})
        self.assertEqual(normalized[1], {"name": "星期日", "cost": 2})
        self.assertEqual(sum(1 for item in normalized if item["name"] == "花火"), 1)
        self.assertNotIn("星期日", [item["name"] for item in normalized[2:]])

        names = [item["name"] for item in normalized]
        self.assertEqual(cw_llm._normalize_allowed(None, normalized), {
            "prefer_choices": tuple(names),
        })
        self.assertEqual(
            cw_llm._normalize_allowed({
                "prefer_characters": " 花火 ",
                "prefer_choices": ["星期日", 1, "星期日", "", "不存在"],
                "unknown": ["x"],
            }, normalized),
            {
                "prefer_characters": ("花火",),
                "prefer_choices": ("星期日",),
                "prefer_supplies": (),
                "prefer_halos": (),
                "prefer_emblems": (),
                "prefer_equip": (),
            },
        )
        self.assertFalse(any(cw_llm._normalize_allowed(["weird"], normalized).values()))

    def test_preference_helpers_and_reorder(self):
        self.assertEqual(
            cw_llm.merge_preferences(("花火", "", " 知更鸟 "), ["花火", "星期日"]),
            ("花火", "知更鸟", "星期日"),
        )
        self.assertEqual(cw_llm.preference_rank("花火", ("知更鸟", "花火")), 1)
        self.assertIsNone(cw_llm.preference_rank("不存在", ("知更鸟", "花火")))

        items = [{"name": "A"}, {"name": "B"}, {"name": "C"}, {"name": "D"}]
        reordered = cw_llm.reorder_by_preference(
            items, ("C", "C", "A", "X"), name_of=lambda item: item["name"]
        )
        self.assertEqual([item["name"] for item in reordered], ["C", "A", "B", "D"])
        self.assertEqual([item["name"] for item in items], ["A", "B", "C", "D"])
        unchanged = cw_llm.reorder_by_preference(items, (), name_of=lambda item: item["name"])
        self.assertEqual([item["name"] for item in unchanged], ["A", "B", "C", "D"])
        self.assertIsNot(unchanged, items)
        self.assertEqual(cw_llm.reorder_by_preference([], ("A",)), [])

    def test_build_corpus_contains_strategy_reference_data(self):
        corpus = cw_llm.build_corpus({"extra": {"x": 1}})
        for key in (
            "core", "back_lead", "costs", "a820_costs", "healers", "sustain", "special",
            "a820_endgame", "a820_unsafe_halos", "a820_environments", "a820_late_recruits",
            "strategy_names", "lineups",
        ):
            self.assertIn(key, corpus)
        self.assertEqual(corpus["extra"], {"x": 1})
        self.assertEqual(corpus["core"], strategy.CORE)
        lineup = corpus["lineups"][strategy.HIGH_ANAXA]
        self.assertEqual(
            set(lineup),
            {"cores", "front", "back", "halos", "emblems", "a820"},
        )
        json.dumps(corpus, ensure_ascii=False)

    def test_extract_content_variants(self):
        self.assertEqual(cw_llm._extract_content("plain"), "plain")
        self.assertEqual(
            cw_llm._extract_content({"choices": [{"message": {"content": "text"}}]}),
            "text",
        )
        self.assertEqual(
            cw_llm._extract_content({
                "choices": [{"message": {"content": [
                    {"type": "text", "text": "a"}, {"text": "b"}, "c", {"x": 1},
                ]}}],
            }),
            "abc",
        )
        for response in ("", None, [], {}, {"choices": []}, {"choices": ["bad"]},
                         {"choices": [{"message": {}}]}, {"choices": [{"message": {"content": 1}}]}):
            with self.subTest(response=response):
                with self.assertRaises(ValueError):
                    cw_llm._extract_content(response)

    def test_extract_json_variants(self):
        self.assertEqual(cw_llm._extract_json('{"a": 1}'), {"a": 1})
        self.assertEqual(cw_llm._extract_json('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(cw_llm._extract_json('```\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(cw_llm._extract_json('前言 {"a": 1} 后记'), {"a": 1})
        self.assertEqual(cw_llm._extract_json('{"a": {"b": 2}}'), {"a": {"b": 2}})
        for content in ("not json", "[1, 2]", "no braces", "{bad json}"):
            with self.subTest(content=content):
                with self.assertRaises(ValueError):
                    cw_llm._extract_json(content)

    def test_advise_success_builds_payload_and_parses_fenced_json(self):
        self._enable()
        response = self._response(
            '```json\n'
            '{"prefer_characters":["知更鸟","不存在",123,"花火"],'
            '"prefer_choices":["选项A"],'
            f'"reason":"优先知更鸟 {SECRET}"'
            '}\n```'
        )
        candidates = [
            {"name": "花火", "cost": 2},
            {"name": "星期日", "cost": 2},
            {"name": "知更鸟", "cost": 2},
            {"name": "选项A", "kind": "choice"},
        ]
        allowed = {
            "prefer_characters": ("花火", "星期日", "知更鸟"),
            "prefer_choices": ("选项A",),
            "prefer_supplies": (),
        }
        with patch.dict(os.environ, {"M7A_CW_RAG_ENABLED": "0"}), \
                patch.object(cw_llm, "_http_post_json", return_value=response) as post, \
                patch.object(cw_llm, "log") as log:
            advice = cw_llm.advise(
                "shop", state={"gold": 12}, candidates=candidates, allowed=allowed
            )

        self.assertIsNotNone(advice)
        self.assertEqual(advice.prefer_characters, ("知更鸟", "花火"))
        self.assertEqual(advice.prefer_choices, ("选项A",))
        self.assertNotIn(SECRET, advice.reason)
        self.assertIn("***", advice.reason)
        post.assert_called_once()
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://llm.example.test/v1/chat/completions")
        self.assertEqual(kwargs, {"api_key": SECRET, "timeout": 6.0})
        payload = args[1]
        self.assertEqual(payload["model"], "test-model")
        self.assertEqual(payload["temperature"], 0.1)
        self.assertEqual(payload["max_tokens"], cw_llm.DEFAULT_MAX_TOKENS)
        self.assertIs(payload["stream"], False)
        self.assertEqual([m["role"] for m in payload["messages"]], ["system", "user"])
        self.assertEqual(payload["messages"][0]["content"], cw_llm.SYSTEM_PROMPT)
        user_data = json.loads(payload["messages"][1]["content"])
        self.assertEqual(user_data["decision"], "shop")
        self.assertEqual(user_data["allowed"], {
            "prefer_characters": ["花火", "星期日", "知更鸟"],
            "prefer_choices": ["选项A"],
        })
        self.assertEqual(user_data["state"], {"gold": 12})
        self.assertEqual([c["name"] for c in user_data["candidates"]], ["花火", "星期日", "知更鸟", "选项A"])
        self.assertEqual(user_data["candidates"][0]["cost"], 2)
        self.assertIn("lineups", user_data["corpus"])
        self.assertIn("rules", user_data)
        self.assertTrue(log.debug.called)
        log.warning.assert_not_called()

    def test_advise_defaults_allowed_to_prefer_choices_and_skips_empty_inputs(self):
        self._enable()
        with patch.object(cw_llm, "_http_post_json",
                          return_value=self._response('{"prefer_choices":["选项A","选项B"]}')) as post:
            advice = cw_llm.advise("choice", state={}, candidates=["选项A", "选项B"])
            self.assertEqual(advice.prefer_choices, ("选项A", "选项B"))
            self.assertEqual(post.call_count, 1)
            user_data = json.loads(post.call_args.args[1]["messages"][1]["content"])
            self.assertEqual(user_data["allowed"], {"prefer_choices": ["选项A", "选项B"]})

            for kwargs in (
                {"candidates": []},
                {"candidates": ["", None, "a\nb"]},
                {"candidates": ["选项A"], "allowed": {"prefer_choices": ()}},
                {"candidates": ["选项A"], "allowed": {"prefer_choices": ["不在候选中的"]}},
            ):
                with self.subTest(kwargs=kwargs):
                    self.assertIsNone(cw_llm.advise("choice", state={}, **kwargs))
            self.assertEqual(post.call_count, 1)

    def test_advise_cache_min_interval_and_ttl(self):
        self._enable(M7A_CW_LLM_MIN_INTERVAL="8", M7A_CW_LLM_CACHE_TTL="45")
        response = self._response('{"prefer_characters":["花火"]}')
        candidates = ["花火", "星期日"]
        allowed = {"prefer_characters": ("花火", "星期日")}
        with patch.object(cw_llm, "_http_post_json", return_value=response) as post:
            first = cw_llm.advise("shop", state={"gold": 1}, candidates=candidates, allowed=allowed)
            self.assertEqual(first.prefer_characters, ("花火",))
            self.assertEqual(post.call_count, 1)

            cached = cw_llm.advise("shop", state={"gold": 1}, candidates=candidates, allowed=allowed)
            self.assertIs(cached, first)
            self.assertEqual(post.call_count, 1)

            self.now = 102.0
            blocked = cw_llm.advise("shop", state={"gold": 2}, candidates=candidates, allowed=allowed)
            self.assertIsNone(blocked)
            self.assertEqual(post.call_count, 1)

            self.now = 109.0
            other = cw_llm.advise("shop", state={"gold": 2}, candidates=candidates, allowed=allowed)
            self.assertIsNotNone(other)
            self.assertEqual(post.call_count, 2)

            self.now = 146.0
            refreshed = cw_llm.advise("shop", state={"gold": 1}, candidates=candidates, allowed=allowed)
            self.assertIsNotNone(refreshed)
            self.assertEqual(post.call_count, 3)

    def test_advise_failure_sets_cooldown_and_recovers(self):
        self._enable(M7A_CW_LLM_COOLDOWN="10", M7A_CW_LLM_MIN_INTERVAL="0")
        candidates = ["花火", "星期日"]
        allowed = {"prefer_characters": ("花火", "星期日")}
        side_effects = [
            TimeoutError(f"timeout using key {SECRET}"),
            self._response('{"prefer_characters":["花火"]}'),
        ]
        with patch.object(cw_llm, "_http_post_json", side_effect=side_effects) as post, \
                patch.object(cw_llm, "log") as log:
            self.assertIsNone(cw_llm.advise("shop", state={}, candidates=candidates, allowed=allowed))
            self.assertEqual(post.call_count, 1)
            log.warning.assert_called_once()
            message = log.warning.call_args.args[0]
            self.assertIn("TimeoutError", message)
            self.assertIn("***", message)
            self.assertNotIn(SECRET, message)

            self.now = 105.0
            self.assertIsNone(cw_llm.advise("shop", state={}, candidates=candidates, allowed=allowed))
            self.assertEqual(post.call_count, 1)

            self.now = 111.0
            advice = cw_llm.advise("shop", state={}, candidates=candidates, allowed=allowed)
            self.assertIsNotNone(advice)
            self.assertEqual(post.call_count, 2)

    def test_advise_failure_modes_return_none_without_raising(self):
        self._enable(M7A_CW_LLM_COOLDOWN="10")
        candidates = ["花火", "星期日"]
        allowed = {"prefer_characters": ("花火", "星期日")}
        cases = (
            ("http_error", urllib.error.HTTPError(
                "https://llm.example.test/v1/chat/completions", 429, "Too Many Requests", None, None)),
            ("malformed_json", self._response("not json")),
            ("missing_choices", {}),
            ("root_list", self._response("[1, 2]")),
            ("null_content", {"choices": [{"message": {"content": None}}]}),
        )
        for label, failure in cases:
            with self.subTest(label=label):
                cw_llm.reset_runtime()
                self.now += 1000.0
                side_effect = failure if isinstance(failure, BaseException) else None
                with patch.object(cw_llm, "_http_post_json") as post, \
                        patch.object(cw_llm, "log") as log:
                    if side_effect is not None:
                        post.side_effect = side_effect
                    else:
                        post.return_value = failure
                    self.assertIsNone(
                        cw_llm.advise("shop", state={}, candidates=candidates, allowed=allowed)
                    )
                    self.assertEqual(post.call_count, 1)
                    log.warning.assert_called_once()
                    message = log.warning.call_args.args[0]
                    self.assertNotIn(SECRET, message)
                    self.assertIn("货币战争LLM决策已跳过", message)
                    if label == "http_error":
                        self.assertIn("429", message)

    def test_shop_purchase_preference_overlay(self):
        core = strategy.Unit("那刻夏", True, False, 2, equipment=0)
        board = strategy.Board(
            stage="1-3",
            gold=20,
            hp=75,
            used=1,
            capacity=4,
            level=4,
            exp=(0, 4),
            slots=(
                _slot("front", 0, core),
                _slot("front", 1),
                _slot("back", 0),
                _slot("back", 1),
                _slot("bench", 0),
                _slot("bench", 1),
                _slot("bench", 2),
            ),
            lineup=strategy.LINEUPS[strategy.HIGH_ANAXA],
        )
        offers = (
            strategy.Offer("花火", 2, (470, 194), 0, front=True),
            strategy.Offer("星期日", 2, (740, 194), 1, front=True),
            strategy.Offer("知更鸟", 2, (1010, 194), 2, back=True),
        )
        default = strategy.shop_purchase(board, offers)
        self.assertIsNotNone(default)
        self.assertEqual(default.name, "星期日")

        cases = (
            (("花火",), "花火"),
            (("星期日",), "星期日"),
            (("知更鸟",), "知更鸟"),
            (("不存在",), default.name),
            (("知更鸟", "花火"), "知更鸟"),
            (("花火", "知更鸟"), "花火"),
        )
        for preferred, expected in cases:
            with self.subTest(preferred=preferred):
                skipped = {}
                chosen = strategy.shop_purchase(
                    board, offers, skipped=skipped, preferred_names=preferred
                )
                self.assertIsNotNone(chosen)
                self.assertEqual(chosen.name, expected)
                self.assertNotIn(chosen, skipped)

        for function in (strategy.shop_purchase, strategy._high_purchase, strategy._a820_purchase):
            self.assertIn("preferred_names", inspect.signature(function).parameters)

        key = strategy._purchase_key(("花火", "星期日"))
        preferred_low = (0, 1, 0, strategy.Offer("花火", 2, (0, 0), 0))
        nonpreferred_high = (99, 99, 99, strategy.Offer("知更鸟", 1, (0, 0), 0))
        self.assertGreater(key(preferred_low), key(nonpreferred_high))
        first_choice = (0, 0, 0, strategy.Offer("花火", 2, (0, 0), 0))
        second_choice = (99, 99, 99, strategy.Offer("星期日", 2, (0, 0), 0))
        self.assertGreater(key(first_choice), key(second_choice))


    def test_normalize_and_validate_goal(self):
        self.assertEqual(cw_llm.normalize_goal(None), "")
        self.assertEqual(cw_llm.normalize_goal("  集图鉴\n\t优先  "), "集图鉴 优先")
        self.assertNotIn(SECRET, cw_llm.normalize_goal(f"优先 {SECRET}"))
        self.assertEqual(cw_llm.validate_goal_input("  集图鉴  "), "集图鉴")
        self.assertNotIn(SECRET, cw_llm.validate_goal_input(f"存钱 {SECRET}"))
        for bad in ("", "   ", "\x01", "a\x7fb", "x" * (cw_llm.GOAL_LIMIT + 1)):
            with self.subTest(bad=bad[:10]):
                with self.assertRaises(ValueError):
                    cw_llm.validate_goal_input(bad)

    def test_parse_session_goal(self):
        empty = cw_llm.parse_session_goal(None)
        self.assertEqual(empty.text, "")
        self.assertEqual(empty.summary(), "未设置额外目标，沿用内置策略")
        self.assertFalse(empty.adjustments)

        goal = cw_llm.parse_session_goal("集图鉴优先补未收录，存钱别乱花，优先知更鸟和花火，遇到连击概念股也要拿")
        self.assertIn("catalog", goal.tags)
        self.assertIn("economy", goal.tags)
        self.assertIn("save_interest", goal.constraints)
        self.assertIn("catalog_first", goal.constraints)
        self.assertEqual(goal.prefer_characters, ("知更鸟", "花火"))
        self.assertEqual(goal.prefer_choices, ("连击概念股",))
        self.assertIn(cw_llm._TAG_ADJUSTMENTS["catalog"], goal.adjustments)
        self.assertIn(cw_llm._CONSTRAINT_ADJUSTMENTS["save_interest"], goal.adjustments)
        summary = goal.summary()
        self.assertIn("图鉴收集", summary)
        self.assertIn("偏好角色=知更鸟/花火", summary)
        data = goal.as_dict()
        self.assertEqual(data["prefer_choices"], ["连击概念股"])
        self.assertEqual(data["adjustments"], list(goal.adjustments))

        free = cw_llm.parse_session_goal("随便打打别翻车")
        self.assertEqual(free.text, "随便打打别翻车")
        self.assertEqual(free.tags, ())
        self.assertEqual(free.constraints, ())
        self.assertEqual(free.adjustments, ("将目标作为自由文本交给 LLM 理解，仅用于候选排序偏好",))
        self.assertIn("自由文本目标", free.summary())

        self.assertEqual(cw_llm._extract_names("知更鸟花火", cw_llm._CHARACTER_NAMES), ("知更鸟", "花火"))
        self.assertEqual(cw_llm._extract_names("花火花火", ("花火花火", "花火")), ("花火花火",))

    def test_parse_advice_plan_explanation_and_as_dict(self):
        allowed = {"prefer_choices": ("选项A",)}
        advice = cw_llm.parse_advice({
            "prefer_choices": ["选项A"],
            "plan": f"  先拿 A\n  {SECRET}  ",
            "explanation": ["买下选项A", "再存钱"],
            "reason": "安全优先",
        }, allowed, api_key=SECRET)
        self.assertTrue(advice)
        self.assertNotIn(SECRET, advice.plan)
        self.assertEqual(advice.explanation, "买下选项A；再存钱")
        self.assertEqual(advice.reason, "安全优先")
        data = advice.as_dict()
        self.assertEqual(data["plan"], advice.plan)
        self.assertEqual(data["explanation"], advice.explanation)
        self.assertEqual(data["reason"], "安全优先")

        only_plan = cw_llm.parse_advice({
            "plan": "长" * (cw_llm.PLAN_LIMIT + 20),
            "explanation": "长" * (cw_llm.EXPLANATION_LIMIT + 20),
            "reason": 123,
        }, allowed)
        self.assertFalse(only_plan)
        self.assertEqual(len(only_plan.plan), cw_llm.PLAN_LIMIT)
        self.assertEqual(len(only_plan.explanation), cw_llm.EXPLANATION_LIMIT)
        self.assertEqual(only_plan.reason, "")

    def test_advise_payload_includes_goal_plan_and_cache_key(self):
        self._enable(M7A_CW_LLM_GOAL="集图鉴优先，花火优先")
        candidates = ["花火", "星期日"]
        allowed = {"prefer_choices": ("花火", "星期日")}
        response = self._response(
            '{"prefer_choices":["花火"],"plan":"先拿花火","explanation":"未收录图鉴优先"}'
        )
        with patch.object(cw_llm, "_http_post_json", return_value=response) as post:
            first = cw_llm.advise("choice", state={"stage": "1-1"}, candidates=candidates, allowed=allowed)
            self.assertEqual(first.prefer_choices, ("花火",))
            self.assertEqual(first.plan, "先拿花火")
            self.assertEqual(first.explanation, "未收录图鉴优先")
            user_data = json.loads(post.call_args.args[1]["messages"][1]["content"])
            self.assertEqual(user_data["goal"], "集图鉴优先，花火优先")
            self.assertIn("catalog", user_data["goal_plan"]["tags"])
            self.assertIn("花火", user_data["goal_plan"]["prefer_characters"])
            self.assertTrue(any("安全" in rule for rule in user_data["rules"]))

            os.environ["M7A_CW_LLM_GOAL"] = "先保利息稳血"
            second = cw_llm.advise("choice", state={"stage": "1-1"}, candidates=candidates, allowed=allowed)
            self.assertIsNotNone(second)
            self.assertEqual(post.call_count, 2)
            payload = json.loads(post.call_args.args[1]["messages"][1]["content"])
            self.assertEqual(payload["goal"], "先保利息稳血")
            self.assertIn("survival", payload["goal_plan"]["tags"])

    def test_trace_sanitize_and_append_jsonl(self):
        self.assertIsNone(cw_llm.trace_path())
        sanitized = cw_llm.sanitize_trace({"event": f"x {SECRET}", "items": list(range(30))}, api_key=SECRET)
        self.assertNotIn(SECRET, sanitized["event"])
        self.assertIn("***", sanitized["event"])
        self.assertEqual(len(sanitized["items"]), cw_llm.TRACE_LIST_LIMIT)
        self.assertEqual(cw_llm.sanitize_trace("a\n b"), "a b")

        trace_file = Path(self._tmp.name) / "trace.jsonl"
        os.environ["M7A_CW_LLM_TRACE_FILE"] = str(trace_file)
        self.assertEqual(cw_llm.trace_path(), trace_file)
        written = cw_llm.append_trace({
            "event": "advice",
            "secret": SECRET,
            "nested": {"list": [SECRET, "ok"]},
            "long": "长" * 500,
        }, api_key=SECRET)
        self.assertNotIn(SECRET, json.dumps(written, ensure_ascii=False))
        self.assertIn("ts", written)
        self.assertEqual(len(written["long"]), cw_llm.TRACE_TEXT_LIMIT)
        lines = trace_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        stored = json.loads(lines[0])
        self.assertEqual(stored["event"], "advice")
        self.assertNotIn(SECRET, lines[0])

        os.environ.pop("M7A_CW_LLM_TRACE_FILE")
        os.environ["M7A_CW_LLM_TRACE"] = "1"
        with patch("utils.paths.logs_dir", return_value=self._tmp.name):
            self.assertEqual(cw_llm.trace_path(), Path(self._tmp.name) / cw_llm.TRACE_FILE_NAME)
        os.environ["M7A_CW_LLM_TRACE"] = "0"
        self.assertIsNone(cw_llm.trace_path())

    def test_chat_session_goal_flows(self):
        def run(inputs, *, current=""):
            pending = list(inputs)
            prompts = []
            output = []

            def fake_input(prompt=""):
                prompts.append(prompt)
                if not pending:
                    raise EOFError
                value = pending.pop(0)
                if isinstance(value, BaseException):
                    raise value
                return value

            result = cw_llm.chat_session_goal(
                input_fn=fake_input, print_fn=output.append, current_goal=current,
            )
            return result, prompts, "\n".join(output)

        result, prompts, text = run(["集图鉴优先", ""])
        self.assertEqual(result, "集图鉴优先")
        self.assertEqual(len(prompts), 2)
        self.assertIn("目标解析", text)
        self.assertIn("· 策略调整", text)
        self.assertIn("不改变硬性安全规则", text)

        self.assertIsNone(run(["q"])[0])
        self.assertIsNone(run(["集图鉴优先", "n"])[0])
        result, _, text = run([""], current="存钱优先")
        self.assertEqual(result, "存钱优先")
        self.assertIn("沿用当前目标", text)
        result, _, text = run([""])
        self.assertEqual(result, "")
        self.assertIn("沿用内置策略", text)
        result, _, text = run(["bad\x01goal"], current="稳血")
        self.assertEqual(result, "稳血")
        self.assertIn("目标无效", text)
        self.assertIsNone(run([EOFError()])[0])
        self.assertIsNone(run(["集图鉴优先", EOFError()])[0])

    def test_thinking_and_reasoning_effort_payload_and_cache(self):
        self._enable(M7A_CW_LLM_THINKING="off", M7A_CW_LLM_REASONING_EFFORT="none")
        settings = cw_llm.get_settings()
        self.assertEqual(settings.thinking, "disabled")
        self.assertEqual(settings.reasoning_effort, "none")

        candidates = ["花火"]
        allowed = {"prefer_choices": ("花火",)}
        response = self._response('{"prefer_choices":["花火"]}')
        with patch.object(cw_llm, "_http_post_json", return_value=response) as post:
            first = cw_llm.advise("choice", state={"stage": "1-1"}, candidates=candidates, allowed=allowed)
            self.assertEqual(first.prefer_choices, ("花火",))
            body = post.call_args.args[1]
            self.assertEqual(body["thinking"], {"type": "disabled"})
            self.assertEqual(body["reasoning_effort"], "none")

            os.environ["M7A_CW_LLM_THINKING"] = "on"
            os.environ["M7A_CW_LLM_REASONING_EFFORT"] = "invalid_level"
            second = cw_llm.advise("choice", state={"stage": "1-1"}, candidates=candidates, allowed=allowed)
            self.assertIsNotNone(second)
            self.assertEqual(post.call_count, 2)
            body2 = post.call_args.args[1]
            self.assertEqual(body2["thinking"], {"type": "enabled"})
            self.assertNotIn("reasoning_effort", body2)

    def test_extract_content_reports_reasoning_token_exhaustion(self):
        exhausted = {
            "choices": [{
                "finish_reason": "length",
                "message": {"content": "", "reasoning_content": "先分析一下候选..."},
            }]
        }
        with self.assertRaisesRegex(ValueError, "reasoning_content 耗尽 max_tokens"):
            cw_llm._extract_content(exhausted)

        reasoning_only = {
            "choices": [{
                "finish_reason": "stop",
                "message": {"content": "", "reasoning_content": "只返回了思考"},
            }]
        }
        with self.assertRaisesRegex(ValueError, "仅返回 reasoning_content"):
            cw_llm._extract_content(reasoning_only)

    def test_parse_session_goal_extracts_bonds(self):
        goal = cw_llm.parse_session_goal("完成羁绊链路——激活5幻月游戏奖励条件，顺便看看仙舟舰队")
        self.assertIn("bond", goal.tags)
        self.assertEqual(goal.prefer_bonds, ("幻月游戏", "仙舟舰队"))
        self.assertIn("偏好羁绊=幻月游戏/仙舟舰队", goal.summary())
        self.assertEqual(goal.as_dict()["prefer_bonds"], ["幻月游戏", "仙舟舰队"])
        self.assertIn(cw_llm._TAG_ADJUSTMENTS["bond"], goal.adjustments)

        implicit = cw_llm.parse_session_goal("走5幻月游戏")
        self.assertIn("bond", implicit.tags)
        self.assertEqual(implicit.prefer_bonds, ("幻月游戏",))

    def test_plan_state_lifecycle_and_clamping(self):
        plan = cw_llm.PlanState()
        self.assertEqual(plan.phase, "early")
        self.assertEqual(cw_llm.PlanState.infer_phase("1-3"), "early")
        self.assertEqual(cw_llm.PlanState.infer_phase("2-4"), "mid")
        self.assertEqual(cw_llm.PlanState.infer_phase("3-2"), "late")
        self.assertEqual(cw_llm.PlanState.infer_phase("3-6"), "endgame")

        goal = cw_llm.parse_session_goal("存钱保利息，凑5幻月游戏")
        plan.seed_goal(goal)
        self.assertEqual(plan.economy_mode, "save")
        self.assertEqual(plan.prefer_bonds, ("幻月游戏",))

        advice = cw_llm.Advice(
            prefer_halos=("光环A",),
            plan="2-1 开始提速升人口",
            economy_mode="level",
            gold_floor=999,
        )
        plan.apply_advice(advice, stage="2-1")
        self.assertEqual(plan.phase, "mid")
        self.assertEqual(plan.economy_mode, "level")
        self.assertEqual(plan.gold_floor, cw_llm.MAX_GOLD_FLOOR)
        self.assertEqual(plan.target_halos, ("光环A",))
        self.assertEqual(plan.active_plan, "2-1 开始提速升人口")

        plan.shop_refreshes_used = 3
        plan.exp_buys_used = 2
        plan.sync_stage("2-2")
        self.assertEqual(plan.shop_refreshes_used, 0)
        self.assertEqual(plan.exp_buys_used, 0)

        for i in range(cw_llm.OUTCOME_LIMIT + 3):
            plan.record_outcome("shop_refresh", stage="2-2", detail=f"n={i}")
        self.assertEqual(len(plan.recent_outcomes), cw_llm.OUTCOME_LIMIT)
        self.assertEqual(plan.recent_outcomes[-1]["detail"], f"n={cw_llm.OUTCOME_LIMIT + 2}")

        data = plan.as_dict()
        self.assertEqual(data["phase"], "mid")
        self.assertEqual(data["gold_floor"], cw_llm.MAX_GOLD_FLOOR)
        self.assertEqual(data["target_halos"], ["光环A"])

        plan.reset()
        self.assertEqual(plan.goal, "")
        self.assertEqual(plan.phase, "early")
        self.assertEqual(plan.economy_mode, "balanced")
        self.assertIsNone(plan.gold_floor)
        self.assertEqual(plan.target_halos, ())
        self.assertEqual(plan.recent_outcomes, [])

    def test_parse_advice_macro_fields_validation_and_clamping(self):
        allowed = {
            "prefer_choices": ("refresh", "hold"),
            "sell_bench": ("白露", "寒鸦"),
        }
        advice = cw_llm.parse_advice({
            "shop_refresh": True,
            "buy_exp": False,
            "gold_floor": 120,
            "sell_bench": ["寒鸦", "那刻夏", "白露", "寒鸦"],
            "halo_refresh": True,
            "halo_refresh_limit": 99,
            "economy_mode": "SAVE",
            "plan": "先稳住利息",
        }, allowed)
        self.assertFalse(advice)
        self.assertTrue(advice.has_macro)
        self.assertIs(advice.shop_refresh, True)
        self.assertIs(advice.buy_exp, False)
        self.assertEqual(advice.gold_floor, cw_llm.MAX_GOLD_FLOOR)
        self.assertEqual(advice.sell_bench, ("寒鸦", "白露"))
        self.assertIs(advice.halo_refresh, True)
        self.assertEqual(advice.halo_refresh_limit, cw_llm.MAX_LLM_HALO_REFRESHES)
        self.assertEqual(advice.economy_mode, "save")
        as_dict = advice.as_dict()
        self.assertEqual(as_dict["sell_bench"], ["寒鸦", "白露"])
        self.assertEqual(as_dict["gold_floor"], cw_llm.MAX_GOLD_FLOOR)

        # Invalid types must be ignored (bool is not int; str/int is not bool)
        invalid = cw_llm.parse_advice({
            "shop_refresh": "true",
            "buy_exp": 1,
            "gold_floor": True,
            "halo_refresh": 0,
            "halo_refresh_limit": -5,
            "economy_mode": "yolo",
        }, allowed)
        self.assertIsNone(invalid.shop_refresh)
        self.assertIsNone(invalid.buy_exp)
        self.assertIsNone(invalid.gold_floor)
        self.assertIsNone(invalid.halo_refresh)
        self.assertEqual(invalid.halo_refresh_limit, 0)
        self.assertEqual(invalid.economy_mode, "")

        # _normalize_allowed supports sell_bench only when explicitly requested
        cands = cw_llm._normalize_candidates(["白露", "寒鸦"])
        norm = cw_llm._normalize_allowed({"sell_bench": ["寒鸦", "不存在"]}, cands)
        self.assertEqual(norm["sell_bench"], ("寒鸦",))

    def test_plan_state_overclock_final_node_and_cache_ignores_history(self):
        self.assertEqual(cw_llm.PlanState.infer_phase("3-5", mode="normal"), "late")
        self.assertEqual(cw_llm.PlanState.infer_phase("3-5", mode="overclock"), "endgame")
        self.assertEqual(cw_llm.PlanState.infer_phase("3-6", mode="normal"), "endgame")

        self._enable()
        cw_llm.reset_runtime()
        response = {
            "choices": [{
                "message": {
                    "content": json.dumps({
                        "prefer_choices": ["野蛮成长"],
                        "plan": "拿成长",
                    }, ensure_ascii=False)
                }
            }]
        }
        candidates = [{"name": "野蛮成长"}, {"name": "分批扩招"}]
        allowed = {"prefer_choices": ("野蛮成长", "分批扩招")}
        with patch.object(cw_llm, "_http_post_json", return_value=response) as post:
            first = cw_llm.advise(
                "investment",
                state={"stage": "3-1", "gold": 40, "history": [], "plan_state": {"active_plan": ""}},
                candidates=candidates,
                allowed=allowed,
            )
            second = cw_llm.advise(
                "investment",
                state={
                    "stage": "3-1", "gold": 40,
                    "history": [{"decision": "investment", "plan": "拿成长"}],
                    "plan_state": {"active_plan": "拿成长"},
                },
                candidates=candidates,
                allowed=allowed,
            )
        self.assertIsNotNone(first)
        self.assertEqual(first, second)
        self.assertEqual(post.call_count, 1)


if __name__ == "__main__":
    unittest.main()
