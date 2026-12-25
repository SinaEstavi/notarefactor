"""Runs ONE version of the code under test and reports what each call did.

This file is started as a script by the project's own interpreter, so it uses the
standard library only and stays compatible with Python 3.9. The parent process
starts two of these, one per version, and compares what they say.

Three things happen here that a plain ``import`` would not do:

* the changed module gets small probes, so the parent learns which branches ran and
  which values were compared (that is what steers the search for a counterexample);
* imports that are not installed become stand-ins, so functions that do not need them
  can still be tested;
* side effects are recorded instead of performed. Writing outside a throw-away folder,
  starting a process or opening a connection raises PermissionError and is reported.
"""
import ast
import asyncio
import collections
import contextlib
import copy
import datetime
import decimal
import enum
import fractions
import functools
import hashlib
import importlib
import importlib.machinery
import importlib.util
import inspect
import io
import json
import math
import operator
import os
import pathlib
import random
import re
import selectors
import shutil
import signal
import sys
import time
import types
import typing
import uuid
import warnings

MAX_ITEMS = 200
MAX_NODES = 6000

# --------------------------------------------------------------------------- probes

HITS = set()
PAIRS = []
OPS = {
    "Eq": operator.eq, "NotEq": operator.ne, "Lt": operator.lt, "LtE": operator.le,
    "Gt": operator.gt, "GtE": operator.ge,
    "In": lambda a, b: a in b, "NotIn": lambda a, b: a not in b,
}
SCALAR = (int, float, str, bytes)


def _nar_c(i, value):
    """A condition: remember which way it went."""
    result = bool(value)
    HITS.add(i * 2 + result)
    return result


def _nar_h(i):
    """An except handler or match case was entered."""
    HITS.add(i * 2 + 1)


def _nar_k(name, a, b):
    """A comparison: remember both sides, so the search can aim for the boundary."""
    if len(PAIRS) < 40 and type(a) in SCALAR:
        if type(b) in SCALAR:
            PAIRS.append((a, b))
        elif type(b) in (list, tuple, set, frozenset, dict) and len(b) <= 30:
            PAIRS.extend((a, x) for x in list(b)[:8] if type(x) in SCALAR)
    return OPS[name](a, b)


class Probe(ast.NodeTransformer):
    def __init__(self):
        self.count = 0
        self.owner = {}
        self.stack = []

    def new_id(self, both=True):
        i = self.count
        self.count += 1
        self.owner[i] = (".".join(self.stack), both)
        return i

    def cond(self, node):
        # In a test only truthiness matters, so operands may safely become bools.
        if isinstance(node, ast.BoolOp):
            node.values = [self.cond(v) for v in node.values]
            return node
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            node.operand = self.cond(node.operand)
            return node
        if isinstance(node, (ast.Constant, ast.NamedExpr)):
            return self.visit(node)
        i = self.new_id()
        call = ast.Call(ast.Name("_nar_c", ast.Load()), [ast.Constant(i), self.visit(node)], [])
        return ast.copy_location(call, node)

    def _tested(self, node):
        node.test = self.cond(node.test)
        for field in ("body", "orelse"):
            part = getattr(node, field, None)
            if isinstance(part, list):
                setattr(node, field, [self.visit(s) for s in part])
            elif part is not None:
                setattr(node, field, self.visit(part))
        return node

    visit_If = visit_While = visit_IfExp = _tested

    def visit_Assert(self, node):
        node.test = self.cond(node.test)
        return node

    def visit_comprehension(self, node):
        node.iter = self.visit(node.iter)
        node.ifs = [self.cond(c) for c in node.ifs]
        return node

    def _entered(self, node, both=False):
        i = self.new_id(both)
        mark = ast.Expr(ast.Call(ast.Name("_nar_h", ast.Load()), [ast.Constant(i)], []))
        node.body = [ast.copy_location(mark, node.body[0])] + [self.visit(s) for s in node.body]
        return node

    def visit_ExceptHandler(self, node):
        return self._entered(node)

    def visit_match_case(self, node):
        if node.guard is not None:
            node.guard = self.cond(node.guard)
        return self._entered(node)

    def visit_Compare(self, node):
        self.generic_visit(node)
        name = type(node.ops[0]).__name__
        if len(node.ops) != 1 or name not in OPS:
            return node
        call = ast.Call(ast.Name("_nar_k", ast.Load()),
                        [ast.Constant(name), node.left, node.comparators[0]], [])
        return ast.copy_location(call, node)

    def _scope(self, node):
        self.stack.append(node.name)
        node.body = [self.visit(s) for s in node.body]
        self.stack.pop()
        return node

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _scope

    def visit_AnnAssign(self, node):
        if node.value is not None:
            node.value = self.visit(node.value)
        return node


# ---------------------------------------------------------------- missing packages

MISSING_USED = []
CALLING = False


class MissingPackage(ImportError):
    pass


class Missing:
    """Stands in for something that could not be imported.

    While modules load it accepts everything (decorators keep the function they wrap).
    Once a test call touches it, that call cannot be judged and says so.
    """

    def __init__(self, name):
        object.__setattr__(self, "_name", name)

    def _touch(self):
        name = object.__getattribute__(self, "_name")
        if CALLING:
            MISSING_USED.append(name)
            raise MissingPackage("needs %s, which is not installed" % name)
        return name

    def __getattr__(self, attr):
        if attr.startswith("__") and attr.endswith("__"):
            raise AttributeError(attr)
        return Missing("%s.%s" % (self._touch(), attr))

    def __call__(self, *args, **kwargs):
        name = self._touch()
        if len(args) == 1 and not kwargs and isinstance(args[0], (types.FunctionType, type)):
            return args[0]
        return Missing(name + "()")

    def __getitem__(self, key):
        return Missing(self._touch() + "[]")

    def __mro_entries__(self, bases):
        return ()

    def __or__(self, other):
        return typing.Any

    __ror__ = __or__

    def __iter__(self):
        self._touch()
        return iter(())

    def __bool__(self):
        self._touch()
        return True

    def _op(self, *_):
        return Missing(self._touch())

    __add__ = __radd__ = __sub__ = __rsub__ = __mul__ = __rmul__ = __truediv__ = _op
    __enter__ = _op

    def __exit__(self, *_):
        return False


class TolerantImports(ast.NodeTransformer):
    """import x  ->  try: import x / except ImportError: x = Missing('x')"""

    def visit_Module(self, node):
        node.body = [part for s in node.body for part in self.wrap(s)]
        return node

    def wrap(self, node):
        """One attempt for each name: in "import os, absent" only the second one is missing."""
        if not isinstance(node, (ast.Import, ast.ImportFrom)) or getattr(node, "module", "") == "__future__" \
                or any(alias.name == "*" for alias in node.names):
            return [node]
        source = "." * getattr(node, "level", 0) + (getattr(node, "module", "") or "")
        parts = []
        for alias in node.names:
            one = ast.Import([alias]) if isinstance(node, ast.Import) else ast.ImportFrom(node.module, [alias], node.level)
            bound = alias.asname or alias.name.split(".")[0]
            full = "%s.%s" % (source, alias.name) if source else alias.name
            missing = ast.Call(ast.Name("_nar_missing", ast.Load()), [ast.Constant(full)], [])
            handler = ast.ExceptHandler(ast.Name("ImportError", ast.Load()), None, [ast.Assign([ast.Name(bound, ast.Store())], missing)])
            parts.append(ast.copy_location(ast.Try([ast.copy_location(one, node)], [handler], [], []), node))
        return [ast.fix_missing_locations(part) for part in parts]


PROBES = {}
_nar_missing = Missing


def compile_module(source, path, probe):
    tree = TolerantImports().visit(ast.parse(source, path))
    if probe:
        prober = Probe()
        tree = prober.visit(tree)
        PROBES.update(prober.owner)
    return compile(ast.fix_missing_locations(tree), path, "exec", dont_inherit=True)


def install_loader(root, probed):
    root = os.path.realpath(root)

    class Loader(importlib.machinery.SourceFileLoader):
        def get_code(self, fullname):
            path = self.get_filename(fullname)
            data = self.get_data(path)
            try:
                return compile_module(data, path, os.path.realpath(path) in probed)
            except RecursionError:
                return compile(data, path, "exec", dont_inherit=True)

        def exec_module(self, module):
            module.__dict__.update(HELPERS)
            super().exec_module(module)

    base = importlib.machinery.FileFinder.path_hook(
        (importlib.machinery.ExtensionFileLoader, importlib.machinery.EXTENSION_SUFFIXES),
        (Loader, importlib.machinery.SOURCE_SUFFIXES))

    def hook(path):
        real = os.path.realpath(path or os.getcwd())
        if (real + os.sep).startswith(root + os.sep) and "site-packages" not in real:
            return base(path)
        raise ImportError(path)

    sys.path_hooks.insert(0, hook)
    sys.path_importer_cache.clear()


HELPERS = {"_nar_c": _nar_c, "_nar_h": _nar_h, "_nar_k": _nar_k, "_nar_missing": _nar_missing}

# --------------------------------------------------------------------- side effects

EFFECTS = []
BOX = None
TOUCHED = False
_inside = False
ASKING = False

PATH_EVENTS = {
    "os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.chmod", "os.chown", "os.link",
    "os.symlink", "os.truncate", "os.utime", "shutil.rmtree", "shutil.move", "os.chflags", "os.setxattr", "os.removexattr",
}
HAS_DIR_FD = PATH_EVENTS - {"os.truncate", "shutil.rmtree", "shutil.move", "os.chflags", "os.setxattr", "os.removexattr"}
WRITING = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
ALWAYS = {
    "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork",
    "os.forkpty", "os.kill", "os.killpg", "signal.pthread_kill", "pty.spawn",
    "socket.connect", "socket.bind", "socket.sendto", "socket.sendmsg", "socket.getaddrinfo",
    "socket.gethostbyname", "socket.gethostbyaddr", "webbrowser.open", "syslog.syslog",
}


class EffectBlocked(PermissionError):
    pass


def _fd_path(fd):
    """The folder behind a file descriptor (Linux, then macOS)."""
    try:
        return os.readlink("/proc/self/fd/%d" % fd)
    except OSError:
        pass
    try:
        import fcntl
        return os.fsdecode(fcntl.fcntl(fd, 50, bytes(1024)).split(b"\0", 1)[0])
    except (ImportError, OSError, ValueError):
        return None


def _in_box(path, dir_fd=None):
    if isinstance(path, int):
        return True
    try:
        name = os.fsdecode(path)
    except (TypeError, ValueError):
        return True
    if isinstance(dir_fd, int) and dir_fd >= 0 and not os.path.isabs(name):
        folder = _fd_path(dir_fd)
        if folder is None:
            return False
        name = os.path.join(folder, name)
    real = os.path.realpath(name)
    return real == os.devnull or (real + os.sep).startswith(BOX + os.sep)


def _refuse(event, what):
    what = (event, _scrub(what))  # a path inside the project must read the same in both versions
    if not ASKING:
        EFFECTS.append(what)
    raise EffectBlocked(1, "blocked by notarefactor: %s %s" % what)


def close_gaps():
    """A few calls that change the outside world raise no audit event, or hide where they do it."""
    real_open = os.open

    def guarded_open(path, flags, mode=0o777, *, dir_fd=None):
        if not _inside and flags & WRITING and not _in_box(path, dir_fd):
            _refuse("write", str(path))
        return real_open(path, flags, mode, dir_fd=dir_fd)

    os.open = guarded_open
    for name in ("mkfifo", "mknod"):
        if hasattr(os, name):
            def guarded(path, *args, _real=getattr(os, name), _name=name, dir_fd=None, **kwargs):
                if not _in_box(path, dir_fd):
                    _refuse("os." + _name, str(path))
                return _real(path, *args, dir_fd=dir_fd, **kwargs)
            setattr(os, name, guarded)
    try:
        import _posixsubprocess
    except ImportError:
        return

    def fork_exec(args, *_rest):  # multiprocessing starts its children with this
        _refuse("run", repr([os.fsdecode(a) for a in args]))

    _posixsubprocess.fork_exec = fork_exec
    for name in ("subprocess", "multiprocessing.util"):
        module = sys.modules.get(name)
        if module is not None and hasattr(module, "_fork_exec"):
            module._fork_exec = fork_exec


def _audit(event, args):
    global _inside, TOUCHED
    if _inside or BOX is None:
        return
    if event != "open" and event not in PATH_EVENTS and event not in ALWAYS \
            and event != "sqlite3.connect":
        return
    _inside = True
    try:
        if event == "open":
            path, _mode, flags = args
            if not isinstance(flags, int) or not flags & WRITING:
                return
            if _in_box(path) and not ASKING:
                TOUCHED = True
                return
            what = ("write", str(path))
        elif event == "sqlite3.connect":
            if str(args[0]) in (":memory:", "") or _in_box(args[0]):
                TOUCHED = True
                return
            what = ("sqlite3", str(args[0]))
        elif event in PATH_EVENTS:
            paths = [a for a in args if isinstance(a, (str, bytes, os.PathLike))]
            if event == "os.symlink":
                paths = paths[1:]  # where the link points does not matter, where it is made does
            folder = args[-1] if event in HAS_DIR_FD else None
            if paths and all(_in_box(p, folder) for p in paths):
                TOUCHED = True
                return
            what = (event, " ".join(str(p) for p in paths))
        elif event == "subprocess.Popen":
            what = ("run", repr(args[1]))
        elif event.startswith("socket."):
            what = ("network", repr(args[-1] if event == "socket.connect" else args[0]))
        else:
            what = (event, _scrub(repr(args))[:200])
        _refuse(*what)
    finally:
        _inside = False


# ---------------------------------------------------------------------- determinism

NOW = 1735689600.0  # 2025-01-01T00:00:00Z


class _Clock:
    """Time only moves when the code looks at it or waits, by the same amount in both versions."""
    start = NOW
    ticks = 0
    step = 1e-6
    waited = 0.0

    @classmethod
    def now(cls):
        cls.ticks += 1
        return cls.start + cls.waited + cls.ticks * cls.step

    @classmethod
    def wait(cls, seconds):
        cls.waited += max(0.0, float(seconds))


class _NoWait(selectors.DefaultSelector):
    """asyncio.sleep(60) moves the clock by a minute and costs nothing."""

    def select(self, timeout=None):
        if timeout is not None and timeout > 0:
            _Clock.wait(timeout)
            timeout = 0
        return super().select(timeout)


def freeze():
    """Everything that reads the clock reads ours, so date.today() and time.strftime("%F") agree."""
    time.time = _Clock.now
    time.time_ns = lambda: int(_Clock.now() * 1e9)
    time.monotonic = time.perf_counter = time.process_time = time.thread_time = _Clock.now
    time.monotonic_ns = time.perf_counter_ns = time.process_time_ns = time.thread_time_ns = time.time_ns
    time.clock_gettime, time.clock_gettime_ns = lambda _id, /: _Clock.now(), lambda _id, /: time.time_ns()
    time.sleep = _Clock.wait

    def at_our_time(real):
        return lambda seconds=None, /: real(_Clock.now() if seconds is None else seconds)

    real_asctime, real_strftime = time.asctime, time.strftime
    time.localtime, time.gmtime, time.ctime = map(at_our_time, (time.localtime, time.gmtime, time.ctime))
    time.asctime = lambda *when: real_asctime(*when or (time.localtime(),))
    time.strftime = lambda form, /, *when: real_strftime(form, *when or (time.localtime(),))
    os.getpid = lambda: 4242
    os.urandom = random._urandom = lambda n: bytes(random.getrandbits(8) for _ in range(n))
    uuid.uuid4 = lambda: uuid.UUID(int=random.getrandbits(128), version=4)
    uuid.uuid1 = lambda *a, **k: uuid.UUID(int=random.getrandbits(128), version=1)

    real_datetime, real_date = datetime.datetime, datetime.date

    class _Meta(type):
        def __instancecheck__(cls, obj):
            return isinstance(obj, cls._real)

        def __subclasscheck__(cls, sub):
            return issubclass(sub, cls._real)

    class FrozenDatetime(real_datetime, metaclass=_Meta):
        _real = real_datetime

        @classmethod
        def now(cls, tz=None):
            return real_datetime.fromtimestamp(_Clock.now(), tz)

        @classmethod
        def utcnow(cls):
            return real_datetime.fromtimestamp(_Clock.now(), datetime.timezone.utc).replace(tzinfo=None)

        @classmethod
        def today(cls):
            return real_datetime.fromtimestamp(_Clock.now())

    class FrozenDate(real_date, metaclass=_Meta):
        _real = real_date

        @classmethod
        def today(cls):
            return real_date.fromtimestamp(_Clock.now())

    for frozen, real in ((FrozenDatetime, real_datetime), (FrozenDate, real_date)):
        frozen.__name__ = frozen.__qualname__ = real.__name__
        frozen.__module__ = "datetime"
    datetime.datetime, datetime.date = FrozenDatetime, FrozenDate


# --------------------------------------------------------------- describing a result

ROOTS = []
# The text Python gives an object that has none of its own: <Cart object at 0x104c3d940>, <function <lambda> at 0x...>.
# Only there is a hexadecimal number an address. Anywhere else it is a colour, a mask or an id.
_OBJECT = re.compile(r"<[^<>]*(?:<[^<>]*>[^<>]*)*>")
_ADDRESS = re.compile(r"(?<= at )0x[0-9a-fA-F]+")


def _scrub(text):
    """Where a version lies must not look like a difference."""
    for root, name in ROOTS:
        text = text.replace(root, name)
    return _OBJECT.sub(lambda m: _ADDRESS.sub("0x...", m.group()), text) if " at 0x" in text else text


class _Budget:
    def __init__(self, left=MAX_NODES):
        self.left = left


def canon(v, budget, seen, depth=0):
    """A JSON-able description that is equal in both processes when the values are equal."""
    budget.left -= 1
    if budget.left < 0 or depth > 40:
        return ["..."]
    t = type(v)
    if v is None or t is bool:
        return v
    if t is int:
        return ["i", str(v) if abs(v) < 10 ** 4000 else hash(v)]
    if t is float:
        return ["f", repr(v)]
    if t is str:
        return ["s", _scrub(v)]
    if t in (bytes, bytearray):
        return ["b", t.__name__, bytes(v).hex()]
    if id(v) in seen:
        return ["ref", len(seen) - seen[id(v)]]  # it contains itself
    # Only the way down from the top is remembered. Whether two equal parts are one object
    # or two is not compared: constants are shared, and ids are reused.
    seen = dict(seen)
    seen[id(v)] = len(seen)
    if t in (list, tuple, collections.deque):
        return ["l", t.__name__, [canon(x, budget, seen, depth + 1) for x in v]]
    if t in (set, frozenset):
        items = [canon(x, budget, seen, depth + 1) for x in v]
        return ["set", t.__name__, sorted(items, key=json.dumps)]
    if isinstance(v, dict):
        return ["d", t.__name__, [[canon(k, budget, seen, depth + 1),
                                   canon(x, budget, seen, depth + 1)] for k, x in v.items()]]
    if isinstance(v, enum.Enum):
        return ["enum", t.__qualname__, v.name]
    if isinstance(v, (int, float, str, bytes)):
        return ["sub", t.__qualname__, repr(v)]
    if isinstance(v, (decimal.Decimal, fractions.Fraction, complex, datetime.date, datetime.time,
                      datetime.timedelta, datetime.tzinfo, pathlib.PurePath, uuid.UUID, range)):
        return ["v", t.__name__, _scrub(repr(v))]
    if isinstance(v, (tuple, list)):
        return ["l", t.__qualname__, [canon(x, budget, seen, depth + 1) for x in list(v)]]
    if isinstance(v, (io.StringIO, io.BytesIO)):
        if v.closed:
            return ["o", t.__name__, [["closed", True]]]
        return ["o", t.__name__, [["_at", ["i", str(v.tell())]], ["text", canon(v.getvalue(), budget, seen, depth + 1)]]]
    if isinstance(v, re.Pattern):
        return ["re", v.pattern if isinstance(v.pattern, str) else v.pattern.hex(), int(v.flags)]
    if isinstance(v, re.Match):
        return ["match", list(v.span()), canon(v.groups(), budget, seen, depth + 1)]
    if isinstance(v, BaseException):
        return ["exc", t.__qualname__, canon(v.args, budget, seen, depth + 1)]
    if depth == 0 and isinstance(v, (types.FunctionType, functools.partial)):
        return ["fn", try_out(v)]
    if isinstance(v, (contextlib._GeneratorContextManager, contextlib._AsyncGeneratorContextManager)):
        twin = type(v)(v.func, v.args, v.kwds)  # each one works only once
        return ["with", [try_with(v, None), try_with(twin, ValueError("inside"))]]
    if isinstance(v, (type, types.FunctionType, types.BuiltinFunctionType, types.ModuleType)):
        name = getattr(v, "__qualname__", v.__name__)
        if "<locals>" not in name:
            return ["name", name]
        INNER.append("made")  # it was made inside the function, and only its name can be told
        return ["o", name, [[k, canon(x, budget, seen, depth + 1)] for k, x in sorted(vars(v).items())
                            if not k.startswith("_") and not callable(x)] if isinstance(v, type) else []]
    if isinstance(v, types.MethodType):
        return ["name", v.__qualname__]
    if hasattr(v, "tolist") and hasattr(v, "dtype"):
        return ["array", str(v.dtype), list(getattr(v, "shape", ())),
                canon(v.tolist(), budget, seen, depth + 1)]
    if hasattr(v, "__next__"):
        out = []
        for x in v:
            out.append(canon(x, budget, seen, depth + 1))
            if len(out) >= MAX_ITEMS:
                out.append(["..."])
                break
        return ["iter", out]
    state = {}
    for klass in t.__mro__:
        slots = klass.__dict__.get("__slots__", ())
        for name in (slots,) if isinstance(slots, str) else slots:
            if name not in ("__dict__", "__weakref__") and hasattr(v, name):
                state[name] = getattr(v, name)
    state.update(getattr(v, "__dict__", {}))
    if depth < 4 and (state or depth == 0):
        for name, value in properties(v).items():
            state.pop(name, None)
            state["@" + name] = value
        if depth == 0 and all(str(k).startswith("_") for k in state):
            state.update(questions(v))
    if state:
        # A property may be huge or new; it must not use up what is left for the real fields.
        return ["o", t.__qualname__,
                [[k, canon(state[k], _Budget(400) if str(k)[:1] in "@." else budget, seen, depth + 1)]
                 for k in sorted(state, key=str)]]
    if t.__repr__ is object.__repr__:
        if hasattr(v, "__iter__"):
            return ["l", t.__qualname__, [canon(x, budget, seen, depth + 1)
                                          for _, x in zip(range(MAX_ITEMS), v)]]
        return ["o", t.__qualname__, []]
    return ["r", t.__qualname__, _scrub(repr(v))]


def properties(v):
    out = {}
    for name in dir(type(v)):
        if not name.startswith("_") and isinstance(inspect.getattr_static(type(v), name, None),
                                                   (property, functools.cached_property)):
            try:
                out[name] = getattr(v, name)
            except Exception as e:
                out[name] = e
            if len(out) >= 8:
                break
    return out


def questions(v):
    """An object that shows nothing in public is judged by what its methods answer."""
    out = {}
    for klass in type(v).__mro__[:-1]:
        for name, raw in list(vars(klass).items()):
            if not isinstance(raw, types.FunctionType) or len(out) >= 8 \
                    or name.startswith("_") and name not in ("__len__", "__iter__", "__str__", "__bool__"):
                continue
            need = [p for p in list(inspect.signature(raw).parameters.values())[1:]
                    if p.default is p.empty and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
            if need or "." + name in out:
                continue
            answer = ask(v, name)
            if answer is not None:
                out["." + name] = answer[0]
    return out


def ask(v, name):
    """Call one method on a copy of the object. Whatever it does there is not the tested code's doing."""
    global ASKING
    ASKING = True
    try:
        twin = copy.deepcopy(v)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return [settle(getattr(twin, name)())]
    except EffectBlocked:
        return None
    except Exception as e:
        return [type(e).__name__]
    finally:
        ASKING = False


def try_with(v, error):
    """A context manager is what it hands out, and what it does with an error inside the block."""
    enter, leave = ("__aenter__", "__aexit__") if hasattr(v, "__aenter__") else ("__enter__", "__exit__")
    try:
        given = canon(settle(getattr(v, enter)()), _Budget(), {}, 1)
        hidden = settle(getattr(v, leave)(type(error) if error else None, error, None))
        # The second time the arguments may have changed already, so only the end counts.
        return ["ret", given, ""] if error is None else ["ret", None, "%s an error inside" % ("hides" if hidden else "passes on")]
    except Timeout:
        raise
    except Exception as e:
        return ["exc", type(e).__name__, "for an error inside" if error else ""]


INNER = []  # what the result holds that could not be judged: "made" inside the function, or a "silent" function


def _echo(*args, **_kwargs):
    return args[0] if args else "Ab"


def try_out(fn, more=True):
    """A returned function (a closure, a decorator) is what it does, not its name."""
    try:
        need = [p for p in inspect.signature(fn).parameters.values()
                if p.default is p.empty and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
        many = any(p.kind is p.VAR_POSITIONAL for p in inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        need, many = [], None
    out, useful = [], False
    for row in ((1, 2, 3, 4), ("a", "b", "c", "d"), (2.5, 0, -1, 7), ([3, 1], [2], [], [0]), (_echo, 1, "a", _echo)) \
            if many is not None else ():
        args = row[:len(need) or (1 if many else 0)]
        given = ", ".join("a function" if x is _echo else repr(x) for x in args)
        try:
            value = settle(fn(*args))
            deeper = more and isinstance(value, (types.FunctionType, functools.partial)) and value is not _echo
            inner = try_out(value, False) if deeper else None
            useful = useful or not deeper or any(how == "ret" for how, _, _ in inner)
            out.append(["ret", ["fn", inner] if deeper else canon(value, _Budget(), {}, 1), given])
        except Timeout:
            raise
        except Exception as e:
            out.append(["exc", type(e).__name__, given])
        if not args:
            break
    if more and not useful:
        INNER.append("silent")
    return out


def loosen(c, hidden=False):
    """The same description without the details a caller rarely depends on.
    With ``hidden``, private fields and the order of dictionaries stay in."""
    if c is True or c is False:
        return ["n", "%d" % c]
    if not isinstance(c, list) or not c:
        return c
    tag = c[0]
    if tag == "i":
        return ["n", c[1]]
    if tag == "f":
        x = float(c[1])  # the last digits of a float depend on the order of the additions
        return ["n", "%d" % x if math.isfinite(x) and x == int(x) and abs(x) < 1e15 else "%.10g" % x]
    if tag in ("l", "iter"):  # a list and a tuple are close, but an iterator works only once
        return [tag, [loosen(x, hidden) for x in c[-1]]]
    if tag == "fn" and isinstance(c[1], list):
        return ["fn", [["ret", loosen(x[1], hidden)] if x[0] == "ret" else x[:2] for x in c[1]]]
    if tag == "with":
        return ["with", [["ret", loosen(x[1], hidden), x[2]] if x[0] == "ret" else x for x in c[1]]]
    if tag == "set":
        return ["set", sorted((loosen(x, hidden) for x in c[2]), key=json.dumps)]
    if tag == "d":
        pairs = [[loosen(k, hidden), loosen(v, hidden)] for k, v in c[2]]
        return ["d", pairs if hidden else sorted(pairs, key=json.dumps)]
    if tag == "o":
        name = c[1].rsplit(".", 1)[-1]
        return ["o", "" if name.startswith("_") else c[1],
                [[str(k).lstrip("@"), loosen(v, hidden)] for k, v in c[2]
                 if hidden and k != "_at" or not str(k).startswith("_")]]
    return c


def has_object(c):
    return isinstance(c, list) and (c[:1] == ["o"] or any(has_object(x) for x in c))


def digest(c):
    return hashlib.blake2b(json.dumps(c).encode("utf-8", "surrogatepass"), digest_size=10).hexdigest()


def outside(c):
    """The description without the private fields of objects that also have public ones."""
    if not isinstance(c, list):
        return c
    fields = [f for f in c[2] if not str(f[0]).startswith("_")] if c[:1] == ["o"] else []
    return c[:2] + [[[k, outside(v)] for k, v in fields]] if fields else [outside(x) for x in c]


def show(v, c):
    c = outside(c)
    if isinstance(v, types.MethodType):
        return "the method " + v.__qualname__
    if isinstance(c, list) and c and c[0] == "iter":
        text = "iterator over " + plain(c[1])
    else:
        try:
            text = repr(v)
        except Exception:
            text = plain(c)
        if text.startswith("<") and isinstance(c, list) and c and c[0] in ("o", "fn", "with") or " object at 0x" in text:
            text = plain(c)
    text = _scrub(text)
    return text if len(text) <= 5000 else text[:5000] + "..."


def plain(c):
    """Readable text for a canonical description (used when repr says too little)."""
    if not isinstance(c, list) or not c:
        return repr(c)
    tag = c[0]
    if tag in ("i", "f"):
        return c[1]
    if tag == "s":
        return repr(c[1])
    if tag == "l":
        return "[" + ", ".join(plain(x) for x in c[2]) + "]"
    if tag == "d":
        return "{" + ", ".join("%s: %s" % (plain(k), plain(v)) for k, v in c[2]) + "}"
    if tag == "o":
        return "%s(%s)" % (c[1], ", ".join(
            "%s=%s" % (str(k).lstrip("@"), plain(v)) if str(k)[:1] != "." else "%s() gives %s" % (k[1:], plain(v))
            for k, v in c[2] if k != "_at"))
    if tag == "with":
        return "a context manager that " + " and ".join(
            " ".join(filter(None, ["gives " + plain(value) if how == "ret" else "raises " + value, more]))
            if how == "exc" or not more else more for how, value, more in c[1])
    if tag == "fn" and not c[1]:
        return "a function"
    if tag == "fn":
        return "a function that gives " + ", ".join(
            (plain(x) if how == "ret" else x) + (" for " + given if given else "") for how, x, given in c[1])
    if tag in ("...", "ref"):
        return "..."
    if all(isinstance(x, list) for x in c):
        return "[" + ", ".join(plain(x) for x in c) + "]"
    return " ".join(str(x) for x in c[1:])


# --------------------------------------------------------------- describing a target

NAMES = {
    "SimpleNamespace": types.SimpleNamespace, "Decimal": decimal.Decimal,
    "Fraction": fractions.Fraction, "Path": pathlib.Path, "datetime": datetime,
    "OrderedDict": collections.OrderedDict, "UUID": uuid.UUID,
    "StringIO": io.StringIO, "BytesIO": io.BytesIO, "deque": collections.deque,
}


BLANKS = set()


def _blank(cls, **attrs):
    """An instance made without running __init__ (only when the constructor will not work)."""
    obj = object.__new__(cls)
    BLANKS.add(id(obj))
    for k, v in attrs.items():
        try:
            object.__setattr__(obj, k, v)
        except AttributeError:
            pass
    return obj


NAMES["_blank"] = _blank
STANDARD = frozenset(NAMES)

SIMPLE = {int: "int", float: "float", str: "str", bool: "bool", bytes: "bytes", complex: "float",
          type(None): "none", list: "list", tuple: "tuple", set: "set", frozenset: "set",
          dict: "dict", object: "any", bytearray: "bytes", collections.OrderedDict: "dict",
          datetime.timedelta: "timedelta", datetime.time: "time", decimal.Decimal: "decimal",
          fractions.Fraction: "fraction", pathlib.Path: "path", pathlib.PurePath: "path",
          uuid.UUID: "uuid", re.Pattern: "pattern"}


def spec_of(ann, depth=0):
    """Turn an annotation into a small JSON recipe for making values."""
    if ann is inspect.Parameter.empty or ann is typing.Any or isinstance(ann, (str, Missing)):
        return None
    if ann is None:
        return {"t": "none"}
    if isinstance(ann, typing.TypeVar):
        options = ann.__constraints__ or ((ann.__bound__,) if ann.__bound__ else ())
        return {"t": "union", "o": [spec_of(o, depth) for o in options]} if options else None
    if isinstance(ann, type) and getattr(ann, "_real", None) is not None:
        ann = ann._real
    if isinstance(ann, type) and issubclass(ann, datetime.datetime):
        return {"t": "datetime"}
    if isinstance(ann, type) and issubclass(ann, datetime.date):
        return {"t": "date"}
    if isinstance(ann, type) and ann in SIMPLE:
        return {"t": SIMPLE[ann]}
    origin, args = typing.get_origin(ann), typing.get_args(ann)
    if origin is not None:
        if origin is typing.Union or origin is getattr(types, "UnionType", None):
            return {"t": "union", "o": [spec_of(a, depth) for a in args]}
        if origin is typing.Literal:
            return {"t": "literal", "v": [repr(a) for a in args]}
        if origin is getattr(typing, "Annotated", None):
            return spec_of(args[0], depth)
        if origin in (typing.ClassVar, typing.Final):
            return spec_of(args[0], depth) if args else None
        if origin is collections.abc.Callable:
            return {"t": "callable", "r": spec_of(args[1], depth + 1) if len(args) == 2 else None}
        if isinstance(origin, type):
            if issubclass(origin, tuple):
                if len(args) == 2 and args[1] is Ellipsis:
                    return {"t": "tuple", "e": spec_of(args[0], depth + 1)}
                return {"t": "tuple", "f": [spec_of(a, depth + 1) for a in args]}
            if issubclass(origin, collections.abc.Mapping):
                return {"t": "dict", "k": spec_of(args[0], depth + 1), "v": spec_of(args[1], depth + 1)}
            if issubclass(origin, collections.abc.Set):
                return {"t": "set", "e": spec_of(args[0], depth + 1)}
            if issubclass(origin, collections.abc.Iterable):
                kind = "iter" if issubclass(origin, collections.abc.Iterator) else "list"
                return {"t": kind, "e": spec_of(args[0], depth + 1)}
        return None
    if not isinstance(ann, type):
        bound = getattr(ann, "__supertype__", None)
        return spec_of(bound, depth) if bound else None
    if issubclass(ann, enum.Enum):
        NAMES.setdefault(ann.__name__, ann)
        return {"t": "literal", "v": ["%s.%s" % (ann.__name__, m) for m in list(ann.__members__)[:20]]}
    if hasattr(ann, "__total__") and hasattr(ann, "__annotations__"):
        return {"t": "fields", "f": {k: spec_of(v, depth + 1) for k, v in hints(ann).items()}}
    if issubclass(ann, collections.abc.Mapping):
        return {"t": "dict"}
    if inspect.isabstract(ann) or ann.__module__ in ("typing", "collections.abc", "abc", "io"):
        if issubclass(ann, io.IOBase) or "IO" in ann.__name__:
            return {"t": "file"}
        return {"t": "list"} if issubclass(ann, collections.abc.Iterable) else None
    return class_spec(ann, depth)


def hints(obj):
    try:
        return typing.get_type_hints(obj)
    except Exception:
        try:
            return dict(getattr(obj, "__annotations__", {}) or {})
        except Exception:
            return {}


def class_spec(cls, depth=0):
    if depth > 3 or cls.__module__ == "builtins":
        return None
    if cls.__module__ == MODULE:
        NAMES[cls.__name__] = cls  # the project's own Fraction wins over the standard one
    NAMES.setdefault(cls.__name__, cls)
    if NAMES[cls.__name__] is not cls:
        return None
    return {"t": "new", "c": cls.__name__, "p": params_of(cls, depth + 1)}


def src_of(value, depth=0):
    """Python source for a default value, or None when it has no simple spelling."""
    if value is None or type(value) in (bool, int, str, bytes):
        return repr(value)
    if type(value) is float:
        return repr(value) if math.isfinite(value) else "float(%r)" % str(value)
    if depth < 4 and type(value) in (list, tuple, dict, set, frozenset):
        parts = list(value.items()) if isinstance(value, dict) else [(None, x) for x in value]
        text = [(src_of(k, depth + 1), src_of(x, depth + 1)) for k, x in parts]
        if any(x is None or k is None for k, x in text):
            return None
        if isinstance(value, dict):
            return "{" + ", ".join("%s: %s" % kx for kx in text) + "}"
        body = ", ".join(x for _, x in text)
        if isinstance(value, list):
            return "[" + body + "]"
        if isinstance(value, tuple):
            return "(" + body + ("," if len(text) == 1 else "") + ")"
        return "%s([%s])" % (type(value).__name__, body)
    if isinstance(value, enum.Enum):
        NAMES.setdefault(type(value).__name__, type(value))
        return "%s.%s" % (type(value).__name__, value.name)
    return None


def params_of(obj, depth=0):
    try:
        signature = inspect.signature(obj)
    except (TypeError, ValueError):
        return []
    types_ = hints(obj.__init__ if isinstance(obj, type) and "__init__" in vars(obj) else obj)
    out = []
    for p in signature.parameters.values():
        spec = spec_of(types_.get(p.name, p.annotation), depth)
        out.append({"name": p.name, "kind": p.kind.name, "spec": spec,
                    "optional": p.default is not inspect.Parameter.empty,
                    "default": None if p.default is inspect.Parameter.empty else src_of(p.default)})
    return out


def siblings(cls):
    """The other public methods, so a test can bring an object into an interesting state."""
    out = {}
    for name, raw in vars(cls).items():
        if isinstance(raw, types.FunctionType) and not name.startswith("_") and len(out) < 12:
            out[name] = params_of(raw)[1:]
    return out


TARGETS = {}
MODULE = None


def module_file(module):
    return os.path.realpath(getattr(module, "__file__", None) or module.__spec__.origin)


def describe(module, qual):
    """Find ``Class.method`` or ``function`` and say how to call it."""
    owner, obj, raw = None, module, None
    for part in qual.split("."):
        owner, raw = obj, inspect.getattr_static(obj, part)
        obj = getattr(obj, part)
    if isinstance(obj, Missing):
        return {"error": "wrapped by a package that is not installed"}
    inner = raw.fget if isinstance(raw, property) else getattr(raw, "__func__", raw)
    code = getattr(inspect.unwrap(inner), "__code__", None) if callable(inner) else None
    info = {"kind": "function", "params": [], "line": code and code.co_firstlineno}
    if isinstance(owner, type):
        class_spec(owner)  # so that a call can name it
        if isinstance(raw, (staticmethod, classmethod)):
            info["kind"] = "function"
        elif isinstance(raw, property) or not callable(raw):
            info.update(kind="property", self=class_spec(owner), cls=owner.__name__, siblings=siblings(owner))
            TARGETS[qual] = (owner, qual.rsplit(".", 1)[-1], "property")
            return info
        elif qual.endswith(("__init__", "__new__", "__post_init__")):
            info["params"] = params_of(owner)
            TARGETS[qual] = (None, owner, "function")
            return info
        else:
            info.update(kind="method", self=class_spec(owner), cls=owner.__name__)
            info["params"] = params_of(obj)[1:]
            info["siblings"] = siblings(owner)
            TARGETS[qual] = (owner, qual.rsplit(".", 1)[-1], "method")
            return info
    if not callable(obj):
        return {"error": "not callable"}
    info["own"] = code is not None and os.path.realpath(code.co_filename) == module_file(module)
    info["params"] = params_of(obj)
    TARGETS[qual] = (None, obj, "function")
    return info


# --------------------------------------------------------------------- running calls


class Timeout(BaseException):
    pass


def _alarm(_signum, _frame):
    raise Timeout()


def set_timers(limit):
    """CPU time decides, so a busy machine does not look like an endless loop. The wall clock
    only catches calls that wait for something that never comes."""
    if hasattr(signal, "setitimer"):
        again = 0.25 if limit else 0  # code with a bare "except:" may swallow the first one
        signal.setitimer(signal.ITIMER_PROF, limit, again)
        signal.setitimer(signal.ITIMER_REAL, limit * 6, again)


def run_async(work):
    loop = asyncio.SelectorEventLoop(_NoWait())
    try:
        return loop.run_until_complete(work)
    finally:
        for task in asyncio.all_tasks(loop):
            task.cancel()
        loop.close()


def settle(value):
    """Run a coroutine to its end; leave everything else alone."""
    if inspect.iscoroutine(value):
        return run_async(value)
    if hasattr(value, "__anext__"):
        async def collect():
            out = []
            async for x in value:
                out.append(x)
                if len(out) >= MAX_ITEMS:
                    break
            return out
        return run_async(collect())
    return value


def describe_state(values):
    budget = _Budget()
    return [canon(v, budget, {}, 1) for v in values]


def files_left():
    found = []
    for folder, _dirs, names in os.walk(BOX):
        for name in sorted(names):
            path = os.path.join(folder, name)
            try:
                with open(path, "rb") as f:
                    data = f.read(200000)
            except OSError:
                data = b""
            found.append([os.path.relpath(path, BOX), hashlib.sha1(data).hexdigest()[:12], len(data)])
    return sorted(found)


def clear_box():
    global TOUCHED, _inside
    _inside = True
    try:
        for name in os.listdir(BOX):
            path = os.path.join(BOX, name)
            shutil.rmtree(path, True) if os.path.isdir(path) and not os.path.islink(path) \
                else os.unlink(path)
    finally:
        _inside = False
    TOUCHED = False


def play(obj, step):
    """One more call on the same object, described like the main one."""
    try:
        value = getattr(obj, step["m"])
        if not step.get("property"):
            value = settle(value(*[eval(a, dict(NAMES)) for a in step["a"]], **{k: eval(a, dict(NAMES)) for k, a in step["k"].items()}))
        c = canon(value, _Budget(), {})
        return {"k": "ret", "l": digest(loosen(c)), "v": show(value, c)}
    except Timeout:
        raise
    except Exception as e:
        return {"k": "exc", "l": type(e).__name__, "v": _scrub("%s: %s" % (type(e).__name__, e))[:300]}


def telling(e):
    """What an error says to a program: an exit code, a status, a field. Sentences are for people."""
    if isinstance(e, SystemExit):
        said = {"exit code": 0 if e.code is None else e.code if isinstance(e.code, int) else 1}
    elif type(e).__module__ == "builtins":
        return {}
    else:
        said = dict({k: v for k, v in getattr(e, "__dict__", {}).items() if not k.startswith("_")}, **{
            str(i): x for i, x in enumerate(e.args) if not (isinstance(x, str) and " " in x)})
    said = {k: canon(x, _Budget(200), {}, 1) for k, x in said.items()}
    return {k: [digest(loosen(c)), plain(c)[:100]] for k, c in said.items()}


def lacking(error, args, kwargs, obj):
    """The new code may read a field that our stand-in object does not have. That says nothing
    about the code, only about the stand-in: name the field, so the next one has it."""
    if not isinstance(error, AttributeError):
        return None
    found = re.search(r"'([\w.]+)' object has no attribute '(\w+)'", str(error))
    if not found:
        return None
    holder = getattr(error, "obj", None)
    if holder is None:
        places = [(i, a) for i, a in enumerate(args)] + list(kwargs.items()) + [("self", obj)]
        holder = next((a for _, a in places if type(a).__name__ == found.group(1).rsplit(".", 1)[-1]), None)
    if type(holder) is not types.SimpleNamespace and id(holder) not in BLANKS:
        return None
    where = next((i for i, a in enumerate(args) if a is holder), None)
    if where is None:
        where = next((k for k, a in kwargs.items() if a is holder), "self" if holder is obj else None)
    return [where, found.group(2)]


def public_state(obj):
    c = canon(obj, _Budget(), {}, 1)  # only look: asking its methods would change it
    fields = [f for f in c[2] if str(f[0])[:1] != "."] if isinstance(c, list) and c and c[0] == "o" else [["value", c]]
    return {str(k).lstrip("@"): [digest(loosen(v)), plain(v)[:200]] for k, v in fields if not str(k).startswith("_")}


def module_state(names):
    """The module's own plain data under these names, such as SEEN or Box.made."""
    out = {}
    for path in names:
        value = sys.modules[MODULE]
        for part in path.split("."):
            value = getattr(value, part, value)
        if isinstance(value, (type(None), bool, int, float, str, bytes, tuple, list, dict, set, frozenset, collections.deque)):
            c = canon(value, _Budget(), {}, 1)
            out[path] = [digest(loosen(c)), plain(c)[:200]]
    return out


def handed_back(value, obj, args):
    """Where an argument that can change is kept or returned as the very same object, not as a copy."""
    given = [x for x in args if isinstance(x, (list, dict, set, bytearray, collections.deque, types.SimpleNamespace))]
    places = [("", value)] + [("." + k, x) for o in (value, obj) for k, x in list(getattr(o, "__dict__", {}).items())[:40]
                              if not k.startswith("_")]
    return sorted({name for name, x in places if any(x is y for y in given + [obj] * (name == "" and obj is not None))})


def twins(obj):
    """Is an object equal to a copy of itself, and can it be put into a set?"""
    try:
        equal = bool(copy.copy(obj) == obj)
    except Exception:
        equal = None
    return equal, type(obj).__hash__ is not None


def private_state(obj):
    """Digests only: the parent uses them to say that something inside differs."""
    found = {}
    for k, v in list(getattr(obj, "__dict__", {}).items())[:40]:
        if k.startswith("_"):
            found[k] = digest(loosen(canon(v, _Budget(2000), {}, 1), True))
    return found


OPERATORS = {"__%s__" % n: getattr(operator, n) for n in (
    "eq ne lt le gt ge add sub mul truediv floordiv mod pow matmul lshift rshift and_ or_ xor").split()}
OPERATORS.update({"__and__": operator.and_, "__or__": operator.or_})


def run_call(call, limit):
    global CALLING, _inside
    owner, attr, kind = TARGETS[call["target"]]
    if call.get("as", kind) != kind:  # used the way the old version is used: a property that became a method is no property
        name, kind = call["target"].rsplit(".", 1)[-1], call["as"]
        owner, attr = (None, getattr(owner, name)) if kind == "function" else (object, name)
    HITS.clear()
    PAIRS.clear()
    EFFECTS.clear()
    MISSING_USED.clear()
    BLANKS.clear()
    ASKED.clear()
    other = call.get("other")  # another roll of the dice, to see whether the result depends on it
    random.seed(1 if other else 0)
    _Clock.ticks, _Clock.waited, _Clock.step = 0, 0.0, 7e-3 if other else 1e-6
    _Clock.start = call.get("now", NOW)
    out, err = io.StringIO(), io.StringIO()
    res = {}
    try:
        set_timers(limit)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                warnings.catch_warnings(record=True) as warned:
            warnings.simplefilter("always")
            CALLING = True
            try:
                args = [eval(a, dict(NAMES)) for a in call["args"]]
                kwargs = {k: eval(a, dict(NAMES)) for k, a in call["kwargs"].items()}
                obj = eval(call["self"], dict(NAMES)) if owner is not None else None
                for step in call.get("prep", ()):
                    play(obj, step)
            except Timeout:
                raise
            except BaseException as e:
                return {"k": "setup", "x": type(e).__name__, "v": _scrub(str(e))[:200]}
            begin, inner = (public_state(obj), private_state(obj)) if owner is not None else ({}, {})
            shared = module_state(call.get("watch", ()))
            HITS.clear()
            PAIRS.clear()
            out.seek(0), out.truncate(0), err.seek(0), err.truncate(0)
            source = call["args"] + list(call["kwargs"].values())
            # Looking at an iterator or a file uses it up, so look at a twin instead.
            once = any("iter(" in text or "IO(" in text for text in source)
            before = describe_state([eval(text, dict(NAMES)) for text in source] if once
                                    else args + list(kwargs.values()))
            try:
                if call.get("skip"):  # only the calls around it, to see whose doing a difference is
                    value = None
                elif kind == "property":
                    value = getattr(obj, attr)
                else:
                    value = (attr if owner is None else getattr(obj, attr))(*args, **kwargs)
                if value is NotImplemented and attr in OPERATORS:  # then Python asks the other side, or gives up
                    value = OPERATORS[attr](obj, *args)
                later = "a coroutine" if inspect.iscoroutine(value) else \
                    "an asynchronous iterator" if hasattr(value, "__anext__") else ""
                value = settle(value)
                INNER.clear()
                own = value is not None and any(value is x for x in [obj] + args + list(kwargs.values()))
                c = canon(value, _Budget(), {}, 1 if own else 0)
                loose = loosen(c)
                res = {"k": "ret", "d": digest(c), "l": digest(loose), "v": plain(c) if call.get("full") else show(value, c),
                       "aw": later, "in": sorted(set(INNER)), "own": handed_back(value, obj, args + list(kwargs.values()))}
                if call["target"].endswith(".__init__"):
                    res["same"], res["hash"] = twins(value)
                if has_object(loose):
                    res["t"], res["h"] = loose, loosen(c, True)  # objects may gain fields, so the parent looks closer
                elif call.get("other") is not None:
                    res["t"] = loose
            except Timeout:
                raise
            except (KeyboardInterrupt, GeneratorExit):
                raise
            except BaseException as e:
                gap = lacking(e, args, kwargs, obj)
                if gap:
                    return {"k": "gap", "need": gap, "v": _scrub(str(e))[:200], "c": sorted(HITS)}
                names = [k.__name__ for k in type(e).__mro__]
                res = {"k": "exc", "x": type(e).__name__, "mro": names[:-1],
                       "v": _scrub("%s: %s" % (type(e).__name__, e))[:400],
                       "says": telling(e)}
            after = describe_state(args + list(kwargs.values()))
            moved = [(i, c) for i, (b, c) in enumerate(zip(before, after)) if b != c and loosen(b) != loosen(c)]
            if moved:
                res["m"] = digest([loosen(c) for c in after])
                res["mv"] = [[i, plain(c)[:300]] for i, c in moved]
            now = module_state(shared)
            res["g0"], res["g"] = list(now), {k: v for k, v in now.items() if v[0] != shared[k][0]}
            res["q"], res["z"] = sorted(ASKED), _Clock.waited
            if warned:
                res["w"] = sorted({"%s: %s" % (w.category.__name__, _scrub(str(w.message))[:200]) for w in warned})
            if owner is not None:
                res["s0"], res["s"] = {k: v[0] for k, v in begin.items()}, public_state(obj)
                res["i0"], res["i"] = inner, private_state(obj)
                if call.get("post"):
                    res["then"] = play(obj, call["post"])
                    res["again"] = play(obj, {"m": call["target"].rsplit(".", 1)[-1], "property": kind == "property",
                                              "a": call["args"], "k": call["kwargs"]})
    except Timeout:
        res = {"k": "hang", "v": "still running after %.1f s" % limit}
    finally:
        set_timers(0)
        CALLING = False
    if MISSING_USED:
        return {"k": "missing", "v": MISSING_USED[0]}
    if out.getvalue():
        res["o"] = _scrub(out.getvalue())[:2000]
    if err.getvalue():
        res["e"] = _scrub(err.getvalue())[:2000]
    if EFFECTS:
        res["f"] = [list(e) for e in EFFECTS[:20]]
    if TOUCHED:
        _inside = True
        left = files_left()
        _inside = False
        if left:  # a temporary file that is gone again changed nothing
            res["files"] = left
        clear_box()
    res["c"] = sorted(HITS)
    res["p"] = [p for p in PAIRS if all(not isinstance(x, bytes) for x in p)]
    return res


def run_tests(cfg):
    """Generated tests, run the way pytest would: real clock, real chance, same wall."""
    enter(cfg)
    sys.path[:0] = [os.path.normpath(os.path.join(cfg["root"], r)) for r in cfg["roots"]]

    class Raises:
        def __enter__(self):
            return self

        def __exit__(self, kind, value, _trace):
            assert kind is not None and issubclass(kind, Exception)
            self.value = value
            return True

    pytest = types.ModuleType("pytest")
    pytest.raises = lambda *_: Raises()
    passed = []
    for body in cfg["tests"]:
        out = io.StringIO()
        capsys = types.SimpleNamespace(readouterr=lambda: types.SimpleNamespace(out=out.getvalue(), err=""))
        try:
            set_timers(20)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                exec(body, {"pytest": pytest, "capsys": capsys, "__name__": "generated"})
            passed.append(True)
        except (Exception, Timeout):
            passed.append(False)
        finally:
            set_timers(0)
    return {"ok": True, "passed": passed}


ASKED = set()


def note_questions(root):
    """Remember the environment variables that the project's own code looks for and does not find."""
    kind = type(os.environ)
    real = kind.__getitem__

    def looked_up(self, key):
        try:
            return real(self, key)
        except KeyError:
            frame = sys._getframe(1)
            while frame and (frame.f_globals is globals() or frame.f_globals.get("__name__") in ("os", "_collections_abc", "collections.abc")):
                frame = frame.f_back
            if frame and os.path.realpath(frame.f_code.co_filename).startswith(os.path.realpath(root) + os.sep):
                ASKED.add(str(key))
            raise
    kind.__getitem__ = looked_up
    kind.__contains__ = lambda self, key: self.get(key) is not None


def enter(cfg):
    global BOX
    BOX = os.path.realpath(cfg["box"])
    os.chdir(BOX)
    os.environ["HOME"] = BOX
    sys.addaudithook(_audit)
    close_gaps()


def this_version(path, project, root):
    """PYTHONPATH and "pip install -e" lead to the project as it is now. Take the copy of the version under test."""
    real = os.path.realpath(path)
    if not project or not (real + os.sep).startswith(project + os.sep):
        return path
    copy_ = os.path.join(root, os.path.relpath(real, project))
    return copy_ if os.path.exists(copy_) else path  # what git does not know (a virtual environment) stays where it is


def load(cfg):
    root = cfg["root"]
    for path in {root, os.path.realpath(root), cfg["box"], os.path.realpath(cfg["box"])}:
        ROOTS.append((path, "<project>"))
    for path in {os.path.dirname(root), os.path.dirname(os.path.realpath(root))}:
        ROOTS.append((path, "<project>/.."))
    ROOTS.sort(key=lambda pair: len(pair[0]), reverse=True)
    freeze()
    path = os.path.join(root, cfg["file"])
    install_loader(root, {os.path.realpath(path)})
    folders = [os.path.join(root, cfg["import_root"]), root, os.path.join(root, "src")]
    sys.path[:0] = [f for f in dict.fromkeys(os.path.normpath(f) for f in folders) if os.path.isdir(f)]
    enter(cfg)
    note_questions(root)
    name = cfg["module"]
    sys.argv = [path]
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        if name in sys.modules or name in getattr(sys, "stdlib_module_names", ()) \
                or not all(part.isidentifier() for part in name.split(".")):
            # Same name as something Python already uses: load our file beside it.
            spec = importlib.util.spec_from_file_location("nar_" + re.sub(r"\W", "_", name), path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            module.__dict__.update(HELPERS)
            with open(path, "rb") as f:
                code = compile_module(f.read(), path, True)
            exec(code, module.__dict__)
        else:
            module = importlib.import_module(name)
    global MODULE
    MODULE = module.__name__
    info = {}
    for qual in cfg["targets"]:
        try:
            info[qual] = describe(module, qual)
        except Exception as e:
            info[qual] = {"error": "%s: %s" % (type(e).__name__, _scrub(str(e))[:200])}
    branches = {}
    for i, (qual, both) in PROBES.items():
        branches.setdefault(qual, []).extend([i * 2 + 1, i * 2] if both else [i * 2 + 1])
    names = {n: c.__module__ for n, c in NAMES.items() if isinstance(c, type) and n not in STANDARD}
    return {"ok": True, "info": info, "branches": branches, "names": names,
            "stand_ins": [n for n, v in vars(module).items() if isinstance(v, Missing)],
            "python": "%d.%d" % sys.version_info[:2]}


def main():
    cfg = json.loads(sys.argv[1])  # our own folder, the first one, must not shadow the project's modules
    sys.path[:] = [this_version(p, cfg["project"], cfg["root"]) for p in cfg["path"] + sys.path[1:]]
    for finder in sys.meta_path:  # the other way in which "pip install -e" leads to the project
        table = getattr(sys.modules.get(getattr(finder, "__module__", "")), "MAPPING", None)
        if isinstance(table, dict):
            table.update({name: this_version(p, cfg["project"], cfg["root"]) for name, p in table.items() if isinstance(p, str)})
    wire_in = os.fdopen(os.dup(0), "r", encoding="utf-8")
    wire_out = os.fdopen(os.dup(1), "w", encoding="utf-8")
    null = os.open(os.devnull, os.O_RDWR)
    os.dup2(null, 0), os.dup2(null, 1), os.dup2(null, 2)
    sys.dont_write_bytecode = True
    sys.setrecursionlimit(600)

    def send(obj):
        wire_out.write(json.dumps(obj) + "\n")
        wire_out.flush()

    if hasattr(signal, "setitimer"):
        signal.signal(signal.SIGALRM, _alarm)
        signal.signal(signal.SIGPROF, _alarm)
    try:
        ready = run_tests(cfg) if "tests" in cfg else load(cfg)
    except BaseException as e:
        send({"ok": False, "error": _scrub("%s: %s" % (type(e).__name__, e))[:500]})
        return
    send(ready)
    for line in wire_in:
        call = json.loads(line)
        try:
            result = run_call(call, cfg["limit"])
        except BaseException as e:
            result = {"k": "setup", "x": type(e).__name__, "v": _scrub(str(e))[:200]}
        try:
            send(result)
        except (ValueError, UnicodeError):
            send({"k": "setup", "x": "Unsendable", "v": ""})


if __name__ == "__main__":
    main()
