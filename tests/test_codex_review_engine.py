"""Findings of the first outside review, in the search and in the worker."""
import ast
import copy
import json
import os
import random
import subprocess
import sys
import tempfile
import unittest

from helper import Case, ROOT

sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "benchmarks"))
import mutants  # noqa: E402
from notarefactor import changes, engine  # noqa: E402

HEAD = "import missing_package\nimport os, tempfile, time\nimport datetime as dt\nfrom datetime import date, datetime, timezone\n" \
       "from decimal import Decimal\nfrom fractions import Fraction\nfrom time import ctime, strftime\n"
ENDINGS = {
    "returned": "return 25",
    "raised": "raise ValueError('no')",
    "blocked": "open('/no/such/place', 'w')",
    "hang": "while True: pass",
    "crash": "os._exit(7)",
    "missing": "return missing_package.load()",
}
# Old ending: verdict for each new ending, in the order of ENDINGS.
TABLE = {
    "returned": "same different different different different untested",
    "raised": "different weak different different different untested",
    "blocked": "different different weak different different untested",
    "hang": "weak weak weak weak weak untested",
    "crash": "weak weak weak weak weak untested",
    "missing": "untested untested untested untested untested untested",
}


class Engine(Case):
    def verdicts(self, bodies, **options):
        """{name: Result} for {name: (old body, new body)} of functions without arguments."""
        for side in (0, 1):
            text = "".join("\n\ndef %s():\n    %s\n" % (name, pair[side]) for name, pair in bodies.items())
            self.write("%d/m.py" % side, HEAD + text)
        roots = [os.path.join(self.dir, side) for side in "01"]
        units, *_ = changes.plan(roots[0], roots[1], [("m.py", "m.py")], everything=True)
        for u in units:
            u.same_code = False
        settings = dict(dict(seconds=3, runs=700, limit=0.5), **options)
        return {r.unit.name: r for r in engine.check(roots[0], roots[1], units, engine.Options(**settings))}

    def expect(self, verdict, pairs):
        bodies = {"f%d" % i: tuple("return " + side for side in pair) for i, pair in enumerate(pairs)}
        found = self.verdicts(bodies)
        self.assertEqual({bodies[n]: r.verdict for n, r in found.items()}, {pair: verdict for pair in bodies.values()},
                         {bodies[n]: (r.why, r.example) for n, r in found.items()})

    def test_every_pair_of_endings(self):
        found = self.verdicts({"%s_%s" % (a, b): (ENDINGS[a], ENDINGS[b]) for a in ENDINGS for b in ENDINGS})
        expected = {"%s_%s" % (a, b): v for a, row in TABLE.items() for b, v in zip(ENDINGS, row.split())}
        self.assertEqual({n: r.verdict for n, r in found.items()}, expected)
        self.assertIn("missing_package", found["returned_missing"].why)

    def test_a_package_that_only_some_calls_need(self):
        old = "import missing_package\n\n\ndef f(n: int, name: str):\n    if n > 5:\n        return 25\n    return n\n"
        new = old.replace("return 25", "return missing_package.load()")
        for a, b, side in ((old, new, "new"), (new, old, "old")):
            code, found, _ = self.compare(a, b)
            self.assertEqual((code, found["f"]["verdict"]), (2, "weak"), found)
            self.assertIn("the %s version needs missing_package" % side, found["f"]["why"])
        code, found, _ = self.compare(new, new.replace("return n\n", "return n + 0\n"))
        self.assertEqual((code, found["f"]["verdict"]), (0, "same"), found)

    def test_a_name_that_does_not_exist(self):
        old = "class Shop:\n    def __init__(self, path):\n        self.rows = open('/no/such/file').read()\n\n" \
              "    def rate(self, n: int):\n        return n * 2\n"
        code, found, _ = self.compare(old, old.replace("n * 2", "n * factor"))
        self.assertEqual((code, found["Shop.rate"]["verdict"]), (1, "different"), found)
        self.assertIn("NameError", found["Shop.rate"]["counterexample"]["after"])

    def test_no_call_is_no_evidence(self):
        result = self.verdicts({"f": ("return 1", "return 2")}, runs=0)["f"]
        self.assertEqual((result.verdict, result.why), ("weak", "no call was compared"))

    def test_all_readers_of_the_clock_agree(self):
        self.expect("same", [
            ("date.today().isoformat()", "time.strftime('%Y-%m-%d')"),
            ("dt.date.today().isoformat()", "strftime('%Y-%m-%d')"),
            ("datetime.now().strftime('%Y-%m-%d %H:%M:%S')", "strftime('%Y-%m-%d %H:%M:%S')"),
            ("time.asctime()", "ctime()"),
            ("datetime.now().timestamp()", "time.time()"),
            ("datetime.today().isoformat()", "datetime.fromtimestamp(time.time()).isoformat()"),
            ("datetime.utcnow().isoformat()", "datetime.now(timezone.utc).replace(tzinfo=None).isoformat()"),
            ("time.time_ns() // 10**9", "int(time.time())"),
            ("time.monotonic()", "time.perf_counter()"),
        ])

    def test_two_kinds_of_time_are_a_difference(self):
        self.expect("different", [
            ("list(time.gmtime())", "list(time.localtime())"),
            ("datetime.now().isoformat()", "datetime.utcnow().isoformat()"),
            ("datetime.utcnow()", "datetime.now(timezone.utc)"),
            ("datetime.utcnow().isoformat()", "datetime.now(timezone.utc).isoformat()"),
            ("datetime.fromtimestamp(86400)", "datetime.fromtimestamp(86400, timezone.utc).replace(tzinfo=None)"),
            ("time.time()", "time.monotonic()"),
        ])

    def test_a_clock_out_of_reach_is_no_difference(self):
        stamp = "with tempfile.NamedTemporaryFile() as f:\n        return date.fromtimestamp(os.stat(f.name).st_mtime).isoformat()"
        found = self.verdicts({"f": (stamp, "return date.today().isoformat()"), "g": ("return date.today().isoformat()", stamp)})
        self.assertEqual({n: (r.verdict, r.why) for n, r in found.items()},
                         dict.fromkeys("fg", ("weak", "its result depends on chance or on the clock")))

    def test_a_temporary_file_that_is_gone_is_no_difference(self):
        old = "with tempfile.TemporaryFile() as f:\n        f.write(b'25')\n        f.seek(0)\n        return int(f.read())"
        found = self.verdicts({"f": (old, "return 25"), "g": ("return 25", old)})
        self.assertEqual({n: r.verdict for n, r in found.items()}, dict.fromkeys("fg", "same"), found)

    def test_only_floats_are_rounded(self):
        self.expect("different", [("10000000000000", "10000000000001"), ("10000000000000", "10000000000001.0"),
                                  ("Decimal('1.00000000000001')", "Decimal('1.00000000000002')"),
                                  ("Fraction(1, 10**13)", "Fraction(1, 10**13 + 1)"), ("True", "False")])
        self.expect("same", [("0.1 + 0.2", "0.3"), ("complex(0.1 + 0.2, 1)", "complex(0.3, 1)"), ("10**16", "1e16"),
                             ("10000000000000.0", "10000000000001.0")])

    def test_only_the_address_of_an_object_is_hidden(self):
        self.expect("different", [("'0xff0000'", "'0x00ff00'"), ("'paint it at 0xff0000'", "'paint it at 0x00ff00'"),
                                  ("['<b>0xff0000</b>']", "['<b>0x00ff00</b>']")])
        self.expect("same", [("repr(object())", "'%r' % object()"), ("[repr(lambda: 1)]", "['%s' % (lambda: 1)]")])

    def test_a_decorator_that_was_left_out_is_not_the_same(self):
        old = "import missing_package\n\ndef one(x):\n    return x + 1\n\n@missing_package.retry(times=3)\ndef both(x):\n    return x * 2\n"
        new = old.replace("def one(x):\n    return x + 1", "@missing_package.retry(times=3)\ndef one(x):\n    return 1 + x").replace("x * 2", "2 * x")
        _, found, _ = self.compare(old, new)
        self.assertEqual({n: found[n]["verdict"] for n in ("one", "both")}, {"one": "weak", "both": "same"})
        self.assertIn("missing_package.retry", found["one"]["why"])

    @unittest.skipUnless(sys.platform == "darwin" and engine.sandbox_name(), "needs a Mac, outside any other sandbox")
    def test_inside_the_sandbox_of_a_coding_agent(self):
        self.write("old.py", "def f(x):\n    return x + 1\n"), self.write("new.py", "def f(x):\n    return x + 2\n")
        for outer in ("(version 1)(allow default)", "(version 1)(allow default)(deny network*)"):
            done = subprocess.run(["sandbox-exec", "-p", outer, sys.executable, "-m", "notarefactor", "old.py", "new.py", "--json"],
                                  cwd=self.dir, env=dict(os.environ, PYTHONPATH=os.path.join(ROOT, "src")),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
            self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
            self.assertIsNone(json.loads(done.stdout)["sandbox"])
            self.assertIn("sandbox", done.stderr)


if __name__ == "__main__":
    unittest.main()


class Benchmark(Case):
    def test_it_cleans_up(self):
        path = self.write("m.py", "def f(n):\n    n += 1\n    return n\n")
        with open(path, "rb") as f:
            source = changes.Source(path, f.read())
        fn = source.functions["f"]
        before, tempfile.tempdir = tempfile.tempdir, self.dir
        try:
            row = mutants.trial(("m", path, source, "f", fn, mutants.control(copy.deepcopy(fn), random.Random(1)), "control",
                                 engine.Options(seconds=0.5, runs=40)))
        finally:
            tempfile.tempdir = before
        self.assertEqual((row["verdict"], os.listdir(self.dir)), ("same", ["m.py"]), ast.unparse(fn))
