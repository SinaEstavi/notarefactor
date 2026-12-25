"""Does a change ever go by without a word?

Takes the files of Python's own standard library, makes one random edit anywhere in a file (two lines swapped, a decorator
dropped, a default, a condition or an import changed, a name that comes, goes or is defined twice, or something inside a
function) and asks notarefactor what it would test and name. Then a judge that knows nothing about notarefactor loads both
versions, looks at everything that is in them, and says whether anything differs.

    python benchmarks/unsaid.py --edits 14 --seed 1

Every edit must be tested or named, or the judge must find both versions the same. All others are printed.
"""
import argparse
import ast
import collections
import concurrent.futures
import contextlib
import copy
import io
import json
import os
import random
import re
import subprocess
import sys
import sysconfig
import tempfile
import time
import types

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from notarefactor import changes  # noqa: E402

FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
ADDED = """_new = __import__('atexit').register(print)
import absent_thing
from math import nothing_like_it
NEW_ONE = 1
print('hi')
del NAME
NAME = 5
def NAME(): return 1
class NAME: pass
if len('') == 0: raise ValueError
sum = max
from os.path import *
for _i in (1, 2): print(_i)
assert not __name__""".splitlines()


# -- the edits. Each gets the tree, the list of statements it may change, a place in it, and chance. It returns what it did, or None.

def is_text(node):
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)


def line(node):
    return ast.unparse(node).split("\n")[0][:100]


def at_import(node):
    """The expressions of a statement that are evaluated when the file is loaded."""
    if isinstance(node, FUNCTION):
        parts = node.decorator_list + node.args.defaults + [d for d in node.args.kw_defaults if d]
    elif isinstance(node, ast.ClassDef):
        parts = node.decorator_list + node.bases + [k.value for k in node.keywords]
    else:
        parts = [n for n in ast.iter_child_nodes(node) if isinstance(n, ast.expr)]
    return [n for part in parts for n in ast.walk(part)]


def drop(tree, body, i, rng):
    gone = body.pop(i)
    body or body.append(ast.Pass())
    return None if isinstance(gone, ast.Pass) else line(gone)


def swap(tree, body, i, rng):
    if i + 1 < len(body) and not is_text(body[i + 1]):
        body[i], body[i + 1] = body[i + 1], body[i]
        return line(body[i + 1]) + "  <->  " + line(body[i])


def twice(tree, body, i, rng):
    body.insert(i, copy.deepcopy(body[i]))
    return line(body[i])


def to_the_end(tree, body, i, rng):
    if body is tree.body and i + 1 < len(body):
        body.append(body.pop(i))
        return line(body[-1])


def add(tree, body, i, rng):
    names = [n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and not n.id.startswith("_")] or ["X"]
    text = rng.choice(ADDED).replace("NAME", rng.choice(names))
    body[i:i] = ast.parse(text).body
    return text


def constant(tree, body, i, rng, inside=None):
    found = [n for n in inside or at_import(body[i]) if isinstance(n, ast.Constant) and n.value is not Ellipsis]
    if found:
        n = rng.choice(found)
        was, n.value = n.value, not n.value if isinstance(n.value, (bool, type(None))) else n.value + (
            "x" if isinstance(n.value, str) else b"x" if isinstance(n.value, bytes) else 1)
        return repr(was)[:60]


def name(tree, body, i, rng, inside=None):
    found = [n for n in inside or at_import(body[i]) if isinstance(n, ast.Name)]
    if found:
        n = rng.choice(found)
        was, n.id = n.id, rng.choice(sorted({x.id for x in ast.walk(tree) if isinstance(x, ast.Name)} - {n.id}) or ["X"])
        return "%s -> %s" % (was, n.id)


def rename(tree, body, i, rng, inside):
    """Another name in all of a function. That is harmless for a local variable, unless the new name meant something before."""
    found = [n for n in inside if isinstance(n, ast.Name)]
    if found:
        given = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
        was = rng.choice(found).id
        new = rng.choice(sorted({x.id for x in ast.walk(tree) if isinstance(x, ast.Name)} - {was} - given) or ["X"])
        for n in found:
            n.id = new if n.id == was else n.id
        return "%s -> %s" % (was, new)


def operator(tree, body, i, rng, inside=None):
    found = [n for n in inside or at_import(body[i]) if isinstance(n, (ast.BinOp, ast.Compare))]
    if found:
        n = rng.choice(found)
        text = ast.unparse(n)[:60]
        if isinstance(n, ast.BinOp):
            n.op = ast.Add() if isinstance(n.op, ast.Sub) else ast.Sub()
        else:
            n.ops[0] = ast.GtE() if isinstance(n.ops[0], ast.Lt) else ast.Lt()
        return text


def attribute(tree, body, i, rng, inside=None):
    found = [n for n in inside or at_import(body[i]) if isinstance(n, ast.Attribute)]
    if found:
        n = rng.choice(found)
        n.attr += "_"
        return "." + n.attr


def head(tree, body, i, rng):
    """A decorator, a base class, a default or the order of two arguments."""
    node = body[i]
    parts = [getattr(node, "decorator_list", []), getattr(node, "bases", []), node.args.defaults if isinstance(node, FUNCTION) else []]
    part = rng.choice([p for p in parts if p] or [None])
    if part is parts[2] and part:
        k = rng.randrange(len(part))
        was, part[k] = part[k], ast.Constant(99)
        return "default %s in %s" % (ast.unparse(was), line(node))
    if part:
        return "%s of %s" % (ast.unparse(part.pop(rng.randrange(len(part)))), line(node))
    if isinstance(node, FUNCTION) and len(node.args.args) > 2:
        node.args.args[1:3] = node.args.args[2:0:-1]
        return "arguments of " + line(node)


def imported(tree, body, i, rng):
    if isinstance(body[i], (ast.Import, ast.ImportFrom)) and body[i].names[0].name != "*":
        a = rng.choice(body[i].names)
        a.name += "x"
        return line(body[i])


def target(tree, body, i, rng):
    if isinstance(body[i], ast.Assign) and isinstance(body[i].targets[0], ast.Name):
        body[i].targets[0].id += "_"
        return line(body[i])


def condition(tree, body, i, rng):
    if isinstance(body[i], (ast.If, ast.While)):
        body[i].test = ast.UnaryOp(ast.Not(), body[i].test)
        return line(body[i])


def in_a_function(tree, body, i, rng):
    functions = [n for n in ast.walk(tree) if isinstance(n, FUNCTION)]
    if functions:
        fn = rng.choice(functions)
        inside = [n for part in fn.body for n in ast.walk(part)]
        kind = rng.choice([constant, name, rename, operator, attribute, drop, swap])
        if kind in (drop, swap):
            body = rng.choice([b for n in [fn] + inside for f in ("body", "orelse", "finalbody") for b in [getattr(n, f, None)]
                               if isinstance(b, list) and b])
            i = rng.randrange(len(body))
            did = None if is_text(body[i]) else kind(tree, body, i, rng)
        else:
            did = kind(tree, body, i, rng, inside)
        return did and "in %s: %s %s" % (fn.name, kind.__name__, did)


KINDS = [drop, swap, twice, to_the_end, add, constant, name, operator, attribute, head, imported, target, condition] + [in_a_function] * 7


def edit(tree, rng):
    """Change the tree in one place outside of functions, or inside one. (kind, what) or None."""
    places, todo = [], [tree]
    while todo:
        node = todo.pop()
        for field in ("body", "orelse", "finalbody", "handlers", "cases"):
            part = getattr(node, field, None)
            if isinstance(part, list) and part:
                todo += [n for n in part if not isinstance(n, FUNCTION)]
                places += [(part, i) for i, n in enumerate(part) if isinstance(n, ast.stmt) and not is_text(n)]
    kind = rng.choice(KINDS)
    did = kind(tree, *rng.choice(places), rng) if places else None
    return did and (kind.__name__, did)


# -- the judge

UNUSED = "a private name, or an import, that no function uses"


def without_text_and_places(text):
    """Docstrings do not count, and neither does the line that something is on."""
    tree = ast.parse(text)
    for n in ast.walk(tree):
        if isinstance(n, FUNCTION + (ast.ClassDef,)) and ast.get_docstring(n, False) is not None:
            n.body = n.body[1:] or [ast.Pass()]
        if hasattr(n, "lineno"):
            n.lineno = n.end_lineno = 1
            n.col_offset = n.end_col_offset = 0
    for c in ast.walk(tree):  # equal functions of two classes must not become one
        for n in ast.walk(c) if isinstance(c, ast.ClassDef) else ():
            if hasattr(n, "lineno"):
                n.col_offset = n.end_col_offset = sum(map(ord, c.name)) % 99 + len(c.name)
    return ast.fix_missing_locations(tree)


def show(v, depth=0, seen=()):
    """Everything there is to see in a value, as lists and text."""
    if id(v) in seen or depth > 5:
        return "..."
    def deeper(x):
        return show(x, depth + 1, seen + (id(v),))
    if isinstance(v, types.FunctionType):
        return ["def", v.__qualname__, code(v.__code__), deeper(v.__defaults__), deeper(v.__kwdefaults__), deeper(getattr(v, "__wrapped__", None))]
    if isinstance(v, (staticmethod, classmethod)):
        return [type(v).__name__, deeper(v.__func__)]
    if isinstance(v, property):
        return ["property"] + list(map(deeper, (v.fget, v.fset, v.fdel)))
    if isinstance(v, types.ModuleType):
        return ["module", v.__name__]
    if isinstance(v, type) and v.__module__ == "victim":
        skip = ("__dict__", "__weakref__", "__doc__", "__firstlineno__", "__static_attributes__")
        return ["class", v.__qualname__, [b.__qualname__ for b in v.__mro__[1:]], {
            k: deeper(x) for k, x in sorted(vars(v).items()) if k not in skip and "annot" not in k}]
    if isinstance(v, dict):
        return [type(v).__name__] + [[deeper(k), deeper(x)] for k, x in v.items()]
    if isinstance(v, (list, tuple)):
        return [type(v).__name__] + list(map(deeper, v))
    if isinstance(v, (set, frozenset)):
        return [type(v).__name__] + sorted(json.dumps(deeper(x)) for x in v)
    own = getattr(v, "__dict__", None) if type(v).__module__ == "victim" else None
    return [type(v).__name__, re.sub(r"0x[0-9a-f]+", "0x", repr(v))[:2000]] + ([deeper(own)] if own else [])


def code(c):
    return [c.co_code.hex(), [code(x) if isinstance(x, types.CodeType) else show(x) for x in c.co_consts], list(c.co_names),
            len(c.co_freevars), c.co_argcount, c.co_varnames[:c.co_argcount]]


def judge(path):
    """What is in this file once it has run, what it printed, and whether it changed the search path or the environment."""
    printed, around = io.StringIO(), [list(sys.path), dict(os.environ)]
    module = sys.modules["victim"] = types.ModuleType("victim")
    module.__file__ = "/victim.py"
    try:
        with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed), open(path, encoding="utf-8") as f:
            exec(compile(without_text_and_places(f.read()), "/victim.py", "exec"), module.__dict__)
        found = {k: show(v) for k, v in vars(module).items() if k not in ("__builtins__", "__doc__", "__conditional_annotations__") and "annot" not in k}
    except BaseException as e:
        found = "%s: %s" % (type(e).__name__, e)
    return [found, printed.getvalue()[:3000], [list(sys.path), dict(os.environ)] != around]


def verdict(old, new):
    """What the judge says about two files, and the names that differ: {name: is it private, or a module that only one of the
    two versions still knows?} Each file is looked at in a process of its own, and the first one once more: what is not the
    same twice in a row does not count."""
    a, b, again = (json.loads(subprocess.run([sys.executable, __file__, "--judge", path], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                             env=dict(os.environ, PYTHONHASHSEED="0"), check=True).stdout) for path in (old, new, old))
    if isinstance(b[0], str) and not isinstance(a[0], str):
        return "cannot be imported any more", {}
    if isinstance(a[0], dict) and isinstance(b[0], dict):
        differ = {k: k.startswith("_") or [a[0].get(k, b[0].get(k))[0], None] == ["module", a[0].get(k) and b[0].get(k)]
                  for k in {**a[0], **b[0]} if a[0].get(k) != b[0].get(k) and a[0].get(k) == again[0].get(k)}
        return "differs" if differ or a[1:] != b[1:] else "the same", differ if a[1:] == b[1:] else {}
    return "the same" if a == b else "cannot be judged, because neither version runs here", {}


# -- all of it

def look_at(path, count, seed):
    """[(how it went, kind of edit, file, what was done)] for one file."""
    sys.setrecursionlimit(5000)
    rng, rows, file = random.Random("%s %s" % (seed, os.path.basename(path))), [], os.path.basename(path)
    with open(path, "rb") as f:
        text = ast.unparse(ast.parse(f.read()))
    with tempfile.TemporaryDirectory(prefix="unsaid-") as folder:
        old, new = (os.path.join(folder, side, file) for side in ("old", "new"))
        for p in (old, new):
            os.mkdir(os.path.dirname(p))
        with open(old, "w", encoding="utf-8") as f:
            f.write(text)
        for _ in range(count * 12):
            tree = ast.parse(text)
            did = edit(tree, rng)
            changed = ast.unparse(ast.fix_missing_locations(tree)) if did else text
            try:
                same = ast.dump(ast.parse(changed)) == ast.dump(ast.parse(text))
            except SyntaxError:
                continue
            if same or len(rows) == count:
                continue
            with open(new, "w", encoding="utf-8") as f:
                f.write(changed)
            changes.known_file.cache_clear()
            units, rests, notes = changes.plan(os.path.dirname(old), os.path.dirname(new), [(file, file)])
            if notes or any(not u.same_code for u in units) or any(r.names or r.said or r.asides or r.calls or r.order for r in rests):
                how = "tested or named"
            else:
                how, names = verdict(old, new)
                read = {getattr(n, "id", getattr(n, "attr", "")) for t in (tree, ast.parse(text)) for fn in ast.walk(t) if isinstance(fn, FUNCTION)
                        for n in ast.walk(fn) if isinstance(n, (ast.Name, ast.Attribute)) and isinstance(n.ctx, ast.Load)}
                if how == "differs" and names and all(quiet and n not in read for n, quiet in names.items()):
                    how = UNUSED
                if not rests and how != "the same":
                    how = "NOT EVEN LOADED: " + how  # notarefactor would not have imported this file at all
            rows.append((how, did[0], file, did[1]))
    return rows


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--edits", type=int, default=14, help="for each file")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--workers", type=int, default=min(8, os.cpu_count() or 2))
    p.add_argument("--judge", help=argparse.SUPPRESS)
    p.add_argument("files", nargs="*", help="other files than those of the standard library")
    args = p.parse_args()
    if args.judge:
        print(json.dumps(judge(args.judge), default=repr))
        return 0
    home, start = sysconfig.get_paths()["stdlib"], time.time()
    files = args.files or [os.path.join(home, f) for f in sorted(os.listdir(home)) if f.endswith(".py")]
    with concurrent.futures.ProcessPoolExecutor(args.workers) as pool:
        rows = [r for part in pool.map(look_at, files, [args.edits] * len(files), [args.seed] * len(files)) for r in part]
    print("%d edits in %d files, %.0f s" % (len(rows), len({r[2] for r in rows}), time.time() - start))
    for how, n in collections.Counter(r[0] for r in rows).most_common():
        print("  %5d  %s" % (n, how))
    left = [r for r in rows if r[0] not in ("tested or named", "the same", "cannot be imported any more")]
    for row in left:
        print("  ".join(row))
    return any("differs" in r[0] or "NOT EVEN" in r[0] for r in left)


if __name__ == "__main__":
    sys.exit(main())
