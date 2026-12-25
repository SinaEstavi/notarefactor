"""Findings of an independent review: the command line, the copies, the written tests and the action."""
import os
import re
import shutil
import subprocess
import sys
import unittest

from helper import ROOT, Case

sys.path.insert(0, os.path.join(ROOT, "src"))
from notarefactor import engine  # noqa: E402

READS = '''
import os


def setting(n):
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), %r)
    return (open(path).read() if os.path.exists(path) else "no file") + str(n%s)
'''
SECRET = "hunter2-do-not-print"


class Copies(Case):
    """A file that may hold a secret is never next to the tested code."""

    def folders(self, name, old="old", new="new"):
        for folder, change in ((old, ""), (new, " + 1")):
            self.write(folder + "/m.py", READS % (name, change))
            self.write(folder + "/" + name, SECRET)

    def report(self, *args):
        done = self.tool("--json", "--seconds", "3", "--runs", "200", *args)
        self.assertIn('"function": "setting"', done.stdout, done.stderr)
        return done.stdout

    def test_two_folders_outside_git(self):
        for name in (".env", ".env.local", "server.pem", "tls.key", "id_ed25519", ".aws/credentials"):
            self.folders(name)
            out = self.report("old", "new")
            self.assertNotIn(SECRET, out, name)
            self.assertIn("no file", out, name)

    def test_two_folders_inside_a_repository(self):
        self.git("init", "-q", "-b", "main"), self.write(".gitignore", "local.ini\n")
        self.folders("local.ini")
        self.assertNotIn(SECRET, self.report("old", "new"))

    def test_folders_that_git_ignores_are_still_compared(self):
        self.git("init", "-q", "-b", "main"), self.write(".gitignore", "venvs/\n")
        self.folders("plain.txt", "venvs/old", "venvs/new")
        self.assertIn(SECRET, self.report("venvs/old", "venvs/new"))  # package data is needed, secrets go by name
        self.folders(".env", "venvs/old", "venvs/new")
        self.assertNotIn(SECRET, self.report("venvs/old", "venvs/new"))

    def test_all_works_on_a_copy(self):
        self.git("init", "-q", "-b", "main"), self.write(".gitignore", ".env\n")
        self.write("m.py", READS.replace("return (", "print(path)\n    return (") % (".env", "")), self.write(".env", SECRET)
        self.git("add", "-A"), self.git("commit", "-qm", "one")
        other = os.path.join(self.dir, "other-python")
        with open(other, "w") as f:  # differs in one variable, so that something is printed
            f.write("#!/bin/sh\nPYTHONOPTIMIZE=1 exec '%s' \"$@\"\n" % sys.executable)
        os.chmod(other, 0o755)
        self.write("m.py", READS % (".env", " + (1 if __debug__ else 2)"))
        out = self.report("--all", "m.py", "--new-python", other)
        self.assertIn('"verdict": "different"', out)
        self.assertNotIn(SECRET, out)

    def test_all_says_when_git_ignores_the_file(self):
        self.git("init", "-q", "-b", "main"), self.write(".gitignore", "made.py\n"), self.write("made.py", "def f(x):\n    return x\n")
        done = self.tool("--all", "made.py")
        self.assertEqual(done.returncode, 2)
        self.assertIn("git ignores it", done.stderr)

    def test_a_new_env_file_nobody_ignored_yet(self):
        self.git("init", "-q", "-b", "main"), self.write("m.py", READS % (".env", ""))
        self.git("add", "-A"), self.git("commit", "-qm", "one")
        self.write("m.py", READS % (".env", " + 1")), self.write(".env", SECRET)
        self.assertNotIn(SECRET, self.report())


    def test_a_new_python_file_in_a_hidden_folder_is_no_problem(self):
        self.git("init", "-q", "-b", "main"), self.write("m.py", "x = 1\n")
        self.git("add", "-A"), self.git("commit", "-qm", "one")
        self.write(".tools/made.py", "def f(x):\n    return x\n")
        done = self.tool()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn("cannot be parsed", done.stdout)


class WriteTests(Case):
    def setUp(self):
        super().setUp()
        self.write("old.py", "def f(x):\n    return x > 3\n"), self.write("new.py", "def f(x):\n    return x >= 3\n")

    def content(self, name="test_kept.py"):
        with open(os.path.join(self.dir, name)) as f:
            return f.read()

    def test_an_existing_file_is_kept(self):
        self.write("test_kept.py", "mine = 1\n")
        done = self.tool("old.py", "new.py", "--write-tests", "test_kept.py")
        self.assertEqual((done.returncode, done.stdout, self.content()), (2, "", "mine = 1\n"))  # refused before the run
        self.assertIn("--overwrite", done.stderr)
        done = self.tool("old.py", "new.py", "--write-tests", "test_kept.py", "--overwrite")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("def test_new_f():", self.content())

    def test_nothing_to_write(self):
        self.write("new.py", "def f(x):\n    return 3 < x\n")
        done = self.tool("old.py", "new.py", "--write-tests", "test_kept.py")
        self.assertFalse(os.path.exists(os.path.join(self.dir, "test_kept.py")), done.stdout)
        self.assertIn("no test to save", done.stderr)
        self.write("test_kept.py", "mine = 1\n")
        self.tool("old.py", "new.py", "--write-tests", "test_kept.py", "--overwrite")
        self.assertEqual(self.content(), "mine = 1\n")

    def test_a_missing_folder_is_said_at_once(self):
        done = self.tool("old.py", "new.py", "--write-tests", "nowhere/test_kept.py")
        self.assertEqual((done.returncode, done.stdout), (2, ""))
        self.assertNotIn("Traceback", done.stderr)

    def test_the_same_name_in_two_modules(self):
        for side, value in (("a", 1), ("b", 2)):
            for module in ("one", "two"):
                self.write("%s/%s.py" % (side, module), "def config():\n    return %r\n" % (module * value))
        done = self.tool("a", "b", "--write-tests", "test_kept.py")
        names = re.findall(r"^def (test_\w+)", self.content(), re.M)
        self.assertEqual(sorted(names), ["test_one_config", "test_two_config"], done.stdout)


class CommandLine(Case):
    def test_relative_interpreters(self):
        self.write("old.py", "def f(x):\n    return x > 3\n"), self.write("new.py", "def f(x):\n    return x >= 3\n")
        self.write("env/bin/python", "#!/bin/sh\nexec '%s' \"$@\"\n" % sys.executable)
        os.chmod(os.path.join(self.dir, "env", "bin", "python"), 0o755)
        for args in (["--python", "env/bin/python"], ["--old-python", "env/bin/python", "--new-python", "./env/bin/python"]):
            done = self.tool("old.py", "new.py", *args)
            self.assertEqual(done.returncode, 1, done.stderr)
            self.assertIn("NOT A REFACTOR", done.stdout)
        done = self.tool("old.py", "new.py", "--python", "env/bin/missing")
        self.assertEqual(done.returncode, 2)
        self.assertNotIn("Traceback", done.stderr)

    def test_a_budget_of_nothing_is_refused(self):
        self.write("old.py", "def f(x):\n    return x > 3\n"), self.write("new.py", "def f(x):\n    return x >= 3\n")
        for args in (("--runs", "0"), ("--runs", "-1"), ("--seconds", "0"), ("--seconds", "nan")):
            done = self.tool("old.py", "new.py", "--strict", *args)
            self.assertEqual((done.returncode, done.stdout), (2, ""), args)
            self.assertIn("must be 1 or more", done.stderr)

    def test_the_index_of_the_repository_is_not_rewritten(self):
        self.git("init", "-q", "-b", "main"), self.write("m.py", "def f(x):\n    return x > 3\n")
        self.write("n.py", "x = 1\n"), self.git("add", "-A"), self.git("commit", "-qm", "one")
        self.write("m.py", "def f(x):\n    return x >= 3\n")
        index = os.path.join(self.dir, ".git", "index")
        for args in ((), ("HEAD",)):
            os.utime(os.path.join(self.dir, "n.py"), (1, 1))  # same content, other time: git wants to note that
            with open(index, "rb") as f:
                before = f.read()
            self.assertEqual(self.tool("--runs", "50", *args).returncode, 1)
            with open(index, "rb") as f:
                self.assertEqual(f.read(), before, args)


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class Action(Case):
    """The shell script in action.yml, with a stand-in for the command."""

    def step(self, code, report, fail):
        with open(os.path.join(ROOT, "action.yml"), encoding="utf-8") as f:
            script = f.read().split("      run: |\n", 1)[1]
        self.write("bin/python3", "#!/bin/sh\nprintf '%s'\necho 'the reason' >&2\nexit %d\n" % (report, code))
        os.chmod(os.path.join(self.dir, "bin", "python3"), 0o755)
        self.write("summary.md", "")
        env = dict(os.environ, PATH=os.path.join(self.dir, "bin") + os.pathsep + os.environ["PATH"], BASE="main",
                   PROJECT_PYTHON="python3", MORE="", FAIL=fail, PYTHONPATH_TOOL="src",
                   GITHUB_STEP_SUMMARY=os.path.join(self.dir, "summary.md"))
        done = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", self.write("step.sh", script)], cwd=self.dir,
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8")
        with open(os.path.join(self.dir, "summary.md")) as f:
            return done.returncode != 0, done.stdout, f.read()

    def test_a_gate_lets_no_failure_through(self):
        for code in (1, 2, 3, 127):
            self.assertTrue(self.step(code, "### report", "true")[0], code)
        self.assertFalse(self.step(0, "### report", "true")[0])

    def test_answers_do_not_fail_a_job_without_a_gate(self):
        for code in (0, 1, 2):
            failed, _, summary = self.step(code, "### report", "false")
            self.assertEqual((failed, summary), (False, "### report"), code)

    def test_a_broken_run_always_fails_and_says_why(self):
        for fail in ("true", "false"):
            for code in (0, 1, 2, 127):
                failed, log, summary = self.step(code, "", fail)
                self.assertTrue(failed, (code, fail))
                self.assertIn("the reason", log), self.assertIn("the reason", summary)


class SystemSandbox(Case):
    @unittest.skipUnless(engine.sandbox_name(), "no system sandbox can be used here; the checks inside Python are tested alone")
    def test_it_is_named_in_the_report(self):
        _, _, document = self.compare("def f(x):\n    return x > 3\n", "def f(x):\n    return x >= 3\n")
        self.assertEqual(document["sandbox"], engine.sandbox_name())
