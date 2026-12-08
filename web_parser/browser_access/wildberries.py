"""Capture matching product JSON responses from Wildberries in a browser tab."""

from collections import deque
from contextlib import suppress
import json
import re
import time
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error as PlaywrightError, Response

from web_parser.browser_access.checks import (
    AUTH_OR_RATE_LIMIT_STATUSES, raise_if_captcha, retryable_status, validate_url,
)
from web_parser.browser_access.models import (
    BrowserAccessDenied, BrowserAccessError, BrowserCaptchaDenied, BrowserFetchFailed,
    BrowserLoginRequired, BrowserProxyConnectionFailed,
)
from web_parser.browser_access.navigation import BrowserNavigation, NavigationState


_WILDBERRIES_JSON_FIRST_WAIT_SECONDS = 45
_WILDBERRIES_JSON_RETRY_WAIT_SECONDS = 10
_WILDBERRIES_CHALLENGE_RELOADS = 3


class WildberriesBrowserSession(BrowserNavigation):
    """A browser session that can collect Wildberries product responses."""

    def fetch_wildberries_json(self, url: str) -> object:
        """Capture search JSON even when the initial page response is HTTP 498."""
        for reload in range(_WILDBERRIES_CHALLENGE_RELOADS + 1):
            try:
                return self._fetch_wildberries_json(
                    url, retry_challenge=reload > 0,
                )
            except BrowserAccessDenied as error:
                if (
                    not self._strict_access or error.status != 498
                    or isinstance(error, BrowserLoginRequired)
                    or reload == _WILDBERRIES_CHALLENGE_RELOADS
                ):
                    raise
        raise AssertionError("Unreachable Wildberries retry state")

    def _fetch_wildberries_json(self, url: str, *, retry_challenge: bool) -> object:
        url = validate_url(url)
        page = self._page
        if page is None:
            raise BrowserAccessError("Сначала откройте сеанс Playwright.")
        documents: list[object] = []
        candidate_responses: deque[Response] = deque()
        denied_json_status: int | None = None
        navigation = NavigationState()
        requested_parts = urlsplit(url)
        requested_query = parse_qs(requested_parts.query)
        search_query = requested_query.get("search", [""])[0]
        brand_match = re.fullmatch(
            r"/brands/(\d+)(?:-[^/]*)?/?", requested_parts.path, re.IGNORECASE,
        )

        def is_product_json(response_url: str) -> bool:
            parts = urlsplit(response_url)
            if parts.hostname not in {
                "www.wildberries.ru", "u-search.wb.ru", "search.wb.ru", "u-catalog.wb.ru",
            }:
                return False
            parameters = parse_qs(parts.query)
            if brand_match is not None:
                if not re.search(r"/brands/v\d+/catalog\Z", parts.path):
                    return False
                if parameters.get("brand") != [brand_match.group(1)]:
                    return False
                if parameters.get("page", ["1"]) != requested_query.get("page", ["1"]):
                    return False
                for key, values in requested_query.items():
                    if (key == "sort" or re.fullmatch(r"f\d+", key)) and parameters.get(key) != values:
                        return False
                return True
            return (
                "/exactmatch/" in parts.path
                and parts.path.endswith("/search")
                and parameters.get("query", [""])[0] == search_query
            )

        def capture(response: Response) -> None:
            nonlocal denied_json_status
            if response.status == 200 and is_product_json(response.url):
                candidate_responses.append(response)
            elif (
                self._strict_access and response.status in (401, 403, 429, 498)
                and denied_json_status not in AUTH_OR_RATE_LIMIT_STATUSES
                and is_product_json(response.url)
            ):
                denied_json_status = response.status

        def read_candidates() -> None:
            while candidate_responses:
                response = candidate_responses.popleft()
                try:
                    document = json.loads(response.body())
                except (PlaywrightError, UnicodeError, ValueError):
                    continue
                if not isinstance(document, dict):
                    continue
                products = document.get("products")
                data = document.get("data")
                if products is None and isinstance(data, dict):
                    products = data.get("products")
                if isinstance(products, list):
                    documents.append(document)
            if denied_json_status is not None:
                raise BrowserAccessDenied(denied_json_status, "сервер ограничил доступ к JSON Wildberries.")

        page.on("response", capture)
        try:
            last_status: int | None = None
            last_problem = "не появился JSON товаров"
            for attempt in range(1, self.attempts + 1):
                self._begin_navigation()
                try:
                    navigation_response = self._navigate(page, url, wait_until="domcontentloaded", state=navigation)
                    if navigation_response is not None:
                        last_status = navigation_response.status
                        self._check_access_response(page, last_status)
                    read_candidates()
                    if documents:
                        return documents[-1]
                    if navigation_response is None:
                        last_problem = "пустой ответ браузера"
                        continue
                    if self._strict_access:
                        raise_if_captcha(page, last_status)
                    if not navigation_response.ok and navigation_response.status not in (403, 498):
                        last_problem = f"HTTP {last_status}"
                        if retryable_status(navigation_response.status):
                            continue
                        raise BrowserAccessError(f"Сервер вернул {last_problem}.")
                    wait_seconds = (
                        _WILDBERRIES_JSON_FIRST_WAIT_SECONDS if attempt == 1 and not retry_challenge
                        else _WILDBERRIES_JSON_RETRY_WAIT_SECONDS
                    )
                    deadline = time.monotonic() + wait_seconds
                    while not documents and time.monotonic() < deadline:
                        self._check_cancelled()
                        page.wait_for_timeout(1_000)
                        read_candidates()
                        if self._strict_access and not documents:
                            raise_if_captcha(page, last_status)
                    if documents:
                        return documents[-1]
                    if self._strict_access and last_status in (403, 498):
                        self._check_access_response(page, last_status)
                        raise_if_captcha(page, last_status)
                        break
                except (PlaywrightError, BrowserProxyConnectionFailed) as error:
                    if isinstance(error, PlaywrightError):
                        self._check_browser_interruption(error)
                    read_candidates()
                    if documents:
                        return documents[-1]
                    if isinstance(error, BrowserProxyConnectionFailed):
                        raise
                    last_problem = f"ошибка браузера: {self._safe_error(error)}"
            if last_status in (403, 498):
                raise BrowserAccessDenied(
                    last_status, "в браузере не появился JSON товаров Wildberries.",
                )
            proxy_diagnostic = self._check_http_proxy_after_navigation_failure(navigation)
            message = f"В открытой выдаче Wildberries {last_problem}. Попыток: {self.attempts}."
            if proxy_diagnostic:
                message += f" {proxy_diagnostic}"
            document_statuses = navigation.document_statuses
            navigation_aborted = navigation.aborted
            if navigation_aborted and document_statuses:
                codes = ", ".join(f"HTTP {code}" for code in dict.fromkeys(document_statuses))
                message += f" До прерывания получены ответы {codes}."
            if navigation.error is not None and (
                not document_statuses or (navigation_aborted and all(200 <= code < 400 for code in document_statuses))
            ):
                self._check_cancelled()
                if self._strict_access and document_statuses:
                    last_document_status = document_statuses[-1]
                    try:
                        self._check_access_response(page, last_document_status)
                        raise_if_captcha(page, last_document_status)
                    except BrowserCaptchaDenied as error:
                        raise BrowserAccessDenied(error.status) from error
                    except PlaywrightError as error:
                        self._check_browser_interruption(error)
                raise BrowserFetchFailed(message) from navigation.error
            raise BrowserAccessError(message)
        finally:
            with suppress(PlaywrightError):
                page.remove_listener("response", capture)
