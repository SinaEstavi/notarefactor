"""Find out which functions a change touched, and where each one lives in both versions."""
import ast
import copy
import dataclasses
import fnmatch
import os
import re
import shutil
import subprocess

SKIP_FILES = re.compile(r"(^|/)(tests?|testing|docs?|examples?|migrations|node_modules|\.venv|venv)/"
                        r"|(^|/)(test_[^/]*|[^/]*_test|conftest|setup|noxfile|tasks|__main__)\.py$")
UNPARSED = "cannot be parsed, so it was not tested"
# Hidden files and folders, and names that usually belong to a key. Python files are code, whatever they are called.
SECRET = re.compile(r"(^|/)(\.[^/]*(/|$)|[^/]*\.(pem|key|p12|pfx|jks|keystore|kdbx)$"
                    r"|(id_[^./]*|id_(rsa|dsa|ecdsa|ed25519)[^/]*)(?<!\.py)$)", re.I)


class UserError(Exception):
    """A problem the person can fix; shown without a traceback."""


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
    reason: str = "changed"   # changed | moved | now inherited | class decorator | uses NAME | calls NAME
    same_code: bool = False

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
        self.decorators = {}
        self._walk(self.tree.body, "")
        for node in self.tree.body:
            self._bindings(node)

    def _walk(self, body, prefix):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                marks = {_last_name(d) for d in node.decorator_list}
                if "overload" in marks:
                    continue
                if marks & {"setter", "deleter"}:
                    self.functions.setdefault(prefix + node.name, node)
                    continue
                self.functions[prefix + node.name] = node
            elif isinstance(node, ast.ClassDef):
                self.decorators[prefix + node.name] = node.decorator_list
                self._walk(node.body, prefix + node.name + ".")
                self.bases[prefix + node.name] = [_last_name(b) for b in node.bases]
                for item in node.body:
                    if isinstance(item, (ast.Assign, ast.AnnAssign)):
                        for name in _stored(item):
                            self.attrs[prefix + node.name + "." + name] = dump(item)
                self.attrs[prefix + node.name + ".(bases)"] = \
                    "".join(dump(b) for b in node.bases + node.decorator_list)
            elif isinstance(node, (ast.If, ast.Try)):
                self._walk(node.body, prefix)

    def inherited(self, qual):
        """The definition a class gets from its bases in this file, for a method it does not define."""
        cls, _, method = qual.rpartition(".")
        waiting, seen = list(self.bases.get(cls, ())), set()
        while waiting:
            base = waiting.pop(0)
            if base not in seen:
                seen.add(base)
                if base + "." + method in self.functions:
                    return self.functions[base + "." + method]
                waiting += self.bases.get(base, ())
        return None

    def _bindings(self, node):
        if isinstance(node, ast.Import):
            for a in node.names:
                self.globals[a.asname or a.name.split(".")[0]] = "import " + \
                    (a.name if a.asname else a.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                self.globals[a.asname or a.name] = "from %s%s import %s" % (
                    "." * node.level, node.module or "", a.name)
        elif not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Expr)):
            text = dump(node)
            for name in _stored(node):
                self.globals[name] = self.globals.get(name, "") + text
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
    done = subprocess.run(["git"] + args, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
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
    drop_outside_links(folder)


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
    which ones those are. Outside, or with consent for a folder that git ignores as a whole, names decide."""
    try:
        git(["rev-parse", "--show-toplevel"], root)
    except FileNotFoundError:
        names = without_git(root)
    except UserError as e:
        if "fatal: not a git repository" not in str(e):
            raise
        names = without_git(root)
    else:
        names = [n for n in seen_by_git(root) if n]
        if not names and git(["ls-files", "-oi", "--exclude-standard", "-z"], root):
            if not ignored:
                raise UserError("git ignores everything in %s, so it may be private. Add --ignored to compare it anyway." % root)
            names = without_git(root)
    copy_files(root, names, folder)


def export_working_tree(root, folder):
    """Copy what git would see: tracked files as they are now, and new files that are not ignored.
    An ignored file (a .env, a local database) stays out, as it does on the other side."""
    copy_files(root, seen_by_git(root), folder)


def copy_file(source, target):
    shutil.copyfile(source, target)
    os.chmod(target, 0o755 if os.stat(source).st_mode & 0o100 else 0o644)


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
    drop_outside_links(folder)


def drop_outside_links(folder):
    """A link that leaves the folder would let tested code reach the real project."""
    home = os.path.realpath(folder) + os.sep
    for here, dirs, files in os.walk(folder):
        for name in dirs + files:
            path = os.path.join(here, name)
            if os.path.islink(path) and not (os.path.realpath(path) + os.sep).startswith(home):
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


def plan(old_root, new_root, files, only=(), everything=False):
    """The functions to test, plus the ones that are the same code or cannot be paired."""
    units, notes, removed, added = [], [], [], []
    for old_file, new_file in files:
        if SKIP_FILES.search("/" + (new_file or old_file)):
            continue
        old = read(old_root, old_file) if old_file else None
        new = read(new_root, new_file) if new_file else None
        if new_file and new is None:
            notes.append("%s: %s" % (new_file, UNPARSED))
            continue
        if old is None or new is None:
            removed += [(old, q) for q in old.functions] if old else []
            added += [(new, q) for q in new.functions] if new else []
            continue
        removed += [(old, q) for q in old.functions if q not in new.functions]
        added += [(new, q) for q in new.functions if q not in old.functions]
        changed = {n for n in set(old.globals) | set(new.globals) if old.globals.get(n) != new.globals.get(n)}
        changed_attrs = {n.rsplit(".", 1)[1] for n in set(old.attrs) & set(new.attrs)
                         if old.attrs[n] != new.attrs[n]} - {"(bases)"}
        shared = [q for q in new.functions if q in old.functions]
        for q in [q for q in old.functions if q not in new.functions]:
            node = new.inherited(q)
            if node is not None:  # the class still has it, now from a base class
                unit = Unit(place(old_root, old, q), place(new_root, new, q, node), "now inherited")
                unit.same_code = fingerprint(old.functions[q]) == fingerprint(node)
                units.append(unit)
                removed.remove((old, q))
        touched = set()
        for q in shared:
            a, b = old.functions[q], new.functions[q]
            owner = q.rpartition(".")[0]
            before, after = (s.decorators.get(owner, []) for s in (old, new))
            wrapped = list(map(dump, before)) != list(map(dump, after)) or any(uses(d, changed) for d in after)
            if everything or wrapped or dump(a) != dump(b):
                unit = Unit(place(old_root, old, q), place(new_root, new, q))
                if wrapped and dump(a) == dump(b):
                    unit.reason = "class decorator"
                unit.same_code = not (everything or wrapped) and fingerprint(a) == fingerprint(b)
                units.append(unit)
                if not unit.same_code:
                    touched.add(q)
        for q in shared:
            if any(u.name == q and u.new.file == new_file and not u.same_code for u in units):
                continue
            name = uses(new.functions[q], changed | changed_attrs)
            if name:
                units = [u for u in units if not (u.name == q and u.new.file == new_file)]
                units.append(Unit(place(old_root, old, q), place(new_root, new, q), "uses " + name))
        # A changed private helper is judged through the functions that call it.
        front = {q for q in touched if q.rsplit(".", 1)[-1].startswith("_")}
        for _ in range(4):
            names = {q.rsplit(".", 1)[-1]: q for q in front}
            front = set()
            for q in shared:
                hit = uses(new.functions[q], set(names) - {q.rsplit(".", 1)[-1]})
                if hit and not any(u.name == q and u.new.file == new_file and not u.same_code for u in units):
                    units = [u for u in units if not (u.name == q and u.new.file == new_file)]
                    units.append(Unit(place(old_root, old, q), place(new_root, new, q), "calls " + hit))
                    if q.rsplit(".", 1)[-1].startswith("_"):
                        front.add(q)
    for old, q in removed:
        match = next(((s, n) for s, n in added if n == q and s.file != old.file), None)
        if match:
            unit = Unit(place(old_root, old, q), place(new_root, match[0], q), "moved")
            unit.same_code = fingerprint(old.functions[q]) == fingerprint(match[0].functions[q]) \
                and not _context_changed(old, match[0], old.functions[q])
            units.append(unit)
            added.remove(match)
        elif not q.rsplit(".", 1)[-1].startswith("_"):
            print_ = fingerprint(old.functions[q])
            twin = next((n for s, n in added if fingerprint(s.functions[n]) == print_), None)
            notes.append("%s: %s was %s" % (old.file, q, "renamed to " + twin if twin else "removed"))
    if only:
        units = [u for u in units if any(fnmatch.fnmatch(u.name, p) or fnmatch.fnmatch(u.new.file, p)
                                         or u.name.endswith("." + p) for p in only)]
    units.sort(key=lambda u: (u.new.file, u.new.node.lineno))
    return units, notes + [n for n in map(signature_note, units) if n]


def signature_note(unit):
    """A renamed or removed parameter breaks people who pass it by name."""
    def names(fn):
        a = fn.args
        return [x.arg for x in a.args + a.kwonlyargs if x.arg not in ("self", "cls") and not x.arg.startswith("_")]
    old, new = names(unit.old.node), names(unit.new.node)
    gone = [n for n in old if n not in new]
    if not gone or unit.new.node.args.kwarg is not None or unit.private:
        return None
    fresh = [n for n in new if n not in old]
    if len(gone) == len(fresh):
        return "%s: %s renamed %s, so callers that pass it by name break" % (
            unit.new.file, unit.name, ", ".join("%s to %s" % p for p in zip(gone, fresh)))
    return "%s: %s no longer accepts %s" % (unit.new.file, unit.name, ", ".join(gone))


def _context_changed(old, new, fn):
    names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
    return any(old.globals.get(n) != new.globals.get(n) for n in names if n in old.globals or n in new.globals)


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
