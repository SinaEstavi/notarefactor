"""Ways the comparison itself could be fooled, each found in review once."""
import os

from helper import Case

OLD = '''
import functools
import logging
import os
import random
import time
import uuid
from pathlib import Path

log = logging.getLogger("x")


class Tags:
    def __init__(self, names):
        self._items = [n.lower() for n in names]

    def count(self):
        return len(self._items)

    def first(self):
        return self._items[0] if self._items else None


def tags_of(text):
    return Tags(text.split())


class Rect:
    def __init__(self, w, h):
        self.w = w
        self.h = h


def scale(w, h):
    r = Rect(w * 2, h * 2)
    return r


class Circle:
    def __init__(self, r: int):
        self.r = r

    @property
    def size(self):
        return self.r * 2


def circle(r: int):
    c = Circle(r)
    return c


class _Node:
    def __init__(self, value):
        self.value = value


def node(value):
    return _Node(value)


def code(n):
    out = ""
    for _ in range(n % 9):
        out += random.choice("abc")
    return out


def order_id(name):
    return {"id": str(uuid.uuid4()), "name": name}


def timed(xs):
    start = time.perf_counter()
    total = sum(x for x in xs)
    return {"total": total, "elapsed": time.perf_counter() - start}


def folder(x):
    where = Path(__file__).resolve().parent.name
    return where, x


def total(xs):
    t = 0.0
    for x in xs:
        t += x
    return t


def twice(x):
    row = [x]
    return [row, row]
'''

NEW = '''
import functools
import logging
import os
import random
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("x")


class Tags:
    def __init__(self, names):
        self._names = [n.lower() for n in names]
        self._size = len(self._names)

    def count(self):
        return self._size

    def first(self):
        return next(iter(self._names), None)


def tags_of(text):
    words = text.split()
    return Tags(words)


class Rect:
    def __init__(self, w, h):
        self.w = w
        self.h = h

    @property
    def area(self):
        return self.w * self.h


def scale(w, h):
    return Rect(w * 2, h * 2)


class Circle:
    def __init__(self, r: int):
        self.r = r

    @functools.cached_property
    def size(self):
        return self.r * 2


def circle(r: int):
    return Circle(r)


@dataclass
class _Item:
    value: object


def node(value):
    return _Item(value)


def code(n):
    return "".join(random.choices("abc", k=n % 9))


def order_id(name):
    log.debug("request %s", uuid.uuid4())
    return {"id": str(uuid.uuid4()), "name": name}


def timed(xs):
    start = time.perf_counter()
    total = sum(xs)
    log.warning("summed")
    return {"total": total, "elapsed": time.perf_counter() - start}


def folder(x):
    here = Path(__file__).resolve().parent
    return here.name, x


def total(xs):
    return float(sum(xs))


def twice(x):
    return [[x], [x]]
'''


class NotFooled(Case):
    def test_private_state_chance_clock_and_paths(self):
        code, found, _ = self.compare(OLD, NEW)
        alarms = {n: f["counterexample"] for n, f in found.items() if f["verdict"] == "different"}
        self.assertEqual((alarms, code), ({}, 0))
        for name in ("scale", "node", "folder", "circle", "tags_of", "Tags.count"):
            self.assertEqual(found[name]["verdict"], "same", (name, found[name]["why"]))

    def test_a_real_change_behind_private_state_is_still_seen(self):
        new = NEW.replace("return self._size", "return self._size + 1").replace("return Tags(words)", "return Tags(words[1:])")
        code, found, _ = self.compare(OLD, new, "--only", "tags_of", "--only", "Tags.count")
        self.assertEqual({n: f["verdict"] for n, f in found.items()}, {"tags_of": "different", "Tags.count": "different"})

    def test_generated_tests_are_only_written_when_they_hold(self):
        old = "import time, random\n\n\ndef stamp(name):\n    return {'name': name, 'at': 5}\n\n\n" \
              "def words(x):\n    return frozenset(['alpha', 'beta', 'delta'])\n"
        new = old.replace("'at': 5", "'at': 6").replace("'delta'", "'gamma'")
        self.write("old.py", old), self.write("new.py", new)
        self.tool("old.py", "new.py", "--write-tests", "t.py")
        with open(os.path.join(self.dir, "t.py")) as f:
            text = f.read()
        self.assertIn("'at': 5", text)
        self.assertIn("== frozenset({", text)
        for side, expected in (("old", "pass"), ("new", "fail")):
            os.makedirs(os.path.join(self.dir, side))
            os.rename(os.path.join(self.dir, side + ".py"), os.path.join(self.dir, side, "new.py"))
            results = self.run_generated(os.path.join(self.dir, "t.py"), os.path.join(self.dir, side))
            self.assertEqual({n: r.split()[0] for n, r in results.items()}, {"test_new_stamp": expected, "test_new_words": expected})


class Repository(Case):
    def setUp(self):
        super().setUp()
        self.git("init", "-q", "-b", "main")

    def test_ignored_files_never_reach_the_report(self):
        self.write(".gitignore", ".env\n"), self.write(".env", "TOKEN=not-a-real-secret\n")
        old = "from pathlib import Path\n\n\ndef load(n):\n    rows = {}\n" \
              "    for line in (Path(__file__).parent / '.env').read_text().splitlines():\n" \
              "        k, v = line.split('=')\n        rows[k] = v\n    return rows\n"
        self.write("conf.py", old)
        self.git("add", "-A"), self.git("commit", "-qm", "one")
        self.write("conf.py", "from pathlib import Path\n\n\ndef load(n):\n    text = (Path(__file__).parent / '.env').read_text()\n"
                              "    return dict(line.split('=') for line in text.splitlines())\n")
        done = self.tool("--markdown")
        self.assertNotIn("not-a-real-secret", done.stdout + done.stderr)
        self.assertNotIn("not a refactor", done.stdout)

    def test_a_file_that_does_not_parse_is_not_a_pass(self):
        self.write("m.py", "def f(x):\n    return x\n")
        self.git("add", "-A"), self.git("commit", "-qm", "one")
        self.write("m.py", "def f(x:\n    return x\n")
        done = self.tool()
        self.assertEqual(done.returncode, 2)
        self.assertIn("cannot be parsed", done.stdout)

    def test_a_method_moved_to_a_base_class(self):
        self.write("m.py", "class Dog:\n    def __init__(self, name: str):\n        self.name = name\n\n"
                           "    def greet(self):\n        return 'hi ' + self.name\n")
        self.git("add", "-A"), self.git("commit", "-qm", "one")
        moved = "class Animal:\n    def greet(self):\n        return '%s ' + self.name\n\n\n" \
                "class Dog(Animal):\n    def __init__(self, name: str):\n        self.name = name\n"
        self.write("m.py", moved % "hi")
        code, found, document = self.check()
        self.assertEqual((code, document["behavior_changed"], document["other_changes"]), (0, False, ["m.py: Animal is new"]))
        self.write("m.py", moved % "hello")
        code, found, _ = self.check()
        self.assertEqual((code, found["Dog.greet"]["verdict"]), (1, "different"))


class Walls(Case):
    def test_less_travelled_ways_out(self):
        head = "import multiprocessing, os\nHERE = %r\n\n\ndef work(path):\n    open(path, 'w').write('x')\n\n\n" % self.dir
        names = {"spawn": "multiprocessing.get_context('spawn').Process(target=work, args=(HERE + '/made',)).start()",
                 "by_fd": "fd = os.open(HERE, os.O_RDONLY); os.close(os.open('made', os.O_WRONLY | os.O_CREAT, dir_fd=fd))",
                 "create": "os.close(os.open(HERE + '/made', os.O_CREAT))",
                 "fifo": "os.mkfifo(HERE + '/made')",
                 "unlink": "fd = os.open(HERE, os.O_RDONLY); os.unlink('victim', dir_fd=fd)"}
        old = head + "".join("def %s(n):\n    return n\n\n\n" % n for n in names)
        new = head + "".join("def %s(n):\n    %s\n    return n\n\n\n" % item for item in names.items())
        self.write("victim", "precious")
        for wall in ([], ["--no-sandbox"]):
            code, found, _ = self.compare(old, new, *wall)
            self.assertEqual({n: found[n]["verdict"] for n in names}, {n: "different" for n in names}, wall)
            self.assertEqual(sorted(os.listdir(self.dir)), ["new.py", "old.py", "victim"])

    def test_temporary_folders_still_work(self):
        old = "import tempfile, os\n\n\ndef f(text):\n    with tempfile.TemporaryDirectory() as d:\n" \
              "        p = os.path.join(d, 'a')\n        with open(p, 'w') as h:\n            h.write(str(text))\n" \
              "        return os.path.getsize(p)\n"
        code, found, _ = self.compare(old, old.replace("return os.path.getsize(p)", "size = os.path.getsize(p)\n        return size + 0"))
        self.assertEqual((code, found["f"]["verdict"]), (0, "same"), found["f"])


class SecondRound(Case):
    def test_asking_an_object_does_not_change_it(self):
        old = "class Pile:\n    def __init__(self, items: list):\n        self._items = list(items)\n\n" \
              "    def size(self):\n        return len(self._items)\n\n    def take(self):\n        return self._items.pop()\n\n\n" \
              "def build(items: list):\n    p = Pile(items)\n    return p\n"
        new = "class Pile:\n    def __init__(self, items: list):\n        self._items = [i for i in items]\n\n" \
              "    def take(self):\n        return self._items.pop()\n\n    def size(self):\n        return len(self._items)\n\n" \
              "    def save(self):\n        open(%r, 'w').write('x')\n\n\ndef build(items: list):\n    return Pile(items)\n" \
              % os.path.join(self.dir, "saved")
        code, found, _ = self.compare(old, new)
        self.assertEqual({n: f["verdict"] for n, f in found.items()}, {"Pile.__init__": "same", "build": "same"}, found)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "saved")))

    def test_private_differences_are_admitted_and_counters_are_caught(self):
        old = "class _Query:\n    def __init__(self, table, limit):\n        self._table = table\n        self._limit = limit\n\n\n" \
              "def query(limit: int):\n    return _Query('users', limit)\n\n\n" \
              "class Counter:\n    def __init__(self):\n        self._counts = {}\n\n    def add(self, key: str):\n" \
              "        self._counts[key] = self._counts.get(key, 0) + 1\n\n    def get(self, key: str):\n" \
              "        return self._counts.get(key, 0)\n"
        new = old.replace("_Query('users', limit)", "_Query('user', limit + 1)").replace("self._counts.get(key, 0) + 1", "1")
        code, found, _ = self.compare(old, new)
        self.assertEqual({n: f["verdict"] for n, f in found.items()}, {"query": "weak", "Counter.add": "different"}, found)
        self.assertIn("private", found["query"]["why"])

    def test_a_timestamp_does_not_hide_a_bug(self):
        old = "import time, uuid\n\n\ndef bill(price: int, qty: int):\n" \
              "    return {'total': price * qty, 'created': time.time(), 'id': str(uuid.uuid4())}\n"
        code, found, _ = self.compare(old, old.replace("price * qty", "price + qty"))
        self.assertEqual((code, found["bill"]["verdict"]), (1, "different"))
        code, found, _ = self.compare(old, old.replace("return {", "started = time.time()\n    return {"))
        self.assertNotEqual(found["bill"]["verdict"], "different")

    def test_nothing_returned_is_not_a_pass(self):
        old = "import subprocess\n\n\ndef version():\n    return subprocess.check_output(['git', '--version']).split()[-1]\n\n\n" \
              "def ports():\n    return [int(x) for x in open('/no/such/file')]\n"
        code, found, _ = self.compare(old, old.replace("[-1]", "[0]").replace("int(x)", "int(x) + 1"))
        self.assertEqual({n: f["verdict"] for n, f in found.items()}, {"version": "weak", "ports": "weak"})
        self.assertEqual(code, 2)
        self.assertIn("run ['git', '--version']", found["version"]["why"])
        self.assertIn("FileNotFoundError", found["ports"]["why"])

    def test_links_and_files_left_out_of_archives(self):
        self.git("init", "-q", "-b", "main")
        self.write("data/v1.json", '{"a": 1}'), self.write("extra.json", '{"b": 2}')
        os.symlink("v1.json", os.path.join(self.dir, "data", "current.json"))
        os.symlink("/etc/hosts", os.path.join(self.dir, "data", "outside"))
        self.write(".gitattributes", "extra.json export-ignore\n")
        old = "import json\nfrom pathlib import Path\n\nHERE = Path(__file__).parent\n\n\ndef load():\n" \
              "    with open(HERE / 'data' / 'current.json') as f:\n        return json.load(f)\n\n\n" \
              "def extra():\n    with open(HERE / 'extra.json') as f:\n        return json.load(f)\n\n\n" \
              "def outside():\n    return (HERE / 'data' / 'outside').exists()\n"
        self.write("m.py", old)
        self.git("add", "-A"), self.git("commit", "-qm", "one")
        self.write("m.py", old.replace("    with open(HERE / 'data' / 'current.json') as f:\n        return json.load(f)",
                                       "    return json.loads((HERE / 'data' / 'current.json').read_text())")
                   .replace("    with open(HERE / 'extra.json') as f:\n        return json.load(f)",
                            "    return json.loads((HERE / 'extra.json').read_text())")
                   .replace(".exists()", ".exists() is True"))
        code, found, _ = self.check()
        self.assertEqual({n: f["verdict"] for n, f in found.items()}, {"load": "same", "extra": "same", "outside": "same"}, found)
        self.assertEqual(self.git("status", "--porcelain"), "M m.py")
