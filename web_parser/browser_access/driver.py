"""Interrupt the Playwright driver owned by a stalled browser walk."""

import asyncio
from collections.abc import Callable
from contextlib import suppress
from subprocess import Popen
from threading import Timer

from playwright.sync_api import Playwright


_DRIVER_STOP_GRACE_SECONDS = 5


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
    process_transport = getattr(process, "_transport", None)
    child = process_transport.get_extra_info("subprocess") if process_transport is not None else None
    native_process = child if isinstance(child, Popen) else None

    def kill_driver() -> None:
        with suppress(ProcessLookupError):
            if native_process is not None:
                if native_process.poll() is None:
                    native_process.kill()
            elif process.returncode is None:
                process.kill()

    def close_driver() -> None:
        if process.returncode is None and process.stdin is not None:
            process.stdin.close()
        if native_process is None:
            loop.call_later(_DRIVER_STOP_GRACE_SECONDS, kill_driver)

    def interrupt() -> None:
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(close_driver)
        if native_process is not None:
            # The worker may be unable to run callbacks on the Playwright loop.
            timer = Timer(_DRIVER_STOP_GRACE_SECONDS, kill_driver)
            timer.daemon = True
            timer.start()

    return interrupt
