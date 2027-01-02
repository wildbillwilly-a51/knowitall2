"""Synthetic provider replies only. No credentials or network needed."""
import json
import os
from datetime import datetime, timezone
from unittest import mock

import test_catalog as catalog
import test_engines as routing
import test_learning as learning
from knowitall2.learning import api_engine as api, cataloguer, extractor, state
from knowitall2.memory import Memory
from knowitall2.store import Store


class ApiTests(learning.LearningTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ, {"KNOWITALL2_HOME": str(self.root / "home"),
                                                       api.KEY_ENV: "fake"}))
        os.environ.pop(api.helper_key.FILE_ENV, None)
        self.post = self.enterContext(mock.patch.object(api, "_post"))
        self.settings = state.LearnerSettings(enabled=True, api_quick_model="gpt-6-luna",
                                              api_filing_model="gpt-5.6-terra", api_limit_usd=1)
        state.save_settings(self.settings)
        self.store = Store.in_memory()
        self.addCleanup(self.store.close)
        self.memory = Memory(self.store, agent="learner", clock=learning.Clock())
        self.state = state.LearnerState(self.root / "state.json")
        self.engine = learning.FakeEngine()

    def reply(self, answer, model="gpt-6-luna"):
        self.post.side_effect = [{"input_tokens": 1000}, {
            "model": model, "status": "completed", "usage": {"input_tokens": 1000, "output_tokens": 200},
            "billing": {"payer": "openai"}, "output": [{"type": "reasoning"}, {"type": "message", "content": [
                {"type": "output_text", "text": json.dumps(answer)}]}]}]

    def learn(self, quick=True):
        state.save_settings(self.settings)
        return learning.learn(logs=[self.log_path], state=self.state, settings=self.settings,
                              memory_factory=lambda: self.memory, extractor=self.engine,
                              dry_run=False, quick=quick, right_away=quick)

    def test_api_quick_pass_and_agent_review(self):
        said = "From now on, always ask before deleting any snapshot. Make that a standing rule."
        learning.LogBuilder(self.project).user(said).assistant(learning.text("OK")).write(self.log_path, idle=False)
        candidate = dict(learning.TwoPassTests.ROUTER, text=f"“{said}”", kind="rule", subjects=["snapshots"],
                         scope="project", evidence=said)
        self.reply({"memories": [candidate]})
        report = self.learn()
        self.assertEqual({"openai-quick": 1}, dict(report.engines), report.blocked)
        self.assertEqual({"fake": 1}, dict(report.filing_engines))
        [record] = self.store.tagged_active("provisional")
        self.assertEqual(("rule", said), (record.kind, record.text))
        self.assertNotIn("total_tokens", report.usage)
        self.assertEqual(1200, report.usage["api_total_tokens"])
        self.assertEqual(0, api.status()["used_usd"])
        self.assertEqual(0.000225, api.status()["complimentary_usd"])
        learning.quiet_longer(self.log_path)
        self.engine.finals.append({"reviews": [learning.review("p1", "confirm")], "memories": []})
        self.learn(quick=False)
        self.assertEqual("final", self.engine.inputs[0][0])
        self.assertFalse(self.store.tagged_active("provisional"))
        self.assertEqual(["/input_tokens", ""], [call.args[0] for call in self.post.call_args_list])
        generation = self.post.call_args.args[1]
        self.assertEqual(8192, generation["max_output_tokens"])
        self.assertFalse(generation["store"])
        self.assertTrue(generation["text"]["format"]["strict"])
        self.assertNotIn("tools", generation)

    def test_original_agent_waits_even_with_cover_and_routing_off(self):
        self.settings.route_by_source = False
        claude, codex = routing.Engine(routing.CLAUDE), routing.Engine(routing.CODEX)
        router = routing.router(self.settings, claude, {routing.CODEX: codex}, covered=True)
        self.assertIs(codex, router.for_source("codex").engine)
        router.block(routing.CODEX, "busy")
        self.assertIsNone(router.for_source("codex").engine)
        self.assertEqual(routing.CODEX, router.waits_for("codex"))

    def test_api_filing_does_not_take_over_profiles_or_quick_learning(self):
        self.settings.api_quick_model = ""
        self.sample_log().write(self.log_path, idle=False)
        self.engine.results.append([])
        self.assertEqual({"fake": 1}, self.learn().engines)
        self.post.assert_not_called()
        record = self.memory.remember("Maple archives hourly.").record
        self.reply({"notes": [catalog.note(record, "Archive schedule", name="Maple")]}, "gpt-5.6-terra")
        native = catalog.FakeEngine()
        report = cataloguer.run_catalog(memory=self.memory, engine=native, budget=2, settings=self.settings)
        self.assertEqual(1, report.filed, report.blocked)
        self.assertEqual(["profile"], [step for step, text in native.inputs])
        self.assertEqual("gpt-5.6-terra", self.post.call_args.args[1]["model"])

    def test_each_task_checks_its_own_output_limit(self):
        for name, model, ceiling in (("quick", "gpt-6-luna", 8192), ("filing", "gpt-5.6-terra", 6144)):
            engine = api.ApiEngine(self.settings, name, None)
            usage = {"input_tokens": 100, "output_tokens": ceiling}
            response = {"model": model, "usage": usage}
            self.assertEqual((100, ceiling, "unknown"), engine._receipt(response, 100))
            usage["output_tokens"] += 1
            with self.assertRaises(ValueError):
                engine._receipt(response, 100)

    def test_schema_bounds_and_booleans(self):
        schema = {"type": "array", "items": {"type": "boolean"}}
        self.assertTrue(api._matches([True, False], schema))
        self.assertFalse(api._matches([1], schema))
        self.assertFalse(api._matches([], dict(schema, minItems=1)))
        self.assertFalse(api._matches([True, False], dict(schema, maxItems=1)))

    def test_filing_batch_and_ceiling(self):
        for i in range(10):
            self.memory.remember(f"Warehouse {i} receives shipment {i + 10} on Tuesday.")
        batch = self.store.unnoted_records(limit=8)
        self.assertEqual(8, len(batch))
        self.reply({"notes": [catalog.note(r, "Shipment day") for r in batch]}, "gpt-5.6-terra")
        report = cataloguer.run_catalog(memory=self.memory, engine=catalog.FakeEngine(), budget=1,
                                         settings=self.settings, coalesce_filing=True, file_only=True)
        self.assertEqual(8, report.filed, report.blocked)
        self.assertEqual(6144, self.post.call_args.args[1]["max_output_tokens"])
        self.assertEqual(2, len(self.store.unnoted_records(limit=10)))

    def test_duplicate_filing_ids_leave_entire_batch_pending(self):
        record = self.memory.remember("Maple archives hourly.").record
        self.memory.remember("Maple runs on Linux.")
        self.reply({"notes": [catalog.note(record, "Archive schedule")]*2}, "gpt-5.6-terra")
        report = cataloguer.run_catalog(memory=self.memory, engine=catalog.FakeEngine(), budget=1,
                                        settings=self.settings)
        self.assertTrue(report.blocked)
        self.assertEqual(1, report.calls)
        self.assertEqual(2, len(self.store.unnoted_records(limit=10)))

    def test_timeout_reserves_full_amount_without_fallback_or_advancing(self):
        self.settings.api_fallback = True
        self.sample_log().write(self.log_path, idle=False)
        self.post.side_effect = [{"input_tokens": 1000}, TimeoutError("sensitive")]
        report = self.learn()
        self.assertTrue(report.blocked)
        self.assertEqual(1, report.calls)
        self.assertNotIn("sensitive", report.blocked)
        self.assertEqual(0, self.state.entry(self.log_path).get("offset", 0))
        self.assertFalse(self.engine.inputs)
        self.assertEqual((1512 * 125 + 8192 * 500) / api.DOLLAR, api.status()["used_usd"])

    def test_no_generation_or_automatic_fallback_on_unavailable_key(self):
        self.assertNotIn(api.KEY_ENV, extractor.engine_environment())
        del os.environ[api.KEY_ENV]
        self.sample_log().write(self.log_path, idle=False)
        self.assertTrue(self.learn().blocked)
        self.assertFalse(self.engine.inputs)
        self.settings.api_fallback = True
        self.engine.run = mock.Mock(return_value={"memories": []})
        self.assertEqual({"fake": 1}, self.learn().engines)
        self.engine.run.assert_called_once()
        self.post.assert_not_called()

    def test_monthly_allowance_is_shared_across_models_and_cannot_be_overbooked(self):
        api._reserve(1, "gpt-5.6-luna", api.DOLLAR - 1, "first")
        with self.assertRaises(extractor.ExtractionError):
            api._reserve(1, "gpt-6-luna", 2, "second")
        self.sample_log().write(self.log_path, idle=False)
        self.assertIn("allowance", self.learn().blocked)
        self.post.assert_not_called()

    def test_rejects_invalid_payload_without_advancing(self):
        self.sample_log().write(self.log_path, idle=False)
        self.reply({"memories": [{"kind": "rule"}]})
        self.assertTrue(self.learn().blocked)
        self.assertEqual(0, self.state.entry(self.log_path).get("offset", 0))
        self.assertFalse(self.store.tagged_active("provisional"))
        self.assertGreater(api.status()["complimentary_usd"], 0)
        self.assertEqual(0, api.status()["used_usd"])

    def test_turning_off_while_counting_tokens_prevents_generation(self):
        def disable(*args):
            state.save_settings(state.LearnerSettings())
            return {"input_tokens": 1000}

        self.sample_log().write(self.log_path, idle=False)
        self.post.side_effect = disable
        self.assertIn("settings changed", self.learn().blocked)
        self.post.assert_called_once()
        self.assertEqual(0, api.status()["used_usd"])

    def test_quick_pause_leaves_agent_review_available(self):
        from knowitall2.learning import command, moments

        del os.environ[api.KEY_ENV]
        self.sample_log().write(self.log_path, idle=False)
        moments.request(transcript=str(self.log_path), session_id=learning.SESSION,
                        agent="claude-code", cwd=str(self.project), reason="commit")
        summary = command.learn_requests(self.store, self.state, self.settings, self.engine)
        self.assertIsNone(summary.blocked)
        self.assertEqual("pending", self.state.entry(self.log_path)["quick_status"])
        self.assertEqual(0, summary.calls)
        self.post.assert_not_called()
        learning.quiet_longer(self.log_path)
        self.learn(quick=False)
        self.assertEqual("final", self.engine.inputs[0][0])

    def test_master_switch_off_mid_count_uses_native_without_generation(self):
        from knowitall2.learning import helper_settings

        def disable(*args):
            helper_settings.configure({"enabled": False})
            return {"input_tokens": 1000}

        self.sample_log().write(self.log_path, idle=False)
        self.post.side_effect = disable
        self.engine.run = mock.Mock(return_value={"memories": []})
        self.assertEqual({"fake": 1}, self.learn().engines)
        self.engine.run.assert_called_once()
        self.post.assert_called_once()
        self.assertEqual(0, api.status()["used_usd"])

    def test_rejected_generation_releases_reservation_and_falls_back(self):
        self.settings.api_fallback = True
        self.sample_log().write(self.log_path, idle=False)
        self.post.side_effect = [{"input_tokens": 100}, api._blocked("HTTP 429", category="http-429")]
        self.engine.run = mock.Mock(return_value={"memories": []})
        self.assertEqual({"fake": 1}, self.learn().engines)
        self.assertEqual(2, self.post.call_count)
        self.assertEqual(0, api.status()["used_usd"])

    def test_high_effort_incomplete_settles_once_without_fallback(self):
        from knowitall2.learning import helpers
        self.settings.api_quick_effort = "high"
        self.settings.api_fallback = True
        self.sample_log().write(self.log_path, idle=False)
        self.post.side_effect = [{"input_tokens": 100}, {
            "model": "gpt-6-luna", "status": "incomplete", "usage": {"input_tokens": 100, "output_tokens": 4096}}]
        self.assertIn("incomplete", self.learn().blocked)
        self.assertEqual((100 * 125 + 4096 * 500) / api.DOLLAR, api.status()["unknown_usd"])
        self.assertEqual(api.status()["unknown_usd"], api.status()["used_usd"])
        self.assertEqual("high", self.post.call_args.args[1]["reasoning"]["effort"])
        self.assertFalse(self.engine.inputs)
        [row] = helpers.status()["recent"]
        self.assertEqual((1, 1, 4196), (row["incomplete"], row["unknown"], row["tokens"]))
        self.assertIsNone(row["estimated_native_tokens"])

    def test_exhausted_allowance_falls_back_then_reopens_without_cooldown(self):
        clock = self.enterContext(mock.patch.object(api, "_now"))
        clock.return_value = datetime(2027, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
        api._reserve(1, "gpt-5.6-terra", api.DOLLAR, "filing")
        api._settle("filing", api.DOLLAR, "developer")
        self.settings.api_fallback = True
        state.save_settings(self.settings)
        self.engine.run = mock.Mock(return_value={"memories": []})
        engine = api.ApiEngine(self.settings, "quick", self.engine)
        kwargs = dict(schema=extractor.OUTPUT_SCHEMA, system_prompt=extractor.SYSTEM_PROMPT)
        engine.run("synthetic", **kwargs)
        self.post.assert_not_called()
        self.engine.run.assert_called_once()
        self.assertEqual("2028-01-01T00:00:00+00:00", api.status()["resets_at"])
        clock.return_value = datetime(2028, 1, 1, tzinfo=timezone.utc)
        self.reply({"memories": []})
        engine.run("synthetic", **kwargs)
        self.assertEqual(2, self.post.call_count)
        self.engine.run.assert_called_once()
        self.assertEqual(0, api.status()["used_usd"])

    def test_reservation_month_is_fixed_even_if_settled_next_month(self):
        clock = self.enterContext(mock.patch.object(api, "_now"))
        feb = datetime(2028, 2, 29, 23, 59, 59, tzinfo=timezone.utc)
        clock.return_value = feb
        api._reserve(1, "gpt-5.6-luna", api.DOLLAR, "old")
        self.assertEqual(1, api.status()["reserved_usd"])
        clock.return_value = datetime(2028, 3, 1, tzinfo=timezone.utc)
        api._reserve(1, "gpt-5.6-luna", api.DOLLAR, "new")
        api._settle("old", api.DOLLAR // 2, "developer")
        api._settle("new", api.DOLLAR, "openai")
        self.assertEqual(0, api.status()["used_usd"])
        self.assertEqual(1, api.status()["complimentary_usd"])
        api._reserve(1, "gpt-6-luna", api.DOLLAR, "another")
        clock.return_value = feb
        self.assertEqual(0.5, api.status()["used_usd"])
        self.assertEqual(0, api.status()["reserved_usd"])

    def test_confirmed_bad_receipts_count_as_unknown_not_in_flight(self):
        self.settings.api_fallback = True
        state.save_settings(self.settings)
        self.engine.run = mock.Mock()
        reserved = 1512 * 125 + 8192 * 500
        for i, changes in enumerate(({"model": "unexpected"}, {"usage": {"input_tokens": -1}},
                                     {"usage": {"input_tokens_details": {
                                         "cache_write_tokens_details": {"ttl_12h_tokens": 1}}}}), 1):
            api.availability.clear("openai-quick")
            self.post.side_effect = [{"input_tokens": 1000}, {"model": "gpt-6-luna", **changes}]
            with self.assertRaises(extractor.ExtractionError) as failed:
                api.ApiEngine(self.settings, "quick", self.engine).run(
                    "synthetic", schema=extractor.OUTPUT_SCHEMA, system_prompt=extractor.SYSTEM_PROMPT)
            self.assertTrue(failed.exception.attempted)
            view = api.status()
            self.assertEqual(0, view["reserved_usd"])
            self.assertEqual(i * reserved / api.DOLLAR, view["unknown_usd"])
            self.assertEqual(view["unknown_usd"], view["used_usd"])
        self.engine.run.assert_not_called()
