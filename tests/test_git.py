"""Comparing commits, branches, the working tree, folders and environments."""
import os
import sys

from helper import Case

CART = '''
import nosuchpackage


def total(items):
    return sum(i["price"] for i in items)


def _clean(name):
    return name.strip().lower()


def same(a, b):
    return _clean(a) == _clean(b)


def remote(x):
    return nosuchpackage.get(x)


def old_name(x):
    return x * 3 + 1
'''


class Git(Case):
    def setUp(self):
        super().setUp()
        self.git("init", "-q", "-b", "main")
        self.write("shop/__init__.py", ""), self.write("shop/cart.py", CART)
        self.git("add", "-A"), self.git("commit", "-qm", "one")

    def edit(self, *pairs):
        path = os.path.join(self.dir, "shop", "cart.py")
        with open(path) as f:
            text = f.read()
        for a, b in pairs:
            self.assertIn(a, text)
            text = text.replace(a, b, 1)
        with open(path, "w") as f:
            f.write(text)

    def test_working_tree_commits_and_branches(self):
        self.edit(('i["price"] for i in items', 'i["price"] for i in items if i["price"] > 1'))
        code, found, document = self.check()
        self.assertEqual((code, document["against"]), (1, "uncommitted changes against HEAD"))
        self.assertEqual({n: f["verdict"] for n, f in found.items()}, {"total": "different"})
        self.git("checkout", "-qb", "topic"), self.git("commit", "-qam", "two")
        for args in ([], ["main"], ["main", "topic"], ["main..topic"], ["main...topic"], ["HEAD~1"]):
            code, found, document = self.check(*args)
            self.assertEqual((code, list(found)), (1, ["total"]), args)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_helpers_missing_packages_and_renames(self):
        self.edit(("return name.strip().lower()", "return name.lower().strip()"),
                  ("nosuchpackage.get(x)", "nosuchpackage.get(x, 1)"),
                  ("def old_name(x):\n    return x * 3 + 1", "def new_name(x):\n    return x * 3 + 1"),
                  ("def total(items):\n    return sum(i[\"price\"] for i in items)",
                   "def total(rows):\n    return sum(r[\"price\"] for r in rows)"))
        code, found, document = self.check()
        self.assertEqual(code, 0, found)
        self.assertEqual(found["same"]["reason"], "calls _clean")
        self.assertEqual(found["same"]["verdict"], "same")
        self.assertEqual(found["remote"]["verdict"], "untested")
        self.assertIn("nosuchpackage", found["remote"]["why"])
        notes = "\n".join(document["other_changes"])
        self.assertIn("old_name was renamed to new_name", notes)
        self.assertIn("renamed items to rows", notes)

    def test_a_helper_may_change_when_nobody_can_tell(self):
        self.write("shop/cart.py", "def _clean(name):\n    return name.strip()\n\n\n"
                                   "def key(name):\n    return _clean(name).lower().strip()\n")
        self.git("commit", "-qam", "two")
        self.write("shop/cart.py", "def _clean(name):\n    return name.strip() + ' '\n\n\n"
                                   "def key(name):\n    return _clean(name).lower().strip()\n")
        code, found, _ = self.check()
        self.assertEqual((code, found["_clean"]["verdict"], found["key"]["verdict"]), (0, "internal", "same"))

    def test_a_moved_function_is_followed(self):
        self.edit(("def old_name(x):\n    return x * 3 + 1", ""))
        self.write("shop/sums.py", "def old_name(x):\n    return x * 3 + 2\n")
        code, found, _ = self.check()
        self.assertEqual((code, found["old_name"]["verdict"], found["old_name"]["reason"]), (1, "different", "moved"))

    def test_nothing_to_compare_and_wrong_usage(self):
        self.assertEqual(self.tool("HEAD").returncode, 0)
        wrong = self.tool("no-such-branch")
        self.assertEqual(wrong.returncode, 2)
        self.assertNotIn("Traceback", wrong.stderr)
        self.assertEqual(self.tool("old.py", "missing.py").returncode, 2)

    def test_same_code_in_two_environments(self):
        code, found, document = self.check("--all", "shop/cart.py", "--old-python", sys.executable, "--new-python", sys.executable)
        self.assertEqual(code, 0)
        self.assertEqual(found["total"]["verdict"], "same")
        self.assertIn("two environments", document["against"])

    def test_two_folders(self):
        self.write("a/p/__init__.py", ""), self.write("b/p/__init__.py", "")
        self.write("a/p/m.py", "from . import k\n\n\ndef f(x):\n    return x[0]\n"), self.write("a/p/k.py", "")
        self.write("b/p/m.py", "from . import k\n\n\ndef f(x):\n    return x[-1]\n"), self.write("b/p/k.py", "")
        code, found, _ = self.check("a", "b")
        self.assertEqual((code, found["f"]["verdict"]), (1, "different"))


class Output(Case):
    def test_reports(self):
        self.write("old.py", "def f(x):\n    return x > 3\n"), self.write("new.py", "def f(x):\n    return x >= 3\n")
        text = self.tool("old.py", "new.py").stdout
        self.assertIn("NOT A REFACTOR", text)
        self.assertIn("f(3)\n      before  returns False\n      after   returns True", text)
        block = self.tool("old.py", "new.py", "--markdown").stdout
        self.assertIn("### This is not a refactor", block)
        self.assertIn("f(3)\n# before: returns False\n# after:  returns True", block)

    def test_a_sequence_of_calls_is_shown_and_becomes_a_test(self):
        old = "class Box:\n    def __init__(self):\n        self._n = 0\n\n    def add(self):\n        self._n += 1\n\n" \
              "    def count(self):\n        return self._n\n"
        self.write("old.py", old), self.write("new.py", old.replace("self._n += 1", "self._n = 1"))
        done = self.tool("old.py", "new.py", "--write-tests", "test_box.py")
        self.assertIn("    obj = Box()\n    obj.add()\n", done.stdout)
        for side, expected in (("old", "pass"), ("new", "fail")):
            root = os.path.join(self.dir, side)
            os.makedirs(root)
            os.rename(os.path.join(self.dir, side + ".py"), os.path.join(root, "new.py"))
            results = self.run_generated(os.path.join(self.dir, "test_box.py"), root)
            self.assertEqual({r.split()[0] for r in results.values()}, {expected}, results)
