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
import contextvars
import copy
import copyreg
import dataclasses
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
import itertools
import json
import logging
import math
import operator
import os
import pathlib
import random
import re
import selectors
import shutil
import signal
import stat
import sys
import threading
import time
import types
import typing
import urllib.parse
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


def _nar_h(i, value=None):
    """An except handler, a match case or a part that changed was entered."""
    HITS.add(i * 2 + 1)
    return value


def _nar_d(i, value=None):
    """A statement that changed was not only entered, it also worked."""
    HITS.add(i * 2)
    return value


def _nar_k(name, a, b):
    """A comparison: remember both sides, so the search can aim for the boundary."""
    if len(PAIRS) < 40 and type(a) in SCALAR:
        if type(b) in SCALAR:
            PAIRS.append((a, b))
        elif type(b) in (list, tuple, set, frozenset, dict) and len(b) <= 30:
            PAIRS.extend((a, x) for x in list(b)[:8] if type(x) in SCALAR)
    return OPS[name](a, b)


class Probe(ast.NodeTransformer):
    def __init__(self, wanted=()):
        self.count = 0
        self.owner = {}
        self.stack = []
        self.wanted = set(map(tuple, wanted))  # the parts that changed, see changes.pieces: did a call get there?
        self.marks = {}  # {such a part: its number}

    def new_id(self, both=True, kind="", node=None):
        i = self.count
        self.count += 1
        if both is not None:
            self.owner[i] = (".".join(self.stack), both)
        if node is not None and (kind, node.lineno, node.col_offset) in self.wanted:
            self.marks["%s:%d:%d" % (kind, node.lineno, node.col_offset)] = i
        return i

    def visit(self, node):
        done = super().visit(node)
        if not isinstance(node, ast.stmt) or ("s", node.lineno, node.col_offset) not in self.wanted:
            return done
        i, field = self.new_id(None, "s", node), self.WORK.get(type(node))
        before, after = (ast.copy_location(ast.Expr(self.call(name, i, node)), node) for name in ("_nar_h", "_nar_d"))
        if isinstance(node, (ast.With, ast.AsyncWith)):
            done.body.insert(0, after)
        elif field and getattr(node, field):
            setattr(done, field, self.call("_nar_d", i, node, getattr(done, field)))
        elif isinstance(node, self.SIMPLE):
            return [before, done, after]
        else:  # nothing of its own that can fail, or it is meant to
            return [before, after, done]
        return [before, done]

    WORK = {ast.Return: "value", ast.For: "iter", ast.AsyncFor: "iter", getattr(ast, "Match", None): "subject"}
    SIMPLE = (ast.Expr, ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Assert, ast.Delete, ast.Import, ast.ImportFrom)

    @staticmethod
    def call(name, i, node, *value):
        return ast.copy_location(ast.Call(ast.Name(name, ast.Load()), [ast.Constant(i), *value], []), node)

    def mark(self, kind, node, *value):
        return self.call("_nar_h", self.new_id(None, kind, node), node, *value)

    def block(self, body):
        return [part for s in body for one in [self.visit(s)] for part in (one if isinstance(one, list) else [one])]

    def cond(self, node):
        # In a test only truthiness matters, so operands may safely become bools.
        if isinstance(node, ast.BoolOp):
            node.values = [self.cond(v) for v in node.values]
            return node
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            node.operand = self.cond(node.operand)
            return node
        if isinstance(node, ast.Constant):
            return self.visit(node)
        i = self.new_id(True, "c", node)
        call = ast.Call(ast.Name("_nar_c", ast.Load()), [ast.Constant(i), self.visit(node)], [])
        return ast.copy_location(call, node)

    def _tested(self, node):
        node.test = self.cond(node.test)
        for field in ("body", "orelse"):
            part = getattr(node, field, None)
            if isinstance(part, list):
                setattr(node, field, self.block(part))
            elif part is not None:
                changed = ("e", part.lineno, part.col_offset) in self.wanted
                setattr(node, field, self.mark("e", part, self.visit(part)) if changed else self.visit(part))
        return node

    visit_If = visit_While = visit_IfExp = _tested

    def visit_Assert(self, node):
        node.test = self.cond(node.test)
        return node

    def visit_comprehension(self, node):
        node.iter = self.visit(node.iter)
        node.ifs = [self.cond(c) for c in node.ifs]
        return node

    def _entered(self, node, place):
        i = self.new_id(False, "h", place)
        mark = ast.Expr(ast.Call(ast.Name("_nar_h", ast.Load()), [ast.Constant(i)], []))
        node.body = [ast.copy_location(mark, node.body[0])] + self.block(node.body)
        return node

    def visit_ExceptHandler(self, node):
        return self._entered(node, node)

    def visit_match_case(self, node):
        if node.guard is not None:
            node.guard = self.cond(node.guard)
        return self._entered(node, node.pattern)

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
        node.body = self.block(node.body)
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
        return Missing(object.__getattribute__(self, "_name") + " | ...")

    __ror__ = __or__

    def __instancecheck__(self, other):
        return bool(self._touch() and False)

    __subclasscheck__ = __instancecheck__

    def __iter__(self):
        self._touch()
        return iter(())

    def __bool__(self):
        self._touch()
        return True

    def _op(self, *_):
        return Missing(self._touch() + " ...")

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


PROBES, MARKS, WANTED = {}, {}, []
NOT_THERE = []  # imports of our file that fail although the package is there


def _nar_missing(name):
    e, where = sys.exc_info()[1], sys._getframe(1).f_code.co_filename
    package, dot, _ = (getattr(e, "name", None) or "").partition(".")
    if os.path.realpath(where) == OURS and (not isinstance(e, ModuleNotFoundError) or dot and package in sys.modules):
        NOT_THERE.append(_scrub(str(e)).partition(" (")[0])
    return Missing(name)


def called_alone(tree):
    """The names of functions that are called for what they do: nobody looks at what they return."""
    names = set()
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            read = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
            for n in ast.walk(fn):
                if isinstance(n, ast.Expr) or isinstance(n, ast.Assign) and all(isinstance(t, ast.Name) and t.id not in read for t in n.targets):
                    call = n.value.value if isinstance(n.value, ast.Await) else n.value
                    names.add(getattr(call.func, "attr", getattr(call.func, "id", "")) if isinstance(call, ast.Call) else "")
    return names


def compile_module(source, path, probe):
    tree = ast.parse(source, path)
    ALONE.update(called_alone(tree))
    tree = TolerantImports().visit(tree)
    if probe:
        prober = Probe(WANTED)
        tree = prober.visit(tree)
        PROBES.update(prober.owner)
        MARKS.update(prober.marks)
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
            if LEFT is not None:
                LEFT[module.__name__] = look_at(module)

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


HELPERS = {"_nar_c": _nar_c, "_nar_h": _nar_h, "_nar_d": _nar_d, "_nar_k": _nar_k, "_nar_missing": _nar_missing}

# --------------------------------------------------------------------- side effects

EFFECTS = []
BOX = None
TOUCHED = False
_STATE = threading.local()
ASKING = False


def _is_inside():
    return getattr(_STATE, "inside", False)


def _set_inside(flag):
    _STATE.inside = flag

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


def _in_box(path, dir_fd=None, allow_devnull=False, box=None, fd_path=_fd_path):
    target_box = BOX if box is None else box
    if not target_box:
        return False
    if isinstance(path, int) and not isinstance(path, bool):
        return True
    try:
        name = os.fsdecode(path)
        if "\x00" in name:
            return False
        if dir_fd is not None:
            fd = int.__index__(operator.index(dir_fd)) if type(dir_fd) is not int else dir_fd
            if fd >= 0 and not os.path.isabs(name):
                folder = fd_path(fd)
                if folder is None:
                    return False
                name = os.path.join(folder, name)
        real = os.path.realpath(name)
        if "\x00" in real:
            return False
    except (TypeError, ValueError, OSError):
        return False
    return (allow_devnull and real == os.devnull) or (real + os.sep).startswith(target_box + os.sep)


def _sqlite_in_box(target, box=None, in_box=_in_box):
    try:
        raw = os.fsdecode(target)
    except (TypeError, ValueError):
        return False
    if "\x00" in raw:
        return False
    if raw in (":memory:", ""):
        return True
    if raw[:5].lower() == "file:":
        try:
            body = raw[5:].split("#", 1)[0].split("?", 1)[0]
            if body.startswith("//"):
                rest = body[2:]
                slash = rest.find("/")
                authority = rest if slash < 0 else rest[:slash]
                path = "" if slash < 0 else rest[slash:]
                if authority.lower() not in ("", "localhost"):
                    return False
            else:
                path = body
            path = urllib.parse.unquote(path)
            if "\x00" in path:
                return False
            if path == ":memory:":
                return True
            if os.name == "nt" and len(path) >= 3 and path[0] == "/" and path[2] == ":":
                path = path[1:]
            return in_box(path, box=box)
        except (TypeError, ValueError):
            return False
    return in_box(raw, box=box)


def _refuse(event, what):
    what = (event, _scrub(what))  # a path inside the project must read the same in both versions
    if not ASKING:
        EFFECTS.append(what)
    raise EffectBlocked(1, "blocked by notarefactor: %s %s" % what)


def _plain_int(value):
    return value if type(value) is int else int.__index__(operator.index(value))


def _is_write_mode(mode):
    if isinstance(mode, str):
        return any(ch in mode for ch in "wax+")
    if isinstance(mode, (bytes, bytearray)):
        return any(ch in mode for ch in b"wax+")
    return False


def _install_wall(box):
    """Install the audit hook and wrap stdlib write paths that bypass audit events or omit dir_fd."""
    in_box = _in_box
    sql_ok = _sqlite_in_box
    refuse = _refuse
    local = _STATE
    native = sys.modules.get(os.name)
    targets = [m for m in (os, native) if m is not None]
    real_open = os.open

    def guarded_open(path, flags, mode=0o777, *, dir_fd=None):
        if not getattr(local, "inside", False):
            try:
                is_write = bool(int.__and__(_plain_int(flags), WRITING))
            except (TypeError, ValueError):
                is_write = True
            if is_write and not in_box(path, dir_fd, allow_devnull=True, box=box):
                refuse("write", str(path))
        return real_open(path, flags, mode) if dir_fd is None else real_open(path, flags, mode, dir_fd=dir_fd)

    for mod in targets:
        if hasattr(mod, "open"):
            mod.open = guarded_open

    def make_node_guard(real, ev_name):
        def guarded(path, *args, dir_fd=None, **kwargs):
            if not getattr(local, "inside", False) and not in_box(path, dir_fd, box=box):
                refuse("os." + ev_name, str(path))
            return real(path, *args, **kwargs) if dir_fd is None else real(path, *args, dir_fd=dir_fd, **kwargs)
        return guarded

    for name in ("mkfifo", "mknod"):
        if hasattr(os, name):
            fn = make_node_guard(getattr(os, name), name)
            for mod in targets:
                if hasattr(mod, name):
                    setattr(mod, name, fn)

    attach_guard = None
    sqlite3_mod = None

    def audit(event, args):
        global TOUCHED
        if getattr(local, "inside", False):
            return
        if event == "sqlite3.connect/handle":
            if attach_guard is not None and sqlite3_mod is not None and args:
                local.inside = True
                try:
                    attach_guard(args[0])
                except sqlite3_mod.ProgrammingError:
                    pass
                finally:
                    local.inside = False
            return
        if event != "open" and event not in PATH_EVENTS and event not in ALWAYS \
                and event != "sqlite3.connect":
            return
        local.inside = True
        try:
            if event == "open":
                path, mode, flags = args
                is_write = (isinstance(flags, int) and bool(int.__and__(flags, WRITING))) or _is_write_mode(mode)
                if not is_write:
                    return
                if in_box(path, allow_devnull=True, box=box) and not ASKING:
                    TOUCHED = True
                    return
                what = ("write", str(path))
            elif event == "sqlite3.connect":
                if sql_ok(args[0], box=box):
                    TOUCHED = True
                    return
                what = ("sqlite3", str(args[0]))
            elif event in PATH_EVENTS:
                if event in ("os.rename", "os.link"):
                    paths = list(args[:2])
                    ok = len(args) >= 4 and in_box(args[0], args[-2], box=box) and in_box(args[1], args[-1], box=box)
                else:
                    paths = [a for a in args if isinstance(a, (str, bytes, os.PathLike))]
                    if event == "os.symlink":
                        paths = paths[1:]  # where the link points does not matter, where it is made does
                    folder = args[-1] if event in HAS_DIR_FD else None
                    ok = bool(paths) and all(in_box(p, folder, box=box) for p in paths)
                if ok:
                    TOUCHED = True
                    return
                what = (event, " ".join(str(p) for p in paths))
            elif event == "subprocess.Popen":
                command, folder, env = args[1:4]
                own = {k: v for k, v in (env or {}).items() if os.environ.get(k) != v}
                what = ("run", repr(command) + (" in %s" % folder if folder else "") + (
                    " with %r in the environment%s" % (own, "" if os.environ.keys() <= env.keys() else " and nothing else") if env is not None else ""))
            elif event.startswith("socket."):
                what = ("network", repr(args[-1] if event == "socket.connect" else args[0]))
            else:
                what = (event, _scrub(repr(args))[:200])
            refuse(*what)
        finally:
            local.inside = False

    sys.addaudithook(audit)

    try:
        import sqlite3
        import _sqlite3
        sqlite3_mod = sqlite3
        attach_code = getattr(sqlite3, "SQLITE_ATTACH", 24)
        real_connect = sqlite3.connect
        real_conn = sqlite3.Connection
        real_set_auth = real_conn.set_authorizer

        def attach_guard(conn, holder=None):
            if holder is None:
                holder = [None]

            def check(action, a1, a2, db, trigger):
                if action == attach_code and (a1 is None or not sql_ok(a1, box=box)):
                    if not ASKING:
                        EFFECTS.append(("sqlite3.attach", _scrub(str(a1))))
                    return sqlite3.SQLITE_DENY
                cb = holder[0]
                return cb(action, a1, a2, db, trigger) if cb is not None else sqlite3.SQLITE_OK

            real_set_auth(conn, check)
            return holder

        def safe_factory(base):
            class _SafeConnection(base):
                def __init__(self, *a, **kw):
                    self._nar_auth = [None]
                    super().__init__(*a, **kw)
                    attach_guard(self, self._nar_auth)

                def set_authorizer(self, callback):
                    self._nar_auth[0] = callback
            return _SafeConnection

        safe_default = safe_factory(real_conn)
        factory_cache = {real_conn: safe_default, safe_default: safe_default}

        def guarded_connect(*args, **kwargs):
            callable_factory = False
            if "factory" in kwargs and kwargs["factory"] is not None:
                base = kwargs["factory"]
                if isinstance(base, type):
                    kwargs["factory"] = factory_cache.setdefault(base, safe_factory(base))
                else:
                    callable_factory = True
            elif len(args) >= 6 and args[5] is not None:
                base = args[5]
                if isinstance(base, type):
                    wrapped = factory_cache.setdefault(base, safe_factory(base))
                    args = args[:5] + (wrapped,) + args[6:]
                else:
                    callable_factory = True
            else:
                kwargs["factory"] = safe_default
            conn = real_connect(*args, **kwargs)
            if callable_factory:
                try:
                    attach_guard(conn)
                except BaseException:
                    conn.close()
                    raise
            return conn

        for mod in (sqlite3, sqlite3.dbapi2, _sqlite3):
            if hasattr(mod, "connect"):
                mod.connect = guarded_connect
            if hasattr(mod, "Connection"):
                mod.Connection = safe_default
    except ImportError:
        attach_guard = None

    for mod_name in ("_dbm", "_gdbm"):
        try:
            dbm_mod = __import__(mod_name)
            real_dbm_open = dbm_mod.open
        except (ImportError, AttributeError):
            continue

        def make_dbm_guard(real, label):
            def guarded(filename, flag="r", *args, **kwargs):
                if not getattr(local, "inside", False):
                    read_only = isinstance(flag, str) and flag in ("r", "rf", "rs", "ru")
                    if not read_only:
                        try:
                            raw = os.fsdecode(filename)
                            ok = all(in_box(raw + ext, box=box) for ext in ("", ".db", ".dir", ".pag", ".dat", ".bak"))
                        except (TypeError, ValueError):
                            ok = False
                        if not ok:
                            refuse(label, str(filename))
                return real(filename, flag, *args, **kwargs)
            return guarded

        guarded_dbm = make_dbm_guard(real_dbm_open, mod_name + ".open")
        dbm_mod.open = guarded_dbm
        alias = sys.modules.get({"_dbm": "dbm.ndbm", "_gdbm": "dbm.gnu"}[mod_name])
        if alias is not None and hasattr(alias, "open"):
            alias.open = guarded_dbm

    try:
        import readline
        for fn_name, pos in (("write_history_file", 0), ("append_history_file", 1)):
            if hasattr(readline, fn_name):
                def make_rl_guard(real, label, idx):
                    def guarded(*args, **kwargs):
                        target = args[idx] if len(args) > idx else kwargs.get("filename")
                        if target is None:
                            target = os.path.join(os.environ.get("HOME", ""), ".history")
                        if not getattr(local, "inside", False) and not in_box(target, box=box):
                            refuse(label, str(target))
                        return real(*args, **kwargs)
                    return guarded
                setattr(readline, fn_name, make_rl_guard(getattr(readline, fn_name), "readline." + fn_name, pos))
    except ImportError:
        pass

    try:
        import _posixsubprocess
    except ImportError:
        _posixsubprocess = None
    if _posixsubprocess is not None:
        def fork_exec(args, *_rest):  # multiprocessing starts its children with this
            refuse("run", repr([os.fsdecode(a) for a in args]))

        _posixsubprocess.fork_exec = fork_exec
        for name in ("subprocess", "multiprocessing.util"):
            module = sys.modules.get(name)
            if module is not None and hasattr(module, "_fork_exec"):
                module._fork_exec = fork_exec


# ---------------------------------------------------------------------- determinism

NOW = 1735689600  # 2025-01-01T00:00:00Z
TICK = 2.0 ** -20  # about a microsecond. Sums of it are exact, so a stretch of time is the same on every clock


class _Clock:
    """Time only moves when the code looks at it or waits, by the same amount in both versions."""
    start = NOW
    ticks = 0
    step = TICK
    waited = 0.0
    seeded = "not called"

    @classmethod
    def passed(cls, asleep=True):
        cls.ticks += 1
        return cls.waited * asleep + cls.ticks * cls.step

    @classmethod
    def now(cls):
        return cls.start + cls.passed()

    @classmethod
    def wait(cls, seconds):
        cls.waited += math.ceil(max(0.0, float(seconds)) / TICK) * TICK


reseed = random.seed


def roll(n):
    """Another roll of the dice at another time of another day. 0 is the usual one."""
    reseed(n)
    _Clock.start, _Clock.step = NOW + int(n * 9.37 * 86400), 2.0 ** -7 * (1 + n % 13) if n else TICK


class _NoWait(selectors.DefaultSelector):
    """asyncio.sleep(60) moves the clock by a minute and costs nothing."""

    def select(self, timeout=None):
        if timeout is not None and timeout > 0:
            _Clock.wait(timeout)
            timeout = 0
        return super().select(timeout)


def freeze():
    """Everything that reads the clock reads ours, so date.today() and time.strftime("%F") agree. As in real life, a stretch of
    time is the same on every clock, but what they show is not."""
    for name, start, asleep in (("time", None, True), ("monotonic", 2 ** 16, True), ("perf_counter", 2 ** 16, True),
                                ("process_time", 8, False), ("thread_time", 4, False)):
        def read(start=start, asleep=asleep):
            return (_Clock.start if start is None else start) + _Clock.passed(asleep)

        def read_ns(start=start, asleep=asleep):
            return (_Clock.start if start is None else start) * 10 ** 9 + int(_Clock.passed(asleep) * 1e9)
        setattr(time, name, lambda read=read: read())
        setattr(time, name + "_ns", lambda read=read_ns: read())
    real_time = getattr(time, "CLOCK_REALTIME", 0)
    time.clock_gettime = lambda which, /: time.time() if which == real_time else time.monotonic()
    time.clock_gettime_ns = lambda which, /: time.time_ns() if which == real_time else time.monotonic_ns()
    time.sleep = _Clock.wait

    def at_our_time(real):
        return lambda seconds=None, /: real(_Clock.now() if seconds is None else seconds)

    real_asctime, real_strftime = time.asctime, time.strftime
    time.localtime, time.gmtime, time.ctime = map(at_our_time, (time.localtime, time.gmtime, time.ctime))
    time.asctime = lambda *when: real_asctime(*when or (time.localtime(),))
    time.strftime = lambda form, /, *when: real_strftime(form, *when or (time.localtime(),))
    def seed(a=None, version=2):
        _Clock.seeded = _scrub(repr(a))[:200]
        reseed(a, version)
    random.seed = seed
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
            return cls.fromtimestamp(_Clock.now(), tz)

        @classmethod
        def utcnow(cls):
            return cls.fromtimestamp(_Clock.now(), datetime.timezone.utc).replace(tzinfo=None)

        @classmethod
        def today(cls):
            return cls.fromtimestamp(_Clock.now())

        def date(self):
            return FrozenDate(self.year, self.month, self.day)

    class FrozenDate(real_date, metaclass=_Meta):
        _real = real_date

        @classmethod
        def today(cls):
            return cls.fromtimestamp(_Clock.now())

    def as_real(self):
        return "datetime." * (type(self) in (FrozenDatetime, FrozenDate)) + self._real.__repr__(self)

    for frozen, real in ((FrozenDatetime, real_datetime), (FrozenDate, real_date)):
        frozen.__name__ = frozen.__qualname__ = real.__name__
        frozen.__module__, frozen.__repr__ = "datetime", as_real
        for name in ("min", "max"):
            end = getattr(real, name)
            setattr(frozen, name, frozen(*(end.timetuple()[:3] if real is real_date else end.timetuple()[:6] + (end.microsecond,))))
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
    """How many parts of a value are looked at. With ``quiet`` nothing may be used up: the value is still needed."""
    def __init__(self, left=MAX_NODES, quiet=False):
        self.left, self.quiet = left, quiet


def canon(v, budget, seen, depth=0):
    """A JSON-able description that is equal in both processes when the values are equal."""
    budget.left -= 1
    if budget.left < 0 or depth > 40:
        INNER.append("cut")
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
    if isinstance(v, contextvars.ContextVar):
        return ["o", "ContextVar", [["value", canon(v.get(None), budget, seen, depth + 1)]]]
    if isinstance(v, BaseException):
        return ["exc", t.__qualname__, canon(v.args, budget, seen, depth + 1)]
    if isinstance(v, logging.Logger):  # it also keeps a private table of the levels it was asked for
        told = {"name": v.name, "level": v.level, "disabled": v.disabled, "propagate": v.propagate, "handlers": [type(h).__name__ for h in v.handlers]}
        return ["o", t.__name__, [[k, canon(told[k], budget, seen, depth + 1)] for k in sorted(told)]]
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
    if budget.quiet and (hasattr(v, "__next__") or getattr(v, "size", 0) and hasattr(v, "tobytes") and v.nbytes > 20000):
        return ["r", t.__qualname__, digest(["b", v.tobytes().hex()]) if hasattr(v, "tobytes") else _scrub(repr(v))]
    if hasattr(v, "tolist") and hasattr(v, "dtype"):
        return ["array", str(v.dtype), list(getattr(v, "shape", ())),
                canon(v.tolist(), budget, seen, depth + 1)]
    if hasattr(v, "__next__"):
        out = []
        if depth == 0:
            READ.append(out)
        v = iter(v)
        while True:
            try:
                out.append(canon(next(v), budget, seen, depth + 1))
            except StopIteration as e:
                out += [["return", canon(e.value, budget, seen, depth + 1)]] * (e.value is not None)
                break
            if len(out) >= MAX_ITEMS:
                out.append(["..."])
                INNER.append("cut")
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
        kind = inspect.getattr_static(type(v), name, None)
        if not name.startswith("_") and isinstance(kind, (property, functools.cached_property)):
            try:  # looking must not fill a cache
                out[name] = kind.func(v) if hasattr(kind, "func") and name not in vars(v) else getattr(v, name)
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


# What the code does with the functions it is given: [name, is it only called for what it does?, digest of the arguments, digest that
# also knows what was passed by name, the arguments as text, the names of the last ones, what became of the answer]
GIVEN, HANDED = [], []  # and the answers that can change: (row, answer, digest of what it was)
ALONE = set()  # see called_alone
LISTEN = False


def _given(name, fn):
    """A function to pass in. It does as it is told, and what it is asked for is written down."""
    def given(*args, **kwargs):
        row = None
        if LISTEN and len(GIVEN) < 200:
            told = [canon(x, _Budget(2000, quiet=True), {}, 1) for x in (*args, *kwargs.values())]
            row = [name, name.rsplit(".", 1)[-1] in ALONE, digest([loosen(c) for c in told]), digest([told, list(kwargs)]),
                   [show(x, c)[:300] for x, c in zip((*args, *kwargs.values()), told)], list(kwargs), ""]
            GIVEN.append(row)
        answer = fn(*args, **kwargs)
        if row and can_change(answer):
            HANDED.append((row, answer, digest(loosen(canon(answer, _Budget(2000, quiet=True), {}, 1)))))
        return answer
    given.__name__ = given.__qualname__ = "<lambda>"
    return given


def _mock(name, return_value=None, side_effect=None):
    """What unittest.mock.Mock makes of these two."""
    answers = iter(side_effect) if isinstance(side_effect, list) else itertools.repeat(return_value if side_effect is None else side_effect)

    def answer(*_args, **_kwargs):
        one = next(answers)
        if isinstance(one, BaseException):
            raise one
        return one
    return _given(name, answer)


def _async_mock(name, **how):
    asked = _mock(name, **how)

    async def given(*args, **kwargs):
        try:
            return asked(*args, **kwargs)
        except StopIteration:
            raise StopAsyncIteration from None
    return given


class Naming(ast.NodeTransformer):
    """Every function inside an argument gets a name, so that its calls can be told apart: db.save, done, rows[0].get"""

    def __init__(self, name):
        self.name = name

    def under(self, part, node):
        was, self.name = self.name, self.name + part
        node, self.name = self.visit(node), was
        return node

    def visit_Call(self, node):
        mock = getattr(node.func, "id", "") in ("Mock", "AsyncMock")
        node.args = [ast.Constant(self.name)] * mock + [self.visit(a) for a in node.args]
        node.keywords = [ast.keyword(k.arg, self.under("()" if mock else "." + k.arg, k.value)) for k in node.keywords]
        return node

    def visit_Lambda(self, node):
        node.body = self.under("()", node.body)
        return ast.Call(ast.Name("_given", ast.Load()), [ast.Constant(self.name), node], [])

    def visit_List(self, node):
        node.elts = [self.under("[%d]" % i, x) for i, x in enumerate(node.elts)]
        return node

    visit_Tuple = visit_List

    def visit_Dict(self, node):
        node.values = [self.under("[%s]" % ast.unparse(k), x) for k, x in zip(node.keys, node.values)]
        return node


@functools.lru_cache(4000)
def _compiled(text, name):
    tree = ast.parse(text, mode="eval")
    if "lambda" in text or "Mock(" in text:
        tree = ast.fix_missing_locations(Naming(name).visit(tree))
    return compile(tree, "<string>", "eval")


def value_of(text, name=""):
    """What an argument stands for."""
    return eval(_compiled(text, name), dict(NAMES))


def answers_changed():
    """The code may also work on what a given function gave it: user = db.get(1); user.name = "x"."""
    for row, answer, was in HANDED:
        c = canon(answer, _Budget(2000, quiet=True), {}, 1)
        now = digest(loosen(c))
        if now != was:
            row[2], row[6] = digest([row[2], now]), plain(c)[:300]


INNER = []  # what the result holds that could not be judged: "made" inside the function, a "silent" function, or "cut" off
READ = []  # what the iterator that was returned gave so far


def _echo(*args, **_kwargs):
    return args[0] if args else "Ab"


def try_out(fn, more=True):
    """A returned function (a closure, a decorator) is what it does, not its name."""
    try:
        signature = inspect.signature(fn, follow_wrapped=False).parameters.values()  # what it takes, not what it says it takes
        need = [p for p in signature if p.default is p.empty and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
        counts = [len(need) + n for n in (1, 2, 0, 3)] if any(p.kind is p.VAR_POSITIONAL for p in signature) else [len(need)]
        named = [{"key": 5}] * any(p.kind is p.VAR_KEYWORD for p in signature)
    except (TypeError, ValueError):
        counts, named = [], []
    out, useful = [], False
    rows = ((1, 2, 3, 4), ("a", "b", "c", "d"), (2.5, 0, -1, 7), ([3, 1], [2], [], [0]), (_echo, 1, "a", _echo))
    for row, names in [(row, {}) for row in rows] + [((8, 9, 6, 7), names) for names in named] if counts else ():
        for args in (row[:n] for n in counts):
            given = ", ".join(["a function" if x is _echo else repr(x) for x in args] + ["%s=%r" % pair for pair in names.items()])
            try:
                value = settle(fn(*args, **names))
                deeper = more and isinstance(value, (types.FunctionType, functools.partial)) and value is not _echo
                inner = try_out(value, False) if deeper else None
                useful = useful or not deeper or any(how == "ret" for how, _, _ in inner)
                said = ["ret", ["fn", inner] if deeper else canon(value, _Budget(), {}, 1), given]
            except Timeout:
                raise
            except Exception as e:
                said = ["exc", type(e).__name__, given]
            if said[:2] != ["exc", "TypeError"]:  # with *args nobody can tell how many it takes
                break
        out.append(said)
        if not args and not named:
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
    if tag == "return":
        return [tag, loosen(c[1], hidden)]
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
    if tag == "return":
        return "and returns " + plain(c[1])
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


NAMES.update(_blank=_blank, _given=_given, Mock=_mock, AsyncMock=_async_mock)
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

    def part(i):
        return spec_of(args[i], depth + 1) if i < len(args) else None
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
            return {"t": "callable", "r": part(1)}
        if isinstance(origin, type):
            if issubclass(origin, tuple):
                if not args or len(args) == 2 and args[1] is Ellipsis:
                    return {"t": "tuple", "e": part(0)}
                return {"t": "tuple", "f": [spec_of(a, depth + 1) for a in args]}
            if issubclass(origin, collections.abc.Mapping):
                return {"t": "dict", "k": part(0), "v": part(1)}
            if issubclass(origin, collections.abc.Set):
                return {"t": "set", "e": part(0)}
            if issubclass(origin, collections.abc.Iterable):  # an Iterable may be something that can be read only once
                return {"t": "iter" if issubclass(origin, collections.abc.Iterator) else "list", "e": part(0), "once": origin is collections.abc.Iterable}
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
MODULE = ROOT = None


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
        info["called"] = getattr(obj, "__name__", None)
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
    info["called"] = getattr(obj, "__name__", None)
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


LOGGED = []


def note_logging():
    """What the code logs is a detail, also where its level is switched off and nobody would see it."""
    real = logging.Logger.isEnabledFor

    def message(msg, args):
        try:
            named = len(args) == 1 and args[0] and isinstance(args[0], collections.abc.Mapping)
            return _scrub(str(msg) % (args[0] if named else args) if args else str(msg))[:200]
        except Exception:
            return "..."

    def isEnabledFor(self, level):
        said = sys._getframe(1)
        if CALLING and not ASKING and len(LOGGED) < 40 and said.f_code.co_filename == real.__code__.co_filename and "msg" in said.f_locals:
            said = said.f_locals
            LOGGED.append("%s %s%s" % (logging.getLevelName(level), message(said["msg"], said.get("args", ())),
                                       " with the traceback" * bool((said.get("kwargs") or {}).get("exc_info"))))
        return real(self, level)
    logging.Logger.isEnabledFor = isEnabledFor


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


UMASK = os.umask(0o022)
os.umask(UMASK)
REAL_TIME = time.time


def files_left():
    """[name, digest, size, what is special] for the files and links that lie there now, and for folders that are empty or that
    not everybody may enter."""
    found = []
    for folder, dirs, names in os.walk(BOX):
        for name in dirs + names:
            path = os.path.join(folder, name)
            data, about, look = b"", [], os.lstat(path)
            rights, a_folder = stat.S_IMODE(look.st_mode), stat.S_ISDIR(look.st_mode)
            if stat.S_ISLNK(look.st_mode):
                about.append("a link to " + _scrub(os.readlink(path)))
            else:
                about += ["mode %o" % rights] * (rights != (0o777 if a_folder else 0o666) & ~UMASK)
                about += ["dated " + time.strftime("%F", time.gmtime(look.st_mtime))] * (abs(REAL_TIME() - look.st_mtime) > 86400)
            if a_folder:
                if not about and os.listdir(path):
                    continue
                about.insert(0, "a folder")
            else:
                with contextlib.suppress(OSError), open(path, "rb") as f:
                    data = f.read(200000)
            found.append([os.path.relpath(path, BOX), hashlib.sha1(data).hexdigest()[:12], len(data), ", ".join(about)])
    return sorted(found)


def clear_box():
    global TOUCHED
    _set_inside(True)
    try:
        for name in os.listdir(BOX):
            path = os.path.join(BOX, name)
            if os.path.islink(path) or not os.path.isdir(path):
                os.unlink(path)
                continue
            os.chmod(path, 0o700)
            for folder, dirs, _names in os.walk(path):
                for inner in (os.path.join(folder, d) for d in dirs):
                    if not os.path.islink(inner):
                        os.chmod(inner, 0o700)
            shutil.rmtree(path, True)
    finally:
        _set_inside(False)
    TOUCHED = False


def play(obj, step, first=None):
    """One more call on the same object, described like the main one. Is what it gives the very same thing as the ``first`` time?"""
    try:
        value = getattr(obj, step["m"])
        if not step.get("property"):
            value = settle(value(*[value_of(a, step["m"]) for a in step["a"]], **{k: value_of(a, step["m"]) for k, a in step["k"].items()}))
        c = canon(value, _Budget(), {})
        return {"k": "ret", "l": digest(loosen(c)), "v": show(value, c), "one": value is first and can_change(value)}
    except (Timeout, KeyboardInterrupt, GeneratorExit):
        raise
    except BaseException as e:  # also SystemExit
        return {"k": "exc", "l": type(e).__name__, "v": _scrub("%s: %s" % (type(e).__name__, e))[:300]}


def is_code(text):
    """E42, not_found, a.b and NOTFOUND are for programs. Ordinary words and sentences are for people."""
    return not re.search(r"\s", text) and (len(text) > 1 and text.isupper() or bool(re.search(r"[\d_]|\w[.:/]\w", text)))


def telling(e):
    """What an error says to a program: an exit code, an errno, a status, a field. The wording is kept apart, under ""."""
    if isinstance(e, SystemExit):
        said = {"exit code": 0 if e.code is None else e.code if isinstance(e.code, int) else 1}
    else:
        said = {k: getattr(e, k) for k in ("errno", "value") if hasattr(type(e), k) and getattr(e, k) is not None}
        said.update({k: v for k, v in getattr(e, "__dict__", {}).items() if not k.startswith("_")})
        if type(e) is not KeyError:  # which key is missing first depends on the order of the lines
            said.update({str(i): x for i, x in enumerate(e.args) if (not isinstance(x, str) or is_code(x)) and x is not said.get("errno")})
    words = {k: v for k, v in said.items() if isinstance(v, str) and " " in v}
    said = {k: canon(x, _Budget(200, quiet=True), {}, 1) for k, x in said.items() if k not in words}
    return dict({k: [digest(loosen(c)), plain(c)[:100]] for k, c in said.items()}, **{"": [digest(sorted(words.items())), ""]})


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
    c = canon(obj, _Budget(quiet=True), {}, 1)  # only look: asking its methods would change it
    fields = [f for f in c[2] if str(f[0])[:1] != "."] if isinstance(c, list) and c and c[0] == "o" else [["value", c]]
    return {str(k).lstrip("@"): [digest(loosen(v)), plain(v)[:200]] for k, v in fields if not str(k).startswith("_")}


# ------------------------------------------------------- what lies outside of the function

GONE = object()
ATOMS = (type(None), bool, int, float, complex, str, bytes)
CELLS = {}    # {target: {name: Cell}}
HOLDERS = {}  # {target: [(prefix, module or class, the names it had the last time)]}
SHARED = {}   # the same variable is one cell for every function
AROUND = {}


def kind_of(v):
    """1: plain data that can never change. 2: plain data that can. 0: there is something else in it."""
    left = [200000]

    def look(v):
        left[0] -= 1
        if type(v) in ATOMS:
            return 1
        if left[0] < 0 or type(v) not in (tuple, frozenset, list, set, dict, collections.deque):
            return 0
        kinds = set(map(look, v)) | (set(map(look, v.values())) if type(v) is dict else set())
        return 0 if 0 in kinds else 1 if type(v) in (tuple, frozenset) and 2 not in kinds else 2
    try:
        return look(v)
    except RecursionError:  # it contains itself
        return 0


class Cell:
    """One variable that a call may change, and what was in it the last time somebody looked."""

    def __init__(self, holder, name):
        self.holder, self.name = holder, name
        self.keep(getattr(holder, name, GONE))

    def keep(self, value):
        self.value, self.kind = value, kind_of(value)
        self.last = copy.deepcopy(value) if self.kind == 2 else value if self.kind == 1 else self.tell(value)

    @staticmethod
    def tell(value):
        """A digest, a text, and a digest that includes what is private."""
        if value is GONE:
            return ["gone", "gone", "gone"]
        c = canon(value, _Budget(2000, quiet=True), {}, 5)
        return [digest(loosen(c)), plain(c)[:200], digest(loosen(c, True))]

    def look(self):
        """What is in it now, if that is something else than the last time."""
        value = getattr(self.holder, self.name, GONE)
        if value is self.value and (self.kind == 1 or self.kind == 2 and value == self.last):
            return None
        before, now = self.last if self.kind == 0 else self.tell(self.last), self.tell(value)
        if value is not self.value or before != now:
            self.keep(value)
        return now if before != now else None


def of_project(module):
    path = getattr(module, "__file__", None)
    return bool(path) and (os.path.realpath(path) + os.sep).startswith(ROOT + os.sep)


def module_of(v):
    return v if isinstance(v, types.ModuleType) else sys.modules.get(getattr(v, "__module__", None)) \
        if isinstance(v, (type, types.FunctionType)) else None


def variables(module):
    """(name, holder, its name there, value) for everything that a module of the project and its classes hold."""
    for key, value in list(vars(module).items()):
        if key[:2] != "__" and key not in HELPERS:
            yield "%s.%s" % (module.__name__, key), module, key, value
            if isinstance(value, type) and module_of(value) is module:
                for part, inner in list(vars(value).items()):
                    if part[:2] != "__" and module_of(inner) is None and not hasattr(type(inner), "__get__"):
                        yield "%s.%s.%s" % (module.__name__, key, part), value, part, inner


LEFT = None  # {module: what its variables held as soon as it was loaded}


def look_at(module):
    return {name: Cell.tell(value)[2] for name, _, _, value in variables(module) if module_of(value) is None and not isinstance(value, property)}


def left_behind():
    """What loading our file changed in other files of the project, and in Python itself."""
    out = {"": digest(AROUND)}
    for name, before in LEFT.items():
        if name in sys.modules and name != MODULE:
            out.update({k: v for k, v in look_at(sys.modules[name]).items() if v != before.get(k)})
    return out


def cells(labels, holders):
    """{name: Cell} for the variables behind these names, and for those in every other module of the project that they lead to.
    A class of this module goes to the holders: a call may give it a new name."""
    home, out, waiting = sys.modules[MODULE], {}, []

    def add(name, holder, key, value):
        if not isinstance(value, (Missing, property, staticmethod, classmethod, types.FunctionType, types.BuiltinFunctionType)):
            where = id(holder), key
            SHARED[where] = SHARED.get(where) or Cell(holder, key)
            out.setdefault(name, SHARED[where])
    for label in labels:
        holder, value, name = None, home, ""
        for name in label.split("."):
            holder, value = value, getattr(value, name, GONE) if value is not GONE else GONE
        if module_of(value) not in (None, home):
            waiting.append(module_of(value))
        elif isinstance(value, type):
            holders.append((label + ".", value, set(vars(value))))
        elif module_of(value) is None and holder is not GONE:
            add(label, holder, name, value)
    seen = {home}
    while waiting and len(out) < 3000:
        module = waiting.pop()
        if module in seen or not of_project(module):
            continue
        seen.add(module)
        for name, holder, key, value in variables(module):
            if module_of(value) is None:
                add(name, holder, key, value)
            elif module_of(value) is not module:
                waiting.append(module_of(value))
    return out


SETTINGS = {
    "os.getcwd()": os.getcwd, "sys.path": lambda: sys.path, "sys.argv": lambda: sys.argv, "random.seed()": lambda: _Clock.seeded,
    "decimal.getcontext()": decimal.getcontext, "warnings.filters": lambda: [f[:3] for f in warnings.filters[:9]],
    "sys.getrecursionlimit()": sys.getrecursionlimit, "sys.excepthook": lambda: sys.excepthook,
    "signal.getsignal(SIGTERM)": lambda: signal.getsignal(signal.SIGTERM), "signal.getsignal(SIGINT)": lambda: signal.getsignal(signal.SIGINT),
}


def surroundings():
    """The environment, the log settings and a few settings of Python itself, as text."""
    out = {"os.environ[%r]" % k: _scrub(repr(v)) for k, v in os.environ.items()}
    out.update({k: _scrub(str(look())) for k, look in SETTINGS.items()})
    loggers = [("root", logging.root)] + [(n, x) for n, x in sorted(logging.root.manager.loggerDict.items()) if isinstance(x, logging.Logger)]
    for name, log in loggers:
        said = [log.level, log.disabled, log.propagate] + [
            [type(h).__name__, h.level, getattr(h.formatter, "_fmt", None)] for h in log.handlers]
        if said != [0, False, True] and said != [30, False, True]:
            out["logging.%s" % name] = "at level %s with %s" % (logging.getLevelName(log.level), said[3:] or "no handler") + " and disabled" * log.disabled
    if logging.root.manager.disable:
        out["logging.disable"] = str(logging.root.manager.disable)
    return out


def outside_changes(target):
    """{name: what is in it now} for everything outside of the function that is not as it was the last time."""
    global AROUND
    out = {}
    table = CELLS.get(target, {})
    for name, cell in table.items():
        told = cell.look()
        if told:
            out[name] = told
    for prefix, holder, names in HOLDERS.get(target, ()):
        for name in vars(holder).keys() - names:
            names.add(name)
            if prefix + name not in table and not callable(vars(holder)[name]):
                table[prefix + name] = Cell(holder, name)
                out[prefix + name] = Cell.tell(vars(holder)[name])
    before, AROUND = AROUND, surroundings()
    if AROUND != before:
        for name in set(before) | set(AROUND):
            if before.get(name) != AROUND.get(name):
                text = AROUND.get(name, "not set")
                out[name] = [text, text, text]
    if os.getcwd() != BOX:
        os.chdir(BOX)
        AROUND = surroundings()
    return out


class Unknown(Exception):
    pass


def by_name(v, module, path, moved):
    """A function or class stands for itself, if that is what is found under its name. A decorated one may only be called so."""
    found = sys.modules.get(module)
    for part in path.split("."):
        found = getattr(found, part, GONE)
    if found is not v and not (isinstance(v, type) and module == "builtins"):  # NoneType is nowhere to be found
        raise Unknown()
    first, dot, rest = path.partition(".")
    full = "%s.%s" % (module, first)
    return ["name", moved.get(full, full) + dot + rest]


def spell(v, moved, seen, left):
    """A value in full, so that two processes can compare it. Unknown if there may be more to it than can be told."""
    left[0] -= 1
    t = type(v)
    if left[0] < 0:
        raise Unknown()
    if t in ATOMS:
        return [t.__name__, _scrub(repr(v))]
    if isinstance(v, Missing):
        name = object.__getattribute__(v, "_name")
        if re.search(r"[^\w.]", name):  # nobody knows what it would have been
            raise Unknown()
        return ["name", name]
    if isinstance(v, types.ModuleType):  # `import xml.dom` and `import xml.sax` give the same module with other things in it
        return ["name", v.__name__] + sorted(n for n in sys.modules if n.startswith(v.__name__ + ".") and hasattr(v, "__path__"))
    if isinstance(v, (type, types.FunctionType, types.BuiltinFunctionType)) and typing.get_origin(v) is None:
        return by_name(v, v.__module__, v.__qualname__, moved)
    if id(v) in seen:
        return ["ref", seen[id(v)]]
    seen[id(v)] = len(seen)
    KEEP.append(v)  # an id is only worth something while the object lives

    def inside(x):
        return spell(x, moved, seen, left)
    if typing.get_origin(v) is not None:  # List[int] and list[int], Optional[int] and int | None are the same
        origin = typing.get_origin(v)
        union = origin in (typing.Union, getattr(types, "UnionType", None))
        return ["hint", "union" if union else inside(origin), [inside(a) for a in typing.get_args(v)]]
    if isinstance(v, typing.TypeVar):
        return ["hint", v.__name__, [inside(a) for a in v.__constraints__], inside(v.__bound__)]
    if isinstance(v, typing.ForwardRef):
        return ["hint", v.__forward_arg__]
    if isinstance(v, enum.Enum):
        return ["enum", inside(t), v.name, inside(v.value)]
    if t in (list, tuple, collections.deque):
        return [t.__name__, [inside(x) for x in v]]
    if t in (set, frozenset):
        return [t.__name__, sorted((spell(x, moved, {}, left) for x in v), key=json.dumps)]
    if t is dict:
        return ["dict", [[inside(k), inside(x)] for k, x in v.items()]]
    if t is re.Pattern:
        return ["re", _scrub(repr(v.pattern)), int(v.flags)]
    if isinstance(v, dataclasses.Field):
        return ["field", [[k, inside(getattr(v, k, None))] for k in ("default", "default_factory", "init", "repr", "hash", "compare", "kw_only")
                          if getattr(v, k, None) is not dataclasses.MISSING] + [str(v._field_type), sorted(map(repr, v.metadata.items()))]]
    try:  # whatever can be pickled says itself what it is made of
        made = copyreg.dispatch_table[t](v) if t in copyreg.dispatch_table else v.__reduce_ex__(4)
    except Exception:
        raise Unknown()
    if isinstance(made, str):  # it only says where it can be found. In a file that changed, that is no answer
        if getattr(v, "__module__", None) in (MODULE, None) and made != "Ellipsis":
            raise Unknown()
        return by_name(v, v.__module__ if made != "Ellipsis" else "builtins", made, moved)
    parts = [list(x) if hasattr(x, "__next__") else x for x in made]
    return ["made", [inside(x) for x in parts]]


KEEP = []
FIELD = {"default_factory": dataclasses.MISSING, "init": True, "repr": True, "hash": None, "compare": True, "kw_only": False}


def look_up(label, moved):
    """What a name of the module stands for: a digest of all of it, a looser one if it is nothing but plain data, a text, and
    whether it can never change. None if it cannot be told."""
    value = sys.modules[MODULE]
    try:
        for name in label.split("."):
            if name == "__doc__":  # functions keep it somewhere else
                value = value.__doc__
            elif isinstance(value, enum.EnumMeta) and name in value.__members__:
                value = value.__members__[name]
            elif isinstance(value, type) and name in getattr(value, "__dataclass_fields__", ()):
                value = value.__dataclass_fields__[name]
            else:
                value = inspect.getattr_static(value, name)
        KEEP.clear()
        if isinstance(value, (type, types.FunctionType)) and (value.__module__, value.__qualname__) == (MODULE, label):
            return None  # Point = namedtuple("Point", "x y"): its name says nothing about it
        c = spell(value, moved, {}, [200000])
    except Exception:
        return None
    text = c[1] if c[0] == "name" else None
    if isinstance(value, enum.Enum):
        value = value.value
    elif isinstance(value, dataclasses.Field):
        special = ["%s=%r" % (k, getattr(value, k)) for k, usual in FIELD.items() if getattr(value, k, usual) not in (usual, dataclasses.MISSING)]
        value = value.default if value.default is not dataclasses.MISSING else GONE
        if special or value is GONE:
            text = "a field with " + ", ".join(special + (["no default"] if value is GONE else ["default=%r" % (value,)]))
    kind = kind_of(value)
    try:
        text = _scrub(repr(value) if text is None else text)[:20000]
    except Exception:
        text = "..."
    return {"d": digest(c), "l": digest(loosen(canon(value, _Budget(200000), {}, 1))) if kind else None,
            "v": text if " object at 0x" not in text else "...", "fixed": kind == 1 or c[0] in ("name", "re", "enum"), "name": c[0] == "name"}


def handed_back(value, obj, args):
    """Where an argument that can change is kept or returned as the very same object, not as a copy."""
    given = [x for x in args if isinstance(x, (list, dict, set, bytearray, collections.deque, types.SimpleNamespace))]
    places = [("", value)] + [("." + k, x) for o in (value, obj) for k, x in list(getattr(o, "__dict__", {}).items())[:40]
                              if not k.startswith("_")]
    return sorted({name for name, x in places if any(x is y for y in given + [obj] * (name == "" and obj is not None))})


def can_change(v):
    """A list, a dictionary, an object with fields: whoever holds it can change it."""
    return isinstance(v, (list, dict, set, bytearray, collections.deque)) or bool(getattr(v, "__dict__", None)) and not isinstance(
        v, (type, types.FunctionType, types.ModuleType, logging.Logger, BaseException, enum.Enum, functools.partial)) \
        and not getattr(getattr(v, "__dataclass_params__", None), "frozen", False)


def is_kept(value, obj, given, target):
    """Does the code hold on to what it returned? Then a caller who changes it also changes what the next one gets."""
    if not can_change(value) or any(value is x for x in [obj] + given):
        return False
    held = [getattr(obj, "__dict__", {})] + [cell.value for cell in CELLS.get(target, {}).values()]
    return any(value is x for x in held) or any(value is x for box in held if isinstance(box, (dict, list, tuple, set, collections.deque))
                                                and len(box) < 5000 for x in (list(box.values()) if isinstance(box, dict) else box))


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
            found[k] = digest(loosen(canon(v, _Budget(2000, quiet=True), {}, 1), True))
    return found


OPERATORS = {"__%s__" % n: getattr(operator, n) for n in (
    "eq ne lt le gt ge add sub mul truediv floordiv mod pow matmul lshift rshift and_ or_ xor").split()}
OPERATORS.update({"__and__": operator.and_, "__or__": operator.or_})


LOOKED = set()  # what a call asked for: "argv", the command line, or "stdin", what is typed in


class Words(list):
    """The command line. It remembers that somebody wanted more than the name of the program."""

    def __getitem__(self, i):
        LOOKED.update(["argv"] * (i != 0))
        return super().__getitem__(i)

    def __iter__(self):
        LOOKED.add("argv")
        return super().__iter__()

    def __len__(self):
        LOOKED.add("argv")
        return super().__len__()


class Typed(io.BytesIO):
    """What is typed in or comes through a pipe. It remembers that somebody wanted it."""


def _asking(name):
    def asked(self, *args):
        LOOKED.add("stdin")
        return getattr(io.BytesIO, name)(self, *args)
    return asked


for _name in ("read", "read1", "readinto", "readinto1", "readline", "readlines", "__next__"):
    setattr(Typed, _name, _asking(_name))


def set_world(world):
    """The environment variables, the command line and the input that a call finds."""
    os.environ.update(world.get("env", {}))
    sys.argv[1:] = world.get("argv", [])
    text = world.get("stdin", "").encode("utf-8", "replace")
    try:
        sys.stdin.buffer.seek(0), sys.stdin.buffer.truncate(), io.BytesIO.write(sys.stdin.buffer, text), sys.stdin.seek(0)
    except (ValueError, AttributeError, OSError):  # somebody closed it
        sys.stdin = io.TextIOWrapper(Typed(text), encoding="utf-8")


def run_call(call, limit):
    global CALLING, LISTEN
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
    LOGGED.clear()
    READ.clear()
    GIVEN.clear()
    HANDED.clear()
    roll(call.get("other") or 0)
    _Clock.step *= not call.get("still")
    _Clock.ticks, _Clock.waited, chance = 0, 0.0, random.getstate()
    _Clock.start = int(call.get("now", _Clock.start))
    out, err = io.StringIO(), io.StringIO()
    res, later, value, world = {}, "", None, call.get("world", {})
    set_world(world)
    try:
        set_timers(limit)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                warnings.catch_warnings(record=True) as warned:
            warnings.simplefilter("always")
            CALLING = True
            try:
                names = call.get("names", [])
                args = [value_of(a, names[i] if i < len(names) else "args[%d]" % i) for i, a in enumerate(call["args"])]
                kwargs = {k: value_of(a, k) for k, a in call["kwargs"].items()}
                obj = value_of(call["self"], "self") if owner is not None else None
                for step in call.get("prep", ()):
                    play(obj, step)
            except Timeout:
                raise
            except BaseException as e:
                return {"k": "setup", "x": type(e).__name__, "v": _scrub(str(e))[:200]}
            begin, inner = (public_state(obj), private_state(obj)) if owner is not None else ({}, {})
            outside_changes(call["target"])  # those that other calls left behind
            HITS.clear()
            PAIRS.clear()
            LOOKED.clear()
            out.seek(0), out.truncate(0), err.seek(0), err.truncate(0)
            source = call["args"] + list(call["kwargs"].values())
            # Looking at an iterator or a file uses it up, so look at a twin instead.
            once = any("iter(" in text or "IO(" in text for text in source)
            before = describe_state([value_of(text) for text in source] if once
                                    else args + list(kwargs.values()))
            LISTEN = True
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
                    "an asynchronous iterator" if hasattr(value, "__anext__") else "an iterator" if hasattr(value, "__next__") else ""
                early = later and [out.tell() + err.tell() > 0, len(EFFECTS), len(LOGGED)]
                value = settle(value)
                INNER.clear()
                own = value is not None and any(value is x for x in [obj] + args + list(kwargs.values()))
                c = canon(value, _Budget(), {}, 1 if own else 0)
                loose = loosen(c)
                res = {"k": "ret", "d": digest(c), "l": digest(loose), "v": plain(c) if call.get("full") else show(value, c),
                       "aw": later * (later != "an iterator"), "at": early, "in": sorted(set(INNER)),
                       "own": handed_back(value, obj, args + list(kwargs.values())), "kept": is_kept(value, obj, args + list(kwargs.values()), call["target"])}
                if isinstance(value, types.FunctionType):
                    res["nm"] = value.__name__ if "<locals>" not in value.__qualname__ else ""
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
                res = {"k": "exc", "x": type(e).__name__, "mro": names[:-1], "aw": later, "got": plain(["l", "", READ[0]]) if READ and READ[0] else "",
                       "v": _scrub("%s: %s" % (type(e).__name__, e))[:400],
                       "says": telling(e)}
            finally:
                LISTEN = False
            if GIVEN:
                answers_changed()
                res["calls"] = list(GIVEN)
            if LOOKED:
                res["look"] = sorted(LOOKED)
            after = describe_state(args + list(kwargs.values()))
            moved = [(i, c) for i, (b, c) in enumerate(zip(before, after)) if b != c and loosen(b) != loosen(c)]
            if moved:
                res["m"] = digest([loosen(c) for c in after])
                res["mv"] = [[i, plain(c)[:300]] for i, c in moved]
            res["g"] = outside_changes(call["target"])
            res["q"], res["z"] = sorted(ASKED), _Clock.waited
            if warned:
                res["w"] = sorted({"%s: %s" % (w.category.__name__, _scrub(str(w.message))[:200]) for w in warned})
            if owner is not None:
                res["s0"], res["s"] = {k: v[0] for k, v in begin.items()}, public_state(obj)
                res["i0"], res["i"] = inner, private_state(obj)
                if call.get("post"):
                    res["then"] = play(obj, call["post"])
            if call.get("post") and owner is not None or call.get("twice"):
                holder, name = (obj, attr) if owner is not None else (types.SimpleNamespace(it=attr), "it")
                _Clock.waited += 3600 if call.get("twice") else 0  # what is remembered for too long is only seen later
                res["again"] = play(holder, {"m": name, "property": kind == "property", "a": call["args"], "k": call["kwargs"]}, value)
                res["kept"] = res.get("kept") or res["again"].pop("one", False) and value is not obj
    except Timeout:
        res = {"k": "hang", "v": "still running after %.1f s" % limit}
    finally:
        set_timers(0)
        CALLING = LISTEN = False
        for name in world.get("env", ()):
            os.environ.pop(name, None)
    if MISSING_USED:
        return {"k": "missing", "v": MISSING_USED[0]}
    if out.getvalue():
        res["o"] = _scrub(out.getvalue())[:2000]
    if err.getvalue():
        res["e"] = _scrub(err.getvalue())[:2000]
    if LOGGED:
        res["lg"] = list(LOGGED)
    if EFFECTS:
        res["f"] = [list(e) for e in EFFECTS[:20]]
    if TOUCHED:
        _set_inside(True)
        try:
            left = files_left()
        finally:
            _set_inside(False)
        if left:  # a temporary file that is gone again changed nothing
            res["files"] = left
        clear_box()
    if _Clock.ticks or random.getstate() != chance:
        res["dice"] = "chance" if random.getstate() != chance else "clock"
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
        was, env = (sys.argv, sys.stdin), dict(os.environ)
        monkeypatch = types.SimpleNamespace(setenv=os.environ.__setitem__, setattr=lambda name, value: setattr(sys, name[4:], value))
        try:
            set_timers(20)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                exec(body, {"pytest": pytest, "capsys": capsys, "monkeypatch": monkeypatch, "__name__": "generated"})
            passed.append(True)
        except (Exception, Timeout):
            passed.append(False)
        finally:
            set_timers(0)
            sys.argv, sys.stdin = was
            for name in os.environ.keys() - env.keys():
                del os.environ[name]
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
    _install_wall(BOX)


def this_version(path, originals, root):
    """PYTHONPATH and "pip install -e" lead to the project as it is now. Take the copy of the version under test. When two
    folders are compared, each one is an original, and what only the other one has is not for this version (None)."""
    real = os.path.realpath(path)
    around = [p for p in originals if p and (real + os.sep).startswith(p + os.sep)]
    if not around:
        return path
    nearest = max(around, key=len)
    copy_ = os.path.join(root, os.path.relpath(real, nearest))
    # What git does not know (a virtual environment) was not copied and stays where it is.
    return copy_ if os.path.exists(copy_) else path if nearest == originals[0] else None


_STDLIB_DIR = None if hasattr(sys, "stdlib_module_names") else __import__("sysconfig").get_paths()["stdlib"]


def _is_stdlib(name):
    """Does this top-level module come with Python? Mirrors changes.standard() for standalone worker.py."""
    known = getattr(sys, "stdlib_module_names", None)
    if known is not None:
        return name in known
    ends = [".py", os.sep + "__init__.py"] + importlib.machinery.EXTENSION_SUFFIXES
    return name in sys.builtin_module_names or any(
        os.path.isfile(os.path.join(_STDLIB_DIR, folder, name + end)) for folder in ("", "lib-dynload") for end in ends)


def load(cfg):
    global ROOT, MODULE, AROUND, LEFT, OURS
    root = cfg["root"]
    ROOT = os.path.realpath(root)
    for path in {root, os.path.realpath(root), cfg["box"], os.path.realpath(cfg["box"])}:
        ROOTS.append((path, "<project>"))
    for path in {os.path.dirname(root), os.path.dirname(os.path.realpath(root))}:
        ROOTS.append((path, "<project>/.."))
    ROOTS.sort(key=lambda pair: len(pair[0]), reverse=True)
    LEFT = {} if cfg["left"] else None
    roll(cfg.get("other", 0))
    freeze()
    path = os.path.join(root, cfg["file"])
    OURS = os.path.realpath(path)
    WANTED[:] = cfg["marks"]
    install_loader(root, {OURS})
    folders = [f for f in dict.fromkeys(os.path.normpath(f) for f in (
        os.path.join(root, cfg["import_root"]), root, os.path.join(root, "src"))) if os.path.isdir(f)]
    enter(cfg)
    sys.path[:0] = folders
    note_questions(root)
    note_logging()
    name = cfg["module"]
    sys.argv, sys.stdin = Words([path]), io.TextIOWrapper(Typed(), encoding="utf-8")
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        top = name.partition(".")[0]
        if top in sys.modules or top in sys.builtin_module_names or _is_stdlib(name) \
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
    MODULE = module.__name__
    ran, info = sorted(HITS), {}
    for qual in cfg["targets"]:
        try:
            info[qual] = describe(module, qual)
        except Exception as e:
            info[qual] = {"error": "%s: %s" % (type(e).__name__, _scrub(str(e))[:200])}
    branches = {}
    for i, (qual, both) in PROBES.items():
        branches.setdefault(qual, []).extend([i * 2 + 1, i * 2] if both else [i * 2 + 1])
    names = {n: c.__module__ for n, c in NAMES.items() if isinstance(c, type) and n not in STANDARD}
    told = {n: look_up(n, cfg["moved"]) for n in cfg["names"]}
    for qual, labels in cfg["targets"].items():
        HOLDERS[qual] = [("", module, set(vars(module)))]
        CELLS[qual] = cells(labels + [qual.rpartition(".")[0]] * ("." in qual), HOLDERS[qual])
    AROUND = surroundings()
    return {"ok": True, "info": info, "branches": branches, "marks": MARKS, "ran": ran, "names": names, "values": told,
            "left": left_behind() if cfg["left"] else None,
            "not_there": NOT_THERE,
            "watched": {qual: [n for n, cell in table.items() if cell.value is not GONE] for qual, table in CELLS.items()},
            "stand_ins": [n for n, v in vars(module).items() if isinstance(v, Missing)],
            "python": "%d.%d" % sys.version_info[:2]}


def main():
    cfg = json.loads(sys.argv[1])  # our own folder, the first one, must not shadow the project's modules
    sys.path[:] = filter(None, [this_version(p, cfg["originals"], cfg["root"]) for p in cfg["path"] + sys.path[1:]])
    for finder in sys.meta_path:  # the other way in which "pip install -e" leads to the project
        table = getattr(sys.modules.get(getattr(finder, "__module__", "")), "MAPPING", None)
        if isinstance(table, dict):
            table.update({name: this_version(p, cfg["originals"], cfg["root"]) or p for name, p in table.items() if isinstance(p, str)})
    wire_in = os.fdopen(os.dup(0), "r", encoding="utf-8")
    wire_out = os.fdopen(os.dup(1), "w", encoding="utf-8")
    null = os.open(os.devnull, os.O_RDWR)
    os.dup2(null, 0), os.dup2(null, 1), os.dup2(null, 2)
    sys.dont_write_bytecode = True
    sys.setrecursionlimit(5000)  # a long chain of "elif" is a deep tree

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
    sys.setrecursionlimit(600)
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
