# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""The probe of real sites tells numbers only."""

import runpy
from pathlib import Path

PROBE = Path(__file__).parents[1] / "tools" / "probe.py"


def test_probe(cfg, docdb, indico, capsys):
    main = runpy.run_path(str(PROBE))["main"]
    docdb.add(900, 1, "Private title", "2026-12-20")
    assert main(["docdb", docdb.url("public")]) == 0
    assert main(["indico", indico.base, "7"]) == 0
    said = capsys.readouterr().out
    assert "FAILED" not in said, said
    assert "3 events, 1 with times, 1 sessions" in said and "begins as iCal: True" in said
    assert "speakers" in said and "in bulk" not in said
    for private in ("title", "Doe", "meeting", "Workshop", "a" * 32):
        assert private not in said.replace("'title'", "")
    assert main([]) == 2
