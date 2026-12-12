"""The labelled migration-risk findings are complete and the check reads them (#239).

The run itself needs six checkouts: ``python scripts/check_migration_risk.py``.
"""

from __future__ import annotations

import importlib.util
import json
import unittest
from collections import Counter
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
_spec = importlib.util.spec_from_file_location("check_risk", SCRIPTS / "check_migration_risk.py")
assert _spec is not None and _spec.loader is not None
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)


class MigrationRiskCorpusTest(unittest.TestCase):
    def test_labels_add_up_to_the_published_numbers(self) -> None:
        projects = json.loads((check.CORPUS / "projects.json").read_text(encoding="utf-8"))
        rows = [row for name in projects for row in check.labels(name).values()]
        self.assertEqual(Counter(r["verdict"] for r in rows), {"false": 405, "real": 2})
        self.assertEqual(
            Counter(r["cause"] for r in rows if r["cause"]),
            {
                "squashed": 208,
                "blank-text": 83,
                "no-column": 37,
                "created-in-same-migration": 25,
                "squash-leaves": 17,
                "fills-itself": 16,
                "nulls-do-not-collide": 12,
                "name-comes-back": 5,
                "data-migration-first": 2,
            },
        )
        self.assertEqual({r["now"] for r in rows if r["verdict"] == "real"}, {"critical"})
        self.assertNotIn("critical", {r["now"] for r in rows if r["verdict"] == "false"})

    def test_every_kind_of_difference_is_reported(self) -> None:
        expected = check.labels("posthog")
        found = {key: row["now"] for key, row in expected.items() if row["now"] != "-"}
        self.assertEqual(check.compare(expected, found), [])
        real = next(iter(found))
        false = next(key for key in expected if key not in found)
        new = ("app/migrations/0002_new.py", 1, "some_rule", "")
        lines = check.compare(expected, {false: "critical", new: "critical"})
        self.assertEqual(len(lines), 4)  # both real ones lost, a false one back, a new one
        self.assertTrue(any(real[0] in line and "critical -> -" in line for line in lines))
        self.assertTrue(any("not labelled" in line for line in lines))


if __name__ == "__main__":
    unittest.main()
