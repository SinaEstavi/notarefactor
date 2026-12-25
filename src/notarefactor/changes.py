"""Find out which functions a change touched, and where each one lives in both versions."""
import ast
import copy
import dataclasses
import difflib
import fnmatch
import hashlib
import os
import re
import shutil
import subprocess

TESTS = re.compile(r"(^|/)(tests?|node_modules|\.venv|venv)/|(^|/)(test_[^/]*|[^/]*_test|conftest)\.py$")
PROGRAMS = re.compile(r"(^|/)(setup|__main__)\.py$")
NOT_TESTED = "not tested"  # a note with these words counts as something that was not settled
TEST_CODE = "test code, not compared"
ELSEWHERE = "now defined another way"  # by an import, an assignment, a decorator such as @dataclass, or a base class
UNPARSED = "cannot be parsed, so it was not tested"
STILL_USED = "still uses it"
LEFT_OUT = "git leaves it out, so it may be private and was not tested. Add --ignored to compare it."
# What these decorators and base classes do shows when the function is called. Others may also set up something
# elsewhere, such as a route or a limit, and nobody would see that from a call.
IMPORTS = ("import ", "from ")
FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
CHANGERS = {"append", "appendleft", "add", "update", "setdefault", "pop", "popleft", "popitem", "clear", "extend", "insert", "remove",
            "discard", "sort", "reverse"}
PLAIN = re.compile(r"(import|from) (functools|dataclasses|contextlib|abc|collections|numbers|typing|typing_extensions|enum)\b")
# Hidden files and folders, and names that usually belong to a key. Python files are code, whatever they are called.
SECRET = re.compile(r"(^|/)(\.[^/]*(/|$)|[^/]*\.(pem|key|p12|pfx|jks|keystore|kdbx)$"
                    r"|(id_[^./]*|id_(rsa|dsa|ecdsa|ed25519)[^/]*)(?<!\.py)$)", re.I)


class UserError(Exception):
    """A problem the person can fix; shown without a traceback."""


class NoGit(UserError):
    pass


@dataclasses.dataclass
class Place:
    """One version of one function."""
    file: str
    module: str
    import_root: str
    qual: str
    node: object
    source: "Source"


@dataclasses.dataclass
class Unit:
    old: Place
    new: Place
    reason: str = "changed"   # changed | moved | now inherited | decorator or class line | uses NAME | calls NAME
    same_code: bool = False
    above: str = ""           # what changed above it that a call may not show, in words

    @property
    def name(self):
        return self.new.qual

    @property
    def private(self):
        return any(p.startswith("_") and not p.startswith("__") for p in self.new.qual.split(".")) \
            or os.path.basename(self.new.file).startswith("_") and not self.new.file.endswith("__init__.py")


class Source:
    """A parsed file: its functions, constants and imports."""

    def __init__(self, file, text):
        self.file, self.text = file, text
        self.tree = ast.parse(text, file)
        self.functions, self.globals, self.attrs, self.constants, self.bases = {}, {}, {}, {}, {}
        self.classes, self.defined, self.loose = {}, {}, []
        self.definitions = {}  # {name: every function of that name}, also a setter or the one after "else:"
        self._define(self.tree, "")
        self._walk(self.tree.body, "")
        for node in self.tree.body:
            if isinstance(node, ast.If) and uses(node.test, {"__name__"}):  # nobody who imports the file gets to see this
                self.loose.append(_meaning(node))
                continue
            self._bindings(node)
            for name in _bound(node):
                self.defined.setdefault(name, []).append(node)
        # `def _` is how registered variants are written, one after the other: the last one is not "the" function.
        self.functions = {q: n for q, n in self.functions.items() if n.name != "_"}

    def _walk(self, body, prefix):
        for node in body:
            if isinstance(node, FUNCTION):
                marks = {_last_name(d) for d in node.decorator_list}
                if "overload" in marks:
                    continue
                if marks & {"setter", "deleter"}:
                    self.functions.setdefault(prefix + node.name, node)
                    continue
                self.functions[prefix + node.name] = node
            elif isinstance(node, ast.ClassDef):
                self.classes[prefix + node.name] = node
                self._walk(node.body, prefix + node.name + ".")
                self.bases[prefix + node.name] = [_last_name(b) for b in node.bases]
                for item in node.body:
                    if isinstance(item, (ast.Assign, ast.AnnAssign)):
                        for name in _bound(item):  # a hint can matter to a decorator or a base class
                            self.attrs[prefix + node.name + "." + name] = \
                                dump(item) if node.decorator_list or node.bases else _meaning(item)
            elif isinstance(node, (ast.If, ast.Try)):
                self._walk(node.body, prefix)

    def _define(self, owner, prefix):
        for node in ast.iter_child_nodes(owner):
            if isinstance(node, FUNCTION):
                if "overload" not in map(_last_name, node.decorator_list):
                    self.definitions.setdefault(prefix + node.name, []).append(node)
            elif not isinstance(node, ast.expr):
                self._define(node, prefix + node.name + "." if isinstance(node, ast.ClassDef) else prefix)

    def top(self, qual):
        """What stands above the body of the classes a function is in: their decorators, and their bases."""
        marks, bases = [], []
        while "." in qual:
            qual = qual.rpartition(".")[0]
            if qual in self.classes:
                cls = self.classes[qual]
                marks, bases = marks + cls.decorator_list, bases + cls.bases + cls.keywords
        return marks, [b for b in bases if getattr(b, "id", "") != "object"]

    def class_lines(self, qual):
        return [list(map(dump, part)) for part in self.top(qual)]

    def above(self, qual, node):
        """The lines above a function whose effect a call may not show: its decorators and those of its class, the bases
        of its class and of every base that is defined here, and {name: text} for what the decorators depend on."""
        marks, bases = self.top(qual)
        marks, line = [n for n in node.decorator_list + marks if not self._plain(n)], []
        needs = {n: self.globals[n] if self.globals.get(n, "").startswith(IMPORTS) else "".join(map(dump, nodes))
                 for n, nodes in self.reach(marks).items()}
        if self.reads_hints(node):
            needs["a type hint"] = " ".join(dump(a) for a in _hints(node))
        while bases:
            base = bases.pop(0)
            text = ast.unparse(base)
            if text not in line and not self._plain(getattr(base, "value", base) if isinstance(base, ast.keyword) else base):
                line.append(text)
                bases += self.top(text + ".")[1]
        return list(map(ast.unparse, marks)), line, needs

    def reads_hints(self, node):
        """A decorator that comes from elsewhere may act on the type hints: FastAPI, Typer and singledispatch do."""
        return any(not self._plain(d) and (_root(d) not in self.definitions or _last_name(d) == "register")
                   for d in node.decorator_list)

    def identity(self, node):
        """Equal for two definitions that do the same thing."""
        return fingerprint(node) + (" ".join(map(dump, _hints(node))) if self.reads_hints(node) else "")

    def meaning(self, name):
        """What a name stands for in this file, as text. Empty: nothing that is written here."""
        return self.globals.get(name, "") + "".join(map(self.identity, self.definitions.get(name, ()))) \
            + (dump(self.classes[name]) if name in self.classes else "")

    def _plain(self, node):
        root = _root(node)
        return _last_name(node) in ("setter", "getter", "deleter") or bool(PLAIN.match(self.globals.get(root, ""))) or \
            root in ("staticmethod", "classmethod", "property") and root not in self.defined

    def spread(self, names):
        """These names, and the constants of this file that are worked out from them."""
        names, more = set(), set(names)
        while more - names:
            names |= more
            more = {n for n, nodes in self.defined.items() if any(
                uses(d, names) for d in nodes if not isinstance(d, FUNCTION + (ast.ClassDef,)))}
        return names

    def reach(self, nodes, functions=False):
        """{name: where this file defines it} for everything these expressions depend on. Functions are left out
        unless asked for: they are tested themselves."""
        found, waiting = {}, list(nodes)
        while waiting:
            for n in ast.walk(waiting.pop()):
                if isinstance(n, ast.Name) and n.id in self.defined and n.id not in found:
                    found[n.id] = [d for d in self.defined[n.id]
                                   if functions or not isinstance(d, FUNCTION)]
                    waiting += found[n.id]
        return found

    def inherited(self, qual, table=None):
        """The definition a class gets from its bases in this file, for a method (or an attribute) it does not define."""
        table = self.functions if table is None else table
        cls, _, method = qual.rpartition(".")
        waiting, seen = list(self.bases.get(cls, ())), set()
        while waiting:
            base = waiting.pop(0)
            if base not in seen:
                seen.add(base)
                if base + "." + method in table:
                    return table[base + "." + method]
                waiting += self.bases.get(base, ())
        return None

    def family(self, cls):
        """A class with everything in this file that it inherits from or that inherits from it."""
        out, waiting = set(), [cls]
        while waiting:
            one = waiting.pop()
            if one not in out:
                out.add(one)
                waiting += self.bases.get(one, []) + [c for c, bases in self.bases.items() if one in bases]
        return out

    def still_has(self, qual):
        """Is there something else under the name of a function that is no longer written here?"""
        owner, _, last = qual.rpartition(".")
        if not owner:
            return qual in self.defined
        cls = self.classes.get(owner)
        return cls is not None and bool(cls.bases or cls.decorator_list or last in dir(object))

    def _bindings(self, node):
        if isinstance(node, ast.Import):
            for a in node.names:
                self.globals[a.asname or a.name.split(".")[0]] = "import " + \
                    (a.name if a.asname else a.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                self.globals[a.asname or a.name] = "from %s%s import %s" % (
                    "." * node.level, node.module or "", a.name)
        elif not isinstance(node, FUNCTION + (ast.ClassDef,)):
            text, names = _meaning(node), _bound(node)
            for name in names:
                self.globals[name] = self.globals.get(name, "") + text
            if not names and not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)):
                self.loose.append(text)
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                try:
                    self.constants[node.targets[0].id] = ast.literal_eval(node.value)
                except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
                    pass

    def literals(self, node):
        """Every constant a function mentions, directly or through a module constant."""
        out = []
        for n in ast.walk(node):
            if isinstance(n, ast.Constant) and type(n.value) in (int, float, str):
                out.append(n.value)
            elif isinstance(n, ast.Name) and n.id in self.constants:
                value = self.constants[n.id]
                items = value if isinstance(value, (list, tuple, set, dict)) else [value]
                out.extend(v for v in list(items)[:40] if type(v) in (int, float, str))
        return out


def _last_name(node):
    if isinstance(node, ast.Call):
        node = node.func
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")


def _root(node):
    """`app` in `@app.route("/")`."""
    while isinstance(node, (ast.Call, ast.Attribute, ast.Subscript)):
        node = node.func if isinstance(node, ast.Call) else node.value
    return getattr(node, "id", "")


def _hints(fn):
    a = fn.args
    return [x.annotation for x in a.posonlyargs + a.args + [a.vararg] + a.kwonlyargs + [a.kwarg] if x and x.annotation] \
        + ([fn.returns] if fn.returns else [])


def _bound(node):
    """The names that a statement gives a meaning. What is inside a function or class stays there."""
    if isinstance(node, FUNCTION + (ast.ClassDef,)):
        return {node.name}
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return {a.asname or a.name.split(".")[0] for a in node.names}
    if isinstance(node, ast.Name):
        return {node.id} if isinstance(node.ctx, ast.Store) else set()
    if isinstance(node, ast.Lambda):
        return set()
    return set().union(*map(_bound, ast.iter_child_nodes(node)))


def _meaning(node):
    """The text of a statement without the hints of an assignment and without the functions inside it."""
    class Outline(ast.NodeTransformer):
        def visit_FunctionDef(self, n):
            return ast.Pass()
        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_AnnAssign(self, n):
            return ast.Assign([n.target], n.value) if n.value else ast.Pass()
    return dump(Outline().visit(copy.deepcopy(node)))


def _stored(node):
    return [n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)]


def dump(node):
    return ast.dump(node, include_attributes=False)


def fingerprint(fn):
    """Text that is equal when two functions differ only in comments, layout, docstring,
    type hints or the names of local variables."""
    fn = copy.deepcopy(fn)
    fn.name = "f"
    args = fn.args
    for a in args.posonlyargs + args.args + args.kwonlyargs + [args.vararg, args.kwarg]:
        if a is not None:
            a.annotation = None
    fn.returns = None
    if fn.body and isinstance(fn.body[0], ast.Expr) and isinstance(fn.body[0].value, ast.Constant) \
            and isinstance(fn.body[0].value.value, str):
        fn.body = fn.body[1:] or [ast.Pass()]
    fixed = {a.arg for a in ast.walk(fn) if isinstance(a, ast.arg)}
    for n in ast.walk(fn):
        if isinstance(n, (ast.Global, ast.Nonlocal)):
            fixed.update(n.names)
    names = {}
    dynamic = any(isinstance(n, ast.Name) and n.id in ("locals", "vars", "eval", "exec") for n in ast.walk(fn))
    if not dynamic:
        local = set(_stored(fn)) - fixed
        for n in ast.walk(fn):
            if isinstance(n, ast.Name) and n.id in local:
                n.id = names.setdefault(n.id, "local%d" % len(names))
    return dump(fn)


def git(args, cwd, env=None):
    env = dict(env or os.environ, LC_ALL="C", GIT_OPTIONAL_LOCKS="0")  # only look: `git status` would rewrite the index
    try:
        done = subprocess.run(["git"] + args, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except FileNotFoundError:
        raise NoGit("git is not installed")
    if done.returncode:
        raise UserError("git %s: %s" % (" ".join(args[:3]), done.stderr.decode("utf-8", "replace").strip()))
    return done.stdout.decode("utf-8", "replace")


def choose_base(root):
    """What should the working tree be compared with, when nobody said?"""
    if git(["status", "--porcelain", "--", "*.py"], root).strip():
        return "HEAD", "uncommitted changes against HEAD"
    head = git(["rev-parse", "HEAD"], root).strip()
    for name in ("origin/HEAD", "origin/main", "origin/master", "main", "master"):
        try:
            base = git(["merge-base", name, "HEAD"], root).strip()
        except UserError:
            continue
        if base != head:
            return base, "this branch against %s" % name
    try:
        git(["rev-parse", "--verify", "--quiet", "HEAD~1"], root)
    except UserError:
        raise UserError("nothing to compare: there is one commit, and no Python file changed since")
    return "HEAD~1", "the last commit"


def export(root, rev, folder):
    """Write one revision into a folder. The repository itself is not touched: git gets an index
    of its own. (``git archive`` would leave out files marked export-ignore.)"""
    index = folder.rstrip(os.sep) + ".index"
    env = dict(os.environ, GIT_INDEX_FILE=index)
    git(["read-tree", rev], root, env=env)
    no_downloads = ["-c", "filter.lfs.smudge=", "-c", "filter.lfs.process=", "-c", "filter.lfs.required=false"]
    git(no_downloads + ["checkout-index", "-a", "-f", "-q", "--prefix=" + os.path.join(folder, "")], root, env=env)
    os.remove(index)
    tidy(folder)


LFS_NOTE = re.compile(rb"version https://git-lfs\.\S+\n(?:ext-.*\n)*oid sha256:([0-9a-f]{64})\nsize \d+\n")


def unpack_lfs(commit, working_tree):
    """For a file in Git LFS a commit only holds a note with its checksum. If the working tree has that very file,
    use it: nothing is downloaded."""
    for here, _, files in os.walk(commit):
        for path in (os.path.join(here, name) for name in files):
            if os.path.getsize(path) > 1000:
                continue
            with open(path, "rb") as f:
                note = LFS_NOTE.fullmatch(f.read())
            twin = os.path.join(working_tree, os.path.relpath(path, commit))
            if note and os.path.isfile(twin):
                with open(twin, "rb") as f:
                    content = f.read()
                if hashlib.sha256(content).hexdigest().encode() == note.group(1):
                    shutil.copyfile(twin, path)


def seen_by_git(root):
    """Tracked files, and new files that are neither ignored nor named like a secret. New Python files
    always count: changed_files lists them too."""
    new = git(["ls-files", "-o", "--exclude-standard", "-z"], root).split("\0")
    return git(["ls-files", "-c", "-z"], root).split("\0") + [
        n for n in new if n.endswith(".py") or not SECRET.search(n)]


def without_git(root):
    """Every file, except those named like a secret."""
    for here, dirs, files in os.walk(root):
        inside = os.path.relpath(here, root)
        links = [d for d in dirs if os.path.islink(os.path.join(here, d))]
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "__pycache__"]
        for name in files + links:
            path = os.path.normpath(os.path.join(inside, name))
            if not SECRET.search(path.replace(os.sep, "/")):
                yield path


def export_folder(root, folder, ignored=False):
    """Copy a folder as it is now, without the files that may hold secrets. Inside a repository git knows
    which ones those are. Outside, and for what git leaves out when --ignored asks for it, names decide."""
    try:
        names = seen_by_git(root)
    except UserError as e:
        if not isinstance(e, NoGit) and "not a git repository" not in str(e):
            raise
        names, ignored = [], True
    copy_files(root, names + (list(without_git(root)) if ignored else []), folder)


def python_files(root):
    """(path, content) of every Python file in a folder."""
    for here, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in ("__pycache__", "node_modules", "venv"))
        for path in (os.path.join(here, f) for f in sorted(files) if f.endswith(".py")):
            if os.path.isfile(path):
                with open(path, "rb") as f:
                    yield os.path.relpath(path, root), f.read()


def left_out(old, new, old_copy, new_copy):
    """A note about Python files that differ in two folders and that git did not list in one of them."""
    def differ(name):
        with open(os.path.join(old, name), "rb") as a, open(os.path.join(new, name), "rb") as b:
            return a.read() != b.read()
    names = sorted(n for n in set(without_git(old)) & set(without_git(new)) if n.endswith(".py")
                   and not all(os.path.isfile(os.path.join(c, n)) for c in (old_copy, new_copy)) and differ(n))
    return ["%s: %s" % (listed(names), LEFT_OUT)] if names else []


def listed(names):
    return ", ".join(names[:3]) + (" and %d more" % (len(names) - 3) if len(names) > 3 else "")


def export_working_tree(root, folder):
    """Copy what git would see: tracked files as they are now, and new files that are not ignored.
    An ignored file (a .env, a local database) stays out, as it does on the other side."""
    copy_files(root, seen_by_git(root), folder)


def copy_file(source, target):
    shutil.copy(source, target)
    plain_mode(target)


def plain_mode(path):
    """The two modes that git knows, so that both versions have the same ones."""
    os.chmod(path, 0o755 if os.stat(path).st_mode & 0o100 else 0o644)


def copy_files(root, names, folder):
    os.makedirs(folder, exist_ok=True)
    for name in dict.fromkeys(n for n in names if n):
        source, target = os.path.join(root, name), os.path.join(folder, name)
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.islink(source):
                os.symlink(os.readlink(source), target)
            elif os.path.isfile(source):
                copy_file(source, target)
        except OSError:
            continue
    tidy(folder)


def tidy(folder):
    """A link that leaves the folder would let tested code reach the real project."""
    home = os.path.realpath(folder) + os.sep
    for here, dirs, files in os.walk(folder):
        for name in dirs + files:
            path = os.path.join(here, name)
            if os.path.isfile(path) and not os.path.islink(path):
                plain_mode(path)
            elif os.path.islink(path) and not (os.path.realpath(path) + os.sep).startswith(home):
                os.unlink(path)


def changed_files(root, base, head):
    """[(old path, new path)] for every Python file that differs."""
    args = ["-c", "diff.autoRefreshIndex=false", "diff", "--name-status", "-M", "-z", base] \
        + ([head] if head else []) + ["--", "*.py"]
    parts = git(args, root).split("\0")
    out, i = [], 0
    while i < len(parts) and parts[i]:
        status = parts[i][0]
        if status in "RC":
            out.append((parts[i + 1], parts[i + 2]))
            i += 3
        else:
            path = parts[i + 1]
            out.append((None if status == "A" else path, None if status == "D" else path))
            i += 2
    if not head:
        for path in git(["ls-files", "-o", "--exclude-standard", "-z", "--", "*.py"], root).split("\0"):
            if path:
                out.append((None, path))
    return out


def locate(root, file):
    """(folder to put on sys.path, dotted module name) for a file."""
    folder, stem = os.path.split(file)
    stem = stem[:-3]
    names = [] if stem == "__init__" else [stem]
    while folder and os.path.exists(os.path.join(root, folder, "__init__.py")):
        folder, last = os.path.split(folder)
        names.insert(0, last)
    return folder, ".".join(names) or stem


def read(root, file):
    try:
        with open(os.path.join(root, file), "rb") as f:
            return Source(file, f.read())
    except (OSError, SyntaxError, ValueError, RecursionError):
        return None


def place(root, source, qual, node=None):
    import_root, module = locate(root, source.file)
    return Place(source.file, module, import_root, qual, node or source.functions[qual], source)


def uses(fn, names):
    for n in ast.walk(fn):
        if isinstance(n, ast.Name) and n.id in names:
            return n.id
        if isinstance(n, ast.Attribute) and n.attr in names:
            return n.attr
    return None


def plan(old_root, new_root, files, only=(), everything=False, named=False):
    """The functions to test, the ones that are the same code, and in words whatever else changed: nothing is
    passed over without saying so."""
    units, notes, removed, added, tests, now = [], [], [], [], [], {}

    def wanted(name, file):
        return not only or any(fnmatch.fnmatch(name, p) or fnmatch.fnmatch(file, p) or name.endswith("." + p) for p in only)

    for old_file, new_file in files:
        file = new_file or old_file
        chosen = named or everything or any(fnmatch.fnmatch(file, p) for p in only)
        if TESTS.search("/" + file) and not chosen:
            tests.append(file)
            continue
        old = read(old_root, old_file) if old_file else None
        new = read(new_root, new_file) if new_file else None
        if new_file and new is None or old_file and old is None:
            notes.append("%s%s: %s" % (file, "" if new_file and new is None else ", the old version", UNPARSED))
            continue
        program = PROGRAMS.search("/" + file) and not chosen  # it runs as soon as it is imported
        if program and old:
            names = missed(old, new, []) + [q for q in old.functions if q not in new.functions] if new else ["the whole file"]
            if names:
                notes.append("%s runs as soon as it is imported, so what changed in it was %s: %s" % (file, NOT_TESTED, listed(names)))
            continue
        if old is None or new is None:
            removed += [(old, q) for q in old.functions] if old else []
            added += [(new, q) for q in new.functions] if new else []
            now[old or file] = new or Source(file, b"")
            continue
        now[old] = new
        removed += [(old, q) for q in old.functions if q not in new.functions]
        added += [(new, q) for q in new.functions if q not in old.functions]
        here = compare_files(old_root, new_root, old, new, everything)
        removed = [r for r in removed if r[0] is not old or r[1] not in {u.name for u in here}]
        names = [n for n in missed(old, new, here, everything) if wanted(n.split(" (")[0], file)]
        if names:
            notes.append("%s: %s %s%s %s" % (file, listed(names), "" if everything else "changed and ",
                                             "were" if len(names) > 1 else "was", NOT_TESTED))
        names = [q for q in new.functions if q not in old.functions and q.endswith("__") and q.rpartition(".")[0] in old.classes
                 and wanted(q, file)]
        if names:
            notes.append("%s: %s, and Python itself calls %s" % (
                file, listed(names) + (" are new" if len(names) > 1 else " is new"), "them" if len(names) > 1 else "it"))
        units += here
    gone = {old.file: [n for n in lost(old, new) if wanted(n, old.file) and not any(
        s is not new and (n in s.classes or n in s.globals and s.meaning(n) == old.meaning(n)) for s in now.values())]
        for old, new in now.items() if isinstance(old, Source)}
    for old, q in removed:
        match = next(((s, n) for s, n in added if n == q and s.file != old.file and alike(old.functions[q], s.functions[n])), None)
        if match:
            a, b = old.functions[q], match[0].functions[q]
            unit = Unit(place(old_root, old, q), place(new_root, match[0], q), "moved", above=changed_above(old, match[0], q, a, b))
            unit.same_code = not unit.above and fingerprint(a) == fingerprint(b) and not _context_changed(old, match[0], a)
            units.append(unit)
            added.remove(match)
        elif ("." not in q or public(q)) and now[old].still_has(q):
            units.append(Unit(place(old_root, old, q), place(new_root, now[old], q, old.functions[q]), ELSEWHERE))
        elif public(q) and q.rpartition(".")[0] not in gone[old.file]:  # the class says it all
            print_ = fingerprint(old.functions[q])
            twin = next((n for s, n in added if fingerprint(s.functions[n]) == print_), None)
            if twin:
                notes.append("%s: %s was renamed to %s" % (old.file, q, twin))
            else:
                gone[old.file].append(q)
        elif not public(q):
            gone[old.file].append(q)
    for old, new in now.items():
        for name, other in still_used(new_root, new, gone[old.file]).items() if isinstance(old, Source) else ():
            notes.append("%s: %s was removed, and %s %s" % (old.file, name, other, STILL_USED if "." not in name else "uses that name"))
            gone[old.file].remove(name)
    gone = {file: [n for n in names if public(n)] for file, names in gone.items()}
    notes += ["%s: %s %s removed" % (file, listed(names), "were" if len(names) > 1 else "was") for file, names in gone.items() if names]
    if tests:
        notes.append("%s: %s" % (listed(tests), TEST_CODE))
    units = [u for u in units if wanted(u.name, u.new.file)]
    units.sort(key=lambda u: (u.new.file, u.new.node.lineno))
    return units, notes + [n for n in map(signature_note, units) if n]


def lost(old, new):
    """Constants, classes and fields that others may use and that are no longer there."""
    return [n for n in list(old.globals) + list(old.classes) + list(old.attrs) if not new.meaning(n)
            and n not in new.classes and n not in new.attrs and not new.inherited(n, new.attrs)
            and not old.globals.get(n, "").startswith(IMPORTS)
            and ("." not in n or n.rpartition(".")[0] in new.classes)]


def alike(a, b):
    """Is it the same function in another file, or did only the name appear again? A main() that goes and another
    main() that comes have nothing to do with each other."""
    one, two = (re.findall(r"\w+", ast.unparse(ast.arguments([], n.args.args, None, [], [], None, [])) + " ".join(map(ast.unparse, n.body)))
                for n in (a, b))
    return dump(a) == dump(b) or difflib.SequenceMatcher(None, one, two, autojunk=False).ratio() > 0.4


def public(name):
    last = name.rsplit(".", 1)[-1]
    return not last.startswith("_") or last.startswith("__") and last.endswith("__")


def compare_files(old_root, new_root, old, new, everything):
    """The units of one file: what changed itself, and what depends on something that changed."""
    units = {}

    def unit(q, reason="changed", node=None, **more):
        units[q] = Unit(place(old_root, old, q), place(new_root, new, q, node), reason, **more)
        return units[q]

    shared = [q for q in new.functions if q in old.functions]
    for q in old.functions:
        node = None if q in new.functions else new.inherited(q)
        if node is not None:  # the class still has it, now from a base class
            unit(q, "now inherited", node).same_code = fingerprint(old.functions[q]) == fingerprint(node)
        elif q not in new.functions and "." in q and public(q) and new.still_has(q):  # or from a decorator such as @dataclass
            unit(q, ELSEWHERE, old.functions[q])
    for q in shared:
        a, b = old.functions[q], new.functions[q]
        above = changed_above(old, new, q, a, b)
        lines = bool(above) or old.class_lines(q) != new.class_lines(q)
        if everything or lines or dump(a) != dump(b):
            u = unit(q, "changed" if everything or dump(a) != dump(b) else "decorator or class line", above=above)
            u.same_code = not (everything or lines) and fingerprint(a) == fingerprint(b)
    touched = {q for q in shared if q in units and not units[q].same_code}
    for q in set(shared) - touched:  # a changed decorator shows in what it decorates
        name = next((n for n in new.reach(new.functions[q].decorator_list + new.top(q)[0], functions=True) if n in touched), None)
        if name:
            unit(q, "uses " + name)
    touched |= {q for q in shared if q in units and not units[q].same_code}
    changed = new.spread({n for n in set(old.globals) | set(new.globals) if old.globals.get(n) != new.globals.get(n)})
    changed |= {n.rsplit(".", 1)[1] for n in set(old.attrs) & set(new.attrs) if old.attrs[n] != new.attrs[n]}
    for q in shared:
        name = uses(new.functions[q], changed) if q not in touched else None
        name = name or q not in units and came_or_went(old, new, q)
        if name:
            unit(q, "uses " + name)
    # A changed private helper is judged through the functions that call it.
    front = {q for q in units if not units[q].same_code and q.rsplit(".", 1)[-1].startswith("_")}
    for _ in range(4):
        names = {q.rsplit(".", 1)[-1] for q in front}
        front = set()
        for q in shared:
            last = q.rsplit(".", 1)[-1]
            hit = uses(new.functions[q], names - {last}) if q not in units or units[q].same_code else None
            if hit:
                unit(q, "calls " + hit)
                if last.startswith("_"):
                    front.add(q)
    return list(units.values())


def came_or_went(old, new, qual):
    """The name of something this function uses and that only one version defines: a helper that was removed, a new
    function called sum, a method that a subclass now overrides."""
    fn, owner = new.functions[qual], qual.rpartition(".")[0]
    names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)} - set(_stored(fn)) - {a.arg for a in ast.walk(fn) if isinstance(a, ast.arg)}
    fields = {n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute)}
    for one, two in ((old, new), (new, old)):
        for name in list(one.functions) + list(one.classes) + list(one.attrs):
            cls, _, last = name.rpartition(".")
            if name in two.functions or name in two.classes or name in two.attrs or last.startswith("__"):
                continue
            if last in fields and ({owner} | names) & (old.family(cls) | new.family(cls)) if cls else last in names:
                return last
    return None


def changed_above(old, new, qual, a, b):
    """In words, what changed above a function that a call may not show. Empty: nothing."""
    (marks, bases, needs), (marks_now, bases_now, needs_now) = old.above(qual, a), new.above(qual, b)
    # A base that no longer exists cannot be missed by anyone, and a new one that is written here is no secret.
    bases_now = [t for t in bases_now if t in bases or t not in new.classes]
    bases = [t for t in bases if t not in old.classes or t in new.classes]
    for what, before, after in (("decorator @", marks, marks_now), ("base class ", bases, bases_now)):
        if before != after:
            gone, come = (", ".join(what + (t if len(t) <= 140 else t[:85] + "..." + t[-50:]) for t in one if t not in other)
                          for one, other in ((before, after), (after, before)))
            return "%s became %s" % (gone, come) if gone and come else gone + " is gone" if gone else come + " is new" if come \
                else "the %ss have another order" % what.strip(" @")
    names = sorted(n for n in set(needs) | set(needs_now) if needs.get(n) != needs_now.get(n))
    return "%s changed, which a decorator uses" % listed(names) if names else ""


def missed(old, new, units, everything=False):
    """What changed in a file and is not tested by any of these units, by name."""
    nodes = [n for u in units for n in (u.old.node, u.new.node)]
    seen, out = set(map(id, nodes)), []

    def unseen(ours, source, theirs, other):
        known = set() if everything else set(map(other.identity, theirs))
        return [n for n in ours if id(n) not in seen and source.identity(n) not in known]
    for name, before in old.definitions.items():
        after = new.definitions.get(name)
        open_ = after and (unseen(after, new, before, old) or unseen(before, old, after, new))
        if open_:
            out.append("%s (line %d)" % (name, open_[0].lineno))

    def loose(names):
        return not any(uses(n, names) for n in nodes)
    for n in dict.fromkeys(list(old.globals) + list(new.globals)):
        a, b = old.globals.get(n, ""), new.globals.get(n, "")
        if a == b or (a or b).startswith(IMPORTS) or n.startswith("__") and n != "__all__":
            continue
        if n == "__all__":
            if set(map(str, old.constants.get(n, ()))) - set(map(str, new.constants.get(n, ()))):
                out.append(n)
            continue
        if n in old.definitions and n in new.definitions:
            out.append("what is assigned to " + n)
        elif a and b and loose(new.spread({n})):
            out.append(n)
    out += [n for n, text in old.attrs.items() if new.attrs.get(n, text) != text and loose({n.rsplit(".", 1)[1]})]
    for n, node in old.classes.items():
        fields = [[f for f in x.attrs if f.rpartition(".")[0] == n and f in y.attrs] for x, y in ((old, new), (new, old))]
        if n in new.classes and (node.decorator_list or node.bases) and fields[0] != fields[1]:
            out.append("the order of the fields of " + n)
        elif n in new.classes and old.class_lines(n + ".") != new.class_lines(n + ".") \
                and not any(u.name.startswith(n + ".") for u in units):
            out.append(n)
    return out + (["code outside of functions"] if old.loose != new.loose else [])


def used_elsewhere(root, unit, callers):
    """Is a private helper used by anything but these functions of its file? By a setter, by the code at the top of the
    file, or by another file."""
    name = unit.name.rsplit(".", 1)[-1]

    def count(node):
        return sum(getattr(n, "id", getattr(n, "attr", None)) == name for n in ast.walk(node))
    return count(unit.new.source.tree) > sum(count(p.node) for p in [unit.new] + [c.new for c in callers]) \
        or bool(mentioned(root, unit.new.file, [unit.name]))


def still_used(root, new, names):
    """{name: another file} for what a file no longer has and another one, no test, still takes from it."""
    found = mentioned(root, new.file, [n for n in names if "." in n and not public(n)])
    top = {n for n in names if "." not in n} if "__getattr__" not in new.functions else ()
    for path, text in python_files(root) if top else ():
        if path != new.file and not TESTS.search("/" + path) and any(n.encode() in text for n in top):
            try:
                found.update((n, path) for n in sorted(top & taken(ast.parse(text), path, new.file, root)) if n not in found)
            except (SyntaxError, ValueError, RecursionError):
                continue
    return found


def taken(tree, path, file, root):
    """The names that the file at this path takes from the other one, with "from m import x" or as "m.x"."""
    def leads_there(module, level):
        here = os.path.dirname(path)
        for _ in range(level - 1):
            here = os.path.dirname(here)
        target = module.replace(".", os.sep)
        places = [here] if level else ["", "src", here]
        places = [os.path.normpath(os.path.join(p, target + end)) for p in places for end in (".py", "/__init__.py")]
        known = [p for p in places if p == file or os.path.isfile(os.path.join(root, p))]
        return known[0] == file if known else not level and module != "" and ("/" + file).endswith("/" + target + ".py")
    names, modules = set(), set()
    optional = {id(n) for t in ast.walk(tree) if isinstance(t, ast.Try) and t.handlers for n in t.body}
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and id(n) not in optional:
            for a in n.names:
                if leads_there(n.module or "", n.level):
                    names.add(a.name)
                elif leads_there(".".join(filter(None, [n.module, a.name])), n.level):
                    modules.add(a.asname or a.name)
        elif isinstance(n, ast.Import):
            modules.update(a.asname or a.name for a in n.names if leads_there(a.name, 0))
    return names | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute) and ast.unparse(n.value) in modules}


def mentioned(root, file, names):
    """{private name: another file} where that file, no test, has the name together with the class or module it is from."""
    found = {}
    words = {n: (n.rsplit(".", 1)[-1].encode(), {w.encode() for w in n.split(".")[-2:-1] or re.findall(r"\w+", file[:-3])})
             for n in names}
    for path, text in python_files(root) if names else ():
        if path != file and not TESTS.search("/" + path) and any(last in text for last, _ in words.values()):
            there = set(re.findall(rb"\w+", text))
            for name, (last, holders) in words.items():
                if last in there and holders & there:
                    found.setdefault(name, path)
    return found


def variables(place):
    """The module's own variables, and those of its classes, that this function may change: SEEN, Box.made."""
    source, owner, out = place.source, place.qual.rpartition(".")[0], set()
    for n in ast.walk(place.node):
        if isinstance(n, ast.Global):
            out.update(n.names)
        if isinstance(n, (ast.Attribute, ast.Subscript)) and not isinstance(n.ctx, ast.Load):
            node = n
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in CHANGERS:
            node = n.func.value
        else:
            continue
        path = []
        while isinstance(node, (ast.Attribute, ast.Subscript)):
            path.append(getattr(node, "attr", ""))
            node = node.value
        root = getattr(node, "id", "")
        if root in source.globals and not source.globals[root].startswith(IMPORTS):
            out.add(root)
        elif path and path[-1] and (root in source.classes or root == "cls"):
            out.add((owner if root == "cls" else root) + "." + path[-1])
    return out


def signature_note(unit):
    """What callers may no longer write. A call that is still allowed is tested, this one is only named."""
    a, b = unit.old.node.args, unit.new.node.args
    if unit.private:
        return None

    def names(*lists):
        return [x.arg for one in lists for x in one if x.arg not in ("self", "cls") and not x.arg.startswith("_")]
    said = []
    gone = [] if b.kwarg else [n for n in names(a.args, a.kwonlyargs) if n not in names(b.args, b.kwonlyargs)]
    if [n for n in gone if n in names(b.posonlyargs)]:
        said.append("takes %s only by place now" % ", ".join(n for n in gone if n in names(b.posonlyargs)))
        gone = [n for n in gone if n not in names(b.posonlyargs)]
    fresh = [n for n in names(b.posonlyargs, b.args, b.kwonlyargs) if n not in names(a.posonlyargs, a.args, a.kwonlyargs)]
    if gone and len(gone) == len(fresh):
        said.append("renamed %s, so callers that pass it by name break" % ", ".join("%s to %s" % p for p in zip(gone, fresh)))
    elif gone:
        said.append("no longer accepts " + ", ".join(gone))
    by_place = [n for n in names(a.posonlyargs, a.args) if n in names(b.kwonlyargs)]
    if by_place and not b.vararg:
        said.append("takes %s only by name now" % ", ".join(by_place))
    said += ["no longer accepts %s%s" % (stars, x.arg) for stars, x, y in (("*", a.vararg, b.vararg), ("**", a.kwarg, b.kwarg)) if x and not y]
    return "%s: %s %s" % (unit.new.file, unit.name, ", and ".join(said)) if said else None


def _context_changed(old, new, fn):
    return any(old.meaning(n.id) != new.meaning(n.id) for n in ast.walk(fn) if isinstance(n, ast.Name))


def call_sites(root, names, limit=250):
    """Literal arguments people already pass to these functions, from the whole repository.

    Tests, docs and README examples are the best source of realistic inputs there is.
    Files are only parsed, never run.
    """
    found = {n: [] for n in names}
    if not names:
        return found
    pattern = re.compile(r"\b(%s)\s*\(" % "|".join(re.escape(n) for n in names))
    paths = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("node_modules", "venv", "build", "dist")]
        paths += [os.path.join(folder, f) for f in files if f.endswith((".py", ".md", ".rst", ".txt"))]
        if len(paths) > 6000:
            break
    seen = 0
    for path in sorted(paths, key=lambda p: ("test" not in p, p)):
        try:
            if os.path.getsize(path) > 400_000:
                continue
            with open(path, encoding="utf-8", errors="ignore") as f:
                text = f.read()
        except OSError:
            continue
        if not pattern.search(text):
            continue
        seen += 1
        if seen > limit:
            break
        for call in _calls(text, path.endswith(".py")):
            name = _last_name(call)
            if name in found and len(found[name]) < 200:
                args = [_literal(a) for a in call.args]
                kwargs = {k.arg: _literal(k.value) for k in call.keywords if k.arg}
                if (args or kwargs) and all(ok for ok, _ in args) and all(ok for ok, _ in kwargs.values()):
                    found[name].append(([v for _, v in args], {k: v for k, (_, v) in kwargs.items()}))
    return found


def _calls(text, is_python):
    chunks = [text]
    if not is_python:
        chunks = re.findall(r"^(?:>>> |\$ )?(.*\w\(.*\).*)$", text, re.M)
    for chunk in chunks:
        try:
            tree = ast.parse(chunk.strip() if not is_python else chunk)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                yield node
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and ">>>" in node.value:
                for line in re.findall(r"^\s*>>> (.*)$", node.value, re.M):
                    try:
                        yield from (n for n in ast.walk(ast.parse(line)) if isinstance(n, ast.Call))
                    except (SyntaxError, ValueError):
                        pass


def _literal(node):
    try:
        return True, ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return False, None
