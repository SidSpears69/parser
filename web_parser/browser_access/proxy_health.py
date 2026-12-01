"""Check whether an HTTP proxy can establish a neutral HTTPS tunnel."""

import base64
from contextlib import closing
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from urllib.parse import urlsplit


def http_proxy_gateway_status(proxy: dict[str, str]) -> int | None:
    endpoint = urlsplit(proxy["server"])
    if endpoint.scheme not in ("http", "https") or endpoint.hostname is None or endpoint.port is None:
        return None

    target = "example.com:443"
    headers = {"Host": target}
    username = proxy.get("username")
    if username:
        password = proxy.get("password", "")
        credentials = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        headers["Proxy-Authorization"] = f"Basic {credentials}"

    connection_type = HTTPSConnection if endpoint.scheme == "https" else HTTPConnection
    try:
        with closing(connection_type(endpoint.hostname, endpoint.port, timeout=2)) as connection:
            connection.request("CONNECT", target, headers=headers)
            return connection.getresponse().status
    except (OSError, HTTPException):
        return None
