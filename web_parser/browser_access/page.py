"""Load marketplace pages and validate the rendered HTML."""

from contextlib import suppress
from urllib.parse import parse_qs, urldefrag, urlsplit

from playwright.sync_api import Error as PlaywrightError, Page, TimeoutError as PlaywrightTimeoutError

from web_parser.browser_access.checks import (
    check_yandex_after_failed_navigation, is_ozon_url, is_wildberries_url, is_yandex_market_url,
    raise_if_captcha, raise_if_yandex_captcha, retryable_status, validate_url,
)
from web_parser.browser_access.models import (
    BrowserAccessCancelled, BrowserAccessDenied, BrowserAccessError, BrowserCaptchaDenied, BrowserFetchFailed,
    OzonNavigationTimeout, PageSnapshot, YandexCaptchaDenied,
)
from web_parser.browser_access.navigation import NavigationState
from web_parser.browser_access.wildberries import WildberriesBrowserSession
from web_parser.captcha_service import CaptchaServiceCancelled, CaptchaServiceError
from web_parser.yandex_captcha import solve_yandex_captcha


_CONTENT_TIMEOUT_MS = 5_000
_OZON_CHALLENGE_TIMEOUT_MS = 20_000
_WILDBERRIES_CHALLENGE_TIMEOUT_MS = 20_000
_YANDEX_SEARCH_TIMEOUT_MS = 10_000
_YANDEX_SETTLE_MS = 750
_YANDEX_SEARCH_STATE = """() => {
    const text = (document.body?.innerText || '').trim();
    if (document.querySelector('[data-auto="searchOrganic"]')) return 'results';
    if (/ничего не найдено|товары не найдены|ничего не нашлось/i.test(text)) return 'empty';
    if (text.startsWith('Что-то не сработало')
            && text.includes('Попробуйте обновить или зайдите позже')) return 'site_error';
    return null;
}"""
_YANDEX_SEARCH_DOCUMENT = "() => { const state = (" + _YANDEX_SEARCH_STATE + """)();
    if (state === 'site_error') return {state, html: ''};
    const root = document.documentElement;
    if (!root) return null;
    const doctype = document.doctype ? new XMLSerializer().serializeToString(document.doctype) : '';
    return {state, html: doctype + root.outerHTML};
}"""


class BrowserPageAccess(WildberriesBrowserSession):
    """Load HTML and product responses in the current browser session."""

    _last_yandex_url: str | None = None

    @staticmethod
    def _read_yandex_document(page: Page) -> tuple[str | None, str]:
        document_handle = page.wait_for_function(_YANDEX_SEARCH_DOCUMENT, timeout=_CONTENT_TIMEOUT_MS)
        try:
            document = document_handle.json_value()
            return document["state"], document["html"]
        finally:
            with suppress(PlaywrightError):
                document_handle.dispose()

    def _yandex_results_ready(self, requested_url: str) -> bool:
        """Check that the current tab contains the requested search after a challenge."""
        page = self.page
        current = urlsplit(page.url)
        requested = urlsplit(requested_url)
        if not is_yandex_market_url(page.url) or not current.path.lower().startswith("/search"):
            return False
        requested_query = parse_qs(requested.query, keep_blank_values=True)
        current_query = parse_qs(current.query, keep_blank_values=True)
        if any(current_query.get(key) != values for key, values in requested_query.items()):
            return False
        try:
            raise_if_yandex_captcha(page)
        except YandexCaptchaDenied:
            return False
        return page.evaluate(_YANDEX_SEARCH_STATE) in ("results", "empty")

    def fetch(self, url: str, *, attempts: int | None = None) -> PageSnapshot:
        """Return nonempty HTML or fail after bounded retries and delays."""
        max_attempts = self.attempts if attempts is None else attempts
        if not 1 <= max_attempts <= self.attempts:
            raise ValueError("Число попыток должно быть от 1 до настроенного максимума.")
        url = validate_url(url)
        page = self._page
        if page is None:
            raise BrowserAccessError("Сначала откройте сеанс Playwright.")

        yandex_market = is_yandex_market_url(url)
        yandex_search = yandex_market and urlsplit(url).path.lower().startswith("/search")
        ozon_page = is_ozon_url(url)
        last_problem = "ответ отсутствует"
        navigation = NavigationState()
        attempt = 0
        captcha_solved: bool | None = None
        last_captcha_error: YandexCaptchaDenied | None = None
        while attempt < max_attempts:
            attempt += 1
            self._begin_navigation()
            try:
                self._report_load_stage(f"переход к странице, попытка {attempt} из {max_attempts}")
                previous_url = page.url if yandex_market else ""
                try:
                    response = self._navigate(
                        page, url, wait_until="domcontentloaded" if yandex_market or ozon_page else "load",
                        state=navigation,
                    )
                except PlaywrightError:
                    self._check_cancelled()
                    if yandex_market:
                        self._report_load_stage("проверка страницы после сбоя навигации")
                        check_yandex_after_failed_navigation(page, previous_url)
                    raise
                self._check_cancelled()
                if response is None:
                    if yandex_market:
                        self._report_load_stage("проверка страницы без HTTP-ответа")
                        check_yandex_after_failed_navigation(page, previous_url)
                    last_problem = "пустой ответ браузера"
                    continue
                self._report_load_stage("проверка доступа")
                if yandex_market:
                    raise_if_yandex_captcha(page, response.status)
                self._check_access_response(page, response.status)
                if self._strict_access and not yandex_market:
                    raise_if_captcha(page, response.status)
                ozon_challenge = response.status == 403 and ozon_page
                wildberries_challenge = response.status == 498 and is_wildberries_url(url)
                if not response.ok and not (ozon_challenge or wildberries_challenge):
                    last_problem = f"HTTP {response.status}"
                    if response.status in (403, 498):
                        raise BrowserAccessDenied(response.status)
                    if retryable_status(response.status):
                        continue
                    raise BrowserAccessError(f"Сервер вернул {last_problem}.")
                try:
                    self._report_load_stage("ожидание содержимого страницы")
                    if ozon_challenge:
                        # The initial 403 can be a browser check that later
                        # renders the requested search results in the same tab.
                        search_page = urlsplit(url).path.lower().startswith("/search")
                        page.wait_for_function(
                            """({searchPage, detectCaptcha}) => {
                                const text = document.body?.innerText.trim() || '';
                                if (detectCaptcha && /(?:подтвердите|докажите).{0,100}не (?:робот|бот)/i.test(
                                    text.replace(/\\s+/g, ' ')
                                )) return true;
                                const searchReady = !searchPage
                                    || !!document.querySelector('a[href*="/product/"]')
                                    || /ничего не найдено|ничего не нашлось|по вашему запросу ничего/i.test(text);
                                return document.title.toLowerCase().includes('ozon')
                                    && text.length >= 500
                                    && !text.includes('Похоже, нет соединения')
                                    && searchReady;
                            }""",
                            arg={"searchPage": search_page, "detectCaptcha": self._strict_access},
                            timeout=_OZON_CHALLENGE_TIMEOUT_MS,
                        )
                    elif wildberries_challenge:
                        # Wildberries can return 498 for its initial browser check,
                        # then replace the document with a usable search page.
                        search_page = urlsplit(url).path.lower().endswith("/search.aspx")
                        page.wait_for_function(
                            """(searchPage) => {
                                const text = document.body?.innerText.trim() || '';
                                const searchReady = !searchPage
                                    || !!document.querySelector('a[href*="/catalog/"][href*="/detail.aspx"]')
                                    || /ничего не найдено|товары не найдены|ничего не нашлось/i.test(text);
                                return document.title.includes('Wildberries')
                                    && text.length >= 100
                                    && !text.includes('Проверяем браузер')
                                    && searchReady;
                            }""",
                            arg=search_page,
                            timeout=_WILDBERRIES_CHALLENGE_TIMEOUT_MS,
                        )
                    elif yandex_search:
                        page.wait_for_function(
                            _YANDEX_SEARCH_STATE,
                            timeout=_YANDEX_SEARCH_TIMEOUT_MS,
                        )
                        page.wait_for_timeout(_YANDEX_SETTLE_MS)
                    else:
                        page.wait_for_function(
                            "document.body && document.body.innerText.trim().length > 0",
                            timeout=_CONTENT_TIMEOUT_MS,
                        )
                except PlaywrightTimeoutError:
                    self._check_cancelled()
                    self._report_load_stage("проверка страницы после тайм-аута загрузки")
                    if yandex_market:
                        raise_if_yandex_captcha(page, response.status)
                    self._check_access_response(page, response.status)
                    if self._strict_access and not yandex_market:
                        raise_if_captcha(page, response.status)
                    if ozon_challenge:
                        raise BrowserCaptchaDenied(
                            response.status,
                            "проверка браузера Ozon не завершилась за 20 секунд; выдача не появилась.",
                        ) from None
                    if wildberries_challenge:
                        raise BrowserAccessDenied(response.status) from None
                    last_problem = (
                        "результаты Яндекс Маркета не появились"
                        if yandex_market else "пустая страница"
                    )
                    continue
                self._check_cancelled()
                self._report_load_stage("проверка доступа после загрузки")
                if yandex_market:
                    raise_if_yandex_captcha(page, response.status)
                self._check_access_response(page, response.status)
                if self._strict_access and not yandex_market:
                    raise_if_captcha(page, response.status)
                self._report_load_stage("чтение HTML страницы")
                if yandex_search:
                    try:
                        search_state, html = self._read_yandex_document(page)
                    except PlaywrightTimeoutError:
                        self._check_cancelled()
                        last_problem = f"браузер не вернул HTML выдачи за {_CONTENT_TIMEOUT_MS // 1000} секунд"
                        continue
                    if search_state == "site_error":
                        last_problem = "Яндекс Маркет показал страницу «Что-то не сработало»"
                        continue
                else:
                    html = page.content()
                self._check_cancelled()
                if not html.strip():
                    last_problem = "пустой HTML"
                    continue
                if yandex_market:
                    self._last_yandex_url = url
                return PageSnapshot(url, page.url, response.status, html, attempt)
            except YandexCaptchaDenied as error:
                if captcha_solved is None:
                    self._report_load_stage("обработка страницы проверки доступа")
                    # The site may navigate by itself while the challenge is
                    # being solved. Record the actual document response.
                    challenge_url = urldefrag(page.url).url
                    document_statuses: list[tuple[str, int]] = []

                    def capture_document(document_response):
                        with suppress(PlaywrightError):
                            request = document_response.request
                            if request.is_navigation_request() and request.frame == page.main_frame:
                                document_statuses.append((
                                    urldefrag(document_response.url).url, document_response.status,
                                ))

                    page.on("response", capture_document)
                    try:
                        try:
                            captcha_solved = self._solve_yandex_captcha(error)
                        except YandexCaptchaDenied as service_error:
                            error = service_error
                            captcha_solved = False
                        self._check_cancelled()
                        if captcha_solved and yandex_search and self._yandex_results_ready(url):
                            html = page.content()
                            self._check_cancelled()
                            if html.strip():
                                self._last_yandex_url = url
                                final_url = urldefrag(page.url).url
                                status = next((code for observed_url, code in reversed(document_statuses)
                                               if observed_url == final_url), None)
                                if status is None and final_url == challenge_url:
                                    status = error.status
                                # 0 means the final document response was not observed.
                                return PageSnapshot(url, page.url, status if status is not None else 0, html, attempt)
                    except PlaywrightError as browser_error:
                        self._check_browser_interruption(browser_error)
                        captcha_solved = False
                    finally:
                        with suppress(PlaywrightError):
                            page.remove_listener("response", capture_document)
                    last_captcha_error = error
            except BrowserAccessError:
                raise
            except PlaywrightError as error:
                self._check_browser_interruption(error)
                last_problem = f"ошибка браузера: {self._safe_error(error)}"
        if last_captcha_error is not None:
            # Preserve any solver error while reporting the shared navigation budget.
            last_captcha_error.attempts = attempt
            last_captcha_error.args = (
                f"{last_captcha_error} Попыток: {attempt}. Страница недоступна.",
            )
            raise last_captcha_error
        self._report_load_stage("проверка соединения через прокси")
        proxy_diagnostic = self._check_http_proxy_after_navigation_failure(navigation)
        if self._check_socks5_after_failed_navigation(page, navigation, include_generic=ozon_page):
            last_problem += ". Контрольный HTTPS-запрос через SOCKS5 выполнен"
        message = f"Не удалось получить страницу {url}. Попыток: {max_attempts}; {last_problem}."
        if proxy_diagnostic:
            message += f" {proxy_diagnostic}"
        if self._strict_access and ozon_page and navigation.timed_out:
            raise OzonNavigationTimeout(message, status=navigation.last_ozon_status)
        raise BrowserFetchFailed(message)

    def check_yandex_captcha(self) -> bool:
        """Detect a challenge that appeared after navigation, while cards were loading."""
        self._check_cancelled()
        try:
            raise_if_yandex_captcha(self.page)
        except YandexCaptchaDenied as error:
            if not self._last_yandex_url or not self._solve_yandex_captcha(error):
                raise
            if self._yandex_results_ready(self._last_yandex_url):
                return True
            # The caller owns the navigation budget when a reload is needed.
            error.solved = True
            raise
        return False

    def _solve_yandex_captcha(self, error: YandexCaptchaDenied) -> bool:
        api_key = (self._captcha_api_key or "").strip()
        if not api_key:
            return False
        try:
            solved = solve_yandex_captcha(
                self.page, api_key=api_key, cancelled=self._cancel_requested,
            )
            self._check_cancelled()
            return solved
        except CaptchaServiceCancelled:
            raise BrowserAccessCancelled("Обход остановлен пользователем.") from None
        except CaptchaServiceError as service_error:
            raise YandexCaptchaDenied(
                error.status, f"Не удалось решить капчу Яндекс Маркета: {service_error}"
            ) from None
