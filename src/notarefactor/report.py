"""Say what was found: for a person, for an agent, for a pull request, or as a test file."""
import ast
import os
import re

from . import __version__
from .changes import Note
from .engine import DIFFERENT, IDENTICAL, INTERNAL, SAME, UNTESTED, WEAK

URL = "https://github.com/SinaEstavi/notarefactor"
LABEL = {DIFFERENT: "NOT A REFACTOR", SAME: "no difference found", WEAK: "not enough evidence",
         UNTESTED: "not tested", IDENTICAL: "same code", INTERNAL: "internal change"}


def plural(n, word):
    return "%s %s%s" % (format(n, ","), word, "" if n == 1 else "s")


def evidence(r):
    text = plural(r.runs, "run")
    if r.total:
        text += ", %d/%d branches" % (r.hit, r.total)
    return text


def tally(results):
    count = {}
    for r in results:
        count[r.verdict] = count.get(r.verdict, 0) + 1
    return count


def count(notes, kind):
    return sum(n.kind == kind for n in notes)


def summary(results, notes):
    if not results and not count(notes, Note.DIFFERS):
        return "Nothing was tested." if count(notes, Note.OPEN) + count(notes, Note.BROKEN) else "No changed Python functions to compare."
    n = tally(results)
    parts = []
    if count(notes, Note.DIFFERS):
        parts.append("a public value changed")
    if n.get(DIFFERENT):
        parts.append("%d of %s changed behaviour" % (n[DIFFERENT], plural(len(results), "function")))
    if n.get(SAME):
        parts.append("%d with no difference found" % n[SAME])
    if n.get(IDENTICAL):
        parts.append("%d with the same code" % n[IDENTICAL])
    if n.get(INTERNAL):
        parts.append("%d changed only internally" % n[INTERNAL])
    left = n.get(WEAK, 0) + n.get(UNTESTED, 0)
    if left:
        parts.append("%d not settled" % left)
    if count(notes, Note.OPEN):
        parts.append("and more changed that was not tested")
    text = ", ".join(parts) + "."
    return text[0].upper() + text[1:]


def text(results, notes, color=False):
    def paint(code, s):
        return "\033[%sm%s\033[0m" % (code, s) if color else s
    tone = {DIFFERENT: "1;31", SAME: "32", WEAK: "33", UNTESTED: "33", IDENTICAL: "2", INTERNAL: "36"}
    lines, last = [], None
    width = max([len(r.unit.name) for r in results] + [12])
    for r in results:
        if r.unit.new.file != last:
            last = r.unit.new.file
            lines += ["", paint("1", last)]
        detail = evidence(r) if r.verdict in (DIFFERENT, SAME) else r.why
        if r.unit.reason != "changed":
            detail += ("; " if detail else "") + r.unit.reason
        lines.append("  %s  %s  %s" % (r.unit.name.ljust(width), paint(tone[r.verdict], LABEL[r.verdict]),
                                       paint("2", detail)))
        if r.example:
            for e in [r.example] + r.more:
                lines += ["", "    " + e.call.replace("\n", "\n    "), "      before  " + indent(e.before),
                          "      after   " + paint("1", indent(e.after))]
            lines.append("")
        elif r.notes:
            e = r.notes[0]
            label = "only on unusual input" if e.level == 3 else "detail"
            lines += ["    %s: %s" % (label, e.call), "      before  " + indent(e.before),
                      "      after   " + indent(e.after)]
    lines += [""] + ["  " + n for n in notes] + ([""] if notes else [])
    lines.append(paint("1", summary(results, notes)))
    return "\n".join(lines).lstrip("\n")


def indent(s):
    return s.replace("\n", "\n              ")


def as_dict(results, notes, against):
    left = count(notes, Note.ASIDE) < len(notes) or any(r.verdict in (WEAK, UNTESTED) for r in results)
    def example(e):
        return {"call": e.call, "before": e.before, "after": e.after, "kind": e.kind, "level": e.level}
    return {
        "tool": "notarefactor", "version": __version__, "schema": 1, "against": against,
        # null: no difference was found, but some functions are not settled, or other_changes names something
        "behavior_changed": True if any(r.verdict == DIFFERENT for r in results) or count(notes, Note.DIFFERS) else
        None if left else False,
        "summary": summary(results, notes),
        "functions": [{
            "file": r.unit.new.file, "line": r.unit.new.node.lineno, "function": r.unit.name,
            "verdict": r.verdict, "reason": r.unit.reason, "why": r.why, "runs": r.runs,
            "branches_hit": r.hit, "branches_total": r.total,
            "counterexample": example(r.example) if r.example else None,
            "more_counterexamples": [example(e) for e in r.more],
            "notes": [example(e) for e in r.notes]} for r in results],
        "other_changes": notes}


def markdown(results, notes, against):
    """A block for a pull request description or comment."""
    bad = [r for r in results if r.verdict == DIFFERENT]
    checked = [r for r in results if r.verdict in (SAME, DIFFERENT)]
    runs = sum(r.runs for r in results)
    out = ["### " + ("This is not a refactor" if bad or count(notes, Note.DIFFERS) else "Behaviour check"), ""]
    ran = "ran the old and new versions of %s side by side on %s" % (plural(len(checked), "changed function"), plural(runs, "input")) \
        if checked else "looked at the changes"
    out.append("%s [notarefactor](%s) %s (%s)." % (summary(results, notes), URL, ran, against))
    for r in bad:
        out += ["", "**`%s`** in `%s`" % (r.unit.name, r.unit.new.file), "", "```python"]
        for i, e in enumerate([r.example] + r.more):
            out += ([""] if i else []) + [e.call, "# before: " + e.before.replace("\n", "\n#         "),
                                          "# after:  " + e.after.replace("\n", "\n#         ")]
        out.append("```")
    rest = [r for r in results if r.verdict != DIFFERENT]
    if rest:
        out += ["", "<details><summary>Other functions</summary>", "", "| Function | Result | Evidence |",
                "| --- | --- | --- |"]
        out += ["| `%s` | %s | %s |" % (r.unit.name, LABEL[r.verdict], (evidence(r) if r.verdict == SAME else r.why)
                                        .replace("|", "\\|")) for r in rest]
        out += ["", "</details>"]
    if notes:
        out += [""] + ["- " + n for n in notes]
    out += ["", "No difference found is evidence, not proof."]
    return "\n".join(out)


STANDARD = {
    "SimpleNamespace": "types", "Decimal": "decimal", "Fraction": "fractions", "Path": "pathlib",
    "OrderedDict": "collections", "deque": "collections", "UUID": "uuid", "StringIO": "io", "BytesIO": "io"}


def tests(results, proven):
    """Pytest tests that hold the OLD behaviour for every counterexample.

    ``proven`` runs the drafts on both versions, with the real clock and real chance, and returns
    the ones that pass on the old version and fail on the new one. Only those are written.
    Without any, there is nothing to write and the answer is None.
    """
    out, left, drafts, used = [], [], [], set()
    for n, r in enumerate(results):
        for i, e in enumerate([r.example] + r.more if r.verdict == DIFFERENT else []):
            drafts.append((n, i, e, one_test(r.unit, e)))
    good = proven([(n, i, body) for n, i, _, body in drafts if body is not None])
    for n, i, e, body in drafts:
        unit = results[n].unit
        if (n, i) in good:
            title = unique(re.sub(r"\W+", "_", unit.new.module + "_" + unit.name).strip("_").lower(), used)
            needs = ", ".join(n for n in ("capsys", "monkeypatch") if n + "." in "".join(body))
            out += ["", "", "def test_%s(%s):" % (title, needs)] + ["    " + line for line in body]
        else:
            left += ["# %s: %s" % (unit.name, e.call.replace("\n", "; ")),
                     "#   before: " + e.before.replace("\n", " "), "#   after:  " + e.after.replace("\n", " ")]
    if not good:
        return None
    head = ['"""How the old code behaved, recorded by notarefactor (%s).' % URL, "",
            "Each test passed on the old version and fails on the new one. Delete a test if that",
            "change was intended.", '"""']
    if any("pytest." in line for line in out):
        head += ["import pytest"]
    if left:
        out += ["", "", "# Also different, but not something a short test can hold on to:"] + left
    return "\n".join(head + out) + "\n"


def unique(name, used):
    """The name, with a number if it is taken: a second test of the same name would replace the first."""
    free, n = name, 1
    while free in used:
        n += 1
        free = "%s_%d" % (name, n)
    used.add(free)
    return free


def one_test(unit, e):
    """The lines of one test, or None when the difference cannot be written as a short assertion."""
    wire, before, after, qual = e.raw["wire"], e.raw["before"], e.raw["after"], unit.new.qual
    names = qual.split(".")
    if names[-1] in ("__init__", "__new__", "__post_init__"):
        names = names[:-1]

    def call(step):
        return "(%s)" % ", ".join(step[0] + ["%s=%s" % kv for kv in step[1].items()])

    world = wire.get("world") or {"env": {}, "argv": [], "stdin": ""}
    setup = ["monkeypatch.setenv(%r, %r)" % pair for pair in world["env"].items()]
    setup += ["monkeypatch.setattr('sys.argv', %r)" % (["program"] + world["argv"])] * bool(world["argv"])
    setup += ["monkeypatch.setattr('sys.stdin', io.StringIO(%r))" % world["stdin"]] * bool(world["stdin"])
    if wire["self"] is not None:
        setup += ["obj = " + wire["self"]] + ["obj.%s%s" % (s["m"], call((s["a"], s["k"]))) for s in wire.get("prep", ())]
        subject = "obj." + names[-1]
    else:
        subject = ".".join(names)
    args, kwargs, check = list(wire["args"]), dict(wire["kwargs"]), []
    if e.kind == "argument":
        # Keep a name for every argument, so the test can look at it afterwards.
        given = [("arg%d" % (i + 1), a) for i, a in enumerate(args)] + list(kwargs.items())
        setup += ["%s = %s" % pair for pair in given]
        held = {i: v for i, v in before.get("mv", ())}
        for i, (name, a) in enumerate(given):
            text = re.match(r"(?:StringIO|BytesIO)\(text=(.*)\)$", held.get(i, ""), re.S)
            if text and _literal(text.group(1)):
                check.append("assert %s.getvalue() == %s" % (name, text.group(1)))
            elif _literal(held.get(i, a)):
                check.append("assert %s == %s" % (name, held.get(i, a)))
            elif i in held:
                return None
        args, kwargs = [name for name, _ in given[:len(args)]], {k: k for k in kwargs}
    main = subject + ("" if wire["self"] is not None and _is_property(unit) else call((args, kwargs)))
    if isinstance(unit.new.node, ast.AsyncFunctionDef):
        main = "asyncio.run(%s)" % main
    if e.kind in ("effect", "files", "hang", "log", "when") or "files" in before or "f" in before \
            or before.get("v", "").endswith("..."):
        return None
    if e.kind == "calls":
        said = before.get("calls") or []
        if not all(map(_literal, (text for c in said for text in c[4]))) or "Mock(" in str(wire) or any(c[6] for c in said):
            return None
        setup.insert(0, "calls = []")
        names = wire.get("names", [])
        args = [noting(a, names[i] if i < len(names) else "args[%d]" % i) for i, a in enumerate(args)]
        kwargs = {k: noting(a, k) for k, a in kwargs.items()}
        setup = [re.sub(r"^obj = (.*)", lambda m: "obj = " + noting(m.group(1), "self"), line, flags=re.S) for line in setup]
        main = subject + ("" if wire["self"] is not None and _is_property(unit) else call((args, kwargs)))
        main = "asyncio.run(%s)" % main if isinstance(unit.new.node, ast.AsyncFunctionDef) else main
        first = [len(c[4]) - len(c[5]) for c in said]
        check = ["assert calls == [%s]" % ", ".join("(%r, (%s), {%s})" % (
            c[0], "".join(text + ", " for text in c[4][:n]).strip(), ", ".join("%r: %s" % pair for pair in zip(c[5], c[4][n:])))
            for c, n in zip(said, first))]
    elif e.kind == "output":
        if "0x" in before.get("o", "") or "<project>" in before.get("o", ""):
            return None
        check = ["assert capsys.readouterr().out == %r" % before.get("o", "")]
    elif e.kind == "state":
        mine, theirs = before.get("s") or {}, after.get("s") or {}
        held = [(k, v[1]) for k, v in mine.items() if k.isidentifier() and (k not in theirs or theirs[k][0] != v[0])
                and _literal(v[1])]
        if not held:
            return None
        target = "obj" if wire["self"] is not None else "result"
        main = main if target == "obj" else "result = " + main
        check = ["assert %s.%s == %s" % (target, k, v) for k, v in held]
    if before["k"] == "exc":
        body = ["with pytest.raises(Exception) as error:", "    " + main,
                "assert type(error.value).__name__ == %r" % before["x"]] + check
    elif e.kind in ("argument", "output", "state", "calls"):
        body = [main] + check
    elif e.kind == "later":
        then, step = before["then"], wire["post"]
        again = "obj.%s%s" % (step["m"], call((step["a"], step["k"])))
        if then["k"] == "exc":
            body = [main, "with pytest.raises(Exception) as error:", "    " + again,
                    "assert type(error.value).__name__ == %r" % then["l"]]
        elif _literal(then["v"]):
            body = [main, "assert %s == %s" % (again, then["v"])]
        else:
            return None
    elif _literal(re.sub(r"^frozenset\((.*)\)$", r"\1", before["v"], flags=re.S)):
        body = ["assert %s == %s" % (main, before["v"])]
    elif after["k"] != "ret":
        body = [main]
    elif not before["v"].startswith(("<", "iterator over", "a function")) and "0x" not in before["v"]:
        body = ["assert repr(%s) == %r" % (main, before["v"])]
    else:
        return None
    lines = setup + body
    code = "\n".join(lines)
    if "_blank(" in code or "<project>" in code or "nan" in before.get("v", ""):
        return None
    wanted = {names[0]: unit.new.module} if wire["self"] is None else {}
    for name, module in list(e.raw["names"].items()) + list(STANDARD.items()):
        if re.search(r"(?<![\w.'\"])%s\b" % name, code):
            wanted.setdefault(name, unit.new.module if module.startswith("nar_") else module)
    imports = {}
    for name, module in wanted.items():
        imports.setdefault(module, []).append(name)
    head = ["import %s" % m for m in ("asyncio", "datetime", "io") if re.search(r"(?<!['\"\w])%s\." % m, code)]
    head += ["from %s import %s" % (module, ", ".join(sorted(group))) for module, group in sorted(imports.items())]
    return head + lines


def noting(text, name):
    """The same argument, but every function in it writes down in ``calls`` what it is called with."""
    class Noting(ast.NodeTransformer):
        def __init__(self):
            self.name = name

        def visit_keyword(self, node):
            was, self.name = self.name, self.name + "." + node.arg
            node.value, self.name = self.visit(node.value), was
            return node

        def visit_Lambda(self, node):
            note = ast.parse("calls.append((%r, a, k))" % self.name, mode="eval").body
            nothing = isinstance(node.body, ast.Constant) and node.body.value is None
            node.body = note if nothing else ast.Subscript(ast.Tuple([note, node.body], ast.Load()), ast.Constant(1), ast.Load())
            return node
    return ast.unparse(ast.fix_missing_locations(Noting().visit(ast.parse(text, mode="eval")))) if "lambda" in text else text


def _is_property(unit):
    return any(getattr(d, "id", getattr(d, "attr", "")) in ("property", "cached_property")
               for d in unit.new.node.decorator_list)


def _literal(text):
    try:
        ast.literal_eval(text)
        return True
    except (ValueError, SyntaxError, MemoryError, RecursionError, TypeError):
        return False


def wants_color(stream):
    return stream.isatty() and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"
