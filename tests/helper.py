import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QUICK = ("--seconds", "3", "--runs", "700")

# Runs a generated test file without needing pytest: prints "name pass" or "name fail".
RUNNER = r'''
import contextlib, io, sys, types
class Raises:
    def __enter__(self): return self
    def __exit__(self, kind, value, trace):
        assert kind is not None, "nothing was raised"
        self.value = value
        return True
pytest = types.ModuleType("pytest")
pytest.raises = lambda *a: Raises()
sys.modules["pytest"] = pytest
sys.path.insert(0, sys.argv[2])
space = {}
exec(compile(open(sys.argv[1], encoding="utf-8").read(), sys.argv[1], "exec"), space)
for name, test in list(space.items()):
    if name.startswith("test_"):
        out = io.StringIO()
        caught = types.SimpleNamespace(readouterr=lambda: types.SimpleNamespace(out=out.getvalue(), err=""))
        try:
            with contextlib.redirect_stdout(out):
                test(*([caught] if test.__code__.co_argcount else []))
            result = "pass"
        except BaseException as e:
            result = "fail %s: %s" % (type(e).__name__, e)
        print(name, result)
'''


class Case(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="nar-test-"))
        self.addCleanup(shutil.rmtree, self.dir, True)

    def write(self, name, text):
        path = os.path.join(self.dir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(textwrap.dedent(text).lstrip("\n"))
        return path

    def tool(self, *args, cwd=None):
        env = dict(os.environ, PYTHONPATH=os.path.join(ROOT, "src"))
        env.pop("VIRTUAL_ENV", None)
        return subprocess.run([sys.executable, "-m", "notarefactor"] + list(args), cwd=cwd or self.dir, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")

    def check(self, *args, cwd=None):
        """Run with --json and return (exit code, {function: entry}, whole document)."""
        done = self.tool("--json", *(QUICK + args), cwd=cwd)
        self.assertNotIn("Traceback", done.stderr)
        self.assertTrue(done.stdout, done.stderr)
        document = json.loads(done.stdout)
        return done.returncode, {f["function"]: f for f in document["functions"]}, document

    def compare(self, old, new, *args):
        self.write("old.py", old), self.write("new.py", new)
        return self.check("old.py", "new.py", *args)

    def git(self, *args):
        done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                               "-c", "init.defaultBranch=main"] + list(args), cwd=self.dir,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8")
        self.assertEqual(done.returncode, 0, done.stdout)
        return done.stdout.strip()

    def run_generated(self, tests, root):
        runner = self.write("runner/run.py", RUNNER)
        done = subprocess.run([sys.executable, runner, tests, root], cwd=os.path.dirname(runner),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
        self.assertEqual(done.returncode, 0, done.stderr)
        return dict(line.split(" ", 1) for line in done.stdout.splitlines())
