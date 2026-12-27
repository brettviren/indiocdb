# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""indiocdb: a personal catalog of DocDB and Indico instances.

See ``indiocdb-design.md`` for the design; section numbers in docstrings refer to it.
"""

#: Also in pyproject.toml; a release is tagged ``v<version>``.
__version__ = "0.2.0"


class IndiocdbError(Exception):
    """A message for the user; the interfaces show it as one line."""


class UsageError(IndiocdbError):
    """The user asked for something that makes no sense (the CLI exits with 2)."""


class Cancelled(Exception):
    """The job was cancelled between two batches."""
