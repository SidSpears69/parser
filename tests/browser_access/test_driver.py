"""Verify that the watchdog can stop the owned driver without its event loop."""

import asyncio
from subprocess import Popen
import unittest
from unittest.mock import Mock, patch

from playwright.sync_api import Playwright

from web_parser.browser_access.driver import driver_interrupt


class DriverInterruptTests(unittest.TestCase):
    @staticmethod
    def test_driver_can_be_killed_while_playwright_loop_is_blocked():
        native_process = Mock(spec=Popen)
        native_process.poll.return_value = None
        process_transport = Mock()
        process_transport.get_extra_info.return_value = native_process
        stdin = Mock()
        process = Mock(spec=asyncio.subprocess.Process, _transport=process_transport, stdin=stdin)
        connection = Mock(_transport=Mock(_proc=process))
        playwright = Mock(spec=Playwright, _impl_obj=Mock(_connection=connection))

        with (
            patch("web_parser.browser_access.driver.asyncio.get_running_loop") as get_loop,
            patch("web_parser.browser_access.driver.Timer") as timer,
        ):
            interrupt = driver_interrupt(playwright)
            assert interrupt is not None
            interrupt()

        get_loop.return_value.call_soon_threadsafe.assert_called_once()
        timer.return_value.start.assert_called_once()
        stop_driver = timer.call_args.args[1]
        stop_driver()

        native_process.kill.assert_called_once_with()
        stdin.close.assert_not_called()
