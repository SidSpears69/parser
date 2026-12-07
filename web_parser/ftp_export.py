"""Publish one site's parsed search results and original photos over FTP."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from ftplib import FTP, all_errors, error_perm, error_proto, error_reply, error_temp
from io import BytesIO
import json
from pathlib import Path
import re
from time import sleep
from typing import Any
from uuid import uuid4

from web_parser.config import SITES
from web_parser.images import DEFAULT_IMAGE_ROOT, SavedImage
from web_parser.ozon import OzonProduct
from web_parser.product_links import ProductLinks
from web_parser.wildberries import WildberriesProduct
from web_parser.yandex_market import YandexMarketProduct


_MARKETPLACES = (
    ("ozon", "Ozon", "ozon_url"),
    ("wildberries", "Wildberries", "wildberries_url"),
    ("yandex_market", "Яндекс Маркет", "yandex_market_url"),
)
_Product = OzonProduct | WildberriesProduct | YandexMarketProduct
_JSON_NAME = "processed_products.json"
_MAX_PREVIOUS_JSON_BYTES = 64 * 1024 * 1024
_FTP_TIMEOUT_SECONDS = 20
_PHOTO_TIMEOUT_RETRY_SECONDS = 60


class FTPExportError(RuntimeError):
    """The FTP server did not receive a complete, consistent export."""


class FTPExportCancelled(FTPExportError):
    """The user stopped the upload before the JSON was published."""


_FTP_REPLY_REASONS = {
    "421": "сервер временно недоступен",
    "425": "не удалось открыть соединение для передачи данных",
    "426": "передача файла прервана",
    "452": "на сервере недостаточно места",
    "530": "не удалось войти на сервер",
    "550": "сервер отказал в доступе к файлу или каталогу",
    "552": "превышен лимит хранения на сервере",
}


def _transfer_error(stage: str, error: Exception, attempts: int) -> FTPExportError:
    """Describe the failing stage without copying server text or credentials."""
    if isinstance(error, (error_reply, error_temp, error_perm, error_proto)):
        match = re.match(r"(\d{3})\b", str(error))
        code = match.group(1) if match else None
        reason = (
            f"FTP {code}: {_FTP_REPLY_REASONS.get(code, 'сервер отклонил команду')}"
            if code else "некорректный ответ FTP-сервера"
        )
    elif isinstance(error, TimeoutError):
        reason = "превышено время ожидания"
    elif isinstance(error, ConnectionRefusedError):
        reason = "соединение отклонено"
    elif isinstance(error, ConnectionResetError):
        reason = "соединение сброшено"
    elif isinstance(error, BrokenPipeError):
        reason = "соединение разорвано"
    elif isinstance(error, EOFError):
        reason = "сервер закрыл соединение"
    elif isinstance(error, OSError):
        code = getattr(error, "winerror", None) or error.errno
        reason = f"сетевая ошибка (код {code})" if code is not None else "ошибка соединения"
    else:
        reason = "ошибка передачи"
    return FTPExportError(f"{stage}: {reason}. Попыток: {attempts}.")


@dataclass(frozen=True, slots=True)
class FTPExportResult:
    remote_json: str
    uploaded_images: int
    products: int
    preserved_products: int = 0
    omitted_products: int = 0
    photo_errors: tuple[str, ...] = ()


def _path_parts(path: str) -> tuple[bool, tuple[str, ...]]:
    if not isinstance(path, str) or "\\" in path or "\x00" in path:
        raise FTPExportError("Каталог FTP должен быть путём с разделителем «/».")
    absolute = path.startswith("/")
    parts = tuple(part for part in path.split("/") if part)
    if not parts and not absolute:
        raise FTPExportError("Укажите базовый каталог FTP; для корня используйте «/».")
    if any(part in (".", "..") or any(ord(char) < 32 for char in part) for part in parts):
        raise FTPExportError("Укажите базовый каталог FTP без «.» и «..».")
    if not parts:
        # A lone slash means the directory where this account lands after login.
        absolute = False
    return absolute, parts


def _image_relative_path(site: str, image: SavedImage, image_root: Path) -> str:
    try:
        relative = image.path.resolve(strict=True).relative_to((image_root / site).resolve())
    except (OSError, ValueError) as error:
        raise FTPExportError("Сохранённое фото отсутствует или лежит вне каталога сайта.") from error
    parts = relative.parts
    marketplace = next((slug for slug, label, _ in _MARKETPLACES if label == image.marketplace), None)
    if (
        len(parts) != 4 or parts[0] != "images" or parts[2] != marketplace
        or not parts[1] or parts[3] != f"{image.position}{image.path.suffix}"
        or image.product_id == "" or image.position < 1
    ):
        raise FTPExportError("Неверный путь сохранённого фото.")
    return "/".join(parts)


def _remote_image_path(local_path: str, image_directory: str) -> str:
    return f"{image_directory}/{local_path.removeprefix('images/')}"


def _product_document(product: _Product, image_path: str | None) -> dict[str, Any]:
    document: dict[str, Any] = {
        "product_url": product.product_url,
        "name": product.name,
        "price": str(product.price),
        "discounted_price": str(product.discounted_price),
        "rating": str(product.rating) if product.rating is not None else None,
        "reviews": product.reviews,
        "image_url": product.image_url,
        "image_path": image_path,
    }
    if isinstance(product, WildberriesProduct):
        document["wb_id"] = product.wb_id
    return document


def build_document(
    site: str,
    links: Sequence[ProductLinks],
    results: Mapping[str, Mapping[str, Sequence[_Product]]],
    saved_images: Mapping[tuple[str, str], Sequence[SavedImage]],
    *, image_root: Path = DEFAULT_IMAGE_ROOT,
    generated_at: datetime | None = None,
    image_directory: str = "images",
) -> dict[str, Any]:
    """Describe only results from this run; image paths are relative to the site directory."""
    if site not in SITES:
        raise FTPExportError("Неизвестный сайт для выгрузки.")
    photo_paths = {
        (product_id, marketplace, image.position): _remote_image_path(
            _image_relative_path(site, image, image_root), image_directory,
        )
        for (product_id, marketplace), batch in saved_images.items()
        for image in batch
    }
    rows: list[dict[str, Any]] = []
    for link in links:
        marketplaces: dict[str, Any] = {}
        for slug, label, url_field in _MARKETPLACES:
            products = results.get(label, {}).get(link.product_id, ())
            marketplaces[slug] = {
                "search_url": getattr(link, url_field),
                "status": "ok" if link.product_id in results.get(label, {}) else "error",
                "products": [
                    _product_document(product, photo_paths.get((link.product_id, label, position)))
                    for position, product in enumerate(products, 1)
                ],
            }
        rows.append({"id": link.product_id, "marketplaces": marketplaces})
    moment = generated_at or datetime.now(timezone.utc)
    return {"site": site, "generated_at": moment.isoformat(), "products": rows}


def _enter_directory(ftp: FTP, home: str, absolute: bool, parts: tuple[str, ...]) -> None:
    ftp.cwd("/" if absolute else home)
    for part in parts:
        try:
            ftp.cwd(part)
        except error_perm:
            ftp.mkd(part)
            ftp.cwd(part)


def _set_transfer_timeout(ftp: FTP, seconds: int) -> None:
    # The data socket uses ftp.timeout. The final confirmation uses the control socket.
    ftp.timeout = seconds
    if ftp.sock is not None:
        ftp.sock.settimeout(seconds)


def _read_previous_products(
    ftp: FTP, site: str, check_cancelled: Callable[[], None],
) -> dict[str, dict[str, Any]]:
    payload = BytesIO()

    def receive(block: bytes) -> None:
        check_cancelled()
        if payload.tell() + len(block) > _MAX_PREVIOUS_JSON_BYTES:
            raise FTPExportError("Предыдущий JSON на FTP превышает допустимый размер 64 МБ.")
        payload.write(block)

    try:
        ftp.retrbinary(f"RETR {_JSON_NAME}", receive)
    except error_perm as error:
        # 550 also means access denied. Confirm absence in the base directory.
        if not str(error).startswith("550 ") or any(
            name.rstrip("/").rsplit("/", 1)[-1] == _JSON_NAME for name in ftp.nlst()
        ):
            raise
        return {}
    try:
        document = json.loads(payload.getvalue())
    except (ValueError, RecursionError) as error:
        raise FTPExportError("Предыдущий JSON на FTP не удалось прочитать.") from error
    if not isinstance(document, dict) or document.get("site") != site or not isinstance(document.get("products"), list):
        raise FTPExportError("Предыдущий JSON на FTP относится к другому сайту или имеет неверный формат.")
    products: dict[str, dict[str, Any]] = {}
    for row in document["products"]:
        if not isinstance(row, dict):
            raise FTPExportError("В предыдущем JSON на FTP найден неверный формат записи товара.")
        product_id = row.get("id")
        if not isinstance(product_id, str) or not product_id or product_id in products:
            raise FTPExportError("В предыдущем JSON на FTP найден неверный или повторяющийся ID товара.")
        products[product_id] = row
    return products


def _publish_json(ftp: FTP, run_id: str) -> None:
    temporary = f".processed_products.json.uploading-{run_id}"
    final = _JSON_NAME
    backup = f".processed_products.json.backup-{run_id}"
    try:
        ftp.rename(temporary, final)
        return
    except error_perm:
        # Servers differ on whether RNTO may replace an existing file.
        ftp.rename(final, backup)
    try:
        ftp.rename(temporary, final)
    except all_errors:
        try:
            ftp.rename(backup, final)
        except all_errors:
            pass
        raise
    try:
        ftp.delete(backup)
    except error_perm:
        pass


def export_run(
    site: str,
    links: Sequence[ProductLinks],
    results: Mapping[str, Mapping[str, Sequence[_Product]]],
    saved_images: Mapping[tuple[str, str], Sequence[SavedImage]],
    settings: Mapping[str, object],
    *, image_root: Path = DEFAULT_IMAGE_ROOT,
    cancel_requested: Callable[[], bool] = lambda: False,
    preserve_product_ids: frozenset[str] = frozenset(),
) -> FTPExportResult:
    """Upload new photos and preserve previously published rows for failed products."""
    if site not in SITES:
        raise FTPExportError("Неизвестный сайт для выгрузки.")
    host = settings.get("host")
    port = settings.get("port")
    username = settings.get("username")
    password = settings.get("password")
    if (
        not isinstance(host, str) or not host.strip()
        or any(char in host for char in "/\\:@")
        or any(char.isspace() for char in host)
    ):
        raise FTPExportError("Укажите корректный адрес FTP-сервера.")
    if not isinstance(port, int) or isinstance(port, bool):
        raise FTPExportError("Укажите корректный порт FTP-сервера.")
    if not 1 <= port <= 65535:
        raise FTPExportError("Укажите корректный порт FTP-сервера.")
    if not isinstance(username, str) or not isinstance(password, str):
        raise FTPExportError("Укажите логин и пароль FTP.")
    remote_path = settings.get("remote_path")
    if not isinstance(remote_path, str):
        raise FTPExportError("Укажите базовый каталог FTP.")
    absolute, base = _path_parts(remote_path)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid4().hex[:8]
    image_directory = f"images/{run_id}"
    preserved_ids = set(preserve_product_ids)
    if preserved_ids and all(link.product_id in preserved_ids for link in links):
        raise FTPExportError("Нет товаров, собранных полностью для частичной выгрузки.")
    photos = tuple(
        image for (product_id, _marketplace), batch in saved_images.items()
        if product_id not in preserved_ids for image in batch
    )
    photo_errors: list[str] = []
    next_photo = 0
    photo_attempts = 0
    retry_photo_timeout = False
    attempt = 1

    def check_cancelled(_block: bytes | None = None) -> None:
        if cancel_requested():
            raise FTPExportCancelled("Выгрузка на FTP остановлена пользователем.")

    while True:
        ftp = FTP(timeout=_FTP_TIMEOUT_SECONDS)
        stage = "подключение"
        publishing = False
        transferring_photo: SavedImage | None = None
        try:
            check_cancelled()
            ftp.connect(host.strip(), port, timeout=_FTP_TIMEOUT_SECONDS)
            stage = "вход на сервер"
            ftp.login(username, password)
            ftp.set_pasv(True)
            home = ftp.pwd()
            # STOR returns only after the server confirms the transfer.
            while next_photo < len(photos):
                check_cancelled()
                image = photos[next_photo]
                if image.product_id in preserved_ids:
                    next_photo += 1
                    continue
                relative = _image_relative_path(site, image, image_root)
                parts = tuple(_remote_image_path(relative, image_directory).split("/"))
                stage = f"подготовка каталога фото ({image.marketplace}, ID {image.product_id})"
                _enter_directory(ftp, home, absolute, (*base, *parts[:-1]))
                stage = f"передача фото ({image.marketplace}, ID {image.product_id}, №{image.position})"
                try:
                    source = image.path.open("rb")
                except OSError as error:
                    raise FTPExportError("Сохранённое фото недоступно для чтения.") from error
                with source:
                    transferring_photo = image
                    photo_attempts += 1
                    if retry_photo_timeout:
                        _set_transfer_timeout(ftp, _PHOTO_TIMEOUT_RETRY_SECONDS)
                    ftp.storbinary(f"STOR {parts[-1]}", source, callback=check_cancelled)
                transferring_photo = None
                next_photo += 1
                photo_attempts = 0
                attempt = 1
                if retry_photo_timeout:
                    retry_photo_timeout = False
                    _set_transfer_timeout(ftp, _FTP_TIMEOUT_SECONDS)
            check_cancelled()
            updated_links = tuple(link for link in links if link.product_id not in preserved_ids)
            updated_images = {key: batch for key, batch in saved_images.items() if key[0] not in preserved_ids}
            document = build_document(
                site, updated_links, results, updated_images,
                image_root=image_root, image_directory=image_directory,
            )
            stage = "подготовка каталога JSON"
            _enter_directory(ftp, home, absolute, base)
            preserved = omitted = 0
            if preserved_ids:
                stage = "чтение предыдущего JSON"
                previous = _read_previous_products(ftp, site, check_cancelled)
                rows = {row["id"]: row for row in document["products"]}
                rows.update({product_id: previous[product_id] for product_id in preserved_ids & previous.keys()})
                document["products"] = [rows[link.product_id] for link in links if link.product_id in rows]
                preserved = len(document["products"]) - len(updated_links)
                omitted = len(links) - len(document["products"])
            payload = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            check_cancelled()
            stage = "передача временного JSON"
            ftp.storbinary(
                f"STOR .processed_products.json.uploading-{run_id}", BytesIO(payload),
                callback=check_cancelled,
            )
            check_cancelled()
            stage = "публикация JSON"
            publishing = True
            _publish_json(ftp, run_id)
            prefix = f"{home.rstrip('/')}/" if not base else "/" if absolute else ""
            remote_json = prefix + "/".join((*base, _JSON_NAME))
            uploaded = sum(len(batch) for batch in updated_images.values())
            return FTPExportResult(
                remote_json, uploaded, len(document["products"]), preserved, omitted, tuple(photo_errors),
            )
        except FTPExportError:
            raise
        except error_perm as error:
            attempts = photo_attempts if transferring_photo is not None else attempt
            raise _transfer_error(stage, error, attempts) from error
        except all_errors as error:
            if transferring_photo is not None:
                # The final STOR reply may still be pending. Reconnect before sending another command.
                if photo_attempts == 2:
                    failure = _transfer_error(stage, error, photo_attempts)
                    if not isinstance(error, TimeoutError):
                        raise failure from error
                    preserved_ids.add(transferring_photo.product_id)
                    if all(link.product_id in preserved_ids for link in links):
                        raise failure from error
                    photo_errors.append(str(failure))
                    next_photo += 1
                    photo_attempts = 0
                    retry_photo_timeout = False
                    attempt = 1
                else:
                    retry_photo_timeout = isinstance(error, TimeoutError)
            elif attempt == 1 and not publishing:
                attempt = 2
            else:
                raise _transfer_error(stage, error, attempt) from error
        finally:
            try:
                ftp.close()
            except OSError:
                pass
        check_cancelled()
        sleep(1)
