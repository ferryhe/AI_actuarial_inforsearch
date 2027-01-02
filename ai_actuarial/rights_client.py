"""Narrow site-side client for the private, local Hub authority."""

import http.client
import json
import os
import secrets
import socket
from contextlib import closing
from pathlib import Path

from .rights_capture import digest
from .rights_hub import RightsPending

SITES = ("china", "overseas")


def configured():
    return any(
        key in os.environ
        for key in ("IAA_RIGHTS_SITE", "IAA_RIGHTS_SOCKET", "IAA_RIGHTS_TOKEN_FILE")
    )


class _PrivateConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=12)
        self.path = path

    def connect(self):
        family = getattr(socket, "AF_UNIX", None)
        if family is None:
            raise OSError("Unix socket transport unavailable")
        self.sock = socket.socket(family, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def _post(path, token, operation, payload):
    with closing(_PrivateConnection(path)) as connection:
        connection.request(
            "POST",
            "/v1/" + operation,
            json.dumps(payload).encode(),
            {
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
                "Connection": "close",
            },
        )
        response = connection.getresponse()
        return response.status, json.loads(response.read(4096))


def _check(operation, site=None, **values):
    actual = os.getenv("IAA_RIGHTS_SITE")
    try:
        if actual not in SITES or (site and actual != site):
            raise ValueError("wrong private authority target")
        path = os.environ["IAA_RIGHTS_SOCKET"]
        token = Path(os.environ["IAA_RIGHTS_TOKEN_FILE"]).read_text(encoding="ascii").strip()
        if not path.startswith("/") or not token:
            raise ValueError("incomplete private authority settings")
        nonce = secrets.token_hex(16)
        payload = {"schema_version": 1, "site": actual, **values}
        status, reply = _post(path, token, operation, {**payload, "nonce": nonce})
        if status == 200 and reply.get("binding") == digest([nonce, payload, reply["result"]]):
            return reply["result"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException):
        pass
    raise RightsPending(
        (values.get("actions") or ["read_page"])[0], actual, "authority unavailable or denied"
    )


def revision(site):
    value = _check("revision", site)
    if type(value) is not int or value < 0:
        raise RightsPending("read_page", site, "unknown authority revision")
    return value


def has_entries(urls):
    value = _check("enrolled", keys=list(dict.fromkeys(digest(url) for url in urls)))
    if type(value) is not bool:
        raise RightsPending("read_page", None, "unknown enrollment")
    return value


def require(site, anchor, bound, actions, target, language, audience, base_url):
    approved = _check(
        "require",
        site,
        inputs=[
            {"url_key": digest(url), "sha256": sha, "evidence_version": ev}
            for url, sha, ev in bound
        ],
        actions=list(actions),
        target=target,
        language=language,
        audience=audience,
        revision=anchor,
        service_ref=digest(base_url.rstrip("/")) if base_url is not None else None,
    )
    if approved is not True:
        raise RightsPending(actions[0], site, "private authority declined")
    return [{"evidence_version": ev} for _, _, ev in bound]
