# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""The model services indiocdb asks, as ``[[embed]]`` and ``[[summarize]]`` describe them.

Both speak OpenAI's protocol.  Several services may be given for a task: they are tried in order, so that
one that is down is passed over.  A stand-in must serve the same model (``identity``) as the first, and be
trusted if the first is: what is sent does not depend on which of them answers.
"""

from __future__ import annotations

import ipaddress
import json
import os
import subprocess
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from . import IndiocdbError
from .config import Service


def is_local(url: str | None) -> bool:
    """Whether a service is on this computer."""
    host = urlsplit(url or "").hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def api_key(service: Service, task: str) -> str | None:
    """The key itself, from the settings or ``INDIOCDB_<TASK>_API_KEY``; else the first line of a pass(1) entry."""
    if given := service.api_key or os.environ.get(f"INDIOCDB_{task.upper()}_API_KEY"):
        return given.strip()
    if not service.api_key_passname:
        return None
    what = f"[[{task}]] api_key_passname {service.api_key_passname!r}"
    try:  # stderr stays connected, for a passphrase to be asked for
        done = subprocess.run(["pass", "show", service.api_key_passname], stdout=subprocess.PIPE, text=True,
                              timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise IndiocdbError(f"{what}: {exc}") from None
    key = done.stdout.partition("\n")[0].strip()
    if done.returncode or not key:
        raise IndiocdbError(f"{what}: pass gave no key")
    return key


def usable(services: tuple[Service, ...]) -> list[Service]:
    """The first service, and those that may stand in for it."""
    first = services[0]
    return [s for s in services if s.identity == first.identity and (s.trusted or not first.trusted)]


class Services:
    """The services of a task, asked as one."""

    def __init__(self, services: tuple[Service, ...], task: str) -> None:
        if not services:
            raise IndiocdbError(f"no service is configured for this: see [[{task}]] in the settings")
        self.task, self.services = task, usable(services)
        self.first = self.services[0]
        self.identity, self.trusted = self.first.identity, self.first.trusted
        self._keys: dict[Service, str | None] = {}
        self._lock = threading.Lock()  # requests may go out at once; pass is to ask only once

    @property
    def url(self) -> str | None:
        """Where the next request goes: to the service that answered last."""
        return self.services[0].url

    @property
    def local(self) -> bool:
        return is_local(self.url)

    def key(self, service: Service) -> str | None:
        """Looked up only when a service is asked, since pass may ask for a passphrase."""
        with self._lock:
            if service not in self._keys:
                self._keys[service] = api_key(service, self.task)
            return self._keys[service]

    def ask(self, do: Callable[[Service], Any]) -> Any:
        """What the first service that works gives; it is the first to be asked from then on."""
        failed = []
        for service in list(self.services):
            try:
                out = do(service)
            except IndiocdbError as exc:
                failed.append(str(exc))
                continue
            if failed:
                self.services = [service, *(s for s in self.services if s is not service)]
            return out
        raise IndiocdbError("; ".join(failed))

    def post(self, service: Service, path: str, body: dict) -> Any:
        base = (service.url or "").rstrip("/").removesuffix("/v1")
        headers = {"Content-Type": "application/json"}
        if key := self.key(service):
            headers["Authorization"] = f"Bearer {key}"
        request = urllib.request.Request(f"{base}/v1/{path}", json.dumps({"model": service.model, **body}).encode(),
                                         headers)
        try:
            with urllib.request.urlopen(request, timeout=service.timeout) as r:
                return json.load(r)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise IndiocdbError(f"the {self.task} service at {base} failed: {exc}") from None
