"""Background workers for browser walks and source JSON downloads."""

from collections import deque
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from traceback import extract_tb
from urllib.parse import quote, quote_plus, urlsplit

from playwright.sync_api import APIRequestContext
from PySide6.QtCore import QThread, QTimer, Signal, Slot

from web_parser.browser_access import (
    BrowserAccessCancelled, BrowserAccessDenied, BrowserAccessError, BrowserCaptchaDenied,
    BrowserFetchFailed, BrowserLoginRequired, BrowserPageAccess, BrowserProxyAuthenticationRequired,
    BrowserProxyConnectionFailed, BrowserSessionClosed, OzonNavigationTimeout, YandexCaptchaDenied,
    browser_profile_dir,
)
from web_parser.browser_discovery import BrowserInstallation
from web_parser.ftp_export import FTPExportCancelled, FTPExportError, FTPExportResult, export_run
from web_parser.images import ImageBatch, ImageDownloadCancelled, ImageRequestContextClosed, ImageStore, SavedImage
from web_parser.network_errors import browser_interruption_reason
from web_parser.ozon import OzonError, OzonLayoutError, OzonProduct, OzonSearchNotReady, parse_ozon_search
from web_parser.product_links import ProductLinks, ProductLinksError, fetch_product_links
from web_parser.proxy_pool import MARKETPLACES, ProxyPool, WalkProxyRoutes
from web_parser.wildberries import (
    WildberriesClient, WildberriesError, WildberriesLayoutError, WildberriesProduct, WildberriesRequestError,
)
from web_parser.yandex_market import (
    YandexMarketError, YandexMarketLayoutError, YandexMarketProduct, parse_yandex_search,
)


WALK_INACTIVITY_SECONDS = 10 * 60
WALK_WATCHDOG_INTERVAL_MS = 5_000


class BrowserWalkThread(QThread):
    """Visit search pages and collect the first six marketplace products."""

    page_started = Signal(str, str, str, int, int)
    page_loaded = Signal(str, str, int, int, int, bool)
    page_failed = Signal(str, str, str, int, int, str)
    layout_notice = Signal(str, str, str, str)
    layout_failure = Signal(str, str, str, str)
    ozon_parsed = Signal(str, object)
    wildberries_parsed = Signal(str, object)
    yandex_parsed = Signal(str, object)
    image_failed = Signal(str, str, str, str)
    route_changed = Signal(str, str, int)
    ftp_upload_started = Signal()
    browser_notice = Signal(str)
    browser_launch_notice = Signal(str)
    walk_timed_out = Signal(str, str, str)

    def __init__(
        self, site: str, installation: BrowserInstallation, links: tuple[ProductLinks, ...],
        pause_seconds: int, parent=None, *, proxy: dict[str, str] | None = None,
        proxy_routes: WalkProxyRoutes | None = None,
        ftp_settings: dict[str, object] | None = None,
        headless: bool = False,
        captcha_api_key: str = "",
    ) -> None:
        super().__init__(parent)
        self.site = site
        self.installation = installation
        self.links = links
        self.pause_seconds = pause_seconds
        self.headless = headless
        self._captcha_api_key = captcha_api_key
        if proxy_routes is None:
            slots = []
            if proxy is not None:
                slots.append({key: proxy.get(key, "") for key in ("server", "username", "password")})
            proxy_routes = ProxyPool().routes_for_walk(slots)
        self.proxy_routes = proxy_routes
        self.ftp_settings = ftp_settings.copy() if ftp_settings is not None else None
        self.loaded = 0
        self.failed = 0
        self.skipped = 0
        self.cancelled = False
        self.error: str | None = None
        self.fatal_layout: str | None = None
        self.ozon_results: dict[str, tuple[OzonProduct, ...]] = {}
        self.wildberries_results: dict[str, tuple[WildberriesProduct, ...]] = {}
        self.yandex_results: dict[str, tuple[YandexMarketProduct, ...]] = {}
        self.saved_images: dict[tuple[str, str], tuple[SavedImage, ...]] = {}
        self._completed_pages: set[tuple[str, str]] = set()
        self.image_failures = 0
        self.ftp_result: FTPExportResult | None = None
        self.ftp_error: str | None = None
        self.ftp_skip_reason: str | None = None
        self._stop_event = Event()
        self._progress_lock = Lock()
        self._progress_stage = "Запуск обхода"
        self._progress_target = ("", "")
        self._progress_deadline = monotonic() + WALK_INACTIVITY_SECONDS
        self._interrupt_driver: Callable[[], None] | None = None
        self.timeout_error: str | None = None
        self._watchdog = QTimer(self)
        self._watchdog.setInterval(WALK_WATCHDOG_INTERVAL_MS)
        self._watchdog.timeout.connect(self._stop_stalled_walk)
        self.started.connect(self._watchdog.start)
        self.finished.connect(self._watchdog.stop)

    @property
    def ftp_configured(self) -> bool:
        return self.ftp_settings is not None and bool(str(self.ftp_settings.get("host", "")).strip())

    @property
    def stop_requested(self) -> bool:
        return self._stop_event.is_set()

    def stop(self) -> None:
        self._stop_event.set()

    def _mark_progress(
        self, stage: str | None = None, *, target: tuple[str, str] = ("", ""), wait_seconds: float = 0,
    ) -> None:
        with self._progress_lock:
            if stage is not None:
                self._progress_stage = stage
                self._progress_target = target
            self._progress_deadline = monotonic() + wait_seconds + WALK_INACTIVITY_SECONDS

    def _set_driver_interrupt(self, interrupt: Callable[[], None]) -> None:
        with self._progress_lock:
            self._interrupt_driver = interrupt

    @Slot()
    def _stop_stalled_walk(self) -> None:
        with self._progress_lock:
            if self.timeout_error is not None or not self.isRunning() or monotonic() < self._progress_deadline:
                return
            message = f"Обход не продвигается. Последний этап — {self._progress_stage}. Запрошена остановка."
            self.timeout_error = message
            product_id, url = self._progress_target
            self.stop()
            interrupt = self._interrupt_driver
        self.walk_timed_out.emit(product_id, url, message)
        if interrupt is not None:
            interrupt()

    def _pause(self, seconds: float) -> None:
        self._mark_progress(wait_seconds=seconds)
        self._stop_event.wait(seconds)
        self._mark_progress()

    def _failure_message(self, error: Exception | str, attempted_routes: list[int]) -> str:
        message = str(error) or type(error).__name__
        if not attempted_routes:
            return message
        labels = []
        for route in attempted_routes:
            proxy = self.proxy_routes.proxies[route]
            if proxy is None:
                labels.append("напрямую")
            else:
                scheme = urlsplit(proxy["server"]).scheme.upper()
                labels.append(f"прокси №{route} ({scheme})")
        return f"Маршрут: {' → '.join(labels)}. {message}"

    def run(self) -> None:
        total = len(self.links) * len(MARKETPLACES)
        index = 0
        stage = "Обход страниц"
        layout_context: tuple[str, str, str] | None = None
        reported_layouts: set[tuple[str, str]] = set()
        self._mark_progress("Запуск обхода")

        def report_layout_change(layout_message: str) -> None:
            if layout_context is not None:
                signature = (layout_context[1], layout_message)
                if signature not in reported_layouts:
                    reported_layouts.add(signature)
                    self.layout_notice.emit(*layout_context, layout_message)

        def report_load_stage(detail: str) -> None:
            if layout_context is not None:
                current_id, current_marketplace, current_url = layout_context
                self._mark_progress(
                    f"Загрузка выдачи {current_marketplace}, товар {current_id} — {detail}",
                    target=(current_id, current_url),
                )

        try:
            with ExitStack() as resources:
                browsers: dict[int, BrowserPageAccess] = {}
                image_stores: dict[int, ImageStore] = {}
                direct_photo_request: APIRequestContext | None = None
                pending_image_retries: list[tuple[int, str, str, str, ImageBatch]] = []
                wildberries_clients: dict[int, WildberriesClient] = {}
                browser_interruptions: dict[int, str] = {}
                preferred_routes = {
                    marketplace: candidates[0]
                    for marketplace, candidates in self.proxy_routes.candidates.items()
                }
                stopped_marketplaces: set[str] = set()

                def get_direct_photo_request() -> APIRequestContext:
                    nonlocal direct_photo_request
                    if direct_photo_request is None:
                        browser = next(iter(browsers.values()))
                        direct_photo_request = browser.playwright.request.new_context()
                        resources.callback(direct_photo_request.dispose)
                    return direct_photo_request

                def open_browser(route: int) -> BrowserPageAccess:
                    if route not in browsers:
                        profile = browser_profile_dir(self.site, self.installation.name)
                        if route:
                            profile = profile.with_name(f"{profile.name}-proxy-{route}")
                        first = next(iter(browsers.values()), None)
                        if first is not None:
                            self._pause(self.pause_seconds)
                            if self.stop_requested:
                                raise BrowserAccessCancelled("Обход страниц остановлен пользователем.")

                        def report_interruption(event_detail: str) -> None:
                            notice_text = self._failure_message(BrowserSessionClosed(event_detail), [route])
                            browser_interruptions[route] = notice_text

                        access = resources.enter_context(BrowserPageAccess(
                            self.installation, self.pause_seconds, headless=self.headless,
                            sleep=self._pause, cancel_requested=self._stop_event.is_set,
                            profile_dir=profile, proxy=self.proxy_routes.proxies[route],
                            playwright=getattr(first, "playwright", None), strict_access=True,
                            captcha_api_key=self._captcha_api_key,
                            on_interruption=report_interruption, on_driver_started=self._set_driver_interrupt,
                            on_load_stage=report_load_stage,
                        ))
                        browsers[route] = access
                        image_stores[route] = ImageStore(
                            lambda: access.page.request, cancel_requested=self._stop_event.is_set,
                            sleep=self._pause,
                        )
                        notice = getattr(access, "launch_notice", None)
                        if notice:
                            self.browser_launch_notice.emit(notice)
                    return browsers[route]

                def load_wildberries(
                    route: int, access: BrowserPageAccess, listing_url: str,
                ) -> tuple[WildberriesProduct, ...]:
                    if route not in wildberries_clients:
                        wildberries_clients[route] = resources.enter_context(WildberriesClient(
                            proxy=getattr(access, "effective_proxy", self.proxy_routes.proxies[route]),
                            playwright=getattr(access, "playwright", None),
                            on_layout_change=report_layout_change,
                        ))
                    client = wildberries_clients[route]
                    try:
                        document = access.fetch_wildberries_json(listing_url)
                    except (
                        BrowserAccessCancelled, BrowserAccessDenied, BrowserProxyAuthenticationRequired,
                        BrowserProxyConnectionFailed, BrowserSessionClosed,
                    ):
                        raise
                    except BrowserAccessError as browser_error:
                        try:
                            return client.fetch(listing_url)
                        except WildberriesError as request_error:
                            fallback_message = f"{browser_error} Резервный HTTP-запрос: {request_error}"
                            if isinstance(request_error, WildberriesRequestError):
                                cause = request_error.__cause__
                                if isinstance(cause, Exception) and browser_interruption_reason(cause) is not None:
                                    raise BrowserSessionClosed(fallback_message) from request_error
                                if route:
                                    if isinstance(browser_error, BrowserFetchFailed):
                                        raise BrowserProxyConnectionFailed(fallback_message) from request_error
                                    proxy_failure = access.http_proxy_failure()
                                    if proxy_failure is not None:
                                        raise BrowserProxyConnectionFailed(
                                            f"{fallback_message} {proxy_failure}"
                                        ) from request_error
                            raise BrowserAccessError(fallback_message) from request_error
                    return client.parse_document(document)

                for product in self.links:
                    for marketplace, url in zip(MARKETPLACES, (
                        product.ozon_url, product.wildberries_url, product.yandex_market_url,
                    ), strict=True):
                        if self.stop_requested:
                            self.cancelled = True
                            return
                        index += 1
                        if marketplace in stopped_marketplaces:
                            self.skipped += 1
                            continue
                        layout_context = (product.product_id, marketplace, url)
                        self.page_started.emit(product.product_id, marketplace, url, index, total)
                        preferred = preferred_routes[marketplace]
                        ordered_routes = (
                            preferred, *(route for route in self.proxy_routes.candidates[marketplace]
                                         if route != preferred),
                        )
                        if marketplace == "Яндекс Маркет":
                            ordered_routes = (*filter(lambda route: route != 0, ordered_routes), 0)
                        candidates = deque(ordered_routes)
                        attempted_routes: list[int] = []
                        try:
                            route_error: BrowserAccessError | None = None
                            reopened_page = False
                            target = (product.product_id, url)
                            item = f"{marketplace}, товар {product.product_id}"
                            while candidates:
                                route = candidates[0]
                                attempted_routes.append(route)
                                try:
                                    self._mark_progress(f"Запуск браузера для {item}", target=target)
                                    page_access = open_browser(route)
                                    if marketplace == "Wildberries":
                                        self._mark_progress(f"Загрузка выдачи {item}", target=target)
                                        parsed_products = load_wildberries(route, page_access, url)
                                        status = 200
                                    elif marketplace == "Яндекс Маркет":
                                        remaining_attempts = 3
                                        while True:
                                            self._mark_progress(f"Загрузка выдачи {item}", target=target)
                                            snapshot = page_access.fetch(url, attempts=remaining_attempts)
                                            remaining_attempts -= snapshot.attempts
                                            status = snapshot.status
                                            self._mark_progress(f"Чтение карточек {item}", target=target)
                                            try:
                                                parsed_products = parse_yandex_search(
                                                    page_access, on_layout_change=report_layout_change,
                                                )
                                            except YandexCaptchaDenied:
                                                if remaining_attempts <= 0:
                                                    raise
                                                continue
                                            break
                                    else:
                                        for search_attempt in (1, 2):
                                            self._mark_progress(f"Загрузка выдачи {item}", target=target)
                                            status = page_access.fetch(url).status
                                            self._mark_progress(f"Чтение карточек {item}", target=target)
                                            try:
                                                parsed_products = parse_ozon_search(
                                                    page_access, on_layout_change=report_layout_change,
                                                )
                                            except OzonSearchNotReady:
                                                if search_attempt == 2:
                                                    raise
                                            else:
                                                break
                                except BrowserSessionClosed:
                                    session = browsers.get(route)
                                    if (
                                        reopened_page or session is None or self.stop_requested
                                        or not session.reopen_page()
                                    ):
                                        raise
                                    reopened_page = True
                                    browser_interruptions.pop(route, None)
                                    attempted_routes.pop()
                                    continue
                                except (BrowserProxyConnectionFailed, BrowserProxyAuthenticationRequired) as error:
                                    if route == 0:
                                        raise
                                    route_error = error
                                    candidates.popleft()
                                    if candidates:
                                        self.route_changed.emit(product.product_id, marketplace, candidates[0])
                                    continue
                                except (YandexCaptchaDenied, OzonNavigationTimeout) as error:
                                    route_error = error
                                    candidates.popleft()
                                    if candidates:
                                        self.route_changed.emit(product.product_id, marketplace, candidates[0])
                                    continue
                                except BrowserAccessDenied as error:
                                    if (
                                        error.status == 429 or isinstance(error, BrowserCaptchaDenied)
                                        or (marketplace == "Wildberries" and error.status == 498
                                            and not isinstance(error, BrowserLoginRequired))
                                    ):
                                        route_error = error
                                        candidates.popleft()
                                        if candidates:
                                            self.route_changed.emit(product.product_id, marketplace, candidates[0])
                                        continue
                                    if (
                                        isinstance(error, BrowserLoginRequired) or error.status in (401, 498)
                                        or (error.status == 403 and marketplace != "Ozon")
                                    ):
                                        stopped_marketplaces.add(marketplace)
                                    raise
                                break
                            else:
                                assert route_error is not None
                                raise route_error

                            if marketplace == "Ozon":
                                self.ozon_results[product.product_id] = parsed_products
                                self.ozon_parsed.emit(product.product_id, parsed_products)
                            elif marketplace == "Wildberries":
                                self.wildberries_results[product.product_id] = parsed_products
                                self.wildberries_parsed.emit(product.product_id, parsed_products)
                            else:
                                self.yandex_results[product.product_id] = parsed_products
                                self.yandex_parsed.emit(product.product_id, parsed_products)

                            self.proxy_routes.remember(marketplace, route)
                            preferred_routes[marketplace] = route
                            self._mark_progress(f"Загрузка фото {item}", target=target)
                            batch = image_stores[route].save_products(
                                self.site, product.product_id, marketplace, parsed_products, url,
                            )
                            if any(
                                failure.network_error or (route and failure.can_retry_directly(marketplace))
                                for failure in batch.failed
                            ):
                                self.saved_images[(product.product_id, marketplace)] = batch.saved
                                pending_image_retries.append((route, product.product_id, marketplace, url, batch))
                            else:
                                self._record_images(product.product_id, marketplace, batch, route=route)
                        except (BrowserAccessCancelled, ImageDownloadCancelled):
                            self.cancelled = True
                            return
                        except (BrowserSessionClosed, ImageRequestContextClosed) as error:
                            interruption_notice = browser_interruptions.pop(attempted_routes[-1], None)
                            if interruption_notice and not self.stop_requested:
                                self.browser_notice.emit(
                                    f"{marketplace}, товар {product.product_id}. {interruption_notice}"
                                )
                            reason = self._failure_message(error, attempted_routes)
                            raise BrowserAccessError(f"{marketplace}, товар {product.product_id}. {reason}") from error
                        except YandexCaptchaDenied as error:
                            self.failed += 1
                            self.page_failed.emit(
                                product.product_id, marketplace, url, index, total,
                                self._failure_message(error, attempted_routes),
                            )
                        except (OzonLayoutError, WildberriesLayoutError, YandexMarketLayoutError) as error:
                            self.failed += 1
                            self.fatal_layout = str(error)
                            self.layout_failure.emit(product.product_id, marketplace, url, str(error))
                            return
                        except (
                            BrowserAccessError, OzonError, WildberriesError, YandexMarketError,
                        ) as error:
                            message = self._failure_message(error, attempted_routes)
                            if not browsers:
                                raise BrowserAccessError(message) from error
                            self.failed += 1
                            self.page_failed.emit(
                                product.product_id, marketplace, url, index, total, message,
                            )
                        else:
                            self.loaded += 1
                            self.page_loaded.emit(
                                product.product_id, marketplace, index, total, status, route == 0,
                            )
                for photo_route, retry_product_id, retry_marketplace, referer, original_batch in pending_image_retries:
                    stage = f"{retry_marketplace}, товар {retry_product_id}, повторная загрузка фото"
                    self._mark_progress(stage, target=(retry_product_id, referer))
                    layout_context = (retry_product_id, retry_marketplace, referer)
                    try:
                        completed_batch = image_stores[photo_route].retry_network_failures(
                            self.site, retry_product_id, retry_marketplace, original_batch, referer,
                            direct_request_provider=get_direct_photo_request if photo_route else None,
                        )
                    except ImageDownloadCancelled:
                        self.cancelled = True
                        return
                    except ImageRequestContextClosed as error:
                        reason = self._failure_message(error, [photo_route])
                        raise BrowserAccessError(f"{stage}. {reason}") from error
                    self._record_images(retry_product_id, retry_marketplace, completed_batch, route=photo_route)
                stage = "Закрытие браузеров"
                self._mark_progress(stage)
            stage = "Выгрузка на FTP"
            self._mark_progress(stage)
            self._upload_results(total)
        except (BrowserAccessError, OzonError, WildberriesError, YandexMarketError) as error:
            if self.stop_requested:
                self.cancelled = True
            else:
                self.error = str(error) or type(error).__name__
        except Exception as error:
            # Report unexpected worker failures before Qt emits finished.
            if self.stop_requested:
                self.cancelled = True
                return
            reason = browser_interruption_reason(error)
            if reason is None:
                frame = extract_tb(error.__traceback__)[-1]
                reason = f"Внутренняя ошибка {type(error).__name__} ({Path(frame.filename).name}:{frame.lineno})."
            if stage == "Обход страниц" and layout_context is not None:
                product_id, marketplace_name, _ = layout_context
                stage = f"{marketplace_name}, товар {product_id}"
            self.error = f"{stage}. {reason}"

    def _record_images(self, product_id: str, marketplace: str, batch: ImageBatch, *, route: int) -> None:
        key = (product_id, marketplace)
        self.saved_images[key] = batch.saved
        if not batch.failed:
            self._completed_pages.add(key)
        for failure in batch.failed:
            self.image_failures += 1
            reason = self._failure_message(failure.reason, [route]) if failure.network_error else failure.reason
            self.image_failed.emit(
                product_id, marketplace, failure.source_url, f"Фото №{failure.position}: {reason}",
            )

    def _upload_results(self, total: int) -> None:
        if self.stop_requested:
            self.cancelled = True
            return
        settings = self.ftp_settings
        if settings is None or not self.ftp_configured:
            return
        preserve_product_ids = frozenset(
            link.product_id for link in self.links
            if any((link.product_id, marketplace) not in self._completed_pages for marketplace in MARKETPLACES)
        )
        if len(preserve_product_ids) == len(self.links):
            self.ftp_skip_reason = (
                f"Нет товаров, собранных полностью. Загружено страниц: {self.loaded} из {total}. "
                f"Ошибок загрузки фото: {self.image_failures}."
            )
            return
        results = {
            "Ozon": self.ozon_results,
            "Wildberries": self.wildberries_results,
            "Яндекс Маркет": self.yandex_results,
        }
        self.ftp_upload_started.emit()

        def export_cancel_requested() -> bool:
            self._mark_progress()
            return self.stop_requested

        try:
            self.ftp_result = export_run(
                self.site, self.links, results, self.saved_images, settings,
                cancel_requested=export_cancel_requested,
                preserve_product_ids=preserve_product_ids,
            )
        except FTPExportCancelled:
            self.cancelled = True
        except FTPExportError as error:
            self.ftp_error = str(error)


class ProductLinksFetchThread(QThread):
    """Fetch the site's source JSON without blocking the Qt event loop."""

    def __init__(self, source_url: str, token: str, parent=None):
        super().__init__(parent)
        self.source_url = source_url
        self.token = token
        self.links: list[ProductLinks] | None = None
        self.error: str | None = None

    def run(self) -> None:
        try:
            self.links = fetch_product_links(self.source_url, self.token)
        except ProductLinksError as error:
            message = str(error) or type(error).__name__
            # Avoid exposing the credential even if a lower layer includes it
            # in an error message or in an URL-encoded query parameter.
            for secret in {self.token, quote(self.token, safe=""), quote_plus(self.token)}:
                if secret:
                    message = message.replace(secret, "[токен скрыт]")
            self.error = message
