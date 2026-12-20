#!/usr/bin/env python3
"""Regression tests for the 2.0.0 release-review site and doc findings.

Run from the repository root:
    python3 site/scripts/test_site_release_content.py
"""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SITE_SRC = ROOT / "site" / "src"


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class TestReleaseCandidateLabel(unittest.TestCase):
    def test_no_hardcoded_release_candidate_in_components(self):
        for name in ("Hero.astro", "Limitations.astro", "Header.astro"):
            text = read(SITE_SRC / "components" / name)
            self.assertNotIn("Release candidate", text, name)
            self.assertNotIn("ahead of 2.0.0", text, name)

    def test_label_derived_from_version_prerelease_suffix(self):
        config = read(SITE_SRC / "config" / "site.ts")
        self.assertIn("export const VERSION = readVersion();", config)
        self.assertIn("IS_PRERELEASE", config)
        self.assertIn("VERSION.includes('-')", config)
        for name in ("Hero.astro", "Limitations.astro", "Header.astro"):
            self.assertIn("IS_PRERELEASE", read(SITE_SRC / "components" / name), name)


class TestUnprovenCaveat(unittest.TestCase):
    def test_workswith_carries_unproven_caveat(self):
        text = read(SITE_SRC / "components" / "WorksWith.astro")
        self.assertIn("unproven", text)

    def test_readme_profiles_row_carries_unproven_caveat(self):
        rows = [line for line in read(ROOT / "README.md").splitlines() if "agent profiles" in line]
        self.assertTrue(rows, "README must mention jstack agent profiles")
        self.assertTrue(any("unproven" in row for row in rows), rows)


class TestDeadTodoScaffolding(unittest.TestCase):
    def test_no_todo_branch_or_css(self):
        self.assertNotIn("startsWith('TODO')", read(SITE_SRC / "components" / "Fit.astro"))
        self.assertNotIn("class=\"todo\"", read(SITE_SRC / "components" / "Fit.astro"))
        self.assertNotIn(".todo", read(SITE_SRC / "styles" / "global.css"))


class TestCaptureMediaDocs(unittest.TestCase):
    def test_sips_documented_as_macos_only(self):
        text = read(ROOT / "site" / "README.md")
        self.assertIn("sips", text)
        self.assertIn("macOS", text)


class TestFinalReleaseTestPlan(unittest.TestCase):
    def test_plan_exists_with_required_checks(self):
        plan_path = ROOT / "TESTING-2.0.0.md"
        self.assertTrue(plan_path.is_file(), "TESTING-2.0.0.md is missing")
        plan = read(plan_path)
        for needle in ("run_tests.sh", "TESTING-2.0.0-rc1.md", "TESTING-2.0.0-rc2.md",
                       "TESTING-2.0.0-rc3.md", "PREVIEW=false"):
            self.assertIn(needle, plan)
        self.assertIn("version", plan.lower())
        self.assertIn("cockpit", plan.lower())

    def test_readme_links_final_plan_alongside_rc_plans(self):
        rows = [line for line in read(ROOT / "README.md").splitlines()
                if "TESTING-2.0.0-rc2.md" in line and "TESTING-2.0.0-rc3.md" in line]
        self.assertTrue(rows, "README must link the rc2 and rc3 plans together")
        self.assertTrue(any("TESTING-2.0.0.md" in row for row in rows), rows)


if __name__ == "__main__":
    unittest.main()
