# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""What indiocdb asks of a backend.  Only modules of this package import the remotes (design, D3)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

from .. import IndiocdbError
from ..config import SiteConfig
from ..selector import Selector

Progress = Callable[[str], None]


def quiet(message: str) -> None:
    pass


@dataclass
class Asked:
    """What asking a site came to."""

    #: The native numbers of the records the selector names (documents or events), fetched now or not.
    found: list[int] = field(default_factory=list)
    #: By number: why a record was refused.
    denied: dict[int, str] = field(default_factory=dict)
    #: Those of ``denied`` that the site no longer offers (not a passing failure).
    gone: list[int] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    requests: int = 0
    committed: bool = False
    #: Records may be missing from ``found`` because the site hides them, not because they are gone.
    unsure: bool = False

    def add(self, other: Asked) -> None:
        self.found += [n for n in other.found if n not in set(self.found)]
        self.denied.update(other.denied)
        self.gone += other.gone
        self.warnings += [w for w in other.warnings if w not in self.warnings]
        self.requests += other.requests
        self.committed |= other.committed
        self.unsure |= other.unsure


class Backend(ABC):
    """One site, asked through its git-annex special remote's package."""

    kind: str

    def __init__(self, site: SiteConfig) -> None:
        self.site = site
        self.top = site.dataset
        self.prefix = site.prefix
        #: An access key given for this once: ``access_key``, or ``access_key_pass`` with a name in ``pass``.
        self.access: dict[str, str] = {}

    @staticmethod
    @abstractmethod
    def normalize(url: str) -> str:
        """The address of the site a page's URL is of."""

    @abstractmethod
    def check(self) -> list[str]:
        """Whether the site answers and who it says we are, as lines for people; raises if it doesn't."""

    @abstractmethod
    def url(self, selector: Selector) -> str:
        """The page a selector stands for."""

    @abstractmethod
    def from_url(self, url: str) -> Selector:
        """The selector a page of the site stands for."""

    @abstractmethod
    def count(self, selector: Selector, since: date | None, until: date | None) -> list[tuple[int, str]]:
        """The records a selector names now, ``(number, mark)``, changing nothing here.

        The mark differs when the record does: how a fetch is estimated.
        """

    @abstractmethod
    def taxa(self, progress: Progress = quiet) -> Asked:
        """Bring the site's taxonomy (not its records) into the dataset."""

    @abstractmethod
    def pages(self) -> None:
        """Make the pages (HTML) of the dataset again from its records, and stage them."""

    def _not_ours(self, url: str) -> IndiocdbError:
        return IndiocdbError(f"{url} is not a page of {self.site.name} ({self.site.url}) that names records")


def make(site: SiteConfig) -> Backend:
    if site.backend == "docdb":
        from .docdb import DocDB
        return DocDB(site)
    from .indico import Indico
    return Indico(site)


def normalize(backend: str, url: str) -> str:
    """The address of a site from the URL of any of its pages."""
    if backend == "docdb":
        from .docdb import DocDB
        return DocDB.normalize(url)
    from .indico import Indico
    return Indico.normalize(url)
