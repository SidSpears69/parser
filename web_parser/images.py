"""Download and save marketplace primary photos without modifying their bytes."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Protocol
from urllib.parse import quote, urlsplit

from playwright.sync_api import APIRequestContext, Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from web_parser.config import SITES
from web_parser.network_errors import browser_interruption_reason, request_failure_reason
from web_parser.paths import ARTIFACT_ROOT


DEFAULT_IMAGE_ROOT = ARTIFACT_ROOT
_MAX_IMAGE_BYTES = 30 * 1024 * 1024
_REQUEST_TIMEOUT_MS = 20_000
_DEFERRED_RETRY_TIMEOUT_MS = 45_000
_ATTEMPTS = 3
_TIMEOUT_ERROR = re.compile(r"\b(?:timeout \d+ms exceeded|ETIMEDOUT)\b", re.IGNORECASE)
_HTTP_RESPONSE_LOG = re.compile(r"^[ \t]*(?:-[ \t]*)?←[ \t]+\d{3}\b", re.MULTILINE)
_REFERER_SAFE = ":/?#[]@!$&'()*+,;=%-._~"
_MARKETPLACES = {
    "Ozon": "ozon",
    "Wildberries": "wildberries",
    "Яндекс Маркет": "yandex_market",
}
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "COM5",
    "COM6", "COM7", "COM8", "COM9", "LPT1", "LPT2", "LPT3", "LPT4",
    "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


class ImageDownloadError(RuntimeError):
    """A marketplace photo could not be downloaded or saved."""


class ImageDownloadCancelled(ImageDownloadError):
    """The user stopped the browser walk during photo processing."""


class ImageRequestContextClosed(ImageDownloadError):
    """The browser request context closed during photo processing."""


class _ImageRequestFailed(ImageDownloadError):
    """The photo request exhausted its HTTP and network attempts."""

    def __init__(
        self, message: str, *, network_error: bool, timed_out_without_response: bool, missing_cdn_file: bool,
    ) -> None:
        super().__init__(message)
        self.network_error = network_error
        self.timed_out_without_response = timed_out_without_response
        self.missing_cdn_file = missing_cdn_file


class ProductWithImage(Protocol):
    image_url: str


@dataclass(frozen=True, slots=True)
class SavedImage:
    product_id: str
    marketplace: str
    position: int
    source_url: str
    path: Path
    size_bytes: int


@dataclass(frozen=True, slots=True)
class ImageFailure:
    position: int
    source_url: str
    reason: str
    network_error: bool = False
    timed_out_without_response: bool = False
    missing_cdn_file: bool = False

    def can_retry_directly(self, marketplace: str) -> bool:
        return (
            (marketplace == "Яндекс Маркет" and self.timed_out_without_response)
            or (marketplace == "Wildberries" and self.missing_cdn_file)
        )


@dataclass(frozen=True, slots=True)
class ImageBatch:
    saved: tuple[SavedImage, ...]
    failed: tuple[ImageFailure, ...]


def _safe_product_id(product_id: str) -> str:
    if (re.fullmatch(r"[A-Za-z0-9_-]{1,64}", product_id)
            and product_id.upper() not in _WINDOWS_RESERVED):
        return product_id
    return sha256(product_id.encode("utf-8")).hexdigest()[:24]


def _check_image_url(url: str, marketplace: str) -> None:
    if not isinstance(url, str):
        raise ImageDownloadError("Некорректная ссылка на фото.")
    try:
        parts = urlsplit(url)
        valid = parts.scheme == "https" and not parts.username and not parts.password
        host = parts.hostname or ""
        _ = parts.port
    except ValueError:
        valid, host = False, ""
    valid_host = (
        host == "ir.ozone.ru" if marketplace == "Ozon" else
        host.endswith(".wbbasket.ru") if marketplace == "Wildberries" else
        host == "avatars.mds.yandex.net"
    )
    if not valid or not valid_host:
        raise ImageDownloadError("Фото ведёт за пределы CDN маркетплейса.")


def _image_extension(payload: bytes) -> str:
    if payload.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if payload[:4] == b"RIFF" and payload[8:12] == b"WEBP":
        return ".webp"
    if payload[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if payload[4:8] == b"ftyp" and b"avif" in payload[8:32]:
        return ".avif"
    raise ImageDownloadError("Сервер вернул файл без распознаваемого формата изображения.")


class ImageStore:
    """Save original photos with an optional direct route after proxy failures."""

    def __init__(
        self, request_provider: Callable[[], APIRequestContext],
        root: Path = DEFAULT_IMAGE_ROOT, *,
        cancel_requested: Callable[[], bool] = lambda: False,
        sleep: Callable[[float], None] = time.sleep,
        fallback_request_provider: Callable[[], APIRequestContext] | None = None,
        primary_route_label: str = "Через прокси",
        fallback_route_label: str = "напрямую",
    ) -> None:
        self._request_provider = request_provider
        self._fallback_request_provider = fallback_request_provider
        self._primary_route_label = primary_route_label
        self._fallback_route_label = fallback_route_label
        self.root = Path(root)
        self._cancel_requested = cancel_requested
        self._sleep = sleep

    def _check_cancelled(self) -> None:
        if self._cancel_requested():
            raise ImageDownloadCancelled("Загрузка фотографий остановлена.")

    def _download(
        self, url: str, marketplace: str, referer: str, *, attempts: int, timeout_ms: int, allow_fallback: bool,
        direct_request_provider: Callable[[], APIRequestContext] | None = None,
    ) -> tuple[bytes, str]:
        _check_image_url(url, marketplace)
        if direct_request_provider is not None:
            return self._download_from(
                direct_request_provider, url, marketplace, "", attempts=attempts, timeout_ms=timeout_ms,
                max_redirects=0,
            )
        try:
            return self._download_from(
                self._request_provider, url, marketplace, referer, attempts=attempts, timeout_ms=timeout_ms,
            )
        except _ImageRequestFailed as primary_error:
            if not allow_fallback or self._fallback_request_provider is None:
                raise
            try:
                return self._download_from(
                    self._fallback_request_provider, url, marketplace, referer,
                    attempts=attempts, timeout_ms=timeout_ms,
                )
            except ImageDownloadCancelled:
                raise
            except ImageDownloadError as fallback_error:
                raise ImageDownloadError(
                    f"{self._primary_route_label}: {primary_error}; "
                    f"{self._fallback_route_label}: {fallback_error}"
                ) from fallback_error

    def _download_from(
        self, request_provider: Callable[[], APIRequestContext],
        url: str, marketplace: str, referer: str, *, attempts: int, timeout_ms: int, max_redirects: int = 3,
    ) -> tuple[bytes, str]:
        last_problem = "Не удалось загрузить фото."
        headers = {"Accept": "image/*"}
        if referer:
            headers["Referer"] = quote(referer, safe=_REFERER_SAFE)
        network_error = False
        received_response = False
        timed_out = False
        missing_attempts = 0
        for attempt in range(attempts):
            self._check_cancelled()
            network_error = False
            timed_out = False
            response = None
            try:
                response = request_provider().get(
                    url, headers=headers, timeout=timeout_ms, max_redirects=max_redirects,
                )
                received_response = True
                _check_image_url(response.url, marketplace)
                if not response.ok:
                    last_problem = f"Сервер фото вернул HTTP {response.status}."
                    missing_on_cdn = marketplace == "Wildberries" and response.status == 404
                    missing_attempts += int(missing_on_cdn)
                    retryable = missing_on_cdn or response.status in (408, 429) or response.status >= 500
                    if not retryable:
                        break
                else:
                    content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
                    if content_type and not (
                        content_type.startswith("image/") or content_type == "application/octet-stream"
                    ):
                        raise ImageDownloadError("Вместо фото сервер вернул другой тип данных.")
                    length = response.headers.get("content-length", "")
                    if length.isdecimal() and int(length) > _MAX_IMAGE_BYTES:
                        raise ImageDownloadError("Фото превышает допустимый размер 30 МБ.")
                    payload = response.body()
                    if len(payload) > _MAX_IMAGE_BYTES:
                        raise ImageDownloadError("Фото превышает допустимый размер 30 МБ.")
                    return payload, _image_extension(payload)
            except PlaywrightError as error:
                if browser_interruption_reason(error) is not None:
                    self._check_cancelled()
                    raise ImageRequestContextClosed("Браузер или его контекст закрыт при загрузке фото.") from error
                network_error = True
                message = str(error)
                received_response = received_response or _HTTP_RESPONSE_LOG.search(message) is not None
                timed_out = (
                    isinstance(error, PlaywrightTimeoutError)
                    or _TIMEOUT_ERROR.search(message.partition("\n")[0]) is not None
                )
                last_problem = f"Не удалось загрузить фото по сети: {request_failure_reason(error)}."
            finally:
                if response is not None:
                    try:
                        response.dispose()
                    except PlaywrightError:
                        pass
            if attempt + 1 < attempts:
                self._sleep(1)
        raise _ImageRequestFailed(
            last_problem, network_error=network_error, timed_out_without_response=timed_out and not received_response,
            missing_cdn_file=missing_attempts > 0 and missing_attempts == attempts,
        )

    @staticmethod
    def _save(path: Path, payload: bytes) -> None:
        temporary: Path | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".image-", delete=False,
            ) as output:
                temporary = Path(output.name)
                output.write(payload)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
        except OSError as error:
            raise ImageDownloadError("Не удалось сохранить фото на диск.") from error
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def save_products(
        self, site: str, product_id: str, marketplace: str,
        products: Sequence[ProductWithImage], referer: str,
    ) -> ImageBatch:
        """Save each main photo independently and report partial failures."""
        photos = enumerate((product.image_url for product in products), 1)
        return self._save_images(site, product_id, marketplace, photos, referer, attempts=_ATTEMPTS)

    def retry_network_failures(
        self, site: str, product_id: str, marketplace: str, batch: ImageBatch, referer: str,
        *, direct_request_provider: Callable[[], APIRequestContext] | None = None,
    ) -> ImageBatch:
        """Retry network failures and missing CDN files on the applicable route."""
        saved = list(batch.saved)
        remaining: list[ImageFailure] = []
        for failure in batch.failed:
            direct = direct_request_provider if failure.can_retry_directly(marketplace) else None
            if direct is None and not failure.network_error:
                remaining.append(failure)
                continue
            retried = self._save_images(
                site, product_id, marketplace, ((failure.position, failure.source_url),), referer,
                attempts=1, timeout_ms=_DEFERRED_RETRY_TIMEOUT_MS, allow_fallback=False, direct_request_provider=direct,
            )
            saved.extend(retried.saved)
            for retry_error in retried.failed:
                if direct is not None:
                    retry_error = ImageFailure(
                        failure.position, failure.source_url,
                        f"{failure.reason} Напрямую: {retry_error.reason}", network_error=True,
                    )
                remaining.append(retry_error)
        return ImageBatch(
            tuple(sorted(saved, key=lambda image: image.position)),
            tuple(sorted(remaining, key=lambda image_failure: image_failure.position)),
        )

    def _save_images(
        self, site: str, product_id: str, marketplace: str, photos: Iterable[tuple[int, str]],
        referer: str, *, attempts: int, timeout_ms: int = _REQUEST_TIMEOUT_MS, allow_fallback: bool = True,
        direct_request_provider: Callable[[], APIRequestContext] | None = None,
    ) -> ImageBatch:
        if site not in SITES or marketplace not in _MARKETPLACES or not product_id:
            raise ValueError("Неизвестный сайт, маркетплейс или ID товара.")
        folder = self.root / site / "images" / _safe_product_id(product_id) / _MARKETPLACES[marketplace]
        saved: list[SavedImage] = []
        failed: list[ImageFailure] = []
        for position, url in photos:
            self._check_cancelled()
            try:
                payload, extension = self._download(
                    url, marketplace, referer, attempts=attempts, timeout_ms=timeout_ms, allow_fallback=allow_fallback,
                    direct_request_provider=direct_request_provider,
                )
                path = folder / f"{position}{extension}"
                self._check_cancelled()
                self._save(path, payload)
            except (ImageDownloadCancelled, ImageRequestContextClosed):
                raise
            except _ImageRequestFailed as error:
                failed.append(ImageFailure(
                    position, url, str(error), network_error=error.network_error,
                    timed_out_without_response=error.timed_out_without_response,
                    missing_cdn_file=error.missing_cdn_file,
                ))
            except ImageDownloadError as error:
                failed.append(ImageFailure(position, url, str(error)))
            else:
                saved.append(SavedImage(
                    product_id, marketplace, position, url, path, len(payload),
                ))
        return ImageBatch(tuple(saved), tuple(failed))
