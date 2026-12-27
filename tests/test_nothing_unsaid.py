"""Whatever changed is either tested or named. Found by the third review: silence is the worst answer."""
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import unittest

from helper import QUICK, ROOT, Case

HEAD = "import functools\nimport absent\nfrom absent import guard, limits, login_required, registry, stop_after_attempt, stop_after_delay\n\n"


class WhatStandsAbove(Case):
    """A decorator can set up something elsewhere: a limit, a route, a registration. No call shows that."""

    def test_changed_decorators_are_never_no_difference(self):
        old = HEAD + '''
MINUTE = 60
PERIOD = 5 * MINUTE
STOP = stop_after_attempt(3) | stop_after_delay(10)

class Args:
    x: int = 1

def logged(fn):
    def inner(*args):
        return fn(*args)
    return inner

@logged
@limits(calls=10, period=60)
def under_a_plain_wrapper(x): return x + 1

@logged
@login_required
def unprotected(x): return x + 1

@absent.retry(stop=STOP)
def by_name(x): return x + 1

@absent.cached(PERIOD)
def by_two_names(x): return x + 1

@registry["a"]
def by_key(x): return x + 1

@absent.validate(model=Args)
def by_class(x): return x + 1

@absent.cached(key=lambda x: x)
def lambda_unchanged(x): return x + 1

@absent.guard(absent.Policy(3))
def object_unchanged(x): return x + 1

@functools.lru_cache(maxsize=10)
def harmless(x): return x + 1
'''
        new = old
        for a, b in (("calls=10", "calls=1"), ("@login_required\n", ""), ("delay(10)", "delay(30)"), ("MINUTE = 60", "MINUTE = 50"),
                     ('["a"]', '["b"]'), ("x: int = 1", "x: int = 2"), ("maxsize=10", "maxsize=None")):
            self.assertEqual(new.count(a), 1, a)
            new = new.replace(a, b)
        new = new.replace("lambda_unchanged(x): return x + 1", "lambda_unchanged(x): return 1 + x") \
            .replace("object_unchanged(x): return x + 1", "object_unchanged(x): return 1 + x")
        code, found, _ = self.compare(old, new, "--strict")
        self.assertEqual(code, 1)
        said = {"under_a_plain_wrapper": "calls=10", "unprotected": "login_required is gone", "by_name": "STOP changed",
                "by_two_names": "MINUTE changed", "by_key": "registry['b']", "by_class": "Args changed"}
        self.assertEqual({n: found[n]["verdict"] for n in found}, dict(
            {n: "weak" for n in said}, lambda_unchanged="same", object_unchanged="same", harmless="same"))
        for name, text in said.items():
            self.assertIn(text, found[name]["why"])

    def test_routes_and_base_classes(self):
        old = '''
import collections

class App:
    def __init__(self):
        self.routes = {}

    def route(self, path):
        def keep(fn):
            self.routes[path] = fn
            return fn
        return keep

app = App()

@app.route("/items")
def items(n: int): return n + 1

class Shy(KeyError):
    def text(self, n: int): return n + 1

class Animal:
    def legs(self, n: int): return n * 4

class Dog:
    def __init__(self): self.name = "rex"
    def bark(self, n: int): return "wuff" * n
'''
        for a, b, name, verdict, said in (
                ('"/items"', '"/things"', "items", "weak", "'/things'"),
                ("Shy(KeyError)", "Shy(ValueError)", "Shy.text", "weak", "base class KeyError became base class ValueError"),
                ("class Dog:", "class Dog(Animal):", "Dog.bark", "same", ""),       # it is written here for all to see
                ("class Dog:", "class Dog(object):", "Dog.bark", None, "")):
            with self.subTest(change=b):
                code, found, _ = self.compare(old, old.replace(a, b))
                self.assertEqual(found.get(name, {}).get("verdict"), verdict, found)
                self.assertEqual(code, 2 if verdict == "weak" else 0)
                self.assertIn(said, found[name]["why"] if verdict else "")


class WhatIsNotTested(Case):
    def test_definitions_outside_the_usual_places(self):
        old = '''
import functools

class Box:
    def __init__(self): self._n = 0

    @property
    def n(self): return self._n

    @n.setter
    def n(self, value): self._n = value

try:
    from fast import total
except ImportError:
    def total(items):
        result = 0
        for i in items: result += i
        return result

if len("") > 1:
    def pick(x): return x
else:
    def pick(x): return x + 1

@functools.singledispatch
def show(x): return "?"

@show.register
def _(x: int): return "int"

@show.register
def _(x: str): return "str"

double = lambda x: x * 2
LIMIT = 10
HINTED = 3

class Settings:
    size = 5
    hinted = 6

for name in ("a", "b"):
    print(name)

print("ready")
'''
        for a, b, said, verdicts in (
                ("self._n = value", "self._n = value + 1", "Box.n (line 10) changed and was not tested", {}),
                ("result += i", "result += i + 1", "total (line 15) changed and was not tested", {}),
                ("return x + 1", "return x + 2", "pick (line 23) changed and was not tested", {"pick": "untested"}),
                ('return "int"', 'return "INT"', "_ (line 29) changed and was not tested", {"show": "different"}),
                ("x * 2", "x * 3", "double changed and was not tested", {}),
                ("print(name)", "print(name * 2)", "code outside of functions changed and was not tested", {}),
                ('"ready"', '"steady"', "code outside of functions changed and was not tested", {}),
                ("LIMIT = 10", "LIMIT = 11", "LIMIT was 10 and is 11", {}),
                ("size = 5", "size = 7", "Settings.size was 5 and is 7", {})):
            with self.subTest(change=b):
                self.assertEqual(old.count(a), 1)
                code, found, document = self.compare(old, old.replace(a, b))
                differs = " was " in said and "not tested" not in said or "different" in verdicts.values()
                self.assertEqual({n: f["verdict"] for n, f in found.items()}, verdicts)
                self.assertEqual((code, document["behavior_changed"]), (1, True) if differs else (2, None))
                self.assertEqual(document["other_changes"], ["new.py: " + said])
                self.assertEqual(self.compare(old, old.replace(a, b), "--strict")[0], 1)
        for a, b in (("HINTED = 3", "HINTED: int = 3"), ("hinted = 6", "hinted: int = 6"), ("result += i", "result += i  # sum"),
                     ("self._n = value", "self._n = value\n\n\n    # done")):
            code, found, document = self.compare(old, old.replace(a, b))
            self.assertEqual((code, found, document["other_changes"], document["behavior_changed"]), (0, {}, [], False), b)

    def test_the_definition_that_runs_is_the_one_that_counts(self):
        old = "if len('') > 1:\n    def pick(x): return x\nelse:\n    def pick(x): return x + 1\n"
        code, found, _ = self.compare(old, old.replace("return x\n", "return x * 2\n"))
        self.assertEqual((code, found["pick"]["verdict"]), (2, "untested"))
        self.assertIn("line 4", found["pick"]["why"])

    def test_tested_and_untested_together(self):
        old = "def f(x: int): return x + 1\n\ndouble = lambda x: x * 2\n"
        code, found, document = self.compare(old, old.replace("x + 1", "1 + x").replace("* 2", "* 3"))
        self.assertEqual((code, found["f"]["verdict"], document["behavior_changed"]), (0, "same", None))
        self.assertIn("more changed", document["summary"])
        self.assertEqual(document["other_changes"], ["new.py: double changed and was not tested"])
        cosmetic = "import absent\n\n\ndef f(x):\n    '''a'''\n    return x\n\n\ndef g(x):\n    return absent.go(x)\n"
        code, found, _ = self.compare(cosmetic, cosmetic.replace("'a'", "'b'").replace("go(x)", "go(x + 1)"))
        self.assertEqual({n: f["verdict"] for n, f in found.items()}, {"f": "identical", "g": "untested"})
        self.assertEqual(code, 2)


class Files(Case):
    def setUp(self):
        super().setUp()
        self.git("init", "-q")

    def commit(self, **files):
        for name, text in files.items():
            self.write(name.replace("__", "/") + ".py", text)
        self.git("add", "-A"), self.git("commit", "-qm", "x")

    def test_no_file_is_skipped_for_its_name(self):
        text = "def f(x: int):\n    return x + 1\n"
        names = ("app/tasks.py", "docs/build.py", "examples/a.py", "testing/b.py", "noxfile.py", "migrations/c.py")
        for name in names:
            self.write(name, text)
        self.write("tests/test_a.py", text), self.write("app/__main__.py", text)
        self.git("add", "-A"), self.git("commit", "-qm", "x")
        for name in names + ("tests/test_a.py", "app/__main__.py"):
            self.write(name, text.replace("+ 1", "+ 2"))
        done = self.tool("--json", *QUICK)
        document = json.loads(done.stdout)
        self.assertEqual({f["file"]: f["verdict"] for f in document["functions"]}, {n: "different" for n in names})
        self.assertIn("tests/test_a.py: test code, not compared", document["other_changes"])
        self.assertTrue(any("app/__main__.py runs as soon as" in n and "f (line 1)" in n for n in document["other_changes"]))
        for only in ("tests/test_a.py", "app/__main__.py"):  # who names a file wants it
            code, found, document = self.check("--only", only)
            self.assertEqual((code, [f["file"] for f in document["functions"]]), (1, [only]))
        code, found, _ = self.check("--all", "app/tasks.py")
        self.assertEqual((code, found["f"]["verdict"]), (0, "same"))

    def test_only_test_code_is_no_reason_to_worry(self):
        self.commit(tests__test_a="def test_a(): assert 1\n")
        self.write("tests/test_a.py", "def test_a(): assert 2\n")
        code, found, document = self.check("--strict")
        self.assertEqual((code, found, document["behavior_changed"]), (0, {}, False))

    def test_folders_name_what_git_leaves_out(self):
        self.write(".gitignore", "build/\n")
        for side, n in (("old", 1), ("new", 2)):
            self.write(side + "/m.py", "def f(x: int):\n    return x + %d\n" % n)
            self.write(side + "/build/gen.py", "def g(x: int):\n    return x + %d\n" % n)
            self.write(side + "/build/same.py", "def h(x: int):\n    return x\n")
        code, found, document = self.check("old", "new")
        self.assertEqual((code, list(found)), (1, ["f"]))
        self.assertTrue(document["other_changes"][0].startswith("build/gen.py: git leaves it out"), document["other_changes"])
        self.write("new/m.py", "def f(x: int):\n    return 1 + x\n")
        self.assertEqual(self.check("old", "new")[0], 2)
        code, found, document = self.check("old", "new", "--ignored")
        self.assertEqual((code, found["g"]["verdict"], document["other_changes"]), (1, "different", []))

    def test_a_repository_inside_a_folder_is_named(self):
        for side, n in (("old", 1), ("new", 2)):
            self.write(side + "/inner/m.py", "def f(x: int):\n    return x + %d\n" % n)
            subprocess.run(["git", "init", "-q", os.path.join(self.dir, side, "inner")], check=True)
        code, found, document = self.check("old", "new")
        self.assertEqual((code, found), (2, {}))
        self.assertIn("inner/m.py", document["other_changes"][0])

    def test_a_large_file_that_git_only_points_to(self):
        content = "1\n2\n3\n" * 500
        note = "version https://git-lfs.github.com/spec/v1\noid sha256:%s\nsize %d\n" % (
            hashlib.sha256(content.encode()).hexdigest(), len(content))
        code = "import os\n\n\ndef total():\n    with open(os.path.join(os.path.dirname(__file__), 'data.txt')) as f:\n        return %s\n"
        self.write("data.txt", note)
        self.commit(m=code % "sum(map(int, f))" )
        self.write("data.txt", content), self.write("m.py", code % "sum(int(line) for line in f)")
        exit_code, found, _ = self.check()
        self.assertEqual((exit_code, found["total"]["verdict"]), (0, "same"), found)

    def test_file_modes_do_not_depend_on_the_umask(self):
        code = "import os\n\n\ndef mode():\n    %sreturn os.stat(__file__).st_mode & 0o777\n"
        self.commit(m=code % "")
        self.write("m.py", code % "pass; ")
        for mask in (0o002, 0o077):
            before = os.umask(mask)
            try:
                exit_code, found, _ = self.check()
            finally:
                os.umask(before)
            self.assertEqual((exit_code, found["mode"]["verdict"]), (0, "same"), found)
        self.assertTrue(os.stat(os.path.join(self.dir, "m.py")).st_mode & stat.S_IRUSR)


class SideEffects(Case):
    def test_a_path_in_the_project_is_the_same_path_in_both_versions(self):
        old = "import os\nHERE = os.path.dirname(os.path.abspath(__file__))\n\n" + "".join(
            "def %s(text: str):\n    %s\n    return len(text)\n\n" % item for item in (
                ("note", "open(os.path.join(HERE, 'log.txt'), 'a').write(text)"),
                ("beside", "open(os.path.join(HERE, '..', 'log.txt'), 'a').write(text)"),
                ("folder", "os.makedirs(os.path.join(HERE, 'out'))"),
                ("swallowed", "try: os.remove(os.path.join(HERE, 'gone'))\n    except OSError as e: print(e)")))
        code, found, _ = self.compare(old, old.replace("return len(text)", "return text.__len__()"))
        self.assertNotIn("different", {f["verdict"] for f in found.values()}, found)
        self.assertNotEqual(code, 1)
        code, found, _ = self.compare(old, old.replace("'log.txt'", "'other.txt'"))
        self.assertEqual((found["note"]["verdict"], found["beside"]["verdict"]), ("different", "different"))

    @unittest.skipUnless(hasattr(os, "chflags"), "needs os.chflags")
    def test_flags_of_a_file_outside_stay(self):
        victim = self.write("victim", "x")
        old = "import os\n\n\ndef f(n: int):\n    return n\n"
        code, found, _ = self.compare(old, old.replace("    return n", "    os.chflags(%r, %d)\n    return n" % (victim, stat.UF_NODUMP)),
                                      "--no-sandbox")
        self.assertEqual((code, found["f"]["verdict"]), (1, "different"))
        self.assertEqual(os.stat(victim).st_flags & stat.UF_NODUMP, 0)


class Command(Case):
    def test_messages_instead_of_tracebacks(self):
        self.git("init", "-q")
        done = self.tool()
        self.assertEqual(done.returncode, 2)
        self.write("m.py", "def f(): return 'é'\n"), self.git("add", "-A"), self.git("commit", "-qm", "x")
        done = self.tool()
        self.assertEqual((done.returncode, len(done.stderr.splitlines())), (2, 1), done.stderr)
        self.assertIn("nothing to compare", done.stderr)
        self.write("m.py", "def f(): return 'è'\n")
        env = dict(os.environ, PYTHONPATH=os.path.join(ROOT, "src"), PYTHONIOENCODING="ascii")
        done = subprocess.run([sys.executable, "-m", "notarefactor"], cwd=self.dir, env=env, capture_output=True)
        allowed = (
            b"",
            b"notarefactor: no system sandbox in use; side effects are only blocked inside Python.\n",
        )
        self.assertEqual(done.returncode, 1)
        self.assertIn(done.stderr, allowed)
        self.assertIn(b"\\xe8", done.stdout)
        empty = os.path.join(self.dir, "empty")
        os.mkdir(empty)
        done = subprocess.run([sys.executable, "-m", "notarefactor"], cwd=self.dir, env=dict(env, PATH=empty), capture_output=True)
        self.assertEqual((done.returncode, done.stderr), (2, b"notarefactor: git is not installed\n"))

    def test_a_mistake_of_the_tool_is_not_a_finding(self):
        sys.path.insert(0, os.path.join(ROOT, "src"))
        from notarefactor import cli
        real, cli.run = cli.run, lambda args: 1 / 0
        try:
            with open(os.devnull, "w") as null:
                kept, sys.stderr = sys.stderr, null
                try:
                    self.assertEqual(cli.main([]), 2)
                finally:
                    sys.stderr = kept
        finally:
            cli.run = real

    def test_a_pull_request_without_python(self):
        self.git("init", "-q")
        self.write("a.txt", "1"), self.git("add", "-A"), self.git("commit", "-qm", "one")
        self.write("a.txt", "2"), self.git("commit", "-qam", "two")
        done = self.tool("HEAD~1", "HEAD", "--markdown", "--strict")
        self.assertEqual(done.returncode, 0)
        self.assertIn("\n\nNo changed Python functions to compare. [notarefactor]", done.stdout)
        self.assertNotIn("0 changed functions", done.stdout)

    def test_a_queue_py_in_the_project_is_not_ours(self):
        self.write("queue.py", "raise SystemExit('the wrong queue')\n")
        old = "def f(x: int): return x + 1\n"
        self.assertEqual(self.compare(old, old.replace("x + 1", "1 + x"))[0], 0)


if __name__ == "__main__":
    unittest.main()
