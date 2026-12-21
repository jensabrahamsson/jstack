"""Rename J-stack -> Makeitso (2.1.0): entry scripts, alias and prose checks."""
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
ROOT = os.path.dirname(SKILL)
MAKEITSO = os.path.join(SKILL, "makeitso")
ALIAS = os.path.join(SKILL, "jstack")


def run(script, *args):
    return subprocess.run([sys.executable, script, *args], capture_output=True, text=True)


class EntryScripts(unittest.TestCase):
    def test_makeitso_version(self):
        r = run(MAKEITSO, "--version")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), "makeitso 2.1.0")

    def test_alias_matches_stdout_and_is_silent_without_tty(self):
        for args in (("--version",), ("version", "--json")):
            a, b = run(MAKEITSO, *args), run(ALIAS, *args)
            self.assertEqual(a.stdout, b.stdout, args)
            self.assertEqual(b.stderr, "", args)
            self.assertEqual(a.returncode, b.returncode)

    def test_scripts_are_executable(self):
        self.assertTrue(os.access(MAKEITSO, os.X_OK))
        self.assertTrue(os.access(ALIAS, os.X_OK))


class NoOldNameInProse(unittest.TestCase):
    ALLOWED = ("Renamed from J-stack", "J-stack until", "original name, J-stack",
               "J-stack in 2.1.0", "called <strong>J-stack</strong>")

    def files(self):
        if not os.path.isdir(os.path.join(ROOT, "site", "src")):
            self.skipTest("vendored copy: repo root not present")
        for dirpath, _, names in os.walk(ROOT):
            if any(p in dirpath for p in ("node_modules", ".git", "/dist", ".astro")):
                continue
            for n in names:
                p = os.path.join(dirpath, n)
                rel = os.path.relpath(p, ROOT)
                if (n == "README.md" and dirpath == ROOT) or n == "SKILL.md" \
                        or rel.startswith(os.path.join("site", "src")):
                    yield p

    def test_no_j_stack_in_split_markup(self):
        import re
        if not os.path.isdir(os.path.join(ROOT, "site", "src")):
            self.skipTest("vendored copy: repo root not present")
        bad = []
        for sub in ("src", "scripts"):
            for dirpath, _, names in os.walk(os.path.join(ROOT, "site", sub)):
                for n in names:
                    if not n.endswith((".astro", ".html", ".ts", ".css", ".py")):
                        continue
                    p = os.path.join(dirpath, n)
                    with open(p, encoding="utf-8") as fh:
                        for i, line in enumerate(fh, 1):
                            text = re.sub(r"<[^>]*>", "", line)
                            if "J-stack" in text and not any(a in line for a in self.ALLOWED):
                                bad.append("%s:%d" % (os.path.relpath(p, ROOT), i))
        self.assertEqual(bad, [])

    def test_no_j_stack(self):
        bad = []
        for p in self.files():
            with open(p, encoding="utf-8") as fh:
                for i, line in enumerate(fh, 1):
                    if "J-stack" in line and not any(a in line for a in self.ALLOWED):
                        bad.append("%s:%d" % (os.path.relpath(p, ROOT), i))
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
