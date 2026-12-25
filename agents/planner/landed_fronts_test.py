"""Tests for landed-fronts.py.  Run: python3 -m unittest agents/planner/landed_fronts_test.py"""

import importlib.util
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location("landed_fronts", Path(__file__).with_name("landed-fronts.py"))
landed = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(landed)

ROADMAP = """\
## Active fronts

A line about **§1.9**, which is not a front.

- **§1.1** — `needs-build`. **Fold the widget's `Kind` into one enum (see §1.1).** <!-- claimed: T-101 -->
- **§1.2** — `needs-build`. **Stop the door closing twice (see §1.2).**
- **§1.3** — `data-only`. **Delete the next batch of old records (see §1.3).**
- **§1.4** — `needs-build`. **Drain the readers onto fixtures (see §1.4).**
- **§1.5** — `needs-build`. **Draw the map in one pass (see §1.5).**

## Phase 1

### 1.1 Widgets
Body.
### 1.2 Doors
Reported twice. (#12, #13)
### 1.3 Records
### 1.4 Readers
- **Where**: <!-- owns: readers_allowlist.txt --> the files it lists.
### 1.5 Maps
See color #123456 and docs/x#77. (part of #14)
"""


def log(*prs):
    return "".join(f"Merge pull request #{n} from me/{branch}\x1f{title}\n\nbody §9.9\x1e\n" for n, branch, title in prs)


class LandedFronts(unittest.TestCase):
    def found(self, *prs, completed=()):
        merged = landed.merges(log(*prs))
        hits = {f["section"]: landed.evidence(f, merged, {n: n in completed for n in (12, 13, 14)}) for f in landed.fronts(ROADMAP)}
        return {section: hit[0] for section, hit in hits.items() if hit}

    def test_reads_every_front_and_only_fronts(self):
        self.assertEqual([f["section"] for f in landed.fronts(ROADMAP)], ["1.1", "1.2", "1.3", "1.4", "1.5"])

    def test_nothing_merged_lists_nothing(self):
        self.assertEqual(self.found(), {})

    def test_a_pr_under_the_front_s_title(self):
        self.assertEqual(self.found((5, "task/T-7", "§1.5 — Draw the map in one pass (see §1.5).")), {"1.5": "LANDED"})

    def test_an_operator_merge_under_the_front_s_title(self):
        merged = landed.merges("Merge #5: §1.5 — Draw the map in one pass (see §1.5).\x1f\x1e\n")
        front = landed.fronts(ROADMAP)[4]
        self.assertEqual(landed.evidence(front, merged, {}), ("LANDED", "PR #5 merged under its title"))

    def test_a_pr_from_the_claimed_task(self):
        self.assertEqual(self.found((5, "task/T-101", "Widgets, reworded")), {"1.1": "LANDED"})

    def test_a_follow_up_or_another_front_s_title_is_not_the_front(self):
        self.assertEqual(self.found((5, "task/T-7", "§1.5 follow-up — keep the minimap sharp"),
                                    (6, "task/T-8", "§1.2 — Draw the map in one pass")), {})

    def test_the_planner_s_own_pr_is_not_work_landing(self):
        self.assertEqual(self.found((5, "planner/roadmap", "§1.5 — Draw the map in one pass")), {})

    def test_work_that_names_only_the_issue_is_to_check_once_every_issue_closed(self):
        self.assertEqual(self.found(completed=[12]), {})
        self.assertEqual(self.found(completed=[12, 13]), {"1.2": "CHECK"})
        self.assertEqual(self.found(completed=[14]), {"1.5": "CHECK"})

    def test_a_sliced_front_is_never_called_landed(self):
        self.assertEqual(self.found((5, "task/T-7", "§1.3 — Delete the next batch of old records"),
                                    (6, "task/T-8", "§1.4 — Drain the readers onto fixtures")),
                         {"1.3": "SLICE", "1.4": "SLICE"})


if __name__ == "__main__":
    unittest.main()
