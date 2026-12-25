"""Synthetic, offline regressions: guarded upkeep and optional recap."""

import asyncio
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import test_upkeep_recap as base
from len_bot.next.chat import upkeep
from len_bot.next.memory.jobs import MemoryJobs

SCENE = base.SCENE
READ = dict(action="read", path="events/example.md")
WRITE = dict(action="write", path=READ["path"], reason="fixture", content="完整新稿")


def memory_fixture(mem):
    mem.own_bot_path = Mock()
    mem.known_persona_ids = Mock(return_value=set())
    mem.backend.read = AsyncMock(return_value=NS(content="原稿"))
    mem.execute = AsyncMock(return_value='{"hits":[]}')
    return mem


def reply(*actions):
    return NS(
        tool_calls=[NS(id=str(i), name="memory", arguments=a) for i, a in enumerate(actions)],
        message={"role": "assistant", "content": ""},
        text="",
        finish_reason="tool_calls",
    )


class Guard(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fx = base.Memory()
        fx.setUp()
        self.fx = fx
        self.u = fx.u
        self.mem = memory_fixture(self.u.memory)
        self.mem.jobs.create.side_effect = lambda *a: dict(status="running", details={"writes": [], "tools": []})
        self.mem.jobs.details = Mock()
        self.d = upkeep.MemoryDraft(self.mem, SCENE)

    async def test_duplicate_full_file_not_reinjected(self):
        self.assertIn("原稿", await self.d.execute(READ))
        left = self.d.lookup_left
        self.assertNotIn("原稿", await self.d.execute(dict(READ, scope="scene")))
        self.assertEqual(left, self.d.lookup_left)
        self.mem.backend.read.assert_awaited_once()
        await self.d.execute(WRITE)
        self.assertIn("完整新稿", await self.d.execute(READ))

    async def test_cumulative_budget_never_exposes_partial_or_allows_unseen_overwrite(self):
        self.mem.backend.read.return_value = NS(content="旧" * 7000)
        self.assertIn("旧" * 7000, await self.d.execute(READ))
        another = "events/second.md"
        result = await self.d.execute(dict(READ, path=another))
        self.assertNotIn("旧", result)
        with self.assertRaises(ValueError):
            await self.d.execute(dict(WRITE, path=another))
        self.assertEqual(self.d.operations, [])
        await self.d.execute(WRITE)
        self.assertEqual(len(self.d.operations), 1)

    async def test_unrelated_write_does_not_repeat_original(self):
        await self.d.execute(READ)
        self.mem.backend.read.side_effect = FileNotFoundError
        await self.d.execute(dict(WRITE, path="events/new.md"))
        self.assertNotIn("原稿", await self.d.execute(READ))

    async def test_existing_file_can_be_corrected_after_read(self):
        with self.assertRaises(ValueError):
            await self.d.execute(WRITE)
        await self.d.execute(READ)
        await self.d.execute(WRITE)
        self.assertFalse(self.d.unresolved)
        self.assertEqual(self.d.operations, [WRITE])

    async def test_duplicate_search_and_browse_share_limit(self):
        self.mem.execute.side_effect = ['{"hits":[]}', "字" * 13000]
        await self.d.execute(dict(action="search", query="test"))
        left = self.d.lookup_left
        await self.d.execute(dict(action="search", query="test", limit=5))
        self.assertEqual(self.d.lookup_left, left)
        self.assertNotIn("字" * 100, await self.d.execute(dict(action="browse")))
        self.assertEqual(self.mem.execute.await_count, 2)
        self.assertTrue(self.d.lookup_closed)

    async def test_no_timeout_pair_after_non_timeout_or_other_range(self):
        with tempfile.TemporaryDirectory() as tmp, MemoryJobs(Path(tmp) / "test.sqlite3") as jobs:
            jobs.initialize(SCENE, 0)
            for first, error in [
                (1, "TimeoutError:"),
                (1, "ValueError:"),
                (1, "TimeoutError:"),
                (2, "TimeoutError:"),
            ]:
                jobs.status(jobs.create(SCENE, "test", first, 50), "failed", error)
                self.assertFalse(jobs.timed_out_twice(SCENE, first))

    async def test_public_read_not_authority_to_replace_scene(self):
        self.mem.execute.return_value = '{"content":"sample"}'
        await self.d.execute(dict(READ, scope="public"))
        with self.assertRaises(ValueError):
            await self.d.execute(WRITE)

    async def test_new_file_without_read_allowed(self):
        self.mem.backend.read.side_effect = FileNotFoundError
        await self.d.execute(WRITE)
        self.assertEqual(self.d.operations, [WRITE])

    async def test_timeout_retry_shrinks_persisted_range_only(self):
        with tempfile.TemporaryDirectory() as tmp, MemoryJobs(Path(tmp) / "test.sqlite3") as jobs:
            jobs.initialize(SCENE, 0)
            self.u.memory.jobs = jobs
            for n in range(2):
                job = jobs.create(SCENE, "test", 1, 50)
                jobs.status(job, "failed", "TimeoutError: simulated")
                self.u._retry.add(SCENE)
                self.assertEqual((await self.u._plan(SCENE)).through, 50 if n == 0 else 25)
            self.assertEqual(jobs.after(SCENE), 0)
            for start in (1, 26, 51, 76):
                p = await self.u._plan(SCENE)
                self.assertEqual((p.rows[0][0], p.through), (start, start + 24))
                self.u._retry.clear()
                jobs.status(jobs.create(SCENE, "test", start, p.through), "complete")
            self.assertIsNone(await self.u._plan(SCENE))
            self.fx.rows.extend([(n, self.fx.rows[0][1], 1, None) for n in range(101, 201)])
            self.assertEqual((await self.u._plan(SCENE)).through, 150)

    async def test_missing_full_file_prevents_false_success(self):
        self.mem.backend.read.return_value = NS(content="字" * 15000)
        p = await self.u._plan(SCENE)
        with (
            self.assertLogs(upkeep.LOG, level="ERROR"),
            patch.object(
                upkeep, "request_model", AsyncMock(side_effect=[reply(READ), reply(WRITE), base.fake_reply()])
            ),
        ):
            await self.u._run(SCENE, p, [], self.fx.tools)
        self.u._complete.assert_not_called()
        self.assertEqual(self.mem.jobs.status.call_args.args[1], "failed")

    async def test_bounded_reads_then_write_and_final_without_tools(self):
        p = await self.u._plan(SCENE)
        calls = [reply(READ), reply(dict(READ, path="events/b.md")), reply(WRITE), base.fake_reply()]
        model = AsyncMock(side_effect=calls)
        with patch.object(upkeep, "request_model", model):
            await self.u._run(SCENE, p, [], self.fx.tools)
        self.u._complete.assert_awaited_once()
        self.assertEqual(model.await_args.args[4], [])
        self.assertEqual(self.u._complete.await_args.args[-2].operations, [WRITE])

    async def test_repeated_lookup_requests_end_after_write_opportunity(self):
        p = await self.u._plan(SCENE)
        model = AsyncMock(
            side_effect=[
                reply(READ),
                reply(dict(READ, path="events/2.md")),
                reply(dict(READ, path="events/3.md")),
                base.fake_reply(),
            ]
        )
        with patch.object(upkeep, "request_model", model):
            await self.u._run(SCENE, p, [], self.fx.tools)
        self.assertEqual(self.mem.backend.read.await_count, 2)
        self.assertEqual(model.await_args.args[4], [])
        self.u._complete.assert_awaited_once()
        details = self.u._complete.await_args.args[2].memory_job["details"]
        self.assertEqual(details["lookup_rounds"], 2)
        self.assertLessEqual(details["lookup_tokens_estimate"], 12000)

    async def test_lookup_timeout_aborts_before_final_reserve(self):
        p = await self.u._plan(SCENE)
        self.fx.ingest.timeout_seconds = 1

        async def slow(*args, **kwargs):
            await asyncio.sleep(0.9)
            return base.fake_reply()

        with self.assertLogs(upkeep.LOG, level="ERROR"), patch.object(upkeep, "request_model", slow):
            await self.u._run(SCENE, p, [], self.fx.tools)
        self.u._complete.assert_not_called()
        self.assertEqual(self.mem.jobs.status.call_args.args[1], "failed")

    async def test_final_timeout_does_not_commit(self):
        p = await self.u._plan(SCENE)
        with (
            self.assertLogs(upkeep.LOG, level="ERROR"),
            patch.object(
                upkeep, "request_model", AsyncMock(side_effect=[reply(READ), reply(WRITE), TimeoutError("fixture")])
            ),
        ):
            await self.u._run(SCENE, p, [], self.fx.tools)
        self.u._complete.assert_not_called()

    async def test_write_stage_sets_aside_time_for_final_json(self):
        p = await self.u._plan(SCENE)
        self.fx.ingest.timeout_seconds = 0.8
        calls = [reply(READ), reply(dict(READ, path="events/b.md")), reply(WRITE), base.fake_reply()]

        async def respond(*args, **kwargs):
            if not args[4]:
                await asyncio.sleep(0.65)
            return calls.pop(0)

        with patch.object(upkeep, "request_model", respond):
            await self.u._run(SCENE, p, [], self.fx.tools)
        self.u._complete.assert_awaited_once()
        self.assertFalse(calls)

    async def test_cancelled_work_is_never_saved(self):
        p = await self.u._plan(SCENE)
        with patch.object(
            upkeep, "request_model", AsyncMock(side_effect=[reply(READ), reply(WRITE), asyncio.CancelledError()])
        ):
            with self.assertRaises(asyncio.CancelledError):
                await self.u._run(SCENE, p, [], self.fx.tools)
        self.u._complete.assert_not_called()
        self.assertEqual(self.mem.jobs.status.call_args.args[1], "interrupted")

    async def test_too_late_skips_even_planning(self):
        fx = base.Recap()
        await fx.asyncSetUp()
        original = patch.object

        def checked(obj, key, *args, **kwargs):
            if key == "plan_compaction":
                kwargs["side_effect"] = AssertionError("unneeded planning")
            return original(obj, key, *args, **kwargs)

        with patch("unittest.mock.patch.object", side_effect=checked):
            self.assertEqual((await fx.prepare(3)).messages, ["original"])
