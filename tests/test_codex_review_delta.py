"""Regression checks for the second review."""
import os
import shutil
import stat
import subprocess
import sys
import unittest
from pathlib import Path

from helper import ROOT, Case

sys.path.insert(0, os.path.join(ROOT, "src"))
from notarefactor import changes  # noqa: E402


class Copies(Case):
    def test_ignored_folder_needs_consent(self):
        self.git("init", "-q")
        self.write(".gitignore", "new/\n")
        self.write("old/m.py", "def f(): return 1")
        self.write("new/m.py", "def f(): return 2")
        done = self.tool("old", "new")
        self.assertEqual((done.returncode, done.stderr), (2, ""))
        self.assertIn("m.py: git leaves it out, so it may be private and was not tested. Add --ignored", done.stdout)
        self.assertNotIn("return 2", done.stdout)
        self.assertEqual(self.tool("old", "new", "--ignored").returncode, 1)

    def test_file_modes(self):
        self.git("init", "-q")
        for name, mode in (("run", 0o700), ("data", 0o600)):
            os.chmod(self.write("pkg/" + name, "content"), mode)
        for export in (changes.export_folder, changes.export_working_tree):
            target = Path(self.dir, export.__name__)
            export(os.path.join(self.dir, "pkg"), str(target))
            with self.subTest(export=export.__name__):
                self.assertEqual([stat.S_IMODE((target / n).stat().st_mode) for n in ("run", "data")],
                                 [0o755, 0o644])


class Decorators(Case):
    def test_missing_decorators(self):
        old = """
        import absent_pkg as pkg
        FIRST = SECOND = 1
        @pkg.scale(FIRST)
        def alias(x): return x
        FACTOR = 13
        @pkg.scale(FACTOR)
        def named(x): return x
        @pkg.retry(times=3)
        def kw(x): return x
        @pkg.one
        @pkg.two
        def order(x): return x
        @pkg.tag('LONGa')
        def long_arg(x): return x
        @pkg.same(7)
        def unchanged(x): return x + 1
        @pkg.scale(FACTOR)
        class A:
            def method(self, x): return x
        @pkg.tag('before')
        class B:
            def method(self, x): return x
        """.replace("LONG", "z" * 500)
        new = old.replace("(FIRST)", "(SECOND)").replace("13", "17").replace("times=3", "times=5").replace("za'", "zb'")
        new = new.replace("pkg.one", "pkg.temp").replace("pkg.two", "pkg.one").replace("pkg.temp", "pkg.two")
        new = new.replace("x + 1", "1 + x").replace("before", "after")
        _, found, _ = self.compare(old, new)
        self.assertEqual(found["unchanged"]["verdict"], "same")
        for name, a, b in (("alias", "FIRST", "SECOND"), ("named", "FACTOR", "changed"), ("kw", "times=3", "times=5"),
                           ("order", "decorators", "another order"), ("long_arg", "tag", "tag"), ("A.method", "FACTOR", "changed"),
                           ("B.method", "before", "after")):
            with self.subTest(name=name):
                self.assertIn(name, found)
                self.assertEqual(found[name]["verdict"], "weak")
                why = found[name]["why"]
                self.assertIn(a, why)
                self.assertIn(b, why)
                self.assertLess(len(why), 400)

    def test_a_method_that_changed_itself_is_not_blamed_on_its_class(self):
        old = "import absent_pkg\n\n@absent_pkg.tag(1)\nclass A:\n    def one(self, x):\n        return x + 1\n\n    def two(self, x):\n        return x * 2\n"
        _, found, _ = self.compare(old, old.replace("tag(1)", "tag(2)").replace("x + 1", "x + 2"))
        self.assertEqual({n: (f["verdict"], f["reason"]) for n, f in found.items()},
                         {"A.one": ("different", "changed"), "A.two": ("weak", "decorator or class line")})


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class Action(Case):
    def test_partial_report_and_cleanup(self):
        action = Path(ROOT, "action.yml").read_text()
        step = self.write("step.sh", action.split("      run: |\n", 1)[1])
        runner = Path(self.dir, "runner temp")
        runner.mkdir()
        checkout = Path(self.dir, "checkout")
        checkout.mkdir()
        existing = checkout / "notarefactor.md"
        existing.write_text("keep")
        summary = Path(self.dir, "summary")
        env = dict(os.environ, PATH=self.dir + os.pathsep + os.environ["PATH"], BASE="main", PROJECT_PYTHON="python",
                   MORE="", TOOL="src", RUNNER_TEMP=str(runner), GITHUB_STEP_SUMMARY=str(summary))
        for code in (0, 1, 2, 7):
            with self.subTest(code=code):
                summary.write_text("")
                os.chmod(self.write("python3", "#!/bin/sh\necho partial\nexit %d\n" % code), 0o755)
                done = subprocess.run(["bash", "-eo", "pipefail", step], env=env, cwd=checkout, capture_output=True)
                self.assertEqual(done.returncode, code, done.stderr)
                self.assertIn("partial", summary.read_text())
                self.assertEqual(existing.read_text(), "keep")
                self.assertEqual(list(checkout.iterdir()), [existing])
                self.assertEqual(list(runner.iterdir()), [])
        self.assertNotIn("inputs.fail", action)

    def test_arguments_on_several_lines_and_no_tests_in_the_checkout(self):
        step = self.write("step.sh", Path(ROOT, "action.yml").read_text().split("      run: |\n", 1)[1])
        self.write("tool/notarefactor/__init__.py", "")
        self.write("tool/notarefactor/cli.py",
                   "import sys\ndef main(argv=None):\n    print('report')\n    print(''.join('[%s]' % a for a in argv), file=sys.stderr)\n    return 0\n")
        env = dict(os.environ, BASE="main", PROJECT_PYTHON="python", TOOL=os.path.join(self.dir, "tool"),
                   RUNNER_TEMP=self.dir, GITHUB_STEP_SUMMARY=os.path.join(self.dir, "summary"))
        for more, code, said in (("--strict\n--only  a*b\n", 0, "[--strict][--only][a*b]"),
                                 ('--only "a b"', 0, "[--only][a b]"), ("", 0, "[--markdown]"),
                                 ("--wri x.py", 2, "--write-tests"), ("--strict 'unclosed", 2, "Could not parse args")):
            done = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", step], env=dict(env, MORE=more), cwd=self.dir,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8")
            self.assertEqual(done.returncode, code, done.stdout)
            self.assertIn(said, done.stdout)
