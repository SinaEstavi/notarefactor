"""How often does notarefactor notice a small behaviour change, and does it ever cry wolf?

Takes pure functions from Python's own standard library and makes two kinds of edits:

  bugs      one small semantic change (< for <=, a dropped .strip(), a swapped branch, ...)
  controls  an edit that cannot change behaviour (local names, docstring, a redundant pass)

and runs notarefactor on every (original, edited) pair with no hints from the standard
library's test suite. Some "bugs" cannot be observed from outside, so 100% is not reachable.

    python benchmarks/mutants.py --count 100 --seed 101
    python benchmarks/mutants.py --count 40 --seed 101 --population language
    python benchmarks/mutants.py --count 100 --seed 101 --controls
"""
import argparse
import ast
import collections
import concurrent.futures
import copy
import importlib
import json
import os
import random
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from notarefactor import changes, engine  # noqa: E402

# Grouped the way the Python library reference groups them.
DATA = ["textwrap", "string", "shlex", "fnmatch", "posixpath", "ntpath", "colorsys", "statistics", "bisect", "heapq",
        "calendar", "html", "difflib", "ipaddress", "fractions", "base64", "quopri", "mimetypes", "graphlib",
        "urllib.parse", "json.encoder", "email.utils", "csv", "stat", "copy", "operator", "random", "nturl2path",
        "getopt", "reprlib", "pprint", "genericpath", "email.quoprimime", "email.base64mime", "encodings.punycode",
        "encodings.idna", "functools", "http.cookiejar", "wsgiref.util", "imaplib", "uuid", "configparser",
        "gettext", "locale", "optparse", "http.cookies"]
# These take frames, syntax trees, code objects and archives, which nobody can guess.
LANGUAGE = ["keyword", "token", "opcode", "ast", "dis", "inspect", "tokenize", "codecs", "plistlib", "zipfile", "tarfile",
            "pickletools", "symtable", "traceback", "linecache", "pyclbr", "tabnanny"]
MODULES = {"data": DATA, "language": LANGUAGE}


class Edit(ast.NodeTransformer):
    """Applies the n-th possible edit."""
    SWAP = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Eq: ast.NotEq,
            ast.NotEq: ast.Eq, ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.Add, ast.FloorDiv: ast.Div,
            ast.And: ast.Or, ast.Or: ast.And, ast.In: ast.NotIn, ast.NotIn: ast.In, ast.Is: ast.IsNot,
            ast.IsNot: ast.Is}

    def __init__(self, pick):
        self.pick, self.seen, self.what = pick, 0, None

    def turn(self, what):
        self.seen += 1
        if self.seen - 1 == self.pick:
            self.what = what
            return True
        return False

    def visit_Compare(self, node):
        self.generic_visit(node)
        if type(node.ops[0]) in self.SWAP and self.turn("compare"):
            node.ops[0] = self.SWAP[type(node.ops[0])]()
        return node

    def visit_BinOp(self, node):
        self.generic_visit(node)
        if type(node.op) in self.SWAP and not isinstance(node.left, ast.Constant) and self.turn("arithmetic"):
            node.op = self.SWAP[type(node.op)]()
        return node

    def visit_BoolOp(self, node):
        self.generic_visit(node)
        if self.turn("and/or"):
            node.op = self.SWAP[type(node.op)]()
        return node

    def visit_UnaryOp(self, node):
        self.generic_visit(node)
        return node.operand if isinstance(node.op, ast.Not) and self.turn("dropped not") else node

    def visit_Constant(self, node):
        if type(node.value) is int and self.turn("off by one"):
            return ast.copy_location(ast.Constant(node.value + 1), node)
        return node

    def visit_keyword(self, node):
        return node if node.arg == "stacklevel" else self.generic_visit(node)  # nobody can see that one

    def visit_Call(self, node):
        self.generic_visit(node)
        if isinstance(node.func, ast.Attribute) and node.func.attr in (
                "strip", "lstrip", "rstrip", "lower", "upper", "copy") and self.turn("dropped call"):
            return node.func.value
        return node

    def visit_If(self, node):
        self.generic_visit(node)
        if not node.orelse and self.turn("dropped branch"):
            node.test = ast.copy_location(ast.Constant(False), node.test)
        return node

    def visit_Expr(self, node):
        if isinstance(node.value, ast.Constant):
            return node
        return self.generic_visit(node)

    def visit_FunctionDef(self, node):
        node.body = [self.visit(s) for s in node.body]
        return node


def control(fn, rng):
    """An edit that keeps the meaning but changes the syntax tree."""
    fn = copy.deepcopy(fn)
    fixed = {a.arg for a in ast.walk(fn) if isinstance(a, ast.arg)}
    for n in ast.walk(fn):
        if isinstance(n, (ast.Global, ast.Nonlocal)):
            fixed.update(n.names)
    stored = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)} - fixed
    if not any(isinstance(n, ast.Name) and n.id in ("locals", "vars", "eval", "exec") for n in ast.walk(fn)):
        for n in ast.walk(fn):
            if isinstance(n, ast.Name) and n.id in stored:
                n.id += "_renamed"
    at = 1 if ast.get_docstring(fn) is not None else 0
    fn.body.insert(at, ast.copy_location(ast.Pass(), fn.body[0]))  # defeats the "same code" shortcut
    for n in ast.walk(fn):
        if isinstance(n, ast.If) and n.orelse and not isinstance(n.test, ast.Constant) and rng.random() < 0.7:
            n.test = ast.copy_location(ast.UnaryOp(ast.Not(), n.test), n.test)
            n.body, n.orelse = n.orelse, n.body
    return fn


def candidates(rng, modules):
    out = []
    for name in modules:
        try:
            path = importlib.import_module(name).__file__
            source = changes.Source(path, open(path, "rb").read())
        except (ImportError, SyntaxError, AttributeError):
            continue
        for qual, fn in source.functions.items():
            last = qual.rsplit(".", 1)[-1]
            if last.startswith("_") or last in ("main", "test") or "." in qual or len(fn.body) < 2:
                continue
            live = getattr(getattr(sys.modules[name], qual, None), "__code__", None)
            if live is None or live.co_firstlineno != min([fn.lineno] + [d.lineno for d in fn.decorator_list]):
                continue  # replaced by a C version when the module loads, so the Python text never runs
            if fn.args.args or fn.args.vararg:
                out.append((name, path, source, qual, fn))
    rng.shuffle(out)
    return out


def replaced(source, fn, new):
    lines = source.text.decode().split("\n")
    start = min([fn.lineno] + [d.lineno for d in fn.decorator_list]) - 1
    text = ast.unparse(ast.fix_missing_locations(new)).split("\n")
    return "\n".join(lines[:start] + [" " * fn.col_offset + t if t else t for t in text] + lines[fn.end_lineno:])


def trial(job):
    name, path, source, qual, fn, edited, what, options = job
    with tempfile.TemporaryDirectory(prefix="mutant-") as folder:
        file = name.replace(".", "_") + "_copy.py"
        for side, text in (("old", source.text.decode()), ("new", replaced(source, fn, edited))):
            os.makedirs(os.path.join(folder, side))
            with open(os.path.join(folder, side, file), "w") as f:
                f.write(text)
        old_root, new_root = os.path.join(folder, "old"), os.path.join(folder, "new")
        units, *_ = changes.plan(old_root, new_root, [(file, file)], [qual])
        units = [u for u in units if u.name == qual]
        if not units:
            return None
        units[0].same_code = False
        start = time.monotonic()
        result = engine.check(old_root, new_root, units, options)[0]
        return {"module": name, "function": qual, "edit": what, "verdict": result.verdict, "runs": result.runs,
                "seconds": round(time.monotonic() - start, 2), "why": result.why,
                "example": result.example.call if result.example else None,
                "before": result.example.before if result.example else None,
                "after": result.example.after if result.example else None,
                "diff": ast.unparse(edited)[:3000] if result.verdict != engine.DIFFERENT else None}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--count", type=int, default=100)
    p.add_argument("--seconds", type=float, default=2)
    p.add_argument("--runs", type=int, default=2000)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--workers", type=int, default=5)
    p.add_argument("--population", choices=sorted(MODULES), default="data",
                   help="data: functions that work on ordinary values; language: frames, syntax trees, archives")
    p.add_argument("--controls", action="store_true", help="meaning-preserving edits instead of bugs")
    p.add_argument("--out", default=None)
    args = p.parse_args()
    rng = random.Random(args.seed)
    options = engine.Options(runs=args.runs, seconds=args.seconds, jobs=1)
    jobs = []
    for name, path, source, qual, fn in candidates(rng, MODULES[args.population]) * 4:
        if len(jobs) >= args.count:
            break
        if args.controls:
            edited, what = control(fn, rng), "control"
        else:
            probe = Edit(-1)
            probe.visit(copy.deepcopy(fn))
            if not probe.seen:
                continue
            edit = Edit(rng.randrange(probe.seen))
            edited, what = edit.visit(copy.deepcopy(fn)), edit.what
        jobs.append((name, path, source, qual, fn, edited, what, options))
    start = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(args.workers) as pool:
        rows = [r for r in pool.map(trial, jobs) if r]
    verdicts = collections.Counter(r["verdict"] for r in rows)
    found = [r for r in rows if r["verdict"] == engine.DIFFERENT]
    print("%d %s, %d reported as different (%.0f%%), %.0f s" % (
        len(rows), "controls" if args.controls else "bugs", len(found), 100 * len(found) / max(1, len(rows)),
        time.monotonic() - start))
    print(dict(verdicts))
    if found and not args.controls:
        times = sorted(r["seconds"] for r in found)
        print("time to a confirmed counterexample: median %.1f s, 90%% within %.1f s" % (
            times[len(times) // 2], times[int(len(times) * 0.9)]))
    by = collections.defaultdict(collections.Counter)
    for r in rows:
        by[r["edit"]][r["verdict"] == engine.DIFFERENT] += 1
    for what, c in sorted(by.items()):
        print("  %-14s %d of %d" % (what, c[True], sum(c.values())))
    if args.out:
        with open(args.out, "w") as f:
            json.dump(rows, f, indent=1)


if __name__ == "__main__":
    main()
