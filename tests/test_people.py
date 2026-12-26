# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Who is who (section 9 and Appendix B)."""

import json

import pytest
from helpers import DECEMBER, fill

from indiocdb import people
from indiocdb.fetch import fetch
from indiocdb.indexer.rows import name_key
from indiocdb.people import Account, cluster
from indiocdb.selector import Selector
from indiocdb.service import Service


def accounts(*rows):
    return {n: Account(site, name_key(name), mail, identified) for n, (site, name, mail, identified)
            in enumerate(rows, 1)}


JANE = [("docdb", "Jane Doe", None, True), ("bnl", "Doe, Jane", "h1", True), ("fnal", "J. Doe", "h1", True)]


@pytest.mark.parametrize("who, decisions, clusters", [
    (JANE, [], [[1, 2, 3]]),
    ([*JANE, ("bnl", "Jane Doe", None, False)], [], [[1, 2, 3, 4]]),
    ([("docdb", "J. Doe", None, True), ("fnal", "J. Doe", "h1", True)], [], [[1], [2]]),
    ([("docdb", "Wei Wang", None, True), ("bnl", "Wei Wang", "w1", True), ("bnl", "Wei Wang", "w2", True)], [],
     [[1], [2], [3]]),
    ([("docdb", "José Núñez", None, True), ("fnal", "Nunez, Jose", "n", True)], [], [[1, 2]]),
    (JANE, [(1, 2, False, "manual")], [[1], [2, 3]]),
    (JANE, [(1, 2, False, "manual"), (1, 3, True, "import")], [[1], [2, 3]]),
])
def test_appendix_b(who, decisions, clusters):
    found = cluster(accounts(*who), decisions)
    if any(d[3] == "import" for d in decisions):
        # joined by the import to one, the e-mail rule may not bring in the other
        together = {frozenset(c) for c in found.clusters}
        assert not any({1, 2} <= c for c in together)
    else:
        assert found.clusters == clusters


def test_unclear_names_are_suggested():
    found = cluster(accounts(("docdb", "Wei Wang", None, True), ("bnl", "Wei Wang", "w1", True),
                             ("bnl", "Wei Wang", "w2", True)), [])
    assert sorted(found.unclear) == [(1, 2), (1, 3), (2, 3)]


def test_an_import_that_contradicts_is_refused():
    found = cluster(accounts(*JANE), [(1, 2, False, "manual"), (1, 2, True, "import")])
    assert found.refused == [(1, 2, "import")] and [1] in found.clusters


def test_name_keys():
    assert name_key("Núñez, José") == name_key("Jose  NUNEZ") == "jose nunez"


@pytest.fixture
def service(work):
    fill(work)
    with Service(work.config) as s:
        yield s


def test_a_separated_account_stays_separate(service, work, indico):
    jane = service.person("Jane Doe")
    assert {a.site for a in jane.accounts} == {"dune", "bnl"}
    account = next(a for a in jane.accounts if a.site == "bnl")
    before = service.decisions()
    service.separate(account.account_id)
    assert len(service.people("Jane Doe")) == 2
    indico.events[10]["title"] = "Weekly meeting, moved"
    fetch(work, work.config.site("bnl"), Selector("category", 7), DECEMBER, force=True)
    assert len(service.people("Jane Doe")) == 2
    service.undo(before)
    # of two equal parts either may give the person its ID; the other stays an alias
    assert service.person("Jane Doe").person_id == service.person(jane.person_id).person_id


def test_a_person_keeps_their_identity_when_merged(service):
    jane, wei = service.person("Jane Doe"), service.person("Wei Wang")
    both = service.join([jane.accounts[0].account_id, wei.accounts[0].account_id])
    assert both.person_id in (jane.person_id, wei.person_id)
    # the other ID still finds them
    assert service.person(jane.person_id).person_id == service.person(wei.person_id).person_id == both.person_id


def test_me_and_rename(service):
    jane = service.person("jane doe")
    service.set_me(jane.person_id)
    service.rename_person(jane.person_id, "J. D.")
    assert service.person("me").name == "J. D."
    assert service.ls("person:me").total == service.ls('person:"Jane Doe"').total > 0


def test_suggestions_make_one_card_a_name(service, work, docdb):
    docdb.add(500, 1, "Light", "2026-12-02", topics=[3], authors=["W. Wang"])
    fetch(work, work.config.site("dune"), Selector("doc", 500))
    card, = [c for c in service.suggestions() if "Wang" in c.name]
    assert len(card.accounts) == 3 and card.evidence
    service.differ([a.account_id for a in card.accounts if a.name == "W. Wang"]
                   + [a.account_id for a in card.accounts if a.name != "W. Wang"])
    assert not [c for c in service.suggestions() if "Wang" in c.name]


def test_an_initial_does_not_chain_two_people(service, work, docdb):
    for n, name in enumerate(("John Smith", "Jane Smith", "J. Smith"), 510):
        docdb.add(n, 1, f"About {n}", "2026-12-02", topics=[3], authors=[name])
    fetch(work, work.config.site("dune"), Selector("topic", 3))
    cards = [sorted(a.name for a in c.accounts) for c in service.suggestions() if "Smith" in c.name]
    assert sorted(cards) == [["J. Smith", "Jane Smith"], ["J. Smith", "John Smith"]]


def test_export_then_import(service, work, tmp_path):
    jane, wei = service.person("Jane Doe"), service.person("Wei Wang")
    service.separate(next(a.account_id for a in jane.accounts if a.site == "bnl"))
    service.join([service.person("José Núñez").accounts[0].account_id, wei.accounts[0].account_id])
    data = json.loads(json.dumps(service.export_people()))
    assert data["format"] == "indiocdb-associations/1" and data["different"]
    clusters = {frozenset(a.ref for a in p.accounts) for p in service.people(everyone=True)}
    # into an empty database, before its accounts are known
    import dataclasses
    config = dataclasses.replace(work.config, data=tmp_path / "other")
    with Service(config) as other:
        plan = other.plan_import(data, "jane.json")
        assert plan.pending == plan.new + plan.pending > 0
        other.import_people(plan)
        assert other.people() == []
        other.submit("index", background=False)
        assert {frozenset(a.ref for a in p.accounts) for p in other.people(everyone=True)} == clusters
        assert other.withdraw_import("jane.json")
        assert {a.site for a in other.person("Jane Doe").accounts} == {"dune", "bnl"}


def test_export_without_email(service):
    service.join([a.account_id for p in ("Jane Doe", "Wei Wang") for a in service.person(p).accounts])
    assert "email:" in json.dumps(service.export_people())
    assert "email:" not in json.dumps(service.export_people(email=False))
    assert people.email_hash(" Jane@Example.org ") == people.email_hash("jane@example.org")
