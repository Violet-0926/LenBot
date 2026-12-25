"""Offline exercises for bounded upkeep and optional compaction on the installed 0.4.0."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from len_bot.next.chat import upkeep, session
from len_bot.next.memory.jobs import MemoryJobs
from len_bot.next.models.protocols import build_request
from len_bot.next.models import client, request
from len_bot.next.platform.messages import ChatMessage, Segment, Sender

SCENE = "onebot:group:0"


def fake_reply():
    return client.parse_chat_completion(
        {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}]}
    )


class Memory(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.after = 0
        self.rows = [
            (
                n,
                ChatMessage(
                    id=str(n),
                    platform="onebot",
                    bot_id="bot",
                    scene=SCENE,
                    platform_message_id=str(n),
                    sender=Sender("a", "a", None, None),
                    time=1,
                    segments=[Segment("text", {"text": f"sample-{n}!"})],
                    reply_to=None,
                    mentions_bot=False,
                    is_self=False,
                    send_status="received",
                ),
                1,
                None,
            )
            for n in range(1, 101)
        ]
        self.ingest = NS(
            batch_size=100,
            min_messages=80,
            idle_seconds=100,
            max_age_seconds=5000,
            max_steps=8,
            timeout_seconds=180,
        )
        cfg = NS(
            scenes={SCENE: NS(memory_plugin=None, learning=None, attention=NS(other_bot_ids=[]))},
            bot_id="bot",
            memory=NS(ingest=self.ingest),
            compaction=NS(input_tokens=60000),
            scene_timezone=lambda _: "Asia/Shanghai",
        )

        async def read(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        store = NS(
            db=Mock(),
            now=lambda: 1000,
            max_message_seq=lambda _: 0,
            read=read,
            session_through=lambda _: 0,
            memory_messages=lambda scene, start, limit, exclude_records: [
                r for r in self.rows if r[0] > start and r[0] not in exclude_records
            ][:limit],
            last_memory_input_at=lambda *a, **kw: 1,
            read_message=lambda scene, n: self.rows[n - 1][1],
        )
        jobs = NS(
            initialize=Mock(),
            latest=Mock(return_value=None),
            after=lambda _: self.after,
            excluded_records=Mock(return_value=[]),
            create=Mock(side_effect=lambda *a: dict(status="running", details={"writes": []})),
            status=Mock(),
        )
        mem = NS(jobs=jobs, backend=NS(tree=AsyncMock(return_value=[])), settings=NS(backend="test"))
        self.u = upkeep.SessionUpkeep(cfg, store, Mock(), memory=mem)
        self.u._complete = AsyncMock()
        self.tools = [{"function": {"name": n}} for n in ("memory", "say")]

    async def test_due_range_sliced_even_with_80_minimum(self):
        u = self.u
        self.assertEqual((await u._plan(SCENE)).through, 50)
        self.assertEqual((await u._plan(SCENE)).through, 50)
        self.after = 50
        tail = await u._plan(SCENE)
        self.assertEqual([r[0] for r in tail.rows], list(range(51, 101)))
        self.after = 100
        self.assertIsNone(await u._plan(SCENE))

    async def test_not_due_and_exclusions(self):
        self.rows = self.rows[:79]
        self.assertIsNone(await self.u._plan(SCENE))
        self.u._force[SCENE] = object()
        self.u.memory.jobs.excluded_records.return_value = [4, 5]
        p = await self.u._plan(SCENE)
        self.assertEqual(p.through, 52)
        self.assertNotIn(4, [r[0] for r in p.rows])
        self.after = 52
        self.u._force.clear()
        self.assertEqual((await self.u._plan(SCENE)).through, 79)

    async def test_failure_cannot_skip_messages(self):
        self.u.memory.jobs.latest.return_value = {"status": "failed"}
        self.assertIsNone(await self.u._plan(SCENE))
        self.u._retry.add(SCENE)
        plan = await self.u._plan(SCENE)
        with (
            patch.object(upkeep, "request_model", new=AsyncMock(side_effect=TimeoutError("offline"))),
            self.assertLogs(upkeep.LOG, level="ERROR"),
        ):
            await self.u._run(SCENE, plan, [], self.tools)
        self.u._complete.assert_not_called()
        self.assertEqual(self.u.memory.jobs.status.call_args.args[1], "failed")
        self.assertEqual((await self.u._plan(SCENE)).through, 50)

    async def test_long_history_excluded_batch_kept(self):
        plan = await self.u._plan(SCENE)
        history = [{"role": "system", "content": "OLD-" + "字" * 30000}]
        with patch.object(upkeep, "request_model", new=AsyncMock(return_value=fake_reply())) as model:
            await self.u._run(SCENE, plan, history, self.tools)
        messages, tools = model.await_args.args[3:5]
        self.assertEqual(tools, self.tools[:1])
        self.assertNotIn("OLD-", str(messages))
        self.assertIn("sample-1!", str(messages))
        self.assertIn("sample-50!", str(messages))
        self.assertNotIn("sample-51!", str(messages))
        self.u._complete.assert_awaited_once()

    async def test_real_sqlite_failed_range_resumes_without_skipping(self):
        u = self.u
        del u._complete
        with tempfile.TemporaryDirectory() as folder, MemoryJobs(Path(folder) / "memory.sqlite3") as jobs:
            u.memory.jobs = jobs
            jobs.initialize(SCENE, 0)
            failed = jobs.create(SCENE, "test", 1, 100)
            jobs.status(failed, "failed", "historical timeout")
            self.assertIsNone(await u._plan(SCENE))
            u.retry(SCENE, "memory")
            with patch.object(
                upkeep,
                "request_model",
                new=AsyncMock(side_effect=[fake_reply(), TimeoutError("test"), fake_reply()]),
            ):
                for expected_first, expected_end, expected_cursor in [(1, 50, 50), (51, 100, 50), (51, 100, 100)]:
                    p = await u._plan(SCENE)
                    self.assertEqual((p.rows[0][0], p.through), (expected_first, expected_end))
                    u._retry.clear()
                    if expected_end > expected_cursor:
                        with self.assertLogs(upkeep.LOG, level="ERROR"):
                            await u._run(SCENE, p, [], self.tools)
                        self.assertIsNone(await u._plan(SCENE))
                        u.retry(SCENE, "memory")
                    else:
                        await u._run(SCENE, p, [], self.tools)
                    self.assertEqual(jobs.after(SCENE), expected_cursor)
                self.assertIsNone(await u._plan(SCENE))
                self.assertEqual(jobs.latest(SCENE)["status"], "complete")

    async def test_private_effort(self):
        for role, name, quick, want in [
            ("upkeep", "deepseek-v4.1-flash-1214", None, "low"),
            ("upkeep", "deepseek-v4.1-flash-1214", "medium", "medium"),
            ("mind", "deepseek-v4.1-flash-1214", None, "high"),
            ("pulse", "deepseek-v4.1-flash-1214", None, "high"),
            ("upkeep", "other-model", None, "high"),
        ]:
            s = client.ModelSettings(
                api="openai-chat",
                model=name,
                api_key="dummy",
                base_url="https://test.invalid",
                reasoning_effort="high",
            )
            model = NS(settings=s, complete=AsyncMock(return_value=fake_reply()))
            b = NS(
                history_policy="native",
                provider="test",
                model=name,
                max_output_tokens=1024,
                context_window_tokens=4096,
                quick_reasoning_effort=quick,
            )
            await request.request_model(
                NS(binding=lambda _: b),
                NS(call=AsyncMock(), end_call=Mock()),
                model,
                [],
                [],
                scene=SCENE,
                role=role,
                quick=True,
                input_estimate=(10, "test"),
            )
            chosen = model.complete.await_args.kwargs["settings"] or s
            self.assertEqual(chosen.reasoning_effort, want)
            self.assertEqual(
                build_request(chosen, [{"role": "user", "content": "sample"}], [])[1]["reasoning_effort"], want
            )
            self.assertEqual(s.reasoning_effort, "high")
            self.assertEqual(chosen.timeout_seconds, 90 if role == "upkeep" else 60)


class Recap(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()
        self.plan = NS(through=5, kept_first=None, request_messages=[{"role": "user", "content": "history"}])
        self.cfg = NS(
            scene=SCENE,
            recap_plugin=None,
            recap_output_tokens=30,
            recap_reasoning_reserve=10,
            turn_timeout_seconds=90,
            models=NS(roles=NS(mind=NS(context_window_tokens=1000, max_output_tokens=100))),
            compaction=NS(input_tokens=500, keep_recent_tokens=50),
        )
        self.ctx = NS(
            config=self.cfg,
            store=NS(call=AsyncMock(), commit_recap=Mock()),
            request=AsyncMock(return_value=NS(text="done")),
        )

    async def test_short_timeout_no_commit_then_manual_ok(self):
        async def sleepy(*a, **kw):
            await asyncio.sleep(2)

        self.ctx.request.side_effect = sleepy
        with self.assertRaises(TimeoutError):
            await session.Chat.compact(self.ctx, "turn", self.plan, recap_deadline=self.loop.time() + 0.04)
        self.ctx.store.call.assert_not_awaited()
        self.ctx.request.side_effect = None
        await session.Chat.compact(self.ctx, "turn", self.plan)
        self.ctx.store.call.assert_awaited_once_with(self.ctx.store.commit_recap, SCENE, 5, "done")

    async def prepare(self, remaining, estimate=700):
        f = self.ctx
        f.announce_reference = AsyncMock()
        f.compaction_held_at = None
        f._recap_cooldown_until = 0
        f.turn_deadline = NS(when=lambda: self.loop.time() + remaining)
        f.turn_stopped = False
        f._unseen_tool_seq = None
        f.mind = Mock()
        f.store = Mock(now=lambda: 100)
        f.store.call = AsyncMock()
        f.store.read = AsyncMock(side_effect=[10, (None, []), [], {}, (estimate, "test")])
        f.toolset = NS(tools=[], core_tools=[])
        parts = NS(messages=lambda: ["original"], history=[], system={}, snapshot={}, snapshot_index=0)
        f.context = Mock(project_parts=AsyncMock(return_value=parts))
        f.compact = AsyncMock(side_effect=TimeoutError("synthetic"))
        with (
            patch.object(session, "plan_compaction", return_value=self.plan),
            patch.object(session, "read_prompt", return_value=""),
        ):
            return await session.Chat.prepare_context(f, "turn", observed_at=99)

    async def test_budget_reserves_reply_and_cools_down(self):
        with self.assertLogs(session.logger, level="WARNING"):
            result = await self.prepare(90)
        self.assertEqual(result.messages, ["original"])
        self.assertGreater(self.ctx._recap_cooldown_until, 100)
        deadline = self.ctx.compact.await_args.kwargs["recap_deadline"]
        self.assertAlmostEqual(deadline - self.loop.time(), 50, delta=1)

    async def test_late_turn_skips_optional_recap(self):
        self.assertEqual((await self.prepare(32)).messages, ["original"])
        self.ctx.compact.assert_not_awaited()

    async def test_required_compression_never_sends_oversized_context(self):
        with self.assertRaises(TimeoutError):
            await self.prepare(32, 950)
        self.ctx.compact.assert_awaited_once()
        self.assertIsNone(self.ctx.compact.await_args.kwargs.get("recap_deadline"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
