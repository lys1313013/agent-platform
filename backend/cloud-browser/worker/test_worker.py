"""Fast unit tests for worker ownership and command fencing (no fake production backend)."""

import asyncio
import io
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from browser import BrowserError, observation_url, origin
from worker import Command, Worker, pack_profile, unpack_profile


class ControlledBrowser:
    def __init__(self):
        self.entered = asyncio.Event()
        self.finish = asyncio.Event()
        self.calls = 0
        self.discards = 0
        self.must_stay_human = False

    async def command(self, *_):
        self.calls += 1
        self.entered.set()
        await self.finish.wait()
        return {"ok": True}

    async def discard(self):
        self.discards += 1

    async def resume_safe(self):
        if self.must_stay_human:
            raise BrowserError("human_required")


def command(request_id="1", epoch=1, url="https://example.org"):
    return Command(request_id=request_id, epoch=epoch, operation="navigate", payload={"url": url})


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.browser = ControlledBrowser()
        self.worker = Worker(self.browser)
        self.worker.started = True

    async def test_transition_fences_inflight_and_queued(self):
        dispatched = asyncio.create_task(self.worker.command(command()))
        await self.browser.entered.wait()
        queued = asyncio.create_task(self.worker.command(command("2")))
        self.assertTrue(self.worker.permit_stream(1, "view"))
        transition = asyncio.create_task(self.worker.set_control(2, "paused"))
        await asyncio.sleep(0)
        self.assertFalse(self.worker.permit_stream(1, "view"))
        self.browser.finish.set()
        for task in (dispatched, queued):
            with self.assertRaisesRegex(BrowserError, "control_transition"):
                await task
        self.assertEqual(await transition, {"epoch": 2, "mode": "paused"})
        self.assertEqual(self.browser.calls, 1)
        with self.assertRaisesRegex(BrowserError, "agent_paused"):
            await self.worker.command(command(epoch=2))

    async def test_duplicate_is_replayed_but_different_payload_is_rejected(self):
        self.browser.finish.set()
        await self.worker.command(command())
        self.assertEqual(await self.worker.command(command()), {"ok": True})
        with self.assertRaisesRegex(BrowserError, "request_conflict"):
            await self.worker.command(command(url="https://example.net"))
        self.worker.replies.clear()
        with self.assertRaisesRegex(BrowserError, "duplicate_request"):
            await self.worker.command(command())
        self.assertEqual(self.browser.calls, 1)

    async def test_handoff_does_not_return_to_visible_sensitive_page(self):
        await self.worker.set_control(2, "paused")
        self.browser.must_stay_human = True
        with self.assertRaisesRegex(BrowserError, "human_required"):
            await self.worker.set_control(3, "agent")
        self.assertFalse(self.worker.permit_stream(2, "view"))
        self.assertEqual(self.worker.epoch, 2)
        self.browser.must_stay_human = False
        await self.worker.set_control(3, "agent")
        self.assertTrue(self.worker.permit_stream(3, "view"))

    def test_observation_never_returns_query_fragment_or_url_credentials(self):
        self.assertEqual(origin("https://EXAMPLE.com:443/a?b=c"), "https://example.com")
        self.assertEqual(observation_url("https://example.com/a?token=secret#password"), "https://example.com/a")
        for url in ("file:///etc/passwd", "https://site.example@other.example", "https:\\example.com"):
            with self.assertRaisesRegex(BrowserError, "invalid_url"):
                origin(url)


class ProfileTransportTests(unittest.TestCase):
    def test_profile_roundtrip_uses_actual_tar_and_many_items(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            profile = Path(tmp) / "chromium-profile"
            profile.mkdir()
            for i in range(160):
                (profile / f"child-{i}").write_bytes(b"profile")
            with patch("worker.PROFILE_DIR", profile):
                archive = io.BytesIO()
                pack_profile(archive)
                for entry in profile.iterdir():
                    entry.unlink()
                profile.rmdir()
                archive.seek(0)
                unpack_profile(archive)
            self.assertEqual((profile / "child-129").read_bytes(), b"profile")
            self.assertEqual(len(list(profile.iterdir())), 160)

    def test_import_rejects_traversal_and_link(self):
        for entry in ("chromium-profile/../escape", "chromium-profile/link"):
            with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
                target = Path(tmp) / "chromium-profile"
                stream = io.BytesIO()
                with tarfile.open(fileobj=stream, mode="w") as archive:
                    info = tarfile.TarInfo(entry)
                    info.type = tarfile.SYMTYPE if entry.endswith("/link") else tarfile.REGTYPE
                    info.linkname = "/etc/passwd"
                    archive.addfile(info)
                stream.seek(0)
                with patch("worker.PROFILE_DIR", target), self.assertRaisesRegex(BrowserError, "invalid_profile_archive"):
                    unpack_profile(stream)
                self.assertFalse(target.exists())
