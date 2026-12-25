"""The search: throw the same inputs at both versions until they disagree."""
import ast
import collections
import concurrent.futures
import dataclasses
import functools
import json
import os
import queue
import random
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from . import changes, shapes, values

WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "worker.py")
# Exceptions that mean "this input was never supported", not "this is what the function does".
GARBAGE = {"TypeError", "AttributeError", "RecursionError", "MemoryError", "NameError", "UnboundLocalError",
           "OverflowError", "MissingPackage", "NotImplementedError"}
KEEP_ENV = {"PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "VIRTUAL_ENV", "PYTHONHOME", "SYSTEMROOT",
            "DJANGO_SETTINGS_MODULE", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "PYTHONUSERBASE"}

DIFFERENT, SAME, WEAK, UNTESTED, IDENTICAL, INTERNAL = \
    "different", "same", "weak", "untested", "identical", "internal"
NEW = "new"  # the old version has nothing under this name: not in the report


NO_ATTRIBUTE = re.compile(r"AttributeError: (?:(module) |type object )?'(?:[\w.]+\.)?(\w+)'(?: object)? has no attribute")
TWO_SIDED = {"__%s__" % n for n in "eq ne lt le gt ge add sub mul truediv floordiv mod and or xor".split()}


@dataclasses.dataclass
class Options:
    runs: int = 2000
    seconds: float = 6.0
    limit: float = 1.0
    seed: int = 0
    jobs: int = 0
    old_python: str = sys.executable
    new_python: str = sys.executable
    sandbox: bool = True
    originals: tuple = (None, None)  # for each version, the real folders that lead to code of the project


@dataclasses.dataclass
class Example:
    call: str
    before: str
    after: str
    kind: str
    level: int
    raw: dict = dataclasses.field(default_factory=dict, repr=False)


@dataclasses.dataclass
class Result:
    unit: changes.Unit
    verdict: str
    example: Example = None
    more: list = dataclasses.field(default_factory=list)
    notes: list = dataclasses.field(default_factory=list)
    why: str = ""
    runs: int = 0
    returned: int = 0
    hit: int = 0
    total: int = 0
    seconds: float = 0.0


def _mac_sandbox(box):
    quoted = os.path.realpath(box).replace("\\", "\\\\").replace('"', '\\"')
    return ["sandbox-exec", "-p", "(version 1)(allow default)(deny network*)(deny process-fork)(deny signal)(allow signal (target self))"
            '(deny file-write*)(allow file-write* (subpath "%s") (literal "/dev/null"))' % quoted]


def sandbox_command(command, box):
    """A second wall around the worker, enforced by the operating system when it can be."""
    if sys.platform == "darwin" and _works("sandbox-exec"):
        return _mac_sandbox(box) + command
    if sys.platform.startswith("linux") and _works("bwrap"):
        return ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--bind", box, box,
                "--unshare-net", "--unshare-pid", "--die-with-parent"] + command
    return command


def sandbox_name():
    """The system sandbox in use, or None when only the checks inside Python are left."""
    return {"sandbox-exec": "sandbox-exec", "bwrap": "bwrap"}.get(sandbox_command([""], "/")[0])


_PROBES = {
    "sandbox-exec": lambda: _mac_sandbox("/") + ["/usr/bin/true"],
    "bwrap": lambda: ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-net", "--unshare-pid", "true"],
}
_WORKING = {}


def _works(name):
    """Whether we may use this sandbox here. Inside another one (a coding agent on macOS, many containers) we may not."""
    if name not in _WORKING:
        _WORKING[name] = bool(shutil.which(name)) and subprocess.run(
            _PROBES[name](), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    return _WORKING[name]


class Stopped(BaseException):
    """The program was told to stop."""


class Side:
    """One worker process running one version."""
    running, stopped = set(), False

    def __init__(self, options, new, root, place, hashseed=0, **more):
        self.options, self.hashseed = options, hashseed
        self.python = options.new_python if new else options.old_python
        self.box = tempfile.mkdtemp(prefix="notarefactor-")
        # The worker puts PYTHONPATH on its path itself, once it has its own imports: the project may have a json.py.
        paths = [os.path.abspath(p) for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
        self.config = dict({"root": root, "file": place.file, "module": place.module, "import_root": place.import_root,
                            "targets": {}, "marks": [], "names": [], "left": False, "limit": options.limit, "box": self.box, "path": paths,
                            "originals": options.originals[::-1] if new else options.originals}, **more)
        self.process = None
        self.ready = None

    @classmethod
    def stop_all(cls):
        """End every worker. Whoever waits for one gets Stopped, and cleans up on the way out."""
        cls.stopped = True
        for side in list(cls.running):
            side.process.kill()

    def start(self):
        if Side.stopped:
            raise Stopped()
        env = {k: v for k, v in os.environ.items() if k in KEEP_ENV}
        # Not UTC: datetime.now() and datetime.utcnow() must not look the same. A generated test has to work where the person is.
        zone = {k: v for k, v in os.environ.items() if k == "TZ"} if "tests" in self.config else {"TZ": "<+0530>-5:30"}
        env.update(zone, PYTHONHASHSEED=str(self.hashseed), PYTHONBREAKPOINT="0", PYTHONIOENCODING="utf-8",
                   PYTHONDONTWRITEBYTECODE="1", TMPDIR=self.box, PYTHONWARNINGS="ignore")
        command = [self.python, WORKER, json.dumps(self.config)]
        if self.options.sandbox:
            command = sandbox_command(command, self.box)
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, env=env, cwd=self.box)
        Side.running.add(self)
        self.lines = queue.Queue()
        threading.Thread(target=self._read, args=(self.process, self.lines), daemon=True).start()

    @staticmethod
    def _read(process, lines):
        for line in process.stdout:
            lines.put(line)
        lines.put(None)

    def wait_ready(self):
        line = self._next(60)
        self.ready = json.loads(line) if line else {
            "ok": False, "error": "the interpreter stopped while importing the module"
            if line is None else "importing the module took more than a minute"}
        return self.ready

    def _next(self, timeout):
        """One line, None at the end of the stream, or False when time ran out."""
        try:
            return self.lines.get(timeout=timeout)
        except queue.Empty:
            return False

    def send(self, calls):
        try:
            self.process.stdin.write("".join(json.dumps(c) + "\n" for c in calls).encode())
            self.process.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass

    def collect(self, calls):
        """Results for the calls already sent. A call that kills or freezes the worker is
        reported as such and the rest continue in a new worker."""
        results = []
        while len(results) < len(calls):
            line = self._next(self.options.limit * 8 + 15)
            if line:
                results.append(json.loads(line))
                continue
            results.append({"k": "hang", "v": "stopped responding", "c": [], "p": []} if line is False else
                           {"k": "crash", "v": "the interpreter stopped", "c": [], "p": []})
            self.stop()
            self.start()
            if not self.wait_ready().get("ok"):
                results += [{"k": "crash", "v": "cannot restart", "c": [], "p": []}] * (len(calls) - len(results))
                break
            self.send(calls[len(results):])
        return results

    def stop(self):
        Side.running.discard(self)
        if self.process is not None:
            self.process.kill()
            self.process.wait()
            for pipe in (self.process.stdin, self.process.stdout):
                try:
                    pipe.close()
                except OSError:
                    pass

    def close(self):
        self.stop()
        changes.remove_tree(self.box)


class Pair:
    """Both versions of one module, running side by side."""

    def __init__(self, old_root, new_root, places, units, options, hashseed=0, names=(), moved=None, parts=((), ()), **more):
        watch = [sorted(changes.variables(u.old) | changes.variables(u.new)) for u in units]
        self.old, self.new = (Side(options, new, root, places[new], hashseed, targets={
            (u.new if new else u.old).qual: w for u, w in zip(units, watch)}, names=list(names), moved={} if new else moved or {},
            marks=[part for u in units for part in u.parts[new]] + list(parts[new]), **more)
            for new, root in enumerate((old_root, new_root)))
        try:
            self.old.start(), self.new.start()
            self.old.wait_ready(), self.new.wait_ready()
        except BaseException:
            self.close()
            raise

    def run(self, unit, calls):
        how = dict({"as": self.old.ready["info"][unit.old.qual]["kind"]}, **{"twice": True} if unit.twice else {})
        a = [dict(c, target=unit.old.qual, **how) for c in calls]
        b = [dict(c, target=unit.new.qual, **how) for c in calls]
        self.old.send(a), self.new.send(b)
        out = []
        for one, two in zip(self.old.collect(a), self.new.collect(b)):
            if one.get("g") or two.get("g"):  # a variable that only one version has cannot be compared
                before, after = (side.ready["watched"][place.qual] for side, place in ((self.old, unit.old), (self.new, unit.new)))
                fair = {k for k in {**one.get("g", {}), **two.get("g", {})} if k.startswith(EVERYWHERE) or (k in before) == (k in after) and (
                    k in before or changes.public(k) or k in one.get("g", ()) and k in two.get("g", ()))}
                for r in (one, two):
                    r["g"] = {k: v for k, v in r.get("g", {}).items() if k in fair}
            out.append((one, removed_method(unit, two)))
        return out

    def close(self):
        self.old.close(), self.new.close()


# ------------------------------------------------------------------ judging two results
#
# What one call can tell, by how it ended in the old version (down) and in the new one (across).
# "blocked": it let the refusal of a side effect through. "missing": it needs a package that is not
# installed. "no input": the arguments could not be built, or a stand-in object lacked a field.
#
#   old \ new     returned   raised     blocked    hang/crash  missing  no input
#   returned      evidence   differs    differs    differs     lost     nothing
#   raised        differs    compared   differs    differs     lost     nothing
#   blocked       differs    effects    effects    differs     lost     nothing
#   hang/crash    note       note       note       note        nothing  nothing
#   missing       lost       lost       lost       nothing     nothing  nothing
#   no input      nothing    nothing    nothing    nothing     nothing  nothing
#
# evidence  the only calls that count towards "same", see Search.run
# compared  a difference unless it is the same error, but never a reason to say "same"
# effects   a difference unless both tried the same thing; behind the wall nothing was seen
# note      the old version could not handle this input either (also when it raised one of GARBAGE)
# lost      one version answered and the other could not be run: never "same", see unanswered().
#           Two versions that need different packages are lost to each other as well.
# nothing   nothing was learned, and nothing is held against the change

def unanswered(a, b):
    """Why one version could not be run on a call that the other one could answer, or None."""
    for label, r, other in (("new", b, a), ("old", a, b)):
        if r["k"] == "missing" and (other["k"] in ("ret", "exc") and other.get("x") not in GARBAGE or
                                    other["k"] == "missing" and r["v"].split(".")[0] != other["v"].split(".")[0]):
            return "the %s version needs %s, which is not installed" % (label, r["v"])
    return None


def compare(a, b):
    """None when both versions did the same, else (level, kind).

    1  the old version returned, or was stopped by our wall, and the new one does something else
    2  a deliberate error appeared, disappeared or changed type, or what was done before it is another thing
    3  only on input the old version could not handle anyway
    4  detail: 1 against 1.0, list against tuple, dict order, wording of errors, logs, warnings, waiting time, the same
       object or a copy of it, private fields, environment variables that are looked for. Some of these leave the question
       open, see OPEN_DETAILS
    """
    ka, kb = a["k"], b["k"]
    if {ka, kb} & {"missing", "setup", "gap"}:
        return None  # nothing was learned about this function (a constructor is tested by itself)
    if ka in ("hang", "crash"):
        return None if kb == ka else (3, "hang")
    if ka == "ret":
        level = 1
        if kb != "ret":
            return 1, {"exc": "raises", "hang": "hangs", "crash": "crashes"}.get(kb, "raises")
        if a.get("aw") != b.get("aw"):
            return 1, "awaited"
        if a["d"] != b["d"] and a["l"] != b["l"] and not ("t" in a and "t" in b and alike(a["t"], b["t"])):
            return 1, "value"
    else:
        wall = a["x"] == "EffectBlocked"  # it did not decide to stop here, we did
        level = 1 if wall else 3 if a["x"] in GARBAGE else 2
        if (wall or b.get("x") == "EffectBlocked") and (a.get("f") != b.get("f") or kb == "ret"):
            return level, "effect"
        if kb != "exc" or a["x"] != b["x"] and a["x"] not in b.get("mro", ()):  # who catches the old error also catches a special kind of it
            return level, {"ret": "returns", "exc": "error", "hang": "hangs"}.get(kb, "error")
    left, asked = left_behind(a, b), given_change(a, b)
    if left or asked == "calls":
        return level, left or asked
    if ka == "exc" and said_change(a, b):
        return level, "code"
    if ka == "exc" and (a.get("aw") != b.get("aw") or a.get("got") != b.get("got")):
        return level, "when"
    for field, kind in (("hash", "hash"), ("same", "equality")):
        if None not in (a.get(field), b.get(field)) and a[field] != b[field]:
            return level, kind
    if level < 3 and private_change(a, b):
        return 4, "private"
    if asked == "fewer":
        return 4, asked
    for field, kind in (("q", "environment"), ("kept", "kept"), ("nm", "name"), ("x", "message"), ("v", "message") if ka == "exc" else ("d", "detail"),
                        ("at", "late"), ("e", "log"), ("lg", "logged"), ("w", "warning"), ("own", "identity")):
        if a.get(field) != b.get(field):
            return 4, kind
    if ka == "exc" and a["says"].get("") != b["says"].get(""):
        return 4, "message"
    if asked:
        return 4, asked
    return (4, "waiting") if abs(a.get("z", 0) - b.get("z", 0)) > 0.005 else None


def left_behind(a, b):
    """What a call did apart from giving something back or raising an error: the first kind that differs."""
    if state_change(a, b):
        return "state"
    for field, kind in (("m", "argument"), ("f", "effect"), ("files", "files"), ("o", "output")):
        if a.get(field) != b.get(field):
            return kind
    if any(changes.public(k) for k in module_change(a, b)):
        return "module"
    for field, kind in (("then", "later"), ("again", "again")):
        after, then = a.get(field), b.get(field)
        if after and then and (after["k"], after["l"]) != (then["k"], then["l"]) \
                and not any(t["k"] == "exc" and t["l"] in GARBAGE for t in (after, then)):
            return kind
    return ""


LOG_CALL = re.compile(r"log\w*\.(debug|info|warn|warning|error|exception|critical|log)$", re.I)


def given_change(a, b):
    """How the use of the functions differs that both versions were given: "calls" if one of them is asked for something else.
    "fewer" if only one version makes a certain call, and looks at what it returns: that may just be one it can do without.
    "often" if only the order or the number of such calls differs, or a line that it logs."""
    old, new = a.get("calls") or [], b.get("calls") or []
    if old == new:
        return ""
    alone = {row[0] for row in old + new if row[1]}  # these are called for what they do, so each time counts, and the order too

    def rows(calls, wanted):
        return [(r[0], r[2]) for r in calls if (r[0] in alone) == wanted and not LOG_CALL.search(r[0])]
    was, now = set(rows(old, False)), set(rows(new, False))
    if rows(old, True) != rows(new, True) or was - now and now - was:
        return "calls"
    return "fewer" if was != now else "often"


def private_change(a, b):
    was, now, old, new = (r.get(k) or {} for k in ("i0", "i") for r in (a, b))
    return module_change(a, b, 2) or any(now.get(k) == was.get(k) and k in new and new[k] != v for k, v in old.items()) \
        or "h" in a and "h" in b and a["d"] != b["d"] and hidden_change(a["h"], b["h"])


# These details leave the question open: a call shows them, but not what they lead to.
OPEN_DETAILS = {
    "fewer": "only one version makes a certain call of a function that it is given, and what that call is for was not tested",
    "kept": "only one version gives everybody the very same object, and then a caller who changes it changes it for the others",
    "name": "the function it returns has another __name__, and what depends on that was not tested",
    "private": "a private field differs, but nothing public showed it",
}


def alike(a, b):
    """Equal, except that objects on the new side may have more to offer."""
    if a == b:
        return True
    if not isinstance(a, list) or not isinstance(b, list) or a[:1] != b[:1] or len(a) != len(b):
        return False
    if a[:1] == ["o"]:
        new = dict((k, v) for k, v in b[2])
        return a[1] == b[1] and all(alike(v, new[k]) if k in new else k[:1] == "." for k, v in a[2])
    return all(alike(x, y) for x, y in zip(a, b))


def hidden_change(a, b):
    """A private field that both versions have, with another value in it."""
    if a == b or not isinstance(a, list) or not isinstance(b, list):
        return False
    if a[:1] == ["o"] == b[:1]:
        new = dict((k, v) for k, v in b[2])
        return any(k in new and (new[k] != v if k.startswith("_") else hidden_change(v, new[k])) for k, v in a[2])
    return len(a) == len(b) and any(hidden_change(x, y) for x, y in zip(a, b))


def steady(a, again, b):
    """Is b the same as a, wherever a is the same after another roll of the dice?"""
    if a == again:
        return alike(a, b)
    if all(isinstance(x, list) for x in (a, again, b)) and len(a) == len(again) == len(b):
        if a[0] == again[0] == b[0] and a[0] in ("s", "v"):  # text and dates: the length of a token, a time with or without its zone
            forms = [[re.sub(r"\d+" if x[0] == "v" else r"\w", "0", part) for part in x] for x in (a, again, b)]
            return forms[0] != forms[1] or forms[0] == forms[2]
        return all(steady(x, y, z) for x, y, z in zip(a, again, b))
    return True


def state_change(a, b):
    """Public attributes that ended up different (an attribute only the new version has is fine)."""
    old, new, was, now = a.get("s") or {}, b.get("s") or {}, a.get("s0") or {}, b.get("s0") or {}
    # An attribute that was already different before the call is the constructor's doing.
    return [k for k, v in old.items() if (k not in new or new[k][0] != v[0]) and was.get(k) == now.get(k)]


EVERYWHERE = ("os.", "sys.", "logging.", "random.", "decimal.", "warnings.", "signal.")  # these are always watched, see worker.SETTINGS


def module_change(a, b, part=0):
    """The variables outside of the function that the call left different: public ones, or with ``part=2`` also what is
    private inside of them."""
    old, new = a.get("g") or {}, b.get("g") or {}
    return [k for k in {**old, **new} if (old[k][part] if k in old else 0) != (new[k][part] if k in new else 0)]


def removed_method(unit, result):
    """A stand-in object that lacks a field is our doing. One that lacks a method which only the old class has is not."""
    if result["k"] != "gap":
        return result
    name = "%s.%s" % (unit.old.qual.rpartition(".")[0], result["need"][1])
    old, new = unit.old.source, unit.new.source
    if name not in old.homes or name in new.homes:
        return result
    return {"k": "exc", "x": "AttributeError", "mro": ["AttributeError", "Exception", "BaseException"], "says": result.get("says", {}),
            "v": "AttributeError: " + result["v"], "c": result.get("c", []), "p": []}


def said_change(a, b):
    """What an error tells a program and now tells it differently. A field that only the new version has is fine."""
    return [k for k, v in a["says"].items() if k and b["says"].get(k, [None])[0] != v[0]]


def same_every_time(r, level):
    """The part of an answer that must not change from run to run. The private fields of an object may: a stored
    hash is another number in every process."""
    def first(table):
        return sorted((k, v[0]) for k, v in (table or {}).items())
    return json.dumps([r.get(k) for k in ("k", "d" if level > 2 else "l", "x", "m", "f", "files", "o", "e")] + [
        first(r.get(k)) for k in ("s", "g", "says")] + [(t["k"], t["l"]) for t in (r.get("then"), r.get("again")) if t] + [
        [c[0], c[3 if level > 2 else 2]] for c in r.get("calls") or ()])


def oddness(kind, b):
    """Prefer showing a wrong value over a crash on an input nobody would pass."""
    if b.get("x") in GARBAGE:
        return 2
    return 1 if kind in ("output", "raises", "error", "returns") else 0


def describe(result, other, kind):
    """What to print for one side, given which part differs."""
    text = {"ret": "returns %s", "exc": "raises %s", "hang": "hangs (%s)", "crash": "crashes (%s)",
            "setup": "cannot be called: %s"}.get(result["k"], "%s") % result.get("v", "")
    if result.get("x") == "EffectBlocked":
        text = "tries to " + "; ".join("%s %s" % tuple(e) for e in result.get("f", []))
        if kind == "error":
            return text + ", and lets the error through when that fails"
        if kind == "effect":
            return text
    if kind == "awaited":
        return "returns %s%s" % (result["aw"] and result["aw"] + " that gives ", result["v"])
    if kind == "module":
        names = [k for k in module_change(result, other) if changes.public(k)]
        return text + ", and then " + ", ".join(
            "%s is %s" % (k, result["g"][k][1]) if k in result["g"] else k + " is as it was" for k in names[:4])
    if kind == "identity":
        return text + (", the very object it was given" if result["own"] else ", not the object it was given")
    if kind == "kept":
        return text + (", and keeps it: the next call may give the same object" if result.get("kept") else ", a new one for every call")
    if kind == "name":
        return "returns a function %s" % ("called " + result["nm"] if result.get("nm") else "that is only known by its place inside")
    if kind == "late":
        return text + (", and is busy before anyone reads it" if any(result["at"]) else ", and does nothing before someone reads it")
    if kind == "when":
        return (("returns %s that " % result["aw"] if result["aw"] else "") + text + (" after it gave " + result["got"] if result.get("got") else "")
                + ("" if result["aw"] or other["aw"] == "" else " at once"))
    if kind == "logged":
        return text + (", logs " + "; ".join(result["lg"][:5]) if result.get("lg") else ", logs nothing")
    if kind == "environment":
        return text + ", looks for the environment variable " + (", ".join(result["q"]) or "no more")
    if kind == "waiting":
        return text + ", waits %g s" % round(result["z"], 3)
    if kind == "argument":
        if result.get("mv"):
            return text + ", and changes its argument to " + "; ".join(v for _, v in result["mv"])
        return text + ", argument left as it was"
    if kind == "state":
        mine, theirs = result.get("s") or {}, other.get("s") or {}
        parts = ["%s is %s" % (k, v[1]) for k, v in mine.items() if k in theirs and theirs[k][0] != v[0]] \
            + ["%s is gone" % k for k in theirs if k not in mine]
        return text + ", and then " + (", ".join(parts[:4]) or "nothing else changed")
    if kind in ("later", "again"):
        then = result["then" if kind == "later" else "again"]
        return text + (", and the next call " if kind == "later" else ", and in the end " if "then" in result else ", and the second time ") \
            + ("returns " if then["k"] == "ret" else "raises ") + then["v"]
    if kind == "code":
        said = ["%s%s" % ("" if k.isdigit() else k + " ", result["says"][k][1] if k in result["says"] else "is gone")
                for k in said_change(result, other) or said_change(other, result)]
        return text + (" (%s)" % ", ".join(said[:4]) if result["v"] == other["v"] else "")
    if kind in ("calls", "fewer", "often"):
        told = ["%s(%s)%s" % (c[0], ", ".join(by_name(c)), c[6] and " and makes the answer " + c[6]) for c in result.get("calls") or ()]
        return text + (", and calls " + ", ".join(told[:12]) + ", ..." * (len(told) > 12) if told else ", and calls nothing that it was given")
    if kind == "hash":
        return text + (", which can be put into a set" if result["hash"] else ", which cannot be hashed or put into a set")
    if kind == "equality":
        return text + (", equal to a copy of itself" if result["same"] else ", not equal to a copy of itself")
    if kind == "effect":
        effects = "; ".join("%s %s" % tuple(e) for e in result.get("f", []))
        return text + (", and tries to " + effects if effects else ", no side effect")
    if kind == "files":
        files = ["%s (%s)" % (f[0], ", ".join(["%d bytes" % f[2]] * (f[3][:2] != "a ") + [f[3]] * bool(f[3]))) for f in result.get("files", [])]
        return text + ", writes " + (", ".join(files) if files else "nothing")
    if kind == "private":
        return text + " (a private field differs)"
    if kind == "warning":
        return text + ", warns " + ("; ".join(result["w"]) if result.get("w") else "nothing")
    if kind in ("output", "log"):
        said = result.get("o" if kind == "output" else "e")
        return text + (", prints " + repr(said)[:300] if said else ", prints nothing")
    return text


INNER = {"made", "silent", "cut"}  # see worker.INNER


def by_name(call):
    """The arguments of a call as they were written: x, y=1."""
    first = len(call[4]) - len(call[5])
    return call[4][:first] + ["%s=%s" % pair for pair in zip(call[5], call[4][first:])]


# ------------------------------------------------------------------------- one function


class Search:
    def __init__(self, unit, pair, sites, options, suspects=()):
        self.unit, self.pair, self.options = unit, pair, options
        self.rng = random.Random("%s:%s" % (options.seed, unit.name))
        old, new = unit.old, unit.new
        self.info = pair.old.ready["info"].get(old.qual, {})
        self.info_new = pair.new.ready["info"].get(new.qual, {})
        literals = dict.fromkeys(old.source.literals(old.node) + new.source.literals(new.node))
        self.make = values.Maker(self.rng, literals, any(changes.uses(p.node, {"type", "__class__"}) for p in (old, new)))
        self.shapes = self._shapes(old, new)
        code = [part for p in (old, new) for part in changes.code_behind(p)]
        for text in values.samples(code, self.rng):
            self.make.learn(text)
        self.make.errors = changes.expected(code)
        self.flags = sorted({n.value for part in code for call in ast.walk(part) if isinstance(call, ast.Call) for n in call.args
                             if isinstance(n, ast.Constant) and type(n.value) is str and re.match(r"--?\w[\w-]*$", n.value)})
        self.wants = set()  # what calls looked for around them: "env:NAME", "argv", "stdin"
        self.sites = sites
        self.setup_failures, self.made, self.known, self.chance, self.shaky, self.unshown = 0, 0, {}, False, False, False
        self.answers, self.starts = set(), set()
        self.dice = False  # does it look at the clock, or draw random numbers?
        self.stand_in = self._stand_in_possible()
        self.knows_nan = any(map(changes.knows_nan, (old.node, new.node)))
        me = unit.old.qual.rsplit(".", 1)[-1]
        self.helpers = [n for n in self.info.get("siblings", {}) if n in self.info_new.get("siblings", {})
                        and (n == me or n not in suspects)]
        self.lines = [{i for k, i in side.ready.get("marks", {}).items() if k[0] == "s"} for side in (pair.old, pair.new)]
        self.queue = collections.deque()
        self.corpus, self.tried, self.covered, self.outcomes = [], set(), set(), set()

    def _stand_in_possible(self):
        """An object made without its constructor has guessed fields. That is only fair when both
        versions fill and read the same ones."""
        def fields(place):
            return {n.attr for n in ast.walk(place.node) if isinstance(n, ast.Attribute)
                    and isinstance(n.value, ast.Name) and n.value.id == "self" and n.attr.startswith("_")}

        def init(place):
            node = place.source.functions.get(place.qual.rsplit(".", 1)[0] + ".__init__")
            return node and changes.fingerprint(node)
        return fields(self.unit.old) == fields(self.unit.new) and init(self.unit.old) == init(self.unit.new)

    def _shapes(self, old, new):
        def functions(source):
            return {q.rsplit(".", 1)[-1]: n for q, n in source.functions.items()}
        merged = shapes.infer(old.node, functions(old.source), old.source.constants)
        for name, shape in shapes.infer(new.node, functions(new.source), new.source.constants).items():
            merged.setdefault(name, shape).absorb(shape)
        return merged

    # -- building calls
    def params(self):
        newer = {p["name"]: p for p in self.info_new.get("params", [])}
        for p in self.info.get("params", []):
            other = newer.get(p["name"], {})
            yield p, p["spec"] or other.get("spec")

    def value(self, p, spec):
        shape = self.shapes.get(p["name"])
        if self.info["kind"] == "method":
            known = self.familiar(spec, shape)
            if known:
                return known
        if spec:
            return self.make.typed(spec, shape)  # a type hint is a promise: never break it
        return self.make.shaped(shape or shapes.Shape())

    def familiar(self, spec, shape):
        """For objects that remember: draw from two or three values, so that calls meet each other."""
        if not self.helpers or self.rng.random() < 0.4:
            return None
        kind = spec["t"] if spec else max(shape.votes, key=shape.votes.get) if shape is not None and shape.votes else "any"
        few = {"int": [0, 1, 2], "num": [0, 1, 2], "str": ["a", "b", ""], "any": ["a", "b", 1]}.get(kind)
        return values.lit(self.rng.choice(few)) if few else None

    def step(self):
        """A call to another method of the same object, never one that is itself under suspicion."""
        name = self.rng.choice(self.helpers)
        node = self.unit.old.source.functions.get(self.unit.old.qual.rsplit(".", 1)[0] + "." + name)
        guesses = self.known.setdefault(name, shapes.infer(node, {}, self.unit.old.source.constants) if node else {})
        args, kwargs = [], {}
        for p in self.info["siblings"][name]:
            if p["kind"] in ("VAR_POSITIONAL", "VAR_KEYWORD") or p["optional"] and self.rng.random() < 0.6:
                continue
            value = self.familiar(p["spec"], guesses.get(p["name"])) \
                or self.make.part(p["spec"], guesses.get(p["name"]) or self.shapes.get(p["name"]), 0)
            if p["optional"] or p["kind"] == "KEYWORD_ONLY":
                kwargs[p["name"]] = value
            else:
                args.append(value)
        return (name, args, kwargs)

    def fresh(self):
        call = {"self": None, "args": [], "kwargs": {}}
        if self.info["kind"] != "function":
            call["self"] = self.receiver()
        if self.helpers:
            if self.rng.random() < 0.6:
                call["prep"] = [self.step() for _ in range(self.rng.choice([1, 1, 2, 2, 3, 4]))]
            if self.rng.random() < 0.5:
                call["post"] = self.step()
        open_ended = False
        for p, spec in self.params():
            if p["kind"] == "VAR_POSITIONAL":
                if not open_ended:
                    shape = self.shapes.get(p["name"])
                    elem = shape.elem if shape is not None and shape.elem is not None else shapes.Shape()
                    call["args"] += [self.make.typed(spec, elem) if spec else self.make.shaped(elem)
                                     for _ in range(self.rng.randint(0, 3))]
            elif p["kind"] == "VAR_KEYWORD":
                shape = self.shapes.get(p["name"])
                for key, part in (shape.keys.items() if shape is not None else ()):
                    if key.isidentifier() and self.rng.random() < 0.5:
                        call["kwargs"][key] = self.make.shaped(part)
            elif p["optional"]:
                open_ended = open_ended or p["kind"] != "KEYWORD_ONLY"
                if self.rng.random() < 0.45 and p["kind"] != "POSITIONAL_ONLY":
                    call["kwargs"][p["name"]] = self.value(p, spec)
            elif p["kind"] == "KEYWORD_ONLY":
                call["kwargs"][p["name"]] = self.value(p, spec)
            else:
                call["args"].append(self.value(p, spec))
        if self.wants and self.rng.random() < 0.7:
            call["world"] = self.world()
        if self.rng.random() < 0.4:
            self.rng.choice([self.introduce, self.relate])(call)
        if self.unit.old.node.name in TWO_SIDED and call["args"] and self.rng.random() < 0.5:
            # What an object is compared with or added to is usually another one of its kind, or an equal one.
            call["args"][0] = call["self"] if self.rng.random() < 0.5 else self.receiver()
        return call

    def introduce(self, call):
        """Let one argument be a key or an item of another one: whoever takes both looks one up in the other."""
        spots = [(call["args"], i) for i in range(len(call["args"]))] + [(call["kwargs"], k) for k in call["kwargs"]]
        single = [(box, k) for box, k in spots if box[k][0] == "lit"]
        inside = [(box, k, i) for box, k in spots if box[k][0] in ("dict", "list", "tuple", "set") for i in range(len(box[k][1]))]
        if single and inside:
            (one, k), (many, where, i) = self.rng.choice(single), self.rng.choice(inside)
            item = many[where][1][i]
            item = item[0] if many[where][0] == "dict" else item
            if item[0] == "lit" and type(item[1]) is type(one[k][1]):
                one[k] = item

    def relate(self, call):
        """Let two arguments of the same kind be equal or nearly so: whoever takes both compares them."""
        spots = [(call["args"], i) for i in range(len(call["args"]))] + [(call["kwargs"], k) for k in call["kwargs"]]
        pairs = [(one, other) for one in spots for other in spots if one is not other and (one[0][one[1]][0], type(one[0][one[1]][1])) == (
            other[0][other[1]][0], type(other[0][other[1]][1])) and one[0][one[1]][0] in ("lit", "list", "tuple", "set", "dict")]
        if pairs:
            (box, k), (other, i) = self.rng.choice(pairs)
            value = box[k]
            if (value[0] in ("list", "tuple") or type(value[1]) is str) and self.rng.random() < 0.2:  # one piece, repeated
                box[k], value = ((value[0], value[1][:1] * n) for n in (self.rng.randint(1, 4), self.rng.randint(1, 4)))
            else:
                for _ in range(self.rng.choice([0, 1, 1, 2])):
                    value = self.make.mutate(value)
            other[i] = value

    def world(self):
        """What a call finds around it, as far as calls ask for it: environment variables, a command line, typed text."""
        rng, out = self.rng, {}
        env = {w[4:]: self.make.word() for w in sorted(self.wants) if w.startswith("env:") and rng.random() < 0.7}
        if env:
            out["env"] = env
        if "argv" in self.wants:
            out["argv"] = [self.make.argument(self.flags) for _ in range(rng.choice([0, 1, 1, 2, 2, 3, 4]))]
        if "stdin" in self.wants:
            out["stdin"] = values.lit("".join(self.make.word()[1] + "\n" for _ in range(rng.choice([0, 1, 1, 2, 3]))))
        return out

    def receiver(self):
        """An object to call the method on."""
        spec = self.info.get("self")
        cls = self.info["cls"]
        attrs = self.shapes.get("self")
        self.made += 1
        if spec and (not self.stand_in or self.setup_failures < max(60, self.made * 0.7) or self.rng.random() < 0.3):
            return self.make.instance(spec, 1, self.for_init)
        fields = {}
        for name, shape in (attrs.attrs.items() if attrs is not None else ()):
            if shape.ret is None and not name.startswith("__") \
                    and name not in {q.rsplit(".", 1)[-1] for q in self.unit.old.source.functions}:
                fields[name] = self.make.shaped(shape)
        return ("blank", cls, fields)

    @functools.cached_property
    def for_init(self):
        """What the parameters of the constructor look like, also judging by what the methods do with the fields they end up in."""
        guesses, spec = {}, self.info.get("self") or {}
        for place in (self.unit.old, self.unit.new):
            source, cls = place.source, place.qual.rsplit(".", 1)[0]
            init = source.functions.get(cls + ".__init__")
            for name, shape in (shapes.infer(init, {}, source.constants) if init is not None else {}).items():
                guesses.setdefault(name, shapes.Shape()).absorb(shape)
            names = {p["name"] for p in spec.get("p", ())}
            kept = {name: name for name in names} if init is None else {}
            for target, value in changes.assigned(init) if init is not None else ():
                found = {n.id for n in ast.walk(value) if isinstance(n, ast.Name)} & names
                if isinstance(target, ast.Attribute) and len(found) == 1:
                    kept[target.attr] = next(iter(found))
            for qual, node in source.functions.items():
                me = shapes.infer(node, {}, source.constants).get("self") if qual.rpartition(".")[0] == cls and node is not init else None
                for field, name in kept.items() if me else ():
                    if field in me.attrs:
                        guesses.setdefault(name, shapes.Shape()).absorb(me.attrs[field])
        return guesses

    def seeds(self):
        names, theirs = ([p["name"] for p in info.get("params", []) if p["kind"] in ("POSITIONAL_ONLY", "POSITIONAL_OR_KEYWORD")]
                         for info in (self.info, self.info_new))
        for _ in range(10 if len(theirs) >= len(names) and theirs[:len(names)] != names else 0):
            call = self.fresh()  # everything by place, because the places changed
            call["args"] = [self.value(p, spec) for p, spec in self.params() if p["name"] in names]
            call["kwargs"] = {k: v for k, v in call["kwargs"].items() if k not in names}
            yield call
        for args, kwargs in self.sites:
            call = self.fresh()
            call["args"] = [values.from_python(a) for a in args]
            call["kwargs"] = {k: values.from_python(v) for k, v in kwargs.items()}
            required = sum(1 for p, _ in self.params() if not p["optional"] and p["name"] in names)
            if None in call["args"] or None in call["kwargs"].values() or len(args) + len(kwargs) < required:
                continue
            yield call

    def mutate(self, call):
        call = dict(call, args=list(call["args"]), kwargs=dict(call["kwargs"]))
        if self.wants and self.rng.random() < 0.4:
            return dict(call, world=self.world())
        if self.helpers and self.rng.random() < 0.35:
            prep = list(call.get("prep") or ())
            if prep and self.rng.random() < 0.5:
                i = self.rng.randrange(len(prep))
                name, args, kwargs = prep[i]
                if args and self.rng.random() < 0.7:
                    j = self.rng.randrange(len(args))
                    same = [a for a in call["args"] if self.rng.random() < 0.5]  # reuse a key or an id
                    args = args[:j] + [same[0] if same else self.make.mutate(args[j])] + args[j + 1:]
                    prep[i] = (name, args, kwargs)
                else:
                    del prep[i]
            else:
                prep.insert(self.rng.randint(0, len(prep)), self.step())
            call["prep"] = prep[:6]
            if self.rng.random() < 0.3:
                call["post"] = self.step()
            return call
        spots = [("args", i) for i in range(len(call["args"]))] + [("kwargs", k) for k in call["kwargs"]]
        if call["self"] is not None and (not spots or self.rng.random() < 0.3):
            call["self"] = self.make.mutate(call["self"])
            return call
        if not spots:
            return self.fresh()
        where, key = self.rng.choice(spots)
        if self.rng.random() < 0.15 and self.corpus:
            other = self.rng.choice(self.corpus)[where]
            if where == "args" and key < len(other) or where == "kwargs" and key in other:
                call[where][key] = other[key]
                return call
        call[where][key] = self.make.mutate(call[where][key])
        return call

    def wire(self, call):
        def step(s):
            return {"m": s[0], "a": [values.src(a) for a in s[1]], "k": {k: values.src(v) for k, v in s[2].items()}}
        wire = {"self": values.src(call["self"]) if call["self"] is not None else None,
                "args": [values.src(a) for a in call["args"]],
                "kwargs": {k: values.src(v) for k, v in call["kwargs"].items()}}
        if any("lambda" in text or "Mock(" in text for text in wire["args"]):  # to say which of them was called
            wire["names"] = [p["name"] for p in self.info.get("params", [])][:len(wire["args"])]
        if call.get("prep"):
            wire["prep"] = [step(s) for s in call["prep"]]
        if call.get("post"):
            wire["post"] = step(call["post"])
        if call.get("world"):
            w = call["world"]
            wire["world"] = {"env": {n: v[1] for n, v in w.get("env", {}).items()}, "argv": [v[1] for v in w.get("argv", ())],
                             "stdin": w.get("stdin", ("lit", ""))[1]}
        wire.update({k: call[k] for k in ("other", "twice") if call.get(k)})
        return wire

    def text(self, call, kind=""):
        w = self.wire(call)
        inside = ", ".join(w["args"] + ["%s=%s" % kv for kv in w["kwargs"].items()])
        name = self.unit.new.qual
        if w.get("prep") or w.get("post") and kind in ("later", "again"):
            def line(s):
                return "obj.%s(%s)" % (s["m"], ", ".join(s["a"] + ["%s=%s" % kv for kv in s["k"].items()]))
            lines = ["obj = " + w["self"]] + [line(s) for s in w.get("prep", ())]
            lines.append("obj." + name.rsplit(".", 1)[-1] + ("" if self.info["kind"] == "property" else "(%s)" % inside))
            told = ["then " + ", then ".join(([line(w["post"])] if w.get("post") else []) + ["the same again"] * (kind == "again"))] \
                * (kind in ("later", "again"))
        else:
            if w["self"] is not None:
                lines = ["%s.%s%s" % (w["self"], name.rsplit(".", 1)[-1], "" if self.info["kind"] == "property" else "(%s)" % inside)]
            else:
                lines = ["%s(%s)" % (name.rsplit(".", 1)[0] if name.endswith((".__init__", ".__new__", ".__post_init__")) else name, inside)]
            told = ["twice"] * (kind == "again" or bool(w.get("twice")))
        world = w.get("world") or {"env": {}, "argv": [], "stdin": ""}
        told += ["with %s in the environment" % ", ".join("%s=%r" % pair for pair in world["env"].items())] * bool(world["env"])
        told += ["with %s on the command line" % " ".join(map(shlex.quote, world["argv"]))] * bool(world["argv"])
        told += ["with %r typed in" % world["stdin"]] * bool(world["stdin"])
        return "\n".join(lines) + "    # " * bool(told) + ", ".join(told)

    # -- learning from a run
    def learn(self, call, results):
        fresh = False
        for side, r in enumerate(results):
            for branch in r.get("c", ()):
                if (side, branch) not in self.covered:
                    self.covered.add((side, branch))
                    fresh = True
                if branch % 2 and r["k"] == "exc" and r["x"] not in GARBAGE and r["x"] != "EffectBlocked" and branch // 2 in self.lines[side]:
                    self.covered.add((side, branch - 1))  # it failed on purpose, and that is an answer
            outcome = (side, r["k"], r.get("x"))
            if outcome not in self.outcomes:
                self.outcomes.add(outcome)
                fresh = True
        if fresh:
            self.corpus.append(call)
            for r in results:
                for a, b in r.get("p", ())[:12]:
                    for have, want in ((a, b), (b, a)):
                        child = substitute(call, have, want)
                        if child is not None and len(self.queue) < 400:
                            self.queue.append(child)
        return fresh

    def judge(self, call, a, b):
        if self.half_made(a, b):
            return None
        found = compare(a, b)
        if found and found[0] <= 2 and b["k"] == "exc" and self.own_fault(b):
            return found
        if found and found[0] <= 2 and (oddness(found[1], b) == 2 and not self.plausible(call)
                                        or not self.knows_nan and any(values.has_odd_float(v) for v in self.nodes(call))):
            return 3, found[1]
        if found == (1, "value") and self.rounding(call, a["v"], b["v"]):
            return 4, "detail"
        return found

    def own_fault(self, b):
        """An error that is the fault of the new code, whatever the input: a variable without a value, a method that is no
        longer there, a helper that is called with the wrong number of arguments."""
        if b["x"] in ("NameError", "UnboundLocalError"):
            return True
        source, me = self.unit.new.source, self.unit.new.qual.rsplit(".", 1)[-1]
        found = NO_ATTRIBUTE.match(b["v"])
        if found:
            return bool(found.group(1)) or found.group(2) in {c.rsplit(".", 1)[-1] for c in source.classes}
        found = re.match(r"TypeError: (?:[\w.<>]+\.)?(\w+)\(\) (?:takes|got|missing) ", b["v"])
        return bool(found) and found.group(1) in {q.rsplit(".", 1)[-1] for q in source.definitions} - {me}

    def half_made(self, a, b):
        """Python sets a descriptor up inside a class (__set_name__). Ours stands alone, so it can lack a field that only one
        of the two versions asks for."""
        def fails(r, source):
            found = NO_ATTRIBUTE.match(r["v"]) if r["k"] == "exc" else None
            return bool(found) and any(q.endswith("%s.__set_name__" % found.group(2)) for q in source.functions)
        if fails(a, self.unit.old.source) != fails(b, self.unit.new.source):
            return "one version needs a %s that was set up inside a class" % self.info.get("cls", "value")

    def rounding(self, call, a, b):
        """Two floats that differ by less than the noise of adding the inputs in another order.
        Every other kind of number is exact."""
        try:
            a, b = ast.literal_eval(a[:200]), ast.literal_eval(b[:200])
        except (ValueError, SyntaxError):
            return False
        if {type(a), type(b)} == {int, float}:
            return a == b  # 10**16 and 1e16
        if type(a) is not type(b) or type(a) not in (float, complex):
            return False
        numbers = [abs(float(t)) for v in self.nodes(call) for t in re.findall(r"\d+\.?\d*(?:e[-+]?\d+)?", values.src(v))[:200]]
        return abs(a - b) <= 1e-9 * max([1e-300, abs(a)] + numbers)

    def fill(self, where, name):
        """A stand-in object lacked a field: give it one from now on."""
        params = [p["name"] for p in self.info.get("params", [])]
        if type(where) is int:
            where = params[where] if where < len(params) else None
        for key in [where] if where else [k for k, s in self.shapes.items() if s.attrs]:
            self.shapes.setdefault(key, shapes.Shape()).attr(name)

    def plausible(self, call):
        """Would someone pass this? A crash on a number where the code clearly wants text is not news.
        None always counts: it is what really turns up in production."""
        if call["self"] is not None and call["self"][0] == "blank":
            return False
        names = [p["name"] for p in self.info.get("params", []) if p["kind"] in ("POSITIONAL_ONLY", "POSITIONAL_OR_KEYWORD")]
        given = list(zip(names, call["args"])) + list(call["kwargs"].items())
        hinted = {p["name"] for p in self.info.get("params", []) if p["spec"]}  # these values follow the type hint
        fields = call["self"][2].items() if call["self"] is not None and call["self"][0] == "new" else ()
        typed = {p["name"] for p in (self.info.get("self") or {}).get("p", ()) if p["spec"]}
        return all(name in hinted or shapes.fits(self.shapes.get(name), node) for name, node in given) and all(
            name in typed or shapes.fits(self.for_init.get(name), node) for name, node in fields)

    def run(self):
        start = time.monotonic()
        unit, options = self.unit, self.options
        if unit.reason == changes.ELSEWHERE and "error" in self.info_new:
            return Result(unit, UNTESTED, why="the new version does not have it any more")
        if unit.reason == changes.NEW_HERE and "error" in self.info:
            unknown, special = self.stand_ins(unit.old, self.pair.old), unit.name.endswith("__")
            return Result(unit, UNTESTED if unknown or special else NEW, why="it may replace a method of %s, which is not installed"
                          % ", ".join(sorted(unknown)) if unknown else "it is new, and Python itself calls it")
        for info in (self.info, self.info_new):
            if "error" in info or not info:
                return Result(unit, UNTESTED, why=info.get("error", "not found after import"))
        for info, place in ((self.info, unit.old), (self.info_new, unit.new)):
            if info.get("own") is False and not place.node.decorator_list \
                    and unit.reason != (changes.NEW_HERE if place is unit.old else changes.ELSEWHERE):
                return Result(unit, UNTESTED, why="the module replaces it with something else after defining it")
            if any(n is not place.node and info.get("line") in range(min([n.lineno] + [d.lineno for d in n.decorator_list]), n.lineno + 1)
                   for n in place.source.definitions.get(place.home, ())):
                return Result(unit, UNTESTED, why="line %d defines it a second time, and that is the one that runs here" % info["line"])
        best, runs, returned, repeated, missing, blocked = {}, 0, 0, 0, collections.Counter(), collections.Counter()
        errors, lost, inner = collections.Counter(), collections.Counter(), collections.Counter()
        self.queue.extend(self.seeds())
        takes_input = self.info["kind"] != "function" or any(True for _ in self.params())
        extra, ruled_out, ranked = None, set(), []
        result = Result(unit, SAME)
        while runs < options.runs and time.monotonic() - start < options.seconds:
            batch = []
            for _ in range(400):
                if len(batch) >= (60 if runs else 40):
                    break
                call = self.queue.popleft() if self.queue else \
                    self.mutate(self.rng.choice(self.corpus)) if self.corpus and self.rng.random() < 0.6 else self.fresh()
                if self.dice and takes_input:
                    call = dict(call, other=self.rng.randrange(1, 1000))
                key = json.dumps(self.wire(call))
                if key not in self.tried and len(key) < 6000:
                    self.tried.add(key)
                    batch.append(call)
            for call, (a, b) in zip(batch, self.pair.run(unit, [self.wire(c) for c in batch]) if batch else ()):
                runs += 1
                returned += a["k"] == b["k"] == "ret"
                inner.update((set(a.get("in", ())) | set(b.get("in", ()))) & (INNER if self.plausible(call) else {"made"}))
                self.setup_failures += "setup" in (a["k"], b["k"])
                lost.update(filter(None, [unanswered(a, b) or self.half_made(a, b)]))
                self.learn(call, (a, b))
                if not self.dice and (a.get("dice") or b.get("dice")):
                    self.dice = True
                    self.queue.extend(dict(call, other=n) for n in range(1, 40))
                self.weigh(a)
                wants = {w for r in (a, b) for w in [*r.get("look", ()), *("env:" + n for n in r.get("q", ()))]} - self.wants
                if wants:
                    self.wants |= wants
                    self.queue.extend(dict(call, world=self.world()) for _ in range(60))
                if not call.get("twice") and repeated < 20 and any(r.get(k) for r in (a, b) for k in ("files", "g")):  # now it is there already
                    repeated += 1
                    self.queue.append(dict(call, twice=True))
                for r in (a, b):
                    missing.update([r["v"]] if r["k"] == "missing" else [])
                    blocked.update("%s %s" % tuple(e) for e in r.get("f", ())[:1])
                    errors.update([r["v"][:120]] if r["k"] in ("exc", "hang", "crash") and r.get("x") != "EffectBlocked" else [])
                    if r["k"] == "gap":
                        self.fill(*r["need"])
                found = self.judge(call, a, b)
                if found and found not in ruled_out:
                    size = sum(values.weight(v) for v in self.nodes(call))
                    best.setdefault(found, []).append((oddness(found[1], b), size, runs, call))
            self.make.wild = 0.4 if runs >= 100 and returned < runs * 0.05 else 0.04
            done = not batch or not takes_input and not self.queue
            if any(level <= 2 for level, _ in best):
                # Look a little longer for a simpler or more natural one.
                odd = min((k[0] - 1, min(v)[0]) for k, v in best.items() if k[0] <= 2) > (0, 0)
                extra = (10 if odd else 2) if extra is None else min(extra - 1, 10 if odd else 2)
                if extra <= 0 or done or runs >= options.runs or time.monotonic() - start >= options.seconds:
                    ranked = self.rank(best)
                    self.choose(result, ranked)
                    if result.example:
                        break
                    # None of them held up in fresh processes. Forget those and go on looking.
                    ruled_out.update(k for k in best if k[0] <= 2)
                    best, extra = {k: v for k, v in best.items() if k not in ruled_out}, None
            if done:
                break
        if any(level <= 2 for level, _ in best) and not result.example:
            self.choose(result, self.rank(best))
        ranked = self.rank(best)
        result.runs, result.returned = runs, returned
        result.total, result.hit = self.coverage()
        if not result.example:
            for level, _, found, cases in ranked:
                if level > 2:
                    example = self.confirm(self.shrink(cases[0][3], found), found)
                    if example:
                        result.notes.append(example)
            tried_enough = returned >= 20 or 0 < returned == runs
            reached = result.total == 0 or result.hit * 2 >= result.total
            if missing and returned < 20:
                result.verdict, result.why = UNTESTED, "needs %s, which is not installed" % missing.most_common(1)[0][0]
            elif not returned and self.setup_failures > runs * 0.9:
                result.verdict, result.why = UNTESTED, "could not build a %s to call it on" % self.info.get("cls", "value")
            elif self.chance:
                result.verdict, result.why = WEAK, "its result depends on chance or on the clock"
            elif unit.above:
                result.verdict, result.why = WEAK, unit.above + ", and what that sets up elsewhere does not show in a call"
            elif self.half_installed():
                result.verdict, result.why = WEAK, "%s is installed for only one of the two versions, so the other one ran " \
                    "without that decorator or base class" % ", ".join(self.half_installed())
            elif lost:
                result.verdict = WEAK
                result.why = "%s, on %d of %d calls" % (lost.most_common(1)[0][0], sum(lost.values()), runs)
            elif tried_enough and reached and self.not_reached():
                result.verdict, result.why = WEAK, self.not_reached()
            elif not tried_enough or not reached:
                result.verdict = WEAK
                result.why = "no call was compared" if not runs else \
                    "only %d of %d calls returned in both versions" % (returned, runs) if not tried_enough else \
                    "only %d of %d branches reached" % (result.hit, result.total)
                if blocked:
                    result.why += "; it wants to %s" % blocked.most_common(1)[0][0]
                elif errors and not tried_enough:
                    result.why += "; most often %s" % errors.most_common(1)[0][0].replace("\n", " ")
            elif unit.unseen:
                result.verdict, result.why = WEAK, unit.unseen
            elif takes_input and self.monotonous():
                result.verdict, result.why = WEAK, "every call %s, and that says little" % self.monotonous()
            elif self.info.get("called") != self.info_new.get("called") and unit.reason not in (changes.ELSEWHERE, changes.NEW_HERE):
                result.verdict, result.why = WEAK, "its __name__ was %s and is %s, and what depends on that was not tested" % (
                    self.info.get("called"), self.info_new.get("called"))
            elif inner["silent"] * 2 > returned:
                result.verdict, result.why = WEAK, "it returns a function that none of our calls could use"
            elif inner["cut"] * 2 > returned:
                result.verdict, result.why = WEAK, "it returns more than could be compared, so only the beginning was"
            elif inner["made"] and inside(unit.old) != inside(unit.new):
                result.verdict, result.why = WEAK, "a function or class that is made inside it changed, and only its name can be told"
            elif self.unshown:
                result.verdict, result.why = WEAK, "the results differ, but they look the same when printed"
            elif self.shaky:
                result.verdict, result.why = WEAK, "it differed, but not every time (order of a set, chance, or earlier calls)"
            elif any(e.kind in OPEN_DETAILS for e in result.notes):
                result.verdict, result.why = WEAK, OPEN_DETAILS[next(e.kind for e in result.notes if e.kind in OPEN_DETAILS)]
        result.seconds = time.monotonic() - start
        return result

    def not_reached(self):
        """The first part that changed and that no call got to, in words."""
        for side, ready, where, parts in ((1, self.pair.new.ready, "", self.unit.parts[1]),
                                          (0, self.pair.old.ready, " of the old version", self.unit.parts[0])):
            for kind, line, column in parts:
                i = ready["marks"].get("%s:%d:%d" % (kind, line, column))
                if i is not None:
                    seen = [(side, i * 2 + n) in self.covered for n in (0, 1)]
                    if kind == "c" and any(seen) and not all(seen):
                        return "the condition in line %d%s changed, and it was never %s" % (line, where, "true" if seen[0] else "false")
                    if not any(seen):
                        return "line %d%s changed, and no call got there" % (line, where)
                    if kind == "s" and not seen[0]:
                        return "line %d%s changed, and it failed on every call" % (line, where)
        return ""

    def weigh(self, a):
        """Remember how the old version answered: the same thing every time is thin evidence."""
        if a["k"] != "ret" and (a["k"] != "exc" or a["x"] in GARBAGE or a["x"] == "EffectBlocked"):
            return
        started, first = {k: v[0] for k, v in (a.get("s") or {}).items()} == (a.get("s0") or {}), (a["k"], a.get("l") or a["x"])
        if any(a.get(k) for k in ("m", "f", "files", "o", "e", "lg", "g", "calls")) or not started or a.get("i") != a.get("i0") or any(
                t and (t["k"], t["l"]) != first for t in (a.get("then"), a.get("again"))):
            self.answers.add("did something")
        if len(self.answers) < 3:
            self.answers.add(first + (("returned " if a["k"] == "ret" else "raised ") + a["v"][:60],))
        if len(self.starts) < 2:
            self.starts.add(json.dumps([a.get("s0"), a.get("i0")]))

    def monotonous(self):
        """What every call did, in words, if it was always the same and the function looks at its input."""
        names = {p["name"] for p in self.info.get("params", [])} | {"self", "cls"}
        looks = any(isinstance(n, ast.Name) and n.id in names for p in (self.unit.old, self.unit.new) for n in ast.walk(p.node))
        looks = looks and (len(self.starts) > 1 or any(True for _ in self.params()))  # an object that is always the same is no input
        return next(iter(self.answers))[2] if looks and len(self.answers) == 1 and "did something" not in self.answers else ""

    def half_installed(self):
        """What stands above the function and could be imported for only one of the two versions."""
        return sorted(self.stand_ins(self.unit.old, self.pair.old) ^ self.stand_ins(self.unit.new, self.pair.new))

    @staticmethod
    def stand_ins(place, side):
        """What the lines above a function need and what is not installed."""
        marks, bases = place.source.top(place.qual)
        needs = [d for d in place.node.decorator_list + marks + bases if d is not place.node]
        return place.source._behind(needs, follow=True) & set(side.ready["stand_ins"])

    @staticmethod
    def rank(best):
        return sorted((found[0], min(cases)[0], found, sorted(cases, key=lambda c: c[:3])) for found, cases in best.items())

    def choose(self, result, ranked):
        """Confirm the best candidates, at most one of each kind."""
        for level, odd, found, cases in ranked:
            shown = [e.kind for e in [result.example] + result.more if e]
            if level > 2 or shown and (odd == 2 or found[1] in shown or len(shown) >= 3):
                continue
            for _, _, _, call in cases[:3]:
                example = self.confirm(self.shrink(call, found), found) or self.confirm(call, found)
                if example:
                    result.verdict = DIFFERENT
                    if result.example:
                        result.more.append(example)
                    else:
                        result.example = example
                    break

    @staticmethod
    def nodes(call):
        steps, world = list(call.get("prep") or ()) + ([call["post"]] if call.get("post") else []), call.get("world") or {}
        return list(call["args"]) + list(call["kwargs"].values()) + ([call["self"]] if call["self"] else []) \
            + [v for _, args, kwargs in steps for v in list(args) + list(kwargs.values())] \
            + [*world.get("env", {}).values(), *world.get("argv", ()), *filter(None, [world.get("stdin")])]

    def coverage(self):
        """Branches of the function itself, in whichever version was covered less."""
        worst = None
        for side, (ready, qual) in enumerate(((self.pair.old.ready, self.unit.old.home),
                                              (self.pair.new.ready, self.unit.new.home))):
            ids = [i for q, group in ready["branches"].items() if (q + ".").startswith(qual + ".") for i in group]
            hit = sum(1 for i in ids if (side, i) in self.covered)
            if ids and (worst is None or hit * worst[0] < worst[1] * len(ids)):
                worst = (len(ids), hit)
        return worst or (0, 0)

    def shrink(self, call, found):
        """Make the counterexample as small as it can be while it still disagrees the same way."""
        deadline = time.monotonic() + 4

        def size(c):
            return sum(values.weight(v) for v in self.nodes(c)) + 6 * len(c["kwargs"]) + 40 * len(c.get("prep") or ()) \
                + (20 if c.get("post") else 0) + (20 if c.get("twice") else 0) + 10 * len((c.get("world") or {}).get("env", ()))

        for turn in range(60):
            options = [renumber(call)] if turn < 3 else []
            for name in call["kwargs"]:
                options.append(dict(call, kwargs={k: v for k, v in call["kwargs"].items() if k != name}))
            for i, node in enumerate(call["args"]):
                for s in values.simpler(node):
                    options.append(dict(call, args=call["args"][:i] + [s] + call["args"][i + 1:]))
            for name, node in call["kwargs"].items():
                for s in values.simpler(node):
                    options.append(dict(call, kwargs=dict(call["kwargs"], **{name: s})))
            if call["self"] is not None:
                options += [dict(call, self=s) for s in values.simpler(call["self"])]
            prep = call.get("prep") or []
            for i, (name, args, kwargs) in enumerate(prep):
                options.append(dict(call, prep=prep[:i] + prep[i + 1:]))
                for j, node in enumerate(args):
                    options += [dict(call, prep=prep[:i] + [(name, args[:j] + [s] + args[j + 1:], kwargs)] + prep[i + 1:])
                                for s in values.simpler(node)]
                options += [dict(call, prep=prep[:i] + [(name, args, {k: v for k, v in kwargs.items() if k != gone})]
                                 + prep[i + 1:]) for gone in kwargs]
            options += [dict(call, **{k: None}) for k in ("post", "twice", "world") if call.get(k)]
            world = call.get("world") or {}
            env, argv = world.get("env", {}), world.get("argv", [])
            options += [dict(call, world=dict(world, env={n: v for n, v in env.items() if n != gone})) for gone in env]
            options += [dict(call, world=dict(world, env=dict(env, **{n: s}))) for n, v in env.items() for s in values.simpler(v)]
            options += [dict(call, world=dict(world, argv=argv[:i] + part + argv[i + 1:])) for i, v in enumerate(argv)
                        for part in [[]] + [[s] for s in values.simpler(v) if not v[1].startswith("-")]]
            options += [dict(call, world=dict(world, stdin=s)) for s in (values.simpler(world["stdin"]) if "stdin" in world else ())]
            now = size(call)
            options = sorted((o for o in options if size(o) < now), key=size)[:160]
            better = None
            for i in range(0, len(options), 40):
                chunk = options[i:i + 40]
                for option, (a, b) in zip(chunk, self.pair.run(self.unit, [self.wire(o) for o in chunk])):
                    if better is None and self.judge(option, a, b) == found:
                        better = option
                if better is not None or time.monotonic() > deadline:
                    break
            if better is None:
                break
            call = better
        return call

    def confirm(self, call, found):
        """Repeat it in fresh processes with other hash seeds, and with other rolls of the dice. Anything that depends
        on earlier calls, on set order or on chance does not survive this."""
        def several(seed, ways):
            pair = Pair(self.pair.old.config["root"], self.pair.new.config["root"], (self.unit.old, self.unit.new),
                        [self.unit], self.options, seed)
            try:
                if not (pair.old.ready.get("ok") and pair.new.ready.get("ok")):
                    return None
                return pair.run(self.unit, [dict(self.wire(call), **how) for how in ways])
            finally:
                pair.close()

        def once(seed, **how):
            return (several(seed, [how]) or [None])[0]

        with concurrent.futures.ThreadPoolExecutor(5) as pool:
            # A coin can show the same side three times, but not three times the same row of twelve.
            times = 1 if found[1] in ("hangs", "crashes") else 12
            others = pool.submit(several, 0, [{"other": 1001 + n} for n in range(times)])
            today = pool.submit(once, 0, now=time.time())
            rounds = list(pool.map(lambda seed: several(seed, [{}] * times), (0, 1, 2)))
            others, today = others.result(), today.result()
        def by_the_clock():
            """At the same time of the day both versions must say the same, if they only look at the clock and it stands still."""
            still = several(0, [{"other": 2001 + n, "still": True} for n in range(6)]) if kind == "value" else None
            return bool(still) and all(a.get("dice") == b.get("dice") == "clock" and self.judge(call, a, b) == found for a, b in still)

        kind = found[1]
        if None in rounds or any(self.judge(call, *row[0]) != found for row in rounds) or any(
                len({tuple(same_every_time(pair[side], found[0]) for pair in row) for row in rounds}) != 1 for side in (0, 1)):
            self.shaky = self.shaky or found[0] <= 2
            return None
        a, b = rounds[0][0]
        # The same row of calls, once as always and once with other rolls of the dice. What earlier calls left behind is the same.
        if found[0] <= 2 and (others is None or any(compare(row[0], other[0]) for row, other in zip(rounds[0], others))):
            # The old code does not agree with itself. Judge only the parts of the result that hold still.
            plain = several(0, [{"other": call.get("other", 0)}] * times) if kind == "value" else None
            if (not plain or not others or any("t" not in r for r in (*(r for row in plain for r in row), *(row[0] for row in others)))
                    or any(steady(row[0]["t"], other[0]["t"], row[1]["t"]) for row, other in zip(plain, others))) and not by_the_clock():
                self.chance = True
                return None
        if found[0] <= 2 and any(compare(*row) and not compare(*other) for row, other in zip(rounds[0], others)):
            self.chance = True  # the new code answers one thing or another, and sometimes the old one
            return None
        if found[0] <= 2 and (today is None or (kind not in ("hang", "hangs", "crashes") and {today[0]["k"], today[1]["k"]} & {"hang", "crash"})
                              or compare(*today) is None):
            # They agree once the pretended clock shows the real time: one of them reads a clock
            # that cannot be replaced (the time stamp of a file, a clock inside a C library).
            self.chance = True
            return None
        if kind == "later":
            me = self.unit.old.qual.rsplit(".", 1)[-1]
            alone = once(0, skip=True, prep=[s for s in self.wire(call).get("prep", ()) if s["m"] != me])
            if alone is None or compare(*alone):
                return None  # the next call differs even without this one
        if a["v"] == b["v"] and kind in ("value", "detail", "private"):
            a, b = once(0, full=True) or (a, b)  # repr() hides the difference
            if a["v"] == b["v"] and found[0] <= 2:
                self.unshown = True  # without an example it is no finding, but it is not "the same" either
                return None
        before, after = changes.near(describe(a, b, kind), describe(b, a, kind))
        return Example(self.text(call, kind), before, after, kind, found[0],
                       raw={"wire": self.wire(call), "before": a, "after": b,
                            "names": self.pair.new.ready.get("names", {})})


def inside(place):
    """The functions and classes that are written inside a function."""
    return {changes.dump(n) for n in ast.walk(place.node)
            if isinstance(n, changes.FUNCTION + (ast.ClassDef, ast.Lambda)) and n is not place.node}


def renumber(call):
    """The same call with every piece of text, or every number, replaced by 0, 1, 2 in the same order.
    Changing one at a time would mix types; changing all of them keeps ties and sorting intact."""
    found = {}

    def look(node):
        tag, body = node[0], node[1]
        if tag == "lit" and type(body) in (str, float, int):
            found.setdefault("text" if type(body) is str else "number", set()).add(body)
        for part in (body if tag in ("list", "tuple", "set") else [v for _, v in body] if tag == "dict"
                     else body.values() if tag == "rec" else node[2].values() if tag in ("new", "blank") else ()):
            look(part)

    def swap(node):
        tag, body = node[0], node[1]
        if tag == "lit":
            kind = {str: "text", float: "number", int: "number"}.get(type(body))
            return values.lit(rank[kind][body]) if kind else node
        if tag in ("list", "tuple", "set"):
            return (tag, [swap(n) for n in body])
        if tag == "dict":
            return (tag, [(k, swap(v)) for k, v in body])
        if tag == "rec":
            return (tag, {k: swap(v) for k, v in body.items()})
        return (tag, body, {k: swap(v) for k, v in node[2].items()}) if tag in ("new", "blank") else node

    for node in call["args"] + list(call["kwargs"].values()):
        look(node)
    rank = {kind: {v: i for i, v in enumerate(sorted(group))} for kind, group in found.items()}
    return dict(call, args=[swap(n) for n in call["args"]], kwargs={k: swap(v) for k, v in call["kwargs"].items()})


def substitute(call, have, want):
    """The same call with a value replaced by the one it was compared with."""
    if type(have) is bool or have == want:
        return None

    def swap(node):
        tag, body = node[0], node[1]
        if tag == "lit":
            if type(body) is type(have) and body == have:
                return values.lit(want)
            if type(body) is str and type(have) is int and type(want) is int and body.strip() == str(have):
                return values.lit(str(want + (want >= have)))
            if type(body) is str and type(have) is str and type(want) is str and len(have) > 0 and have in body:
                return values.lit(body.replace(have, want, 1))
            return node
        if tag in ("list", "tuple", "set"):
            return (tag, [swap(n) for n in body])
        if tag == "dict":
            return (tag, [(swap(k), swap(v)) for k, v in body])
        if tag == "rec":
            return (tag, {k: swap(v) for k, v in body.items()})
        if tag in ("new", "blank"):
            return (tag, body, {k: swap(v) for k, v in node[2].items()})
        return node

    world = call.get("world")
    changed = {"prep": call.get("prep"), "post": call.get("post"), "self": swap(call["self"]) if call["self"] is not None else None,
               "args": [swap(a) for a in call["args"]], "kwargs": {k: swap(v) for k, v in call["kwargs"].items()},
               "world": world and {k: {n: swap(v) for n, v in part.items()} if k == "env" else swap(part) if k == "stdin" else list(map(swap, part))
                                   for k, part in world.items()}}
    same = all(changed[k] == call.get(k) for k in changed)
    return None if same else changed


# --------------------------------------------------------------------------- everything


def check(old_root, new_root, units, options, progress=None, rests=()):
    """Test every unit and return one Result each, in the same order. Ask both versions what the names in ``rests`` stand for."""
    Side.stopped, results = False, {id(u): Result(u, IDENTICAL) for u in units if u.same_code}
    groups, rest_of = collections.OrderedDict(), {}
    for rest in rests:
        groups[rest.old.file, rest.new.file] = ((rest.old, rest.new), [])
        rest_of[rest.old.file, rest.new.file] = rest
    for u in units:
        if not u.same_code:
            groups.setdefault((u.old.file, u.new.file), ((u.old, u.new), []))[1].append(u)
    called = {u.name.rsplit(".", 1)[-1] for u in units if not u.same_code}
    called |= {u.name.rsplit(".", 2)[-2] for u in units if not u.same_code and u.name.endswith(".__init__")}
    sites = changes.call_sites(new_root, sorted(called))

    def work(key, places, group, names):
        rest = rest_of.get(key)
        how = {"names": names, "moved": rest and rest.moved, "left": bool(rest and rest.looks_around), "parts": rest.parts if rest else ((), ())}
        pair = Pair(old_root, new_root, places, group, options, **how)
        try:
            failed = [(label, side.ready["error"]) for label, side in (("old", pair.old), ("new", pair.new)) if not side.ready.get("ok")]
            if failed:
                why = "the %s version does not import: %s" % failed[0]
                results.update({id(u): Result(u, UNTESTED, why=why) for u in group})
                if rest:
                    rest.error, rest.broken = why, failed[0][0] == "new"
                return
            told = known(pair, Pair(old_root, new_root, places, (), options, 1, other=True, **how)) if names else ({}, {})
            if rest:
                rest.values, rest.left = told, (pair.old.ready["left"], pair.new.ready["left"])
                rest.not_there = [text for text in pair.new.ready["not_there"] if text not in pair.old.ready["not_there"]]
                rest.said += changes.asleep(rest.parts[1], pair.new.ready["marks"], pair.new.ready["ran"]) \
                    or changes.asleep(rest.parts[0], pair.old.ready["marks"], pair.old.ready["ran"], " of the old version")
            for u in group:
                name = u.name.rsplit(".", 1)[-1]
                name = u.name.rsplit(".", 2)[-2] if name == "__init__" else name
                suspects = {o.name.rsplit(".", 1)[-1] for o in groups[key][1] if o.reason == "changed"}
                if u.needs and all(n in told[0] and told[0][n] == told[1].get(n) and told[0][n]["fixed"] for n in u.needs):
                    results[id(u)] = Result(u, IDENTICAL, why="%s has the same value" % changes.listed(u.needs))
                    continue
                try:
                    results[id(u)] = Search(u, pair, sites.get(name, []), options, suspects).run()
                except Exception as e:  # one strange function must not hide the others
                    results[id(u)] = Result(u, UNTESTED, why="notarefactor failed on it: %s: %s" % (type(e).__name__, e))
                if progress:
                    progress(results[id(u)])
        finally:
            pair.close()

    jobs = options.jobs or max(1, min(6, (os.cpu_count() or 2) // 2))
    share = max(3, -(-sum(len(group) for _, group in groups.values()) // jobs))
    pool = concurrent.futures.ThreadPoolExecutor(jobs)
    try:
        work_done = []
        for key, (places, group) in groups.items():
            names = sorted(set(rest_of[key].asked if key in rest_of else ()).union(*(u.needs for u in group)))
            parts = -(-len(group) // share) or 1
            work_done += [pool.submit(work, key, places, group[i::parts], names) for i in range(parts)]
        for future in work_done:
            future.result()
    except BaseException:
        Side.stop_all()
        raise
    finally:
        pool.shutdown(cancel_futures=True)
    ordered = [results[id(u)] for u in units if results[id(u)].verdict != NEW]
    settle_helpers(ordered, new_root)
    return ordered


def known(first, second):
    """What both versions said about the names, as far as they said the same again with another clock and other chance."""
    try:
        return tuple({n: v for n, v in one.ready["values"].items() if v and v == two.ready.get("values", {}).get(n)}
                     for one, two in ((first.old, second.old), (first.new, second.new)))
    finally:
        second.close()


def try_tests(old_root, new_root, results, pieces, options):
    """{(result, example)} for the test bodies that pass on the old version and fail on the new one."""
    if not pieces:
        return set()
    unit = results[pieces[0][0]].unit
    outcome = []
    for new, root, where in ((False, old_root, unit.old), (True, new_root, unit.new)):
        side = Side(options, new, root, where, "random", tests=["\n".join(body) for _, _, body in pieces],
                    roots=sorted({p.import_root for r in results for p in (r.unit.old, r.unit.new)}))
        try:
            side.start()
            outcome.append(side.wait_ready().get("passed") or [None] * len(pieces))
        finally:
            side.close()
    return {(n, i) for (n, i, _), old, new in zip(pieces, *outcome) if old is True and new is False}


def settle_helpers(results, root):
    """A private helper may change as long as nobody outside can tell.

    When everything that uses it was tested and none of that changed, a difference in the
    helper itself is reported as internal and does not count against the change.
    """
    for r in results:
        name = r.unit.name.rsplit(".", 1)[-1]
        if r.verdict != DIFFERENT or not name.startswith("_") or name.startswith("__") or r.unit.reason in (changes.ELSEWHERE, changes.NEW_HERE):
            continue
        callers = [o for o in results if o is not r and o.unit.new.file == r.unit.new.file
                   and not o.unit.same_code and changes.uses(o.unit.new.node, {name})]
        if callers and all(o.verdict in (SAME, INTERNAL) for o in callers) and not changes.used_elsewhere(root, r.unit, [
                o.unit for o in callers]):
            r.verdict = INTERNAL
            r.why = "%s, which %s it, did not change" % (
                ", ".join(o.unit.name for o in callers[:3]), "use" if len(callers) > 1 else "uses")
