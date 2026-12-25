"""Changes that a comparison of plain results would miss, and harmless ones that look like them."""
import os
import shutil
import unittest

from helper import Case

HEAD = '''
import asyncio, contextlib, dataclasses, functools, os, sys, time

SEEN, TALLY, _HIDDEN = [], {"n": 0}, {}

class Problem(Exception):
    def __init__(self, status, text=""):
        super().__init__(text)
        self.status = status
'''

# name of the function, old code, what is replaced, by what, verdict, words that the answer must contain
CHANGED = [
    ("waits_for", "async def waits_for(x: int): return x + 1", "async def", "def", "different", "a coroutine that gives"),
    ("once_only", "def once_only(items: list): return [i for i in items]", "[i for i in items]", "(i for i in items)", "different", "iterator over"),
    ("in_a_list", "def in_a_list(items: list):\n    yield from items", "yield from items", "return list(items)", "different", "iterator over"),
    ("remember", "def remember(x: int):\n    SEEN.append(x)\n    return x", "    SEEN.append(x)\n", "", "different", "SEEN is as it was"),
    ("count_up", "def count_up(x: int):\n    TALLY['n'] += 1\n    return x", "+= 1", "+= 2", "different", "TALLY is"),
    ("in_private", "def in_private(x: int):\n    _HIDDEN[x] = 1\n    return x", "= 1", "= 2", "weak", "a private field"),
    ("handed_on", "def handed_on(x: list): return x", "return x", "return list(x)", "same", ""),
    ("swapped", "def swapped(a: int, b: int = 1, c: int = 5): return a + b * c + b", "b: int = 1, c: int = 5", "c: int = 5, b: int = 1", "different", ""),
    ("leaves", "def leaves(x: int):\n    if x > 3: sys.exit(1)\n    return x", "exit(1)", "exit(2)", "different", "SystemExit: 2"),
    ("status", "def status(x: int):\n    if x > 3: raise Problem(404, 'not here')\n    return x", "404", "403", "different", "403"),
    ("reworded", "def reworded(x: int):\n    if x > 3: raise Problem(404, 'not here')\n    return x", "not here", "no such thing", "same", ""),
    ("cleans_up", "@contextlib.contextmanager\ndef cleans_up(x: list):\n    x.append(1)\n    try:\n        yield len(x)\n    finally:\n        x.pop()",
     "    try:\n        yield len(x)\n    finally:\n        x.pop()", "    yield len(x)\n    x.pop()", "different", "changes its argument"),
    ("hides", "@contextlib.contextmanager\ndef hides(x: int):\n    yield x", "    yield x", "    try:\n        yield x\n    except ValueError:\n        pass",
     "different", "hides an error inside"),
    ("later_too", "@contextlib.asynccontextmanager\nasync def later_too(x: int):\n    yield x + 1", "x + 1", "x + 2", "different", ""),
    ("asks", "def asks(x: str): return os.environ.get('MODE', x)", "'MODE'", "'APP_MODE'", "different", ""),
    ("asks_the_same", "def asks_the_same(x: str): return os.environ.get('MODE', x)", "os.environ.get('MODE', x)",
     "os.environ['MODE'] if 'MODE' in os.environ else x", "same", ""),
    ("adder", "def adder(n: int):\n    def add(x): return x + n\n    return add", "x + n", "x - n", "different", "a function that gives"),
    ("shout", "def shout(fn):\n    def inner(x): return fn(x).loud()\n    return inner", ".loud()", ".loud().strip()", "different", ""),
    ("whisper", "def whisper(x: int):\n    try:\n        return x.soft()\n    except AttributeError:\n        return 'no'", ".soft()", ".soft().strip()", "weak", "failed on every call"),
    ("make", "def make(n: int):\n    class A:\n        def get(self): return n\n    return A", "return n", "return n + 1", "weak", "no call got there"),
    ("make_sized", "def make_sized(n: int):\n    class A:\n        size = n\n    return A", "size = n", "size = n + 1", "different", "size="),
    ("twice", "def _double(fn):\n    @functools.wraps(fn)\n    def inner(x): return fn(x) * 2\n    return inner\n\n@_double\ndef twice(x: int): return x + 1",
     "* 2", "* 3", "different", ""),
    ("Cart.total", "class Cart:\n    def __init__(self): self.items = []\n    def add(self, n: int): self.items.append(n)\n    @property\n    def total(self): return sum(self.items)",
     "    @property", "    @functools.cached_property", "different", "in the end"),
    ("Tax.rate", "class Tax:\n    def __init__(self, n: int): self.n = n\n    @property\n    def rate(self): return self.n + 1", "    @property\n", "", "different", "the method Tax.rate"),
    ("Bare.x", "class Bare:\n    def x(self, n: int): return n + 1", "    def x(self, n: int)", "    @staticmethod\n    def x(n: int)", "same", ""),
    ("Tied.x", "class Tied:\n    @staticmethod\n    def x(n: int): return n + 1", "    @staticmethod\n    def x(n: int)", "    def x(self, n: int)", "different", "TypeError"),
    ("Made.__init__", "class Made:\n    count = 0\n    def __init__(self, n: int):\n        Made.count += 1\n        self.n = n", "        Made.count += 1\n", "", "different", "Made.count"),
    ("Pair.__init__", "class Pair:\n    def __init__(self, x: int, y: int = 0):\n        self.x = x\n        self.y = y",
     "class Pair:\n    def __init__(self, x: int, y: int = 0):\n        self.x = x\n        self.y = y",
     "@dataclasses.dataclass\nclass Pair:\n    x: int\n    y: int = 0", "different", "cannot be hashed"),
    ("Kept.__init__", "class Kept:\n    def __init__(self, x: int, y: int = 0):\n        self.x = x\n        self.y = y",
     "class Kept:\n    def __init__(self, x: int, y: int = 0):\n        self.x = x\n        self.y = y",
     "@dataclasses.dataclass(eq=False)\nclass Kept:\n    x: int\n    y: int = 0", "same", ""),
    ("Same.__eq__", "class Same:\n    def __init__(self, n: int): self.n = n\n    def __eq__(self, o): return isinstance(o, Same) and self.n == o.n",
     "\n    def __eq__(self, o): return isinstance(o, Same) and self.n == o.n", "", "different", "returns False"),
    ("glue", "def glue(a: list, b: list):\n    return [*a, *b]", "def glue(a: list, b: list):\n    return [*a, *b]", "from itertools import chain as glue", "different", "iterator"),
    ("area", "def area(a: int, b: int):\n    return a * b", "def area(a: int, b: int):\n    return a * b", "from operator import mul as area", "same", ""),
    ("old_name", "def old_name(x: int):\n    return x + 1", "def old_name(x: int):\n    return x + 1", "def brand_new(x: int):\n    return x + 2\n\nold_name = brand_new", "different", ""),
]


class BlindSpots(Case):
    def test_every_kind_of_change(self):
        old = new = HEAD
        for name, before, a, b, _, _ in CHANGED:
            self.assertEqual(before.count(a), 1, name)
            old, new = old + "\n\n" + before + "\n", new + "\n\n" + before.replace(a, b) + "\n"
        code, found, document = self.compare(old, new)
        self.assertEqual({n: found.get(n, {}).get("verdict") for n, *_ in CHANGED}, {n: v for n, _, _, _, v, _ in CHANGED})
        for name, _, _, _, verdict, said in CHANGED:
            example = found[name]["counterexample"]
            self.assertIn(said, found[name]["why"] if verdict == "weak" else example["before"] + example["after"] if example else "", name)
        self.assertEqual(document["other_changes"], [
            "new.py: Pair (decorator @dataclasses.dataclass is new), Kept (decorator @dataclasses.dataclass(eq=False) is new) "
            "changed and were not tested", "new.py: brand_new is new",
            "new.py: Tied.x is no @staticmethod any more, so calls on an object or on the class break"])
        self.assertEqual([n["kind"] for n in found["handed_on"]["notes"]], ["identity"])
        self.assertEqual([n["kind"] for n in found["reworded"]["notes"]], ["message"])

    def test_names_and_assignments(self):
        old = '''
import functools, absent

def plain(x: int): return x + 1
plain = absent.limits(calls=10)(plain)

def cached(x: int): return x + 1

@absent.get("/x")
def route(n: int): return n

@functools.singledispatch
def show(x): return "?"

@show.register
def show_int(x: int): return "int"

class Row:
    a: int
    b: int

class Point(absent.Tuple):
    x: int
    y: int

class Quiet:
    size = 1
    def __init__(self, n: int): self.n = n

LIMIT = 3
'''
        for a, b, said, exit_code in (
                ("calls=10", "calls=1", "what is assigned to plain changed and was not tested", 0),
                ("def cached(x: int): return x + 1", "def cached(x: int): return x + 1\ncached = functools.lru_cache(None)(cached)", None, 0),
                ("    x: int\n    y: int", "    y: int\n    x: int", "the order of the fields of Point changed and was not tested", 2),
                ("    a: int\n    b: int", "    b: int\n    a: int", None, 0),
                ("    size = 1\n", "", "Quiet.size was removed", 0),
                ("LIMIT = 3\n", "", "LIMIT was removed", 0),
                ("    def __init__(self, n: int): self.n = n\n", "    def __init__(self, n: int): self.n = n\n    def __len__(self): return self.n\n",
                 "Quiet.__len__ is new, and Python itself calls it", 0),
                ("def cached(x: int)", "def cached(x: int, *, y=2)", None, 0),
                ("def cached(x: int): return x + 1", "def cached(y: int, /): return y + 1", "cached renamed x to y", 0),
                ("def cached(x: int)", "def cached(x: int, /)", "cached takes x only by place now", 0)):
            with self.subTest(change=b):
                self.assertEqual(old.count(a), 1)
                code, _, document = self.compare(old, old.replace(a, b))
                notes = " ".join(document["other_changes"])
                self.assertIn(said, notes) if said else self.assertEqual(notes, "")
                self.assertEqual(code, exit_code)
                self.assertIs(document["behavior_changed"], None if said else False)
                self.assertEqual(self.compare(old, old.replace(a, b), "--strict")[0], 1 if said else 0)
        for a, b, name in (("def route(n: int)", "def route(n: str)", "route"), ("def show_int(x: int)", "def show_int(x: float)", "show_int")):
            code, found, _ = self.compare(old, old.replace(a, b))
            self.assertEqual((code, found[name]["verdict"]), (2, "weak"))
            self.assertIn("type hint", found[name]["why"])

    def test_a_private_helper_that_others_use_is_not_internal(self):
        old = "def _clean(x: str): return x.strip()\n\ndef first(x: str): return len(_clean('b' + x + 'b'))\n"
        new = old.replace("x.strip()", "x.lstrip()")
        self.assertEqual(self.compare(old, new)[1]["_clean"]["verdict"], "internal")
        for more in ("NAME = _clean(' a ')\n", "class B:\n    @property\n    def n(self): return 1\n    @n.setter\n    def n(self, v): self._n = _clean(v)\n"):
            self.assertEqual(self.compare(old + more, new + more)[1]["_clean"]["verdict"], "different", more)
        self.git("init", "-q")
        self.write("m.py", old), self.write("other.py", "from m import _clean\n\ndef second(x): return _clean(x)\n")
        self.git("add", "-A"), self.git("commit", "-qm", "x")
        self.write("m.py", new)
        self.assertEqual(self.check()[1]["_clean"]["verdict"], "different")

    def test_names_that_come_or_go(self):
        """Not one letter of these functions changed. What they use did."""
        old = '''
def _clean(x: str): return x.strip()

def _rate(kind): return 2 if kind else 3

def first(x: str): return _clean(x) + "!"

def bill(x: int): return x * _rate("normal")

def total(xs: list): return sum(xs)

def kind(name: str): return name.lower()

class Tool:
    _step = 1
    def _size(self, x: str): return len(x)
    def run(self, x: str): return self._size(x) + 1
    def grow(self, n: int): return n + self._step

class Report:
    def __init__(self, database): self.rows = database.connect("localhost").query("select 1")
    def _line(self, row): return str(row)
    def show(self, row): return self._line(row) + "."

class Base:
    def step(self, n: int): return n + 1

class Child(Base):
    def go(self, n: int): return self.step(n)

def fresh(n: int): return Child().step(n)
'''
        for a, b, broken in (
                ('def _clean(x: str): return x.strip()\n', "", {"first": "NameError"}),
                ('def _rate(kind): return 2 if kind else 3', "def _rate(): return 2", {"_rate": "TypeError", "bill": "TypeError"}),
                ("def total(", "def sum(xs: list): return 0\n\ndef total(", {"total": "returns 0"}),
                ("def kind(", "def name(x): return x\n\ndef kind(", {}),  # only its own argument is called so
                ("    def _size(self, x: str): return len(x)\n", "", {"Tool.run": "AttributeError"}),
                ("    def _size(self, x: str): return len(x)\n", "    def _size(self): return 1\n", {"Tool._size": "TypeError", "Tool.run": "TypeError"}),
                ("    _step = 1\n", "", {"Tool.grow": "AttributeError"}),
                ("    def _line(self, row): return str(row)\n", "", {"Report.show": "no attribute '_line'"}),  # on a stand-in object
                ("class Child(Base):\n", "class Child(Base):\n    def step(self, n: int): return n + 2\n",
                 {"Child.go": "returns", "Child.step": "returns", "fresh": "returns"})):
            with self.subTest(change=b or a):
                self.assertEqual(old.count(a), 1)
                code, found, _ = self.compare(old, old.replace(a, b))
                self.assertEqual({n: f["verdict"] for n, f in found.items()}, dict.fromkeys(broken, "different"))
                for name, said in broken.items():
                    self.assertIn(said, found[name]["counterexample"]["after"])
                self.assertEqual(code, 1 if broken else 0)

    def test_a_descriptor_that_stands_alone(self):
        """Only Python can set it up, inside a class. When one version needs that and the other does not, nothing is known."""
        old = '''
class Field:
    def __set_name__(self, owner, name): self.name = {"x": 1}[name]
    def check(self, value: int):
        if value > 100: raise ValueError(self.name)
        return value
'''
        for new, verdict in (("value > 5", "weak"), ("not value <= 100", "same")):
            with self.subTest(new=new):
                _, found, _ = self.compare(old, old.replace("value > 100", new))
                self.assertEqual(found["Field.check"]["verdict"], verdict)
        _, found, _ = self.compare(old, old.replace("return value", "return value + 1"))
        self.assertEqual(found["Field.check"]["verdict"], "different")

    def test_a_removed_name_that_another_file_still_uses(self):
        m = "import os\n\n_LIMIT = 3\n\ndef _clean(x): return x\n\ndef total(xs): return sum(xs)\n\nclass Tool:\n    def _size(self): return 1\n\ndef f(x): return x\n"
        for other, said, exit_code in (
                ("from .m import _clean, _LIMIT\n", ["_LIMIT was removed, and pkg/other.py still uses it", "_clean was removed, and pkg/other.py still uses it"], 2),
                ("from pkg import m\n\ndef g(): return m.total([])\n", ["total was removed, and pkg/other.py still uses it"], 2),
                ("import pkg.m\n\ndef g(): return pkg.m.total([])\n", ["total was removed, and pkg/other.py still uses it"], 2),
                ("from pkg.m import Tool\n\ndef g(): return Tool()._size()\n", ["Tool._size was removed, and pkg/other.py uses that name"], 0),
                ("try:\n    from .m import total\nexcept ImportError:\n    total = sum\n", [], 0),
                ("from .n import _clean, total\n\ndef g(m): return m._LIMIT\n", [], 0)):
            with self.subTest(other=other):
                shutil.rmtree(os.path.join(self.dir, "a"), True), shutil.rmtree(os.path.join(self.dir, "b"), True)
                for side in "ab":
                    self.write(side + "/pkg/__init__.py", ""), self.write(side + "/pkg/other.py", other)
                    self.write(side + "/pkg/n.py", "_clean = total = None\n")
                self.write("a/pkg/m.py", m), self.write("b/pkg/m.py", "class Tool:\n    pass\n\ndef f(x):\n    y = x\n    return y\n")
                code, _, document = self.check("a", "b")
                said = ["pkg/m.py: " + s for s in said]
                self.assertEqual(document["other_changes"][:len(said)], said)
                self.assertEqual([n for n in document["other_changes"] if "uses" in n], said)
                self.assertEqual(code, exit_code)
                self.assertIsNone(document["behavior_changed"])

    def test_operators_and_errors_with_more_to_say(self):
        """`x == 1` is what a program writes, not x.__eq__(1). And an error may gain a field."""
        old = '''
class Top:
    def __eq__(self, other): return isinstance(other, Top)
    def __ge__(self, other): return True

class Problem(Exception):
    def __init__(self, text, status=1):
        super().__init__(text)
        self.status = status

def check(x: int):
    if x > 3: raise Problem("it is too much", 7)
    return x

class Tag:
    def __init__(self, name: str):
        self._name = name
        self._hash = hash(name)
    @property
    def name(self): return self._name

def tags(names: list = None): return [Tag(n) for n in names or ["any"]]
'''
        code, found, _ = self.compare(old, old.replace("isinstance(other, Top)", "isinstance(other, Top) or NotImplemented")
                                      .replace("return True", "return NotImplemented").replace("self.status = status", "self.status, self.code = status, 'x'")
                                      .replace('names or ["any"]', '(["any"] if names is None else names)'))
        self.assertEqual({n: f["verdict"] for n, f in found.items()}, {
            "Top.__eq__": "same", "Top.__ge__": "different", "Problem.__init__": "same", "tags": "different"})
        self.assertIn("TypeError", found["Top.__ge__"]["counterexample"]["after"])
        self.assertEqual(found["tags"]["counterexample"]["before"], "returns [Tag(name='any')]")  # not its private hash

    def test_a_moved_function_with_another_helper_beside_it(self):
        self.git("init", "-q")
        self.write("a.py", "def tidy(x): return x.strip()\n\ndef name(x: str): return tidy(x) + '!'\n"), self.write("b.py", "def tidy(x): return x.lower()\n")
        self.git("add", "-A"), self.git("commit", "-qm", "x")
        self.write("a.py", "def tidy(x): return x.strip()\n"), self.write("b.py", "def tidy(x): return x.lower()\n\ndef name(x: str): return tidy(x) + '!'\n")
        code, found, _ = self.check()
        self.assertEqual((code, found["name"]["verdict"], found["name"]["reason"]), (1, "different", "moved"))


if __name__ == "__main__":
    unittest.main()
