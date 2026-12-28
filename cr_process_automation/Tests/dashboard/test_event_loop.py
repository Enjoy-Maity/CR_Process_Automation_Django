"""Tests for the Windows asyncio policy guard used by Playwright threads."""

import asyncio
import sys
import unittest

from dashboard.utils.event_loop import ensure_windows_proactor_event_loop_policy

IS_WINDOWS = sys.platform == "win32"


@unittest.skipUnless(IS_WINDOWS, "Windows-only event loop policy behaviour")
class WindowsProactorPolicyTests(unittest.TestCase):
    def setUp(self):
        self._original_policy = asyncio.get_event_loop_policy()
        self.addCleanup(asyncio.set_event_loop_policy, self._original_policy)

    def test_noop_when_policy_is_already_proactor(self):
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        self.assertFalse(ensure_windows_proactor_event_loop_policy())
        self.assertIsInstance(
            asyncio.get_event_loop_policy(),
            asyncio.WindowsProactorEventLoopPolicy,
        )

    def test_selector_policy_is_switched_to_proactor(self):
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        self.assertTrue(ensure_windows_proactor_event_loop_policy())
        self.assertIsInstance(
            asyncio.get_event_loop_policy(),
            asyncio.WindowsProactorEventLoopPolicy,
        )

    def test_new_loop_after_switch_supports_subprocess_transport(self):
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        ensure_windows_proactor_event_loop_policy()
        loop = asyncio.new_event_loop()
        try:
            # The Proactor loop is the only Windows loop implementing
            # subprocess transports (Playwright spawns its driver that way).
            self.assertIsInstance(loop, asyncio.ProactorEventLoop)
            self.assertNotEqual(
                type(loop)._make_subprocess_transport,
                asyncio.base_events.BaseEventLoop._make_subprocess_transport,
            )
        finally:
            loop.close()


if __name__ == "__main__":
    unittest.main()
