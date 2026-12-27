# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""What a piece of long work is given: the database, the settings, and a way to tell how it goes."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field

from . import IndiocdbError
from .config import Config


class NeedsConfirmation(IndiocdbError):
    """A fetch is larger than ``limits.confirm_requests`` and nobody agreed to it."""

    def __init__(self, requests: int, what: str) -> None:
        super().__init__(f"{what}: about {requests} requests, more than limits.confirm_requests; confirm to go on")
        self.requests = requests


def _silent(message: str, done: int | None = None, total: int | None = None) -> None:
    pass


@dataclass
class Work:
    conn: sqlite3.Connection
    config: Config
    #: Tells progress: a message, and how many of how many are done.
    say: Callable[..., None] = _silent
    #: Raises ``Cancelled`` if the user no longer wants this; called between batches.
    check: Callable[[], None] = lambda: None
    #: Asked before a large fetch: ``(requests, what) -> go on?``  None: never go on.
    agree: Callable[[int, str], bool] | None = None
    #: An access key given for this once (see ``Backend.access``).
    access: dict[str, str] = field(default_factory=dict)
    #: Things the user should know, that did not stop the work.
    warnings: list[str] = field(default_factory=list)

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def confirm(self, requests: int, what: str) -> None:
        if requests <= self.config.limits.confirm_requests:
            return
        if self.agree is None or not self.agree(requests, what):
            raise NeedsConfirmation(requests, what)
