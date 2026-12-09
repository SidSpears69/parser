"""Navigation and error handling shared by marketplace page loaders."""

from contextlib import suppress
from dataclasses import dataclass, field
import re
from typing import Literal
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError, Page, Response
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from web_parser.browser_access.checks import AUTH_OR_RATE_LIMIT_STATUSES, is_ozon_url
from web_parser.browser_access.models import (
    BrowserAccessDenied, BrowserFetchFailed, BrowserLoginRequired, BrowserProxyAuthenticationRequired,
    BrowserProxyConnectionFailed, BrowserSessionClosed,
)
from web_parser.browser_access.proxy_health import http_proxy_gateway_status
from web_parser.browser_access.session import BrowserSession
from web_parser.network_errors import browser_interruption_reason, request_failure_reason
from web_parser.socks5_relay import responds_to_socks5_greeting


_NAVIGATION_TIMEOUT_MS = 30_000
# Playwright can leave the API name blank while retaining the colon separator.
_NAVIGATION_ERROR_PREFIX = r"(?:(?:Page\.goto)?:[ \t]*)?"
_NAVIGATION_TIMEOUT = re.compile(rf"^{_NAVIGATION_ERROR_PREFIX}Timeout \d+ms exceeded\.(?:\s|$)")
_PROXY_CONNECTION_ERROR = re.compile(
    rf"^{_NAVIGATION_ERROR_PREFIX}(?:net::ERR_PROXY_CONNECTION_FAILED|NS_ERROR_PROXY_CONNECTION_REFUSED)(?:\s|$)"
)
_SOCKS_CONNECTION_ERROR = re.compile(
    rf"^{_NAVIGATION_ERROR_PREFIX}net::ERR_SOCKS_CONNECTION_FAILED(?:\s|$)"
)
_HTTP_PROXY_PROBE_ERROR = re.compile(
    rf"^{_NAVIGATION_ERROR_PREFIX}(?:net::ERR_CONNECTION_RESET|NS_ERROR_NET_RESET"
    r"|net::ERR_TUNNEL_CONNECTION_FAILED)(?:\s|$)"
)
_NAVIGATION_ABORT_ERROR = re.compile(
    rf"^{_NAVIGATION_ERROR_PREFIX}(?:NS_ERROR_ABORT|net::ERR_ABORTED)(?:\s|$)"
)
_GENERIC_NAVIGATION_ERROR = re.compile(rf"^{_NAVIGATION_ERROR_PREFIX}net::ERR_FAILED(?:\s|$)")
_HTTP_RESPONSE_CODE_FAILURE = "net::ERR_HTTP_RESPONSE_CODE_FAILURE"
_PROXY_CONNECT_TIMEOUT_SECONDS = 2
_SOCKS5_CHECK_TIMEOUT_MS = 5_000


@dataclass(slots=True)
class NavigationState:
    """Record document responses and the last navigation error for one URL."""

    document_statuses: list[int] = field(default_factory=list)
    error: PlaywrightError | None = None
    last_ozon_status: int | None = None

    @property
    def timed_out(self) -> bool:
        return isinstance(self.error, PlaywrightTimeoutError) or (
            self.error is not None and _NAVIGATION_TIMEOUT.match(str(self.error)) is not None
        )

    @property
    def aborted(self) -> bool:
        return self.error is not None and _NAVIGATION_ABORT_ERROR.match(str(self.error)) is not None


class BrowserNavigation(BrowserSession):
    """Navigate the current tab while preserving its proxy and session state."""

    def _begin_navigation(self) -> None:
        self._check_cancelled()
        if self._navigated_once:
            self._sleep(self.pause_seconds)
            self._check_cancelled()
        self._navigated_once = True

    def _navigate(
        self, page: Page, url: str, *, wait_until: Literal["domcontentloaded", "load"], state: NavigationState,
    ) -> Response | None:
        ozon = is_ozon_url(url)
        observe_status = ozon or (self._strict_access and self.proxy is not None)
        navigation_status: int | None = None
        state.last_ozon_status = None
        worker_origin: str | None = None
        worker_recovery_attempted = False

        def capture_status(observed_response: Response) -> None:
            nonlocal navigation_status, worker_origin
            request = observed_response.request
            with suppress(PlaywrightError):
                if request.is_navigation_request() and request.frame == page.main_frame:
                    state.document_statuses.append(observed_response.status)
                    if not ozon:
                        return
                    navigation_status = observed_response.status if is_ozon_url(observed_response.url) else None
                    state.last_ozon_status = navigation_status
                    parts = urlsplit(observed_response.url)
                    worker_origin = (
                        f"{parts.scheme}://{parts.netloc}"
                        if navigation_status == 407 and observed_response.from_service_worker is True
                        and parts.scheme == "https" else None
                    )

        if observe_status:
            page.on("response", capture_status)
        try:
            while True:
                state.error = None
                try:
                    response = page.goto(url, wait_until=wait_until, timeout=_NAVIGATION_TIMEOUT_MS)
                except PlaywrightError as error:
                    state.error = error
                    self._check_browser_interruption(error)
                    if self._proxy_connection_failed(error):
                        self._check_cancelled()
                        raise BrowserProxyConnectionFailed("Не удалось установить соединение с прокси.") from error
                    message = str(error)
                    if navigation_status == 407 and (
                        _HTTP_RESPONSE_CODE_FAILURE in message or "net::ERR_INVALID_AUTH_CREDENTIALS" in message
                    ):
                        if not worker_recovery_attempted and worker_origin and self._strict_access:
                            worker_recovery_attempted = True
                            if self._clear_ozon_service_worker(page, worker_origin):
                                navigation_status, worker_origin = None, None
                                self._begin_navigation()
                                continue
                        raise BrowserProxyAuthenticationRequired() from error
                    if (
                        navigation_status is not None and 400 <= navigation_status < 600
                        and _HTTP_RESPONSE_CODE_FAILURE in message
                    ):
                        self._check_cancelled()
                        message = (
                            f"Ozon вернул HTTP {navigation_status} для страницы, "
                            "и браузер не смог её открыть (ERR_HTTP_RESPONSE_CODE_FAILURE)."
                        )
                        if navigation_status == 408 or navigation_status >= 500:
                            raise PlaywrightError(message) from error
                        raise BrowserFetchFailed(message) from error
                    raise
                if response is not None:
                    state.document_statuses.append(response.status)
                if (response is not None and response.status == 407 and worker_origin
                        and not worker_recovery_attempted and self._strict_access):
                    worker_recovery_attempted = True
                    if self._clear_ozon_service_worker(page, worker_origin):
                        navigation_status, worker_origin = None, None
                        self._begin_navigation()
                        continue
                return response
        finally:
            if observe_status:
                with suppress(PlaywrightError):
                    page.remove_listener("response", capture_status)

    def _clear_ozon_service_worker(self, page: Page, origin: str) -> bool:
        """Remove a stale Ozon worker after it returned an HTTP 407 itself."""
        if self.installation.name not in ("Google Chrome", "Microsoft Edge"):
            return False
        try:
            session = page.context.new_cdp_session(page)
            try:
                session.send("Storage.clearDataForOrigin", {
                    "origin": origin, "storageTypes": "service_workers",
                })
            finally:
                session.detach()
        except PlaywrightError as error:
            self._check_browser_interruption(error)
            return False
        self._check_cancelled()
        return True

    def _proxy_connection_failed(self, error: PlaywrightError) -> bool:
        if not self._strict_access or self.proxy is None:
            return False
        message = str(error)
        if _PROXY_CONNECTION_ERROR.match(message):
            return True
        if not _SOCKS_CONNECTION_ERROR.match(message):
            return False

        endpoint = urlsplit(self.proxy["server"])
        if endpoint.scheme != "socks5" or endpoint.hostname is None or endpoint.port is None:
            return False
        # A reachable TCP port is insufficient. Chromium can report this error
        # before negotiation or after the proxy rejects a destination.
        self._check_cancelled()
        return not responds_to_socks5_greeting(
            (endpoint.hostname, endpoint.port),
            authenticated=bool(self.proxy.get("username")),
            timeout=_PROXY_CONNECT_TIMEOUT_SECONDS,
        )

    def _check_access_response(self, page: Page, status: int) -> None:
        if status == 407:
            raise BrowserProxyAuthenticationRequired()
        if not self._strict_access:
            return
        if status in AUTH_OR_RATE_LIMIT_STATUSES:
            raise BrowserAccessDenied(status)
        path = urlsplit(page.url).path.lower().rstrip("/")
        if path in ("/login", "/signin", "/sign-in", "/auth/login"):
            raise BrowserLoginRequired(status, "страница перенаправила на вход в аккаунт.")

    def _check_http_proxy_after_navigation_failure(self, state: NavigationState) -> str | None:
        """Check the HTTP proxy independently of the failed navigation."""
        error = state.error
        if (
            error is None or not self._strict_access or self.proxy is None
            or urlsplit(self.proxy["server"]).scheme not in ("http", "https")
            or not (state.timed_out or _HTTP_PROXY_PROBE_ERROR.match(str(error)))
        ):
            return None
        failed_statuses = dict.fromkeys(code for code in state.document_statuses if not 200 <= code < 400)
        if failed_statuses:
            codes = ", ".join(f"HTTP {code}" for code in failed_statuses)
            return f"При навигации получены ответы {codes}. Контрольный CONNECT пропущен."
        status = self._http_proxy_status(self.proxy)
        failure = self._http_proxy_gateway_failure(status)
        if failure is not None:
            raise BrowserProxyConnectionFailed(failure) from error
        if status is None:
            return "Контрольный CONNECT не вернул HTTP-статус."
        return f"Ответ прокси на контрольный CONNECT — HTTP {status}."

    def http_proxy_failure(self) -> str | None:
        """Report a gateway failure confirmed without contacting the marketplace."""
        if not self._strict_access or self.proxy is None:
            return None
        return self._http_proxy_gateway_failure(self._http_proxy_status(self.proxy))

    def _http_proxy_status(self, proxy: dict[str, str]) -> int | None:
        self._check_cancelled()
        status = http_proxy_gateway_status(proxy)
        self._check_cancelled()
        return status

    @staticmethod
    def _http_proxy_gateway_failure(status: int | None) -> str | None:
        if status in (502, 503, 504):
            return f"Прокси не открыл контрольный HTTPS-туннель (HTTP {status})."
        return None

    def _check_socks5_after_failed_navigation(
        self, page: Page, state: NavigationState, *, include_generic: bool,
    ) -> bool:
        """Check the same route independently of the marketplace."""
        if (
            state.document_statuses or state.error is None or not self._strict_access or self.proxy is None
            or urlsplit(self.proxy["server"]).scheme != "socks5"
        ):
            return False
        message = str(state.error)
        if not (
            _SOCKS_CONNECTION_ERROR.match(message) or (include_generic and _GENERIC_NAVIGATION_ERROR.match(message))
        ):
            return False
        self._check_cancelled()
        try:
            response = page.request.head("https://example.com/", timeout=_SOCKS5_CHECK_TIMEOUT_MS, max_redirects=0)
        except PlaywrightError as error:
            self._check_browser_interruption(error)
            reason = request_failure_reason(error)
            raise BrowserProxyConnectionFailed(
                f"Контрольный HTTPS-запрос через SOCKS5 не выполнен. {reason}."
            ) from error
        with suppress(PlaywrightError):
            response.dispose()
        self._check_cancelled()
        return True

    def _check_browser_interruption(self, error: PlaywrightError) -> None:
        self._check_cancelled()
        reason = browser_interruption_reason(error)
        if reason is not None:
            raise BrowserSessionClosed(reason) from error
