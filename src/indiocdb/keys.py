# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Keys of the services indiocdb asks (never those of the sites: the remotes have them).

In ``[embed]`` or ``[llm]``: ``password_command`` (such as ``pass show``) with ``password_name`` as its last
argument, whose first line of output is the key; or ``key_env``, a variable of the environment.
"""

from __future__ import annotations

import ipaddress
import os
import shlex
import subprocess
from urllib.parse import urlsplit

from . import IndiocdbError


def service_key(settings: dict, where: str) -> str | None:
    if name := settings.get("key_env"):
        if not os.environ.get(name):
            raise IndiocdbError(f"[{where}] key_env: ${name} is not set")
        return os.environ[name].strip()
    if "password_command" not in settings and "password_name" not in settings:
        return None
    argv = shlex.split(settings.get("password_command") or "pass show")
    if settings.get("password_name"):
        argv.append(settings["password_name"])
    try:  # stderr stays connected, for a passphrase to be asked for
        done = subprocess.run(argv, stdout=subprocess.PIPE, text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise IndiocdbError(f"[{where}] password_command: {exc}") from None
    key = done.stdout.partition("\n")[0].strip()
    if done.returncode or not key:
        raise IndiocdbError(f"[{where}] password_command gave no key ({shlex.join(argv)})")
    return key


def is_local(url: str) -> bool:
    """Whether a service is on this computer."""
    host = urlsplit(url).hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
