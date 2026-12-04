"""Interrupt the Playwright driver owned by a stalled browser walk."""

import asyncio
from collections.abc import Callable
from contextlib import suppress

from playwright.sync_api import Playwright


def driver_interrupt(playwright: Playwright) -> Callable[[], None] | None:
    # Playwright's sync API has no thread-safe abort or public driver process handle.
    # Keep the access to the pinned version's transport in this adapter.
    implementation = getattr(playwright, "_impl_obj", None)
    connection = getattr(implementation, "_connection", None)
    transport = getattr(connection, "_transport", None)
    process = getattr(transport, "_proc", None)
    if not isinstance(process, asyncio.subprocess.Process):
        return None
    loop = asyncio.get_running_loop()

    def kill_driver() -> None:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()

    def close_driver() -> None:
        if process.returncode is None and process.stdin is not None:
            process.stdin.close()
            loop.call_later(5, kill_driver)

    def interrupt() -> None:
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(close_driver)

    return interrupt
