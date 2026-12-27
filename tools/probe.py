# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Ask real sites the questions of the design's section 16, read-only.

    uv run python tools/probe.py docdb https://docs.example.org/cgi-bin/sso
    uv run python tools/probe.py indico https://indico.example.org CATEGORY

Signs in as git-annex-remote-docdb and git-annex-remote-indico are set up to.  Writes nothing, and prints
only counts, times and hours of day: no title, name or address from the sites.
"""

import statistics
import sys
import time
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

from indiocdb import IndiocdbError
from indiocdb.backends import base
from indiocdb.backends.docdb import calendar_events
from indiocdb.config import SiteConfig, local_zone_name
from indiocdb.selector import Selector


def site(kind: str, url: str) -> SiteConfig:
    return SiteConfig(name="probe", backend=kind, url=base.normalize(kind, url), canonical="probe",
                      dataset=Path("/nonexistent"), timezone=local_zone_name(), label="probe")


def timed(what: str, do):
    start = time.monotonic()
    try:
        out = do()
    except Exception as exc:  # noqa: BLE001 - one question that fails must not stop the others
        print(f"{what}: FAILED: {type(exc).__name__}: {str(exc).splitlines()[0][:200] if str(exc) else ''}")
        return None
    print(f"{what}: {time.monotonic() - start:.1f} s")
    return out


def docdb(url: str) -> None:
    backend = base.make(site("docdb", url))
    client = timed("sign in", backend._client)
    if client is None:
        return
    got = timed("1. the calendar as iCal", lambda: client.request(client.url("ListEventsBy", allevents=1,
                                                                             format="ical"))[0].body)
    if got is not None:
        print("   begins as iCal:", got.lstrip()[:15] == b"BEGIN:VCALENDAR", f"({len(got)} bytes)")
        unread: list[str] = []
        events = timed("   reading it", lambda: calendar_events(got, unread))
        for w in unread:
            print("   ", w)
        if events:
            timed_ones = [e for e in events if not e["all_day"]]
            hours = Counter(str(e["start"]).partition("T")[2][:2] for e in timed_ones)
            print(f"   {len(events)} events, {len(timed_ones)} with times, "
                  f"{sum(e['kind'] == 'session' for e in events)} sessions without their event")
            print("   hours they start at (local if most are 08 to 17):", dict(sorted(hours.items())))
            print("   time zones or Z in the file:", b"TZID" in got, b"Z\r\n" in got)
    last = date.today()
    found = timed("4. a month of changes",
                  lambda: backend.count(Selector("changed"), last - timedelta(days=30), last))
    if found is not None:
        print(f"   {len(found)} documents")


def indico(url: str, category: int) -> None:
    backend = base.make(site("indico", url))
    client = timed("sign in", backend._client)
    if client is None:
        return
    first, last = date.today() - timedelta(days=30), date.today()
    events = timed(f"2. listing a month of category {category}",
                   lambda: list(client.events(category, first, last, "events")))
    if events is not None:
        print(f"   {len(events)} events, {client.requests} requests so far")
    full = timed("3. the same with contributions",
                 lambda: list(client.events(category, first, last, "contributions")))
    if full is not None and len(full) != len(events or ()):
        print(f"   {len(full)} events, though the listing had {len(events or ())}: events cannot be had in bulk here")
    if full:
        people = [p for e in full for c in e.get("contributions", ()) for p in c.get("speakers", ())]
        hashed = sum(bool(p.get("emailHash")) for p in people)
        keys = Counter(k for p in people for k in p)
        print(f"   {len(people)} speakers, {hashed} with an emailHash"
              + (f" ({100 * hashed // len(people)}%)" if people else ""))
        print("   fields of a speaker:", sorted(keys))
        fields = {k for e in full for c in e.get("contributions", ()) for k in c}
        print("   fields of a contribution:", sorted(fields))
        print("   contributions an event, in the middle:",
              statistics.median(len(e.get("contributions", ())) for e in full))


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "docdb":
        docdb(argv[1])
    elif len(argv) == 3 and argv[0] == "indico" and argv[2].isdigit():
        indico(argv[1], int(argv[2]))
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except IndiocdbError as exc:
        sys.exit(f"probe: {exc}")
