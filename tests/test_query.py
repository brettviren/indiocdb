# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""The query language, its compiler and the planner (sections 7.1 and 4.6)."""

from datetime import date

import pytest
from helpers import DECEMBER, fill

from indiocdb import UsageError
from indiocdb.fetch import fetch
from indiocdb.query.dates import parse_range
from indiocdb.query.parse import parse
from indiocdb.query.plan import describe, plan
from indiocdb.records import listing
from indiocdb.selector import Selector

TODAY = date(2026, 12, 26)  # a Saturday


@pytest.mark.parametrize("text, first, last", [
    ("today", "2026-12-26", "2026-12-26"), ("yesterday", "2026-12-25", "2026-12-25"),
    ("this-week", "2026-12-21", "2026-12-27"), ("last-month", "2026-11-01", "2026-11-30"),
    ("2026-02", "2026-02-01", "2026-02-28"), ("2026-12-01..2026-12-31", "2026-12-01", "2026-12-31"),
    ("-7d..+14d", "2026-12-19", "2027-01-09"), ("-30d..", "2026-11-26", None), ("..2026-01-02", None, "2026-01-02"),
])
def test_ranges(text, first, last):
    assert [d and d.isoformat() for d in parse_range(text, TODAY, "monday")] == [first, last]


def test_week_starts_where_the_user_says():
    assert parse_range("this-week", TODAY, "sunday") == (date(2026, 12, 20), date(2026, 12, 26))


def test_mistakes_are_errors(work):
    for text in ("persn:x", "kind:evnt", "when:someday", '"open', "(a", "a)", "or a", "not", "sort:date",
                 "under:dune/topic"):
        with pytest.raises(UsageError):
            listing(work.conn, work.config, text)


def test_an_unknown_term_names_the_nearest():
    with pytest.raises(UsageError, match="person"):
        parse("persn:x")


def ids(work, query):
    found = listing(work.conn, work.config, query)
    assert found.total == len(found.items)
    return {i.uri.split("/", 1)[1] for i in found.items}


def test_queries(work):
    fill(work)
    docs = {"doc/100", "doc/200", "doc/300"}
    talks = {"event/10/contribution/501", "event/10/contribution/502", "event/11/contribution/503",
             "event/11/contribution/503/sub/900"}
    for query, expected in {
        "kind:document": docs,
        "site:dune kind:event": {"event/7", "event/8", "session/55"},
        "backend:indico kind:contribution": talks,
        "under:dune/topic/1": {"doc/100", "doc/200"},
        "under:bnl/category/70 kind:event": {"event/10"},
        'category:"Physics" kind:event': {"event/10", "event/11"},
        'topic:"far detector" title:noise': {"doc/100"},
        "in:detector kind:event,document": {"doc/100", "doc/200", "event/10", "event/11"},
        'person:"Jane Doe" kind:document': {"doc/100", "doc/200"},
        'speaker:"Jane Doe"': {"event/10/contribution/501", "event/11/contribution/503"},
        "author:doe": {"doc/100", "doc/200"},
        "person:nunez": {"doc/300"},
        "chair:carol": {"event/10", "event/11"},
        "when:2026-12-21 kind:event": {"event/11"},
        "when:2026-10-02 site:dune": {"event/7"},
        "modified:2026-08": {"doc/200"},
        "created:2026-09": {"doc/100"},
        "type:csv": {"doc/100"},
        "has:file kind:event": {"event/10"},
        "has:minutes": {"event/10"},
        "is:public kind:document": {"doc/200"},
        '"coherent noise"': {"event/10/contribution/501"},
        "pumps": {"event/10"},
        "satur* or purity": {"event/10/contribution/502"},
        "kind:document not under:dune/topic/1": {"doc/300"},
        "(title:model or title:overview) kind:document": {"doc/200", "doc/300"},
        "kind:session": {"event/11/session/30/31"},
        "when:2026-12-25": {"session/55"},
        "account:bnl/email:" + "a" * 32 + " kind:session": {"event/11/session/30/31"},
        "%": set(ids(work, "")),
        "' or zebra": set(),
        "'; DROP TABLE record; --": set(),
    }.items():
        assert ids(work, query) == expected, query


def test_gone_is_hidden_unless_asked_for(work, indico):
    fill(work)
    del indico.events[10]
    fetch(work, work.config.site("bnl"), Selector("category", 7), DECEMBER)
    assert ids(work, "backend:indico kind:event") == {"event/11"}
    assert ids(work, "is:gone kind:event") == {"event/10"}


def steps(work, query):
    return sorted(map(str, plan(work.conn, work.config, query).steps))


def test_plans(work):
    fill(work)
    p = steps(work, 'person:"Jane Doe" kind:document when:2026-12')
    assert len(p) == 1 and p[0].startswith("dune author:")
    assert steps(work, "under:bnl/category/7 when:2026-12") == []  # it is here
    assert steps(work, "under:bnl/category/70 when:2026-12") == []  # and so what is below it
    assert steps(work, "under:bnl/category/70 when:2027-01") != []
    assert steps(work, "site:dune kind:event when:2026-10") == []  # the calendar is here
    found = plan(work.conn, work.config, "site:bnl when:2027-01")
    assert found.steps == [] and any("categor" in n for n in found.notes)  # never the whole site
    assert "asked" in " ".join(describe(work.conn, work.config, "in:detector kind:event when:2026-12").lines)
