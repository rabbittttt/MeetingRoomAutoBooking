"""Run the actual booking schedulers with a controllable clock and fake browser."""
import asyncio
from contextlib import ExitStack
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import booking_core as core


class ScheduledBrowserLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.open_at = core.at_cn(date(2030, 1, 7), "08:30:00")
        self.prepare_at = self.open_at - timedelta(minutes=5)
        self.guard_at = self.prepare_at - timedelta(minutes=2)
        self.clock = self.guard_at - timedelta(minutes=1)
        self.tick = asyncio.Event()
        self.waiters = {}
        self.sessions = []
        self.current_session = None
        self.authenticated = asyncio.Queue()
        self.prepared = asyncio.Queue()
        self.submitted = asyncio.Queue()
        self.receipts = asyncio.Queue()
        self.closed = asyncio.Queue()

        stack = ExitStack()
        self.addCleanup(stack.close)
        self.profile = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "browser-profile"
        self.launch = AsyncMock(side_effect=self.launch_context)
        manager = MagicMock()
        manager.__aenter__ = AsyncMock(
            return_value=SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=self.launch))
        )
        manager.__aexit__ = AsyncMock(return_value=False)
        weekday = self.open_at.date().isoweekday()
        config = dict(
            STOP_REQUESTED=asyncio.Event(),
            DRIVER_LOST=asyncio.Event(),
            AUTH_BLOCKED=asyncio.Event(),
            CONFIG_BLOCKED=asyncio.Event(),
            PROFILE_DIR=self.profile,
            ROOMS=[core.RoomSpec("F5", "7F-A05R", 1)],
            RELEASE_TARGETS=[],
            WEEKLY_RELEASE_RULES=[{"weekday": weekday, "start": "10:00",
                                   "end": "11:00", "areas": ["F5"]}],
            WATCH_TARGETS=[],
            WATCH_INTERVAL_SECONDS=10,
            WATCH_DURATION_MINUTES=None,
            WATCH_STOP_AT_MEETING_START=True,
            RELEASE_OPEN_AT="08:30:00",
            RELEASE_PREPARE_BEFORE_SECONDS=300,
            RELEASE_STOP_AFTER_SECONDS=300,
            WATCH_PREP_GUARD_SECONDS=120,
            async_playwright=Mock(return_value=manager),
            setup_logging=Mock(),
            require_authorized_account=Mock(return_value="offline-test"),
            auth_preflight=AsyncMock(side_effect=self.authenticate),
            now_cn=lambda: self.clock,
            wait_until=self.wait_until,
            sleep_or_stop=self.sleep_or_stop,
            prepare_until_release=self.prepare,
            release_worker=self.submit,
        )
        stack.enter_context(patch.multiple(core, **config))

    async def launch_context(self, **kwargs):
        self.assertIsNone(self.current_session, "The same login profile cannot open twice")
        self.assertEqual(kwargs["user_data_dir"], str(self.profile))
        context = SimpleNamespace(number=len(self.sessions) + 1,
                                  opened_at=self.clock, set_default_timeout=Mock())
        page = SimpleNamespace(context=context, url="about:blank", on=Mock(),
                               is_closed=Mock(return_value=False))
        handlers = {}
        context.pages = [page]
        context.on = handlers.__setitem__

        async def close():
            self.assertIs(self.current_session, context)
            self.current_session = None
            if on_close := handlers.get("close"):
                on_close(context)
            self.closed.put_nowait(context)

        context.close = AsyncMock(side_effect=close)
        self.current_session = context
        self.sessions.append(context)
        return context

    async def authenticate(self, page, **kwargs):
        self.authenticated.put_nowait(page.context)
        return True

    async def prepare(self, page, room, target, opened, deadline):
        self.prepared.put_nowait((page.context, target.day, self.clock))
        return True

    async def submit(self, page, room, job, opened, deadline, ready):
        await self.wait_until(opened)
        self.submitted.put_nowait(page.context)
        await self.receipts.get()
        job.done.set()
        return "success"

    def advance_to(self, moment):
        self.assertGreaterEqual(moment, self.clock)
        self.clock = moment
        previous_tick = self.tick
        self.tick = asyncio.Event()
        previous_tick.set()

    async def wait_until(self, moment):
        self.waiters.setdefault(moment, asyncio.Event()).set()
        while self.clock < moment and not core.STOP_REQUESTED.is_set():
            signals = [asyncio.create_task(event.wait())
                       for event in (self.tick, core.STOP_REQUESTED)]
            try:
                await asyncio.wait(signals, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for signal in signals:
                    signal.cancel()
                await asyncio.gather(*signals, return_exceptions=True)
        core.raise_if_run_stopped()

    async def sleep_or_stop(self, seconds):
        await self.wait_until(self.clock + timedelta(seconds=seconds))

    async def waiting_for(self, moment):
        await asyncio.wait_for(self.waiters.setdefault(moment, asyncio.Event()).wait(), 2)

    async def receive(self, queue):
        return await asyncio.wait_for(queue.get(), 2)

    def start(self, mode):
        task = asyncio.create_task(core.main(mode))

        async def clean_up():
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        self.addAsyncCleanup(clean_up)
        return task

    async def test_weekly_release_opens_at_prepare_and_closes_after_each_receipt(self):
        task = self.start("release")
        for week in range(2):
            offset = timedelta(weeks=week)
            prepare_at, open_at = self.prepare_at + offset, self.open_at + offset
            self.advance_to(prepare_at - timedelta(seconds=1))
            await self.waiting_for(prepare_at)
            self.assertIsNone(self.current_session)
            self.assertEqual(self.launch.await_count, week)

            self.advance_to(prepare_at)
            context = await self.receive(self.authenticated)
            self.assertEqual(context.opened_at, prepare_at)
            self.assertEqual(await self.receive(self.prepared),
                             (context, open_at.date() + timedelta(days=7), prepare_at))

            self.advance_to(open_at)
            self.assertIs(await self.receive(self.submitted), context)
            context.close.assert_not_awaited()
            self.receipts.put_nowait(True)
            self.assertIs(await self.receive(self.closed), context)
            self.assertFalse(core.DRIVER_LOST.is_set())
            self.assertFalse(task.done())

        core.STOP_REQUESTED.set()
        await asyncio.wait_for(task, 2)
        self.assertEqual(len(self.sessions), 2)
        for context in self.sessions:
            context.close.assert_awaited_once()

    async def test_stop_while_waiting_for_release_leaves_browser_unopened(self):
        task = self.start("release")
        self.advance_to(self.prepare_at - timedelta(seconds=1))
        await self.waiting_for(self.prepare_at)
        core.STOP_REQUESTED.set()
        await asyncio.wait_for(task, 2)
        self.launch.assert_not_awaited()
        core.auth_preflight.assert_not_awaited()

    async def test_release_deadline_cancels_unfinished_login_and_closes_browser(self):
        login_cancelled = asyncio.Event()

        async def slow_authentication(page):
            self.authenticated.put_nowait(page.context)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                login_cancelled.set()
                raise

        with patch.object(core, "auth_preflight", slow_authentication):
            task = self.start("release")
            self.advance_to(self.prepare_at)
            context = await self.receive(self.authenticated)
            self.assertEqual(context.opened_at, self.prepare_at)
            context.close.assert_not_awaited()

            self.advance_to(self.open_at + timedelta(seconds=core.RELEASE_STOP_AFTER_SECONDS))
            self.assertIs(await self.receive(self.closed), context)
            self.assertTrue(login_cancelled.is_set())
            self.assertFalse(core.DRIVER_LOST.is_set())
            self.assertTrue(self.prepared.empty())
            self.assertTrue(self.submitted.empty())
            await self.waiting_for(self.guard_at + timedelta(weeks=1))
            self.launch.assert_awaited_once()

            core.STOP_REQUESTED.set()
            await asyncio.wait_for(task, 2)

    async def test_active_watch_shares_release_browser_and_closes_it_before_next_cycle(self):
        watch_started, watch_finished = asyncio.Queue(), asyncio.Queue()

        async def watch_cycle(pages, job, rooms, **kwargs):
            page = await anext(pages)
            if self.clock >= self.open_at:
                job.done.set()
                watch_finished.put_nowait(page.context)
            else:
                watch_started.put_nowait(page.context)

        raw = {"date": self.open_at.date().isoformat(), "start": "10:00",
               "end": "11:00", "areas": ["F5"]}
        with patch.multiple(core, WATCH_TARGETS=[raw], watch_cycle=watch_cycle):
            task = self.start("both")
            context = await self.receive(watch_started)
            self.assertLess(context.opened_at, self.guard_at)

            self.advance_to(self.prepare_at - timedelta(seconds=1))
            await self.waiting_for(self.prepare_at)
            self.advance_to(self.prepare_at)
            prepared_context, _, _ = await self.receive(self.prepared)
            self.assertIs(prepared_context, context)

            self.advance_to(self.open_at)
            self.assertIs(await self.receive(self.submitted), context)
            self.receipts.put_nowait(True)
            next_guard = self.guard_at + timedelta(weeks=1)
            await self.waiting_for(next_guard)
            context.close.assert_not_awaited()

            self.advance_to(self.open_at + timedelta(seconds=20))
            self.assertIs(await self.receive(watch_finished), context)
            self.advance_to(self.open_at + timedelta(seconds=40))
            self.assertIs(await self.receive(self.closed), context)
            self.launch.assert_awaited_once()
            core.auth_preflight.assert_awaited_once()

            next_prepare = self.prepare_at + timedelta(weeks=1)
            self.advance_to(next_prepare - timedelta(seconds=1))
            await self.waiting_for(next_prepare)
            self.assertIsNone(self.current_session)
            self.advance_to(next_prepare)
            next_context, _, _ = await self.receive(self.prepared)
            self.assertIsNot(next_context, context)
            self.assertEqual(next_context.opened_at, next_prepare)

            core.STOP_REQUESTED.set()
            await asyncio.wait_for(task, 2)
            self.assertIs(await self.receive(self.closed), next_context)


if __name__ == "__main__":
    unittest.main()
