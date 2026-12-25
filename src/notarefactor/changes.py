"""Find out which functions a change touched, and where each one lives in both versions."""
import ast
import builtins
import collections
import copy
import dataclasses
import difflib
import fnmatch
import functools
import hashlib
import importlib.machinery
import os
import re
import shutil
import stat
import subprocess
import sys
import sysconfig

TESTS = re.compile(r"(^|/)tests?/|(^|/)(test_[^/]*|[^/]*_test|conftest)\.py$")
PROGRAMS = re.compile(r"(^|/)(setup|__main__)\.py$")
ELSEWHERE = "now defined another way"  # by an import, an assignment, a decorator such as @dataclass, or a base class
NEW_HERE = "defined another way before"
FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
BLOCKS = (ast.If, ast.With, ast.Try) + ((ast.TryStar,) if hasattr(ast, "TryStar") else ())
RUNS = (ast.Call, ast.BinOp, ast.Compare, ast.Subscript, ast.Attribute, ast.JoinedStr)
COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
CODE = "code outside of functions"
TYPING = {"typing", "typing_extensions", "collections.abc"}  # the same hint from another shelf
# What these decorators and base classes do shows when the function is called. Others may also set up something
# elsewhere, such as a route or a limit, and nobody would see that from a call.
PLAIN = re.compile(r"(import|from) (functools|dataclasses|contextlib|abc|collections|numbers|typing|typing_extensions|enum)\b")
IMPORT = re.compile(r"(?:from (\.*)(\S*) )?import (\S+)")
ACTING = {"__import__", "compile", "delattr", "eval", "exec", "input", "open", "print", "setattr"}  # they do more than give a value
OUTSIDE = {"environ", "environb", "getenv", "getenvb", "argv"}  # what is read here comes from whoever starts the program
OWN_NAMES = {"locals", "vars", "eval", "exec", "dir", "f_locals", "currentframe", "_getframe"}  # they see what a local variable is called
# Hidden files and folders, and names that usually belong to a key. Python files are code, whatever they are called.
SECRET = re.compile(r"(^|/)(\.[^/]*(/|$)|[^/]*\.(pem|key|p12|pfx|jks|keystore|kdbx)$"
                    r"|(id_[^./]*|id_(rsa|dsa|ecdsa|ed25519)[^/]*)(?<!\.py)$)", re.I)


class Note(str):
    """A line of the report about something else than a tested function. Its ``kind`` is what it means for the answer."""
    ASIDE = "aside"      # good to know: test code, new names
    NEWS = "news"        # those who use the code should know: something was removed, renamed or moved
    OPEN = "open"        # it changed, and nothing was compared
    DIFFERS = "differs"  # a public value is another one now
    BROKEN = "broken"    # a file that could not be looked at, or a missing name that another file imports

    def __new__(cls, kind, file, text, names=()):
        self = super().__new__(cls, text)
        self.kind, self.file, self.names = kind, file, names
        return self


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
    home: str = ""            # where a method that a class takes over is written


@dataclasses.dataclass
class Unit:
    old: Place
    new: Place
    reason: str = "changed"   # changed | moved | now inherited | decorator or class line | uses NAME | calls NAME
    needs: tuple = ()         # the only reason: these names are not the same any more. If their values are, nothing is left to test
    same_code: bool = False
    above: str = ""           # what changed above it that a call may not show, in words
    uses: tuple = ()          # names in it that do not mean the same any more

    @property
    def name(self):
        return self.new.qual

    @functools.cached_property
    def parts(self):
        return changed_parts(self.old.node, self.new.node, self.uses)

    @functools.cached_property
    def unseen(self):
        return unseen(self.old, self.new)

    @functools.cached_property
    def twice(self):
        """A new decorator, such as a cache, or another place where something is kept may only show when the same call is made again."""
        return any(look(self.old) != look(self.new) for look in (
            lambda p: [dump(d) for d in p.node.decorator_list], variables,
            lambda p: {n.attr for n in ast.walk(p.node) if isinstance(n, ast.Attribute) and getattr(n.value, "id", "") in ("self", "cls")}))

    @property
    def private(self):
        return any(p.startswith("_") and not p.startswith("__") for p in self.new.qual.split(".")) \
            or os.path.basename(self.new.file).startswith("_") and not self.new.file.endswith("__init__.py")


class Source:
    """A parsed file: its functions and classes, and what made every name in it."""

    def __init__(self, file, text, root=None):
        self.file, self.text, self.root = file, text, root
        self.tree = ast.parse(text, file)
        self.functions, self.classes, self.bases, self.constants = {}, {}, {}, {}
        self.definitions = {}  # {name: every function of that name}, also a setter or the one after "else:"
        self._define(self.tree, "")
        self._walk(self.tree.body, "")
        # `def _` is how registered variants are written, one after the other: the last one is not "the" function.
        self.functions = {q: n for q, n in self.functions.items() if n.name != "_"}
        # For every name, see _run: the statements that made it and the names in them, a fingerprint of all that led to it and
        # the names behind that, what belongs to it, and what its code looks up once it runs. For a function also what stood
        # for its defaults when it was defined.
        self.own, self.direct, self.made, self.read, self.parts, self.later, self.early = {}, {}, {}, {}, {}, {}, {}
        self.imports, self.given = {}, {}  # {name: the functions and classes that a decorator of it gets, in order}: @app.route("/")
        self.objects = set()  # which of these are used as objects: not @retry, and not @package.retry either
        self.hints = {}  # {field: its type hint} where something from another file may act on it
        self.docs = {}   # {function or class: its docstring}
        self.calls = []  # what runs while the file is loaded and leads out of it: (the names it makes, its text, the lines of the imports)
        self.globals = {name for n in ast.walk(self.tree) if isinstance(n, ast.Global) for name in n.names}
        self.reads_docs = bool(uses(self.tree, {"__doc__"}))
        self.hints_are_text = any(isinstance(n, ast.ImportFrom) and n.module == "__future__" and "annotations" in {a.name for a in n.names}
                                  for n in self.tree.body)
        if self.reads_docs and ast.get_docstring(self.tree, False):
            self._make("__doc__", dump(self.tree.body[0]), ("", ()))
        self._run(self.tree.body)
        self.homes = self._homes()
        # __all__, and the imports that are meant for others: those in __all__ and everything public in an __init__.py
        self.offered = {n.value for line in self.tree.body if uses(line, {"__all__"}) for n in ast.walk(line)
                        if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        self.exports = {n for n in self.imports if n in self.offered or os.path.basename(file) == "__init__.py" and public(n)}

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
            elif isinstance(node, (ast.If, ast.Try)) and not is_main(node):
                self._walk(node.body, prefix)

    def _define(self, owner, prefix):
        for node in ast.iter_child_nodes(owner):
            if isinstance(node, FUNCTION):
                if "overload" not in map(_last_name, node.decorator_list):
                    self.definitions.setdefault(prefix + node.name, []).append(node)
            elif not isinstance(node, ast.expr):
                self._define(node, prefix + node.name + "." if isinstance(node, ast.ClassDef) else prefix)

    # -- what made a name
    #
    # The file is gone through the way Python runs it. A name gets the text of its statement together with what every
    # name in that statement stands for at that moment. So it counts as changed when anything that led to it changed:
    # a value, an import, a condition around it, or the order of two lines. What a function does is left out, because
    # functions are compared by running them.

    def _run(self, body, prefix="", around=("", ())):
        for node in body:
            if isinstance(node, FUNCTION):
                self._function(node, prefix, around)
            elif isinstance(node, ast.ClassDef):
                self._class(node, prefix, around)
            elif isinstance(node, BLOCKS) and not is_main(node):
                self._block(node, prefix, around)
            else:
                self._statement(node, prefix, around)

    def _block(self, node, prefix, around):
        """What stands in a block depends on its condition, and below "try:" or "with:" on every line before it."""
        head = [node.test] if isinstance(node, ast.If) else getattr(node, "items", [])
        text, names = type(node).__name__ + " ".join(map(dump, head)), sorted(set().union(*map(_bound, head)))
        for n in names:
            self._make(prefix + n, text, around, head, prefix)
        self._act([c for n in head for c in _now(n) if isinstance(c, ast.Call)], [prefix + n for n in names], text, around, prefix)
        around = inside = self._after(around, text, head, prefix)
        for one in node.body:
            self._run([one], prefix, inside)
            if not isinstance(node, ast.If):
                inside = self._after(inside, _meaning(one), [one], prefix)
        for handler in getattr(node, "handlers", ()):
            self._run(handler.body, prefix, self._after(inside, "except" + (dump(handler.type) if handler.type else ""), [], prefix))
        for word in ("orelse", "finalbody"):
            self._run(getattr(node, word, ()), prefix, (inside[0] + word, inside[1]))
        # What is caught decides about all of it, and a block that makes no name must not be passed over.
        caught = "".join("except" + (dump(h.type) if h.type else "") for h in getattr(node, "handlers", ()))
        made = [n for n in (prefix + n for n in sorted(_bound(node)) + [CODE]) if n in self.made]
        for n in made if caught else ():
            self._touch(n, caught, around)
        if not made:
            self._make(prefix + CODE, text + caught, around, head, prefix)

    def _after(self, around, text, nodes, prefix):
        names = self._behind(nodes, prefix)
        return short(around[0] + text + self._state(names)), set(around[1]).union(names)

    def _function(self, node, prefix, around):
        name, above = prefix + node.name, node.args.defaults + [d for d in node.args.kw_defaults if d]
        if "overload" in map(_last_name, node.decorator_list):
            return
        if not around[0] and name not in self._names(node.decorator_list + above, prefix):  # @size.setter adds to size
            self._forget(name)
        tested = self.functions.get(name) is node
        calls = [d for d in node.decorator_list if isinstance(d, ast.Call)]
        above += [a for d in calls if not self._plain(d) for a in d.args + [k.value for k in d.keywords]]
        if tested:
            self.early[name] = {n: self.made[n] for n in self._behind(above, prefix)}
        self._make(name, "", around)
        self._touch(name, "function" if tested else self.identity(node), around)
        cls = prefix[:-1]
        self.later[name] = names_in(node) | {c + "." + f for f in fields_in(node) for c in self.ancestors(cls)} if cls else names_in(node)
        self._describe(name, node, around)
        for d in node.decorator_list:  # @show.register, @size.setter: it adds something to another function
            root = next((n for n in (prefix + _root(d), _root(d)) if n in self.made), None)
            if root in self.functions and isinstance(d.func if isinstance(d, ast.Call) else d, ast.Attribute):
                self._touch(root, node.name + " ".join(map(dump, node.decorator_list)) + ("" if tested else self.identity(node)), around)
        self._decorate(name, node, prefix, around)

    def _describe(self, name, node, around):
        self.docs[name] = ast.get_docstring(node, False)
        if self.reads_docs and self.docs[name] is not None:
            self._make(name + ".__doc__", repr(self.docs[name]), around)

    def _decorate(self, name, node, prefix, around):
        """@app.route("/") hands the function to something else, and that may keep it."""
        for d in node.decorator_list:
            root = next((n for n in (prefix + _root(d), _root(d)) if n in self.made), None)
            if root and not self._plain(d):
                if root not in self.functions:
                    self.given.setdefault(root, []).append(name)
                    if isinstance(d.func if isinstance(d, ast.Call) else d, ast.Attribute) and not self.imports.get(root, "").startswith("import "):
                        self.objects.add(root)
                self._act([d], [name], "@%s %s" % (dump(d), name), around, prefix, kept=root in self.functions or root in self.classes)

    def _class(self, node, prefix, around):
        name, bases = prefix + node.name, [b for b in node.bases if _last_name(getattr(b, "value", b)) not in ("object", "Generic")]
        head = node.decorator_list + bases + [k.value for k in node.keywords]
        if not around[0] and name not in self._names(head, prefix):
            self._forget(name)
        if name not in self.classes:  # below "else:"
            self.classes[name], self.bases[name] = node, [_last_name(b) for b in node.bases]
        self._run(node.body, name + ".", around)
        self._make(name, " ".join(map(dump, node.decorator_list + bases + node.keywords)) or "class", around, head, prefix)
        inside = [n for n in self.made if n.startswith(name + ".")]
        self.later[name] = set(inside).union(names_in(ast.Tuple(head, ast.Load())), self.bases.get(name, ()))
        if self.counts_fields(name):
            self.parts[name] = [n for n in inside if "." not in n[len(name) + 1:] and n not in self.definitions
                                and n not in self.classes and not n.endswith(CODE)]
            self._touch(name, " ".join(self.parts[name]), around)
        self._describe(name, node, around)
        self._decorate(name, node, prefix, around)
        # A metaclass, __init_subclass__ and whatever a base class from elsewhere does also run now.
        family = self.ancestors(name)
        above = [k.value for c in family for k in self.classes[c].keywords] + [
            b for c in family for b in self.classes[c].bases if _last_name(b) not in self.classes]
        hooks = [c + ".__init_subclass__" for c in family[1:] if c + ".__init_subclass__" in self.made]
        self._act(above, [name], "class " + name, around, prefix, hooks)

    def _forget(self, name):
        """It is defined again, whatever happens before, or it is deleted: what it was so far is gone."""
        for table in (self.own, self.direct, self.made, self.read, self.parts, self.later, self.hints, self.docs, self.imports, self.constants):
            for n in [n for n in table if n == name or n.startswith(name + ".")]:
                del table[n]

    def _statement(self, node, prefix, around):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                text = "import " + a.name if isinstance(node, ast.Import) else \
                    "from %s%s import %s" % ("." * node.level, "typing" if node.module in TYPING else node.module or "", a.name)
                name = prefix + (a.asname or (a.name.split(".")[0] if isinstance(node, ast.Import) else a.name))
                for n in [n for n in self.made if "." not in n] if name == "*" else ():
                    self._touch(n, text, around)  # it may take the place of anything that was there before
                self._make(name, text, around)
                self.imports[name] = text
            return
        if isinstance(node, ast.Delete):
            known = [prefix + t.id for t in node.targets if isinstance(t, ast.Name) and prefix + t.id in self.made]
            for n in known:
                self._touch(n, "del", around) if around[0] else self._forget(n)
            if len(known) == len(node.targets):
                return
        if isinstance(node, ast.Pass) or isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            return
        fields = bool(prefix) and self.counts_fields(prefix[:-1])
        names, text = sorted(_bound(node)), _meaning(node)
        if fields and isinstance(node, ast.AnnAssign) and names and self._reads_field_hints(node, prefix[:-1]):
            self.hints[prefix + names[0]] = dump(node.annotation)
        if isinstance(node, ast.AnnAssign) and not node.value and not fields:
            return
        for n in names:
            self._make(prefix + n, text, around, [node], prefix)
            self.imports.pop(prefix + n, None)
        if is_main(node):  # it does not run when the file is imported
            self._make(prefix + CODE, text, around)
            return
        loose = not names or any(isinstance(n, (ast.Expr, ast.Assert, ast.Raise)) or _sets_outside(n) for n in _at_the_top([node]))
        if loose:
            self._make(prefix + CODE, text, around, [node], prefix)
        self._act([node] if loose else [c for c in _now(node) if isinstance(c, ast.Call)], [prefix + n for n in names], text, around, prefix)
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) and not prefix:
            try:
                self.constants[names[0]] = ast.literal_eval(node.value)
            except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
                self.constants.pop(names[0], None)
        lambdas = [n for n in ast.walk(node) if isinstance(n, ast.Lambda)]
        for n in names if lambdas else ():
            self.parts[prefix + n] = sorted(names_in(ast.Tuple(lambdas, ast.Load())) - {n})

    def _make(self, name, text, around, nodes=(), prefix=""):
        names = self._behind(nodes, prefix)
        if any(isinstance(n, ast.Name) and n.id in ("globals", "locals", "vars", "dir") and n.id not in self.made for node in nodes for n in _now(node)):
            names, text = set(self.made), text + " ".join(self.made)  # it sees everything, and in which order it came
        self.own[name] = self.own.get(name, "") + text
        self.direct[name] = self.direct.get(name, set()) | self._names(nodes, prefix)
        self.made[name] = short(self.made.get(name, "") + around[0] + text + self._state(names))
        self.read[name] = self.read.get(name, set()).union(names, around[1], *(self.read.get(n, ()) for n in names))
        self.constants.pop(name, None)

    def _touch(self, name, text, around):
        self.made[name] = short(self.made[name] + around[0] + text)
        if name == "__all__":
            self.constants.pop(name, None)

    def _act(self, nodes, names, text, around, prefix="", more=(), kept=True):
        """This runs while the file is loaded, and it may do more than give a value: `first = next(numbers)` leaves numbers
        another one than before. So what it may change here counts as changed. Where it leads to elsewhere is kept, see set_off."""
        if not nodes and not more:
            return
        said = self._names(nodes, prefix).union(more)
        behind = self._behind(nodes, prefix, True, more)
        state = self._state(behind)
        for n in behind.difference(names, self.definitions, self.classes, self.imports):
            if n in self.globals or not isinstance(self.constants.get(n), (int, float, str, bytes, tuple)):
                self._touch(n, text + state, around)
        asked = {_root(c) for n in nodes for c in ast.walk(n) if isinstance(c, ast.Call)}
        lines = self.abroad(behind, {n for n in said if n.rpartition(".")[2] not in asked})
        if asked & ACTING - set(self.made):
            lines.add("import builtins")
        if lines and kept:
            self.calls.append((tuple(names) or (prefix + CODE,), text, lines))

    def abroad(self, names, only_named=()):
        """The lines of the imports behind these names, also of those that made them. Python's plain helpers are left out."""
        found = {m for n in names for m in ({n} if n in only_named else self.read.get(n, set()) | {n}) if m in self.imports}
        return {self.imports[m] for m in found if not PLAIN.match(self.imports[m])}

    def _names(self, nodes, prefix):
        """The names of this file that these nodes mention, first those of the class they stand in."""
        found = {n.id for node in nodes for n in ast.walk(node) if isinstance(n, ast.Name)}
        return {n for n in (prefix + n if prefix + n in self.made else self._known(n) for n in found) if n}

    def _known(self, name):
        return name if name in self.made else "*" if "*" in self.made and "." not in name and not hasattr(builtins, name) else None

    def _behind(self, nodes, prefix="", follow=False, more=()):
        """Everything that these nodes depend on at this moment, also through the functions that they call."""
        found, waiting = set(), list(self._names(nodes, prefix).union(more))
        follow = follow or any(isinstance(n, RUNS) for node in nodes for n in ast.walk(node))  # {"a": f} only mentions f
        while waiting:
            name = waiting.pop()
            if name not in found:
                found.add(name)
                more = self.parts.get(name, ()) if name in self.functions and not follow else \
                    list(self.parts.get(name, ())) + list(self.later.get(name, ()))
                waiting += [n for n in map(self._known, more) if n]
        return found

    def _state(self, names):
        return "".join("%s=%s;" % (n, self.made[n]) for n in sorted(names))

    def reached(self, name, deep=True):
        """A name, what belongs to it and, with ``deep``, everything that its code leads to once it runs."""
        found, waiting = set(), [name]
        while waiting:
            name = self._known(waiting.pop())
            if name and name not in found:
                found.add(name)
                waiting += list(self.parts.get(name, ())) + (list(self.later.get(name, ())) if deep else [])
        return found

    def from_outside(self, name):
        """Is this name made from an environment variable or from the command line?"""
        return bool(re.search(r"'(%s)'" % "|".join(OUTSIDE), self.own.get(name, ""))) or any(
            uses(self.functions[n], OUTSIDE) for n in self.read.get(name, ()) if n in self.functions)

    def stands_for(self, name, deep=False):
        """What a name stands for once the file has run, as text. Empty: nothing that is written here. A function counts as
        what it is called. With ``deep`` it is what it does, together with everything that it uses."""
        return " ".join("%s=%s%s" % (n, self.made[n], "".join(map(self.identity, self.definitions.get(n, ()))) if deep else "")
                        for n in sorted(self.reached(name, deep)))

    # -- classes

    def ancestors(self, cls):
        """A class and those it inherits from, as far as this file knows them."""
        out, waiting = [], [cls]
        while waiting:
            one = waiting.pop(0)
            if one not in out:
                out.append(one)
                waiting += [b for b in self.bases.get(one, ()) if b in self.classes]
        return out

    def _homes(self):
        """{name: where it is written} for everything in a class, also for what the class takes over from another one."""
        out, inside = {n: n for n in self.made}, {}
        for n in self.made:
            inside.setdefault(n.rpartition(".")[0], []).append(n.rpartition(".")[2])
        for cls in self.classes:
            for base in self.ancestors(cls)[1:]:
                for name in inside.get(base, ()):
                    if name not in (CODE, "__doc__"):
                        out.setdefault(cls + "." + name, base + "." + name)
        return out

    def counts_fields(self, cls):
        """Does something act on the fields of this class and on their order? @dataclass, Enum, NamedTuple and the like do."""
        ordinary = {"ABC", "Generic", "Protocol"}.union(self.classes, vars(builtins))
        return cls in self.classes and self.lists_fields or any(self.classes[c].decorator_list or self.classes[c].keywords or set(self.bases[c]) - ordinary
                   for c in self.ancestors(cls) if c in self.classes)

    @functools.cached_property
    def lists_fields(self):
        return bool(uses(self.tree, {"__dict__", "vars", "getmembers"}))

    def _reads_field_hints(self, node, cls):
        """Python's own dataclasses and named tuples do not care whether a field is an int. Others may turn text into one."""
        above = [d for c in self.ancestors(cls) if c in self.classes for d in self.classes[c].decorator_list + self.classes[c].bases]
        return any(not self._plain(d) and _last_name(d) not in self.classes and not hasattr(builtins, _last_name(d)) for d in above) \
            or bool(re.search("ClassVar|InitVar|KW_ONLY", dump(getattr(node, "annotation", ast.Pass()))))

    @functools.cached_property
    def undefined(self):
        """The names that this file uses and that nothing in it makes."""
        if {"*", "__getattr__"} & set(self.made):
            return set()
        return {n for n in _outside(self.tree) if n not in self.made and not hasattr(builtins, n) and not (n.startswith("__") and n.endswith("__"))}

    def star(self):
        """What `from this import *` gives, without what this file imports itself."""
        names = self.offered if "__all__" in self.made else {n for n in self.made if "." not in n and not n.startswith("_")}
        return names - set(self.imports) - {CODE, "*"}

    def leads(self, line):
        """(file of the project or None, the name that is taken from it, or None for the file as a whole) for the line of an import."""
        dots, module, name = IMPORT.fullmatch(line).groups()
        level, dots = len(dots or ""), dots or ""
        whole = leads_to(self.root, self.file, ".".join(filter(None, [module, name])), level)
        part = not whole and (module or dots) and leads_to(self.root, self.file, module or "", level)
        return (whole, None) if whole else (part or None, name)

    def origins(self, lines, seen=None):
        """Where the lines of these imports lead: "python", "project" or the name of a package, also through other files of the project."""
        out, seen = set(), set() if seen is None else seen
        for line in lines:
            file, name = self.leads(line)
            module = line.split()[1].partition(".")[0]
            if not file:
                out.add("python" if standard(module) else module or "a package")
            elif (file, name) not in seen:
                seen.add((file, name))
                out.add("project")
                other = known_file(self.root, file)
                if isinstance(other, Source):
                    out |= other.origins(other.abroad(other._behind([], more={name} & set(other.made) if name else set(other.made), follow=True)), seen)
        return out

    @property
    def acts(self):
        """Does importing this file do more than define things? It may register something, or start it."""
        marks = [d for n in [*self.functions.values(), *self.classes.values()] for d in n.decorator_list]
        return any(isinstance(n, ast.Expr) and isinstance(n.value, ast.Call) or _sets_outside(n) for n in _at_the_top(self.tree.body)) \
            or not all(map(self._plain, marks)) or any(map(self.tells_a_base, self.classes))

    def tells_a_base(self, cls):
        """Does a base class learn that this class exists? With __init_subclass__, a metaclass, or in a package, where nobody knows."""
        for one in self.ancestors(cls):
            if one != cls and one + ".__init_subclass__" in self.made or self.classes[one].keywords:
                return True
            for base in self.classes[one].bases:
                line = self.imports.get(_root(base), "")
                if line and not PLAIN.match(line):
                    file, name = self.leads(line)
                    other = known_file(self.root, file) if file else None
                    name = name or _last_name(base)
                    if not file and not standard(line.split()[1].partition(".")[0]) or isinstance(other, Source) and name in other.classes and (
                            name + ".__init_subclass__" in other.made or other.tells_a_base(name)):
                        return True
        return False

    def is_shown(self, name):
        """May something from elsewhere read the docstring of this function or class? A command line does, and so does a tool for an AI."""
        node = self.classes.get(name) or self.functions.get(name)
        marks = node.decorator_list + getattr(node, "bases", []) if node else []
        return any(self.imports.get(_root(d)) and not self._plain(d) or isinstance(node, FUNCTION) and _root(d) in self.given for d in marks)

    def finds_by_name(self):
        """Does this file look for things by a name that it puts together, as in getattr(self, "do_" + command)?"""
        return bool(uses(self.tree, {"getattr", "globals", "locals", "vars", "__dict__", "eval", "exec", "dir", "getmembers", "attrgetter",
                                     "methodcaller"}))

    def takes_over(self, cls):
        """May this class have methods that are not written here? From a base class or a decorator of another file."""
        return any(self.classes[c].decorator_list or set(self.bases[c]) - set(self.classes) - {"object"} or self.classes[c].keywords
                   for c in self.ancestors(cls) if c in self.classes)

    def top(self, qual):
        """What stands above the body of the classes a function is in: their decorators, and their bases."""
        marks, bases = [], []
        while "." in qual:
            qual = qual.rpartition(".")[0]
            if qual in self.classes:
                cls = self.classes[qual]
                marks, bases = marks + cls.decorator_list, bases + cls.bases + cls.keywords
        return marks, [b for b in bases if _last_name(getattr(b, "value", b)) not in ("object", "Generic")]

    def class_lines(self, qual):
        return [list(map(dump, part)) for part in self.top(qual)]

    def above(self, qual, node=None):
        """The lines above a function whose effect a call may not show: its decorators and those of its class, the bases
        of its class and of every base that is defined here, and {name: text} for what the decorators depend on. Without
        a function: all the lines above the class."""
        marks, bases = self.top(qual)
        marks, line = [n for n in (node.decorator_list if node else []) + marks if not node or not self._plain(n)], []
        needs = {n: self.own[n] + (dump(self.classes[n]) if n in self.classes else "") for n in self.reach(marks)}
        if node and self.reads_hints(node):
            needs["a type hint"] = " ".join(dump(a) for a in _hints(node))
        while bases:
            base = bases.pop(0)
            text = ast.unparse(base)
            if text not in line and not (node and self._plain(getattr(base, "value", base) if isinstance(base, ast.keyword) else base)):
                line.append(text)
                bases += self.top(text + ".")[1]
        return list(map(ast.unparse, marks)), line, needs

    def reach(self, nodes):
        """The names that these expressions mention, and those in the lines that made them. Not through functions: those
        are tested themselves."""
        found, waiting = set(), list(self._names(nodes, ""))
        while waiting:
            name = waiting.pop()
            if name not in found and name not in self.functions:
                found.add(name)
                waiting += self._names([self.classes[name]], "") if name in self.classes else self.direct[name]
        return found

    @functools.cached_property
    def hints_matter(self):
        """Does anything read type hints? The file itself, or something from elsewhere that stands above a function or a class."""
        return bool(uses(self.tree, {"__annotations__", "get_type_hints", "get_annotations", "signature"})) or any(
            not re.search("ClassVar|InitVar|KW_ONLY", hint) for hint in self.hints.values()) or any(
            _hints(n) and self.reads_hints(n) for n in self.functions.values())

    def reads_hints(self, node):
        """A decorator that comes from elsewhere may act on the type hints: FastAPI, Typer and singledispatch do."""
        return any(not self._plain(d) and (_root(d) not in self.definitions or _last_name(d) == "register")
                   for d in node.decorator_list)

    def identity(self, node):
        """Equal for two definitions that do the same thing."""
        return fingerprint(node) + (" ".join(map(dump, _hints(node))) if self.reads_hints(node) else "")

    def _plain(self, node):
        root = _root(node)
        return _last_name(node) in ("setter", "getter", "deleter") or bool(PLAIN.match(self.imports.get(root, ""))) or \
            root in ("staticmethod", "classmethod", "property") and root not in self.made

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


def is_main(node):
    """if __name__ == "__main__":"""
    return isinstance(node, ast.If) and bool(uses(node.test, {"__name__"}))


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
    if isinstance(node, COMPREHENSIONS):
        return {n.target.id for n in ast.walk(node) if isinstance(n, ast.NamedExpr)}
    # "except E as e", "case [a, *b]" and "case {**rest}" keep the name as text
    named = {name for name in (getattr(node, "name", None), getattr(node, "rest", None)) if isinstance(name, str)}
    return named.union(*map(_bound, ast.iter_child_nodes(node)))


def _heads(node):
    """What is evaluated when a function is defined, not when it is called."""
    return getattr(node, "decorator_list", []) + node.args.defaults + [d for d in node.args.kw_defaults if d]


def _now(node):
    """This code and all of it that runs at once: without the insides of functions."""
    yield node
    for child in _heads(node) if isinstance(node, FUNCTION + (ast.Lambda,)) else ast.iter_child_nodes(node):
        yield from _now(child)


def _own_names(node):
    """The local variables of a function."""
    body, args = node.body if isinstance(node.body, list) else [node.body], node.args
    names = {a.arg for a in args.posonlyargs + args.args + args.kwonlyargs + [args.vararg, args.kwarg] if a}
    return names.union(*map(_bound, body)) - {
        name for line in body for n in _now(line) if isinstance(n, (ast.Global, ast.Nonlocal)) for name in n.names}


def _outside(*nodes):
    """The names in this code that mean something from outside of it, the way Python looks them up. Hints are left out."""
    found = set()
    for node in nodes:
        if isinstance(node, ast.Name):
            found.update([node.id] * (not isinstance(node.ctx, ast.Store)))
        elif isinstance(node, FUNCTION + (ast.Lambda,)):
            body = node.body if isinstance(node.body, list) else [node.body]
            found |= _outside(*_heads(node)) | _outside(*body) - _own_names(node)
        elif isinstance(node, COMPREHENSIONS):
            first = node.generators[0]
            inside = [n for n in ast.iter_child_nodes(node) if n is not first] + first.ifs
            found |= _outside(first.iter) | _outside(*inside) - {name for g in node.generators for name in _bound(g.target)}
        elif isinstance(node, ast.AnnAssign):
            found |= _outside(node.target, *[node.value] * bool(node.value))
        else:
            found |= _outside(*ast.iter_child_nodes(node))
    return found


def _meaning(node):
    """The text of a statement without the hints of an assignment and without the functions inside it."""
    class Outline(ast.NodeTransformer):
        def visit_FunctionDef(self, n):
            return ast.Pass()
        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_AnnAssign(self, n):
            return ast.Assign([n.target], n.value) if n.value else ast.Pass()
    return dump(Outline().visit(copy.deepcopy(node)))


def _at_the_top(body):
    """Every statement that runs when a file is imported."""
    for node in body:
        if not isinstance(node, FUNCTION + (ast.ClassDef,)):
            yield node
            skip = isinstance(node, ast.If) and uses(node.test, {"__name__", "TYPE_CHECKING"})
            for word in ("handlers", "cases", "orelse", "finalbody") + ("body",) * (not skip):
                yield from _at_the_top(getattr(node, word, ()))


def _loading(body):
    """Every part of the code that may run when a file is imported."""
    for line in body:
        if isinstance(line, ast.If) and uses(line.test, {"__name__", "TYPE_CHECKING"}):
            yield from _loading(line.orelse)
        elif getattr(line, "module", "") != "__future__":
            yield from _now(line)


def _sets_outside(node):
    """`TABLE["x"] = 1` or `module.name = 1`: it changes something that was there before."""
    return isinstance(node, (ast.Assign, ast.AugAssign, ast.Delete)) and any(
        isinstance(n, (ast.Attribute, ast.Subscript)) and not isinstance(n.ctx, ast.Load) for n in ast.walk(node))


def _stored(node):
    return [n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)]


def _running(node):
    """What is evaluated when a function is defined or called. Its hints are not, and its decorators are compared as lines."""
    if not isinstance(node, FUNCTION):
        return [node]
    return node.body + [d for d in node.args.defaults + node.args.kw_defaults if d] + [
        a for d in node.decorator_list if isinstance(d, ast.Call) for a in d.args + [k.value for k in d.keywords]]


@functools.lru_cache(None)
def names_in(node):
    """The names that a function (or an expression) looks up outside of itself."""
    declared = {name for n in ast.walk(node) if isinstance(n, ast.Global) for name in n.names}
    if not isinstance(node, FUNCTION):
        return declared | _outside(node)
    return declared | _outside(*_running(node)[len(node.body):]) | _outside(*node.body) - _own_names(node)


def fields_in(node):
    return {n.attr for part in _running(node) for n in ast.walk(part) if isinstance(n, ast.Attribute)}


def dump(node):
    return ast.dump(node, include_attributes=False)


def short(text):
    return hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=8).hexdigest()


@functools.lru_cache(None)
def fingerprint(fn):
    """Text that is equal when two functions differ only in comments, layout, docstring,
    type hints or the names of local variables."""
    # What a name means outside must stay, and so must the fields of a class that is made inside.
    fixed = _outside(fn).union(*(_bound(line) for n in ast.walk(fn) if isinstance(n, ast.ClassDef) for line in n.body))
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
    fixed.update(a.arg for a in ast.walk(fn) if isinstance(a, ast.arg))
    for n in ast.walk(fn):
        if isinstance(n, (ast.Global, ast.Nonlocal)):
            fixed.update(n.names)
    if not uses(fn, OWN_NAMES):
        local, names = set(_stored(fn)) - fixed, {}
        for n in ast.walk(fn):
            if isinstance(n, ast.Name) and n.id in local:
                n.id = names.setdefault(n.id, str(len(names)))  # no real name starts with a digit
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
            if os.path.islink(path) or os.path.getsize(path) > 1000:
                continue
            with open(path, "rb") as f:
                note = LFS_NOTE.fullmatch(f.read())
            twin = os.path.join(working_tree, os.path.relpath(path, commit))
            if note and os.path.isfile(twin):
                with open(twin, "rb") as f:
                    content = f.read()
                if hashlib.sha256(content).hexdigest().encode() == note.group(1):
                    shutil.copyfile(twin, path)


def new_files(root):
    """Files that git does not know and does not ignore."""
    return [n for n in git(["ls-files", "-o", "--exclude-standard", "-z"], root).split("\0") if n]


def seen_by_git(root):
    """Tracked files, and new files that are neither ignored nor named like a secret."""
    return git(["ls-files", "-c", "-z"], root).split("\0") + [n for n in new_files(root) if not SECRET.search(n)]


def is_foreign(folder):
    """A folder of installed or generated files: a virtual environment, whatever it is called, node_modules, caches."""
    return os.path.basename(folder) in ("__pycache__", "node_modules", "site-packages", ".git",
                                          ".tox", ".mypy_cache", ".pytest_cache", ".ruff_cache") or \
        os.path.isfile(os.path.join(folder, "pyvenv.cfg"))


def remove_tree(path):
    """Remove a folder even when tested code took write or list rights away from subfolders."""
    def unlock(target, is_dir=False):
        if os.path.islink(target):
            return
        if hasattr(os, "chflags") and hasattr(stat, "UF_IMMUTABLE"):
            try:
                flags = os.lstat(target).st_flags
                if flags & stat.UF_IMMUTABLE:
                    os.chflags(target, flags & ~stat.UF_IMMUTABLE)
            except OSError:
                pass
        if is_dir:
            try:
                os.chmod(target, 0o700)
            except OSError:
                pass

    if not path or not os.path.lexists(path):
        return
    if os.path.islink(path) or not os.path.isdir(path):
        unlock(path)
        try:
            os.unlink(path)
        except OSError:
            pass
        return
    unlock(path, is_dir=True)
    for here, dirs, files in os.walk(path):
        for name in dirs:
            unlock(os.path.join(here, name), is_dir=True)
        for name in files:
            unlock(os.path.join(here, name))
    shutil.rmtree(path, ignore_errors=True)


def without_git(root):
    """Every file, except those named like a secret."""
    for here, dirs, files in os.walk(root):
        inside = os.path.relpath(here, root)
        links = [d for d in dirs if os.path.islink(os.path.join(here, d))]
        dirs[:] = [d for d in dirs if not d.startswith(".") and not is_foreign(os.path.join(here, d))]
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
    """(path, content or None when unreadable) of every Python file in a folder."""
    unreadable = []

    def on_error(err):
        if err.filename:
            unreadable.append(os.path.relpath(err.filename, root))

    for here, dirs, files in os.walk(root, onerror=on_error):
        dirs[:] = sorted(d for d in dirs if not is_foreign(os.path.join(here, d)))
        for path in (os.path.join(here, f) for f in sorted(files) if f.endswith(".py")):
            rel = os.path.relpath(path, root)
            try:
                if stat.S_ISREG(os.stat(path).st_mode):
                    with open(path, "rb") as f:
                        yield rel, f.read()
            except FileNotFoundError:
                continue
            except OSError:
                yield rel, None
    for rel in sorted(unreadable):
        yield rel, None


def left_out(old, new, old_copy, new_copy):
    """Notes about Python files that differ in two folders, or that only one of them has, and that were not copied."""
    notes, (before, after) = [], (dict(python_files(folder)) for folder in (old, new))
    unreadable = sorted(n for n in set(before) | set(after)
                        if (n in before and before[n] is None) or (n in after and after[n] is None))
    if unreadable:
        notes.append(Note(Note.BROKEN, unreadable[0], "%s: cannot be read, so it was not tested" % listed(unreadable)))
    skip = set(unreadable)
    names = [n for n in sorted((set(before) | set(after)) - skip) if before.get(n) != after.get(n) and any(
        n in there and not os.path.isfile(os.path.join(copied, n)) for there, copied in ((before, old_copy), (after, new_copy)))]
    for group, why in (([n for n in names if SECRET.search(n)], "hidden, so it may be private and was not tested"),
                       ([n for n in names if not SECRET.search(n)],
                        "git leaves it out, so it may be private and was not tested. Add --ignored to compare it.")):
        if group:
            both = any(n in before and n in after for n in group)
            notes.append(Note(Note.BROKEN if both else Note.NEWS, group[0], "%s: %s" % (listed(group), why)))
    return notes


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
        out += [(None, path) for path in new_files(root) if path.endswith(".py") and not SECRET.search(path)]
    return out


def hidden_files(root):
    """A note about new Python files that nobody showed to git, and that look private."""
    names = [n for n in new_files(root) if n.endswith(".py") and SECRET.search(n)]
    return [Note(Note.NEWS, names[0], "%s: hidden and unknown to git, so it may be private and was not looked at" % listed(names))] if names else []


def locate(root, file):
    """(folder to put on sys.path, dotted module name) for a file."""
    folder, stem = os.path.split(file)
    stem = stem[:-3]
    names = [] if stem == "__init__" else [stem]
    while folder and os.path.exists(os.path.join(root, folder, "__init__.py")):
        folder, last = os.path.split(folder)
        names.insert(0, last)
    return folder, ".".join(names) or stem


@functools.lru_cache(None)
def known_file(root, file):
    """Like read, for files that are only asked something. They do not change while this program runs."""
    return read(root, file)


def read(root, file):
    """The parsed file, or in words why there is none."""
    try:
        with open(os.path.join(root, file), "rb") as f:
            text = f.read()
        level, depth = [ast.parse(text, file)], 0
        while level and depth < 700:  # what follows goes down the tree again and again
            level, depth = [n for node in level for n in ast.iter_child_nodes(node)], depth + 1
        return "is nested too deeply" if level else Source(file, text, root)
    except (OSError, SyntaxError, ValueError, RecursionError):
        return "cannot be parsed"


def place(root, source, qual, node=None):
    import_root, module = locate(root, source.file)
    home = source.homes.get(qual, qual)
    return Place(source.file, module, import_root, qual, node or source.functions[home], source, home)


def uses(fn, names):
    for n in ast.walk(fn):
        if isinstance(n, ast.Name) and n.id in names:
            return n.id
        if isinstance(n, ast.Attribute) and n.attr in names:
            return n.attr
    return None


@dataclasses.dataclass
class Rest:
    """What is not the same any more in one file and is no function: constants, imports, fields, code at the top. Both
    versions are asked for the values (see engine.check), and what is still open after that is named (see settle)."""
    old: Place
    new: Place
    names: dict = dataclasses.field(default_factory=dict)   # {name: must it be named even if a tested function uses it?}
    said: list = dataclasses.field(default_factory=list)    # what has no value to ask for, in words
    asides: list = dataclasses.field(default_factory=list)  # what is good to know, in words
    calls: dict = dataclasses.field(default_factory=dict)   # {name: where the call that makes it leads to}, see set_off
    order: list = dataclasses.field(default_factory=list)   # [(two names, where their calls lead to)]
    moved: dict = None          # {"old module.name": "new module.name"}
    values: tuple = ({}, {})    # what the old and the new version say about the names
    left: tuple = (None, None)  # what loading each version left behind in other files and in Python itself
    error: str = ""             # why there are no values
    broken: bool = False        # the old version can be imported, and the new one cannot
    not_there: list = ()        # imports that fail only in the new version, in words
    parts: tuple = ((), ())     # what only the old or the new version has of the code that runs when the file is loaded, see pieces

    @property
    def asked(self):
        return [*self.names, *(n for n in self.calls if n not in self.names and not n.endswith(CODE))]

    @property
    def looks_around(self):
        """Is it of interest what loading the file does elsewhere?"""
        return any(where & {"project", "python"} for where in [*self.calls.values(), *(where for _, where in self.order)])

    @property
    def nothing(self):
        """Is there no reason to load both versions? A new hint is one: with a name that is not there, the file cannot be imported."""
        return not (self.names or self.said or self.asides or self.calls or self.order) and dump(self.old.source.tree) == dump(self.new.source.tree)


def plan(old_root, new_root, files, only=(), everything=False, named=False):
    """The functions to test, what else is left to compare, and in words whatever is known without running anything.
    Nothing is passed over without saying so."""
    units, rests, notes, tests, now, fresh = [], [], [], [], {}, []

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
        why = next(((label, x) for label, x in (("", new), (", the old version,", old)) if isinstance(x, str)), None)
        if why:
            notes.append(Note(Note.BROKEN, file, "%s%s %s, so it was not tested" % ((file,) + why)))
        elif old is None:
            fresh.append(new)
        elif PROGRAMS.search("/" + file) and not chosen:  # it runs as soon as it is imported
            names = ["the whole file"]
            if new:
                rest = left_over(old, new, [])
                names = rest.said + rest.asides + rest.asked + lost(old, new) + [q for q in old.functions if q not in new.functions]
            if names:
                notes.append(Note(Note.OPEN, file, "%s runs as soon as it is imported, so what changed in it was not tested: %s" % (
                    file, listed(names))))
        else:
            now[old] = new or Source(old_file, b"")
            if new:
                here = compare_files(old_root, new_root, old, new, everything)
                units += here
                rests.append(left_over(old, new, here, everything))
    moved = follow(new_root, now, fresh)
    for (old, new), names in moved.items():
        differences = Differences(old, new, True)
        here = [Unit(place(old_root, old, q), place(new_root, new, q), "moved") for q in old.functions
                if q in new.functions and q.partition(".")[0] in names]
        for u in here:
            u.above = changed_above(old, new, u.name, u.old.node, u.new.node)
            u.same_code = not u.above and fingerprint(u.old.node) == fingerprint(u.new.node) \
                and not differences.needs(u.name, u.old.node, u.new.node)
        units = [u for u in units if u.old.source is not old or u.name.partition(".")[0] not in names] + here
        rests.append(left_over(old, new, here, within=names))
    users = takers(new_root, {old.file for old in now})
    notes += who_misses_it(new_root, now, moved, fresh, units, users)
    notes += filter(None, map(signature_note, units))
    if tests:
        notes.append(Note(Note.ASIDE, "", "%s: test code, not compared" % listed(tests)))
    ways = {"%s.%s" % (at(old_root, old).module, n): "%s.%s" % (at(new_root, new).module, n) for old, new, names in
            [(old, new, names) for (old, new), names in moved.items()] + [(old, new, old.made) for old, new in now.items() if new.file != old.file]
            for n in names if "." not in n}
    for rest in rests:
        rest.names = {n: must or n in users.get(rest.old.file, ()) for n, must in rest.names.items() if wanted(n, rest.new.file)}
        rest.said, rest.asides = ([n for n in part if wanted(n.split(" (")[0], rest.new.file)] for part in (rest.said, rest.asides))
        rest.calls = {n: where for n, where in rest.calls.items() if wanted(n, rest.new.file)}
        rest.order = [(names, where) for names, where in rest.order if any(wanted(n, rest.new.file) for n in names)]
        rest.moved = ways
    units = sorted((u for u in units if wanted(u.name, u.new.file)), key=lambda u: (u.new.file, u.new.node.lineno))
    busy = {(u.old.file, u.new.file) for u in units if not u.same_code}  # they are loaded anyway, and that may already fail
    return units, [r for r in rests if not r.nothing or (r.old.file, r.new.file) in busy], [
        n for n in notes if any(wanted(x, n.file) for x in n.names or [""])]


def follow(root, now, fresh):
    """What left one file and turned up in another one: {(old version of the first, new version of the second): names}."""
    came, before, moved = {}, {new: old for old, new in now.items()}, {}
    for source in list(now.values()) + fresh:
        for n in source.made:
            if "." not in n and n != CODE and n not in source.imports and (source not in before or n not in before[source].made):
                came.setdefault(n, []).append(source)

    def same(n, old, new):
        kinds = [n in table for s in (old, new) for table in (s.functions, s.classes)]
        if kinds == [True, False, True, False]:
            return alike(old.functions[n], new.functions[n])
        if kinds == [False, True, False, True]:
            return alike(old.classes[n], new.classes[n])
        return not any(kinds) and old.own[n] == new.own[n]
    for old, new in now.items():
        for n in old.made:
            if "." in n or n == CODE or n in old.imports or n in new.made and n not in new.imports:
                continue
            for other in came.get(n, ()):
                if other is not new and same(n, old, other) and (
                        n not in new.imports or n in taken(new.tree, new.file, other.file, root)):
                    moved.setdefault((old, other), []).append(n)
                    break
    return moved


def who_misses_it(root, now, moved, fresh, units, users):
    """Notes about files and names that came or went, and about other files that still count on them."""
    notes, settled = [], {(u.old.source, u.old.qual) for u in units}
    arrived = {new: {n for (_, to), names in moved.items() if to is new for n in names} for new in list(now.values()) + fresh}
    added = {new: [q for q in new.made if (q not in new.imports or q in new.exports) and not q.endswith((CODE, "__doc__")) and q != "*"
                   and q not in old.homes and q.partition(".")[0] not in arrived[new]] for old, new in now.items()}
    added.update({new: [q for q in new.made if q not in new.imports and not q.endswith((CODE, "__doc__")) and q != "*"
                        and q.partition(".")[0] not in arrived[new] and ("." not in q or q in new.functions)] for new in fresh})
    renamed = {old.file: new.file for old, new in now.items()}

    for u in units:
        if u.new.qual in added.get(u.new.source, ()):
            added[u.new.source].remove(u.new.qual)

    def note(kind, source, text, names):
        notes.append(Note(kind, source.file, "%s: " % source.file + text, tuple(names)))

    def are(names, one, more):
        return "%s %s" % (listed(names), more if len(names) > 1 else one)

    for old, new in now.items():
        here = {n for n in new.made if "." not in n} if new.file == old.file else set()
        used, left = users.get(old.file, {}), {n for (o, _), names in moved.items() if o is old for n in names}
        missing = [n for n in old.made if "." not in n and n != CODE and n not in here] if not {"*", "__getattr__"} & here else []
        for name in sorted(n for n in missing if n in used):
            note(Note.BROKEN, old, "%s was removed, and %s still uses it" % (name, used[name]), [name])
        named, deleted = any(n in used for n in missing), new.file == old.file and not os.path.isfile(os.path.join(root, old.file))
        if "" in used and deleted and not named:
            notes.append(Note(Note.BROKEN, old.file, "%s was removed, and %s still uses it" % (old.file, used[""])))
        gone = lost(old, new)
        gone = [n for n in gone + [q for q in old.functions if q not in new.homes and (old, q) not in settled and q.rpartition(".")[0] not in gone]
                if n not in used and n.partition(".")[0] not in left]
        gone += [q for (o, to), names in moved.items() if o is old for q in old.functions if "." in q and q.partition(".")[0] in names
                 and q not in to.homes]
        elsewhere = mentioned(root, new.file, [n for n in gone if "." in n and not public(n)])
        for name, other in elsewhere.items():
            note(Note.NEWS, old, "%s was removed, and %s uses that name" % (name, other), [name])
        for q in [q for q in gone if q in old.functions and public(q)]:
            twin = next(((s, n) for s, names in added.items() for n in names if n in s.functions
                         and fingerprint(s.functions[n]) == fingerprint(old.functions[q])), None)
            if twin:
                note(Note.NEWS, old, "%s was renamed to %s" % (q, twin[1]), [q, twin[1]])
                gone.remove(q), added[twin[0]].remove(twin[1])
        inside = {n for u in units if u.new.source is new and not u.same_code for n in names_in(u.new.node)}
        broken = sorted(new.undefined - old.undefined - inside) if not deleted and new.file == old.file else []
        if broken:
            note(Note.BROKEN, new, "%s not there any more, and something in this file that was not tested still uses %s" % (
                are(broken, "is", "are"), "it" if len(broken) == 1 else "them"), broken)
        # Who used a private name and does no longer has changed too, and that was looked at.
        asked = [_outside(s.tree) for s in (old, new)]
        unused = [n for n in gone if not public(n) and n not in elsewhere and n not in broken and (
            n not in asked[0] if "." not in n else not looks_up(old.tree, n.rpartition(".")[2]) or looks_up(new.tree, n.rpartition(".")[2]))]
        gone = [n for n in gone if public(n) and n not in broken]
        if deleted and (gone or not named and "" not in used):
            notes.append(Note(Note.NEWS, old.file, "%s was removed%s" % (old.file, ": " + listed(gone) if gone else ""), tuple(gone)))
        elif gone:
            note(Note.NEWS, old, are(gone, "was removed", "were removed"), gone)
        if unused and not deleted:  # dead code, or something that is found in another way
            secret = old.finds_by_name() or any(old.takes_over(n.rpartition(".")[0]) for n in unused if "." in n)
            quiet = not any("." in n and looks_up(old.tree, n.rpartition(".")[2]) for n in unused)
            note(Note.NEWS if secret else Note.ASIDE, old, are(unused, "was removed", "were removed") + ". Nothing here used %s by name" % (
                "it" if len(unused) == 1 else "them") * quiet, unused)
        if new.file != old.file:
            notes.append(Note(Note.NEWS, old.file, "%s is now %s" % (old.file, new.file)))
        if not deleted:
            before, after = ([renamed.get(f, f) for f in awake(s)] for s in (old, new))
            for here, there, word, one, other in ((old, new, "no longer imports", before, after), (new, old, "now imports", after, before)):
                busy = [f for f in one if f not in other and f != new.file]
                if busy:
                    note(Note.NEWS, new, "%s %s, and importing %s does something" % (word, listed(busy), "it" if len(busy) == 1 else "them"), ())
                still = {renamed.get(f, f) for f in imported(there)}
                idle = [f for f, names in imported(here).items() if renamed.get(f, f) not in still.union(busy, [new.file])
                        and not any(looks_up(here.tree, n) for n in names - here.exports)]
                if idle:
                    note(Note.ASIDE, new, "%s %s, which nothing in it %s" % (word, listed(idle), "used" if here is old else "uses"), ())
            swapped = reordered(before, after)
            if swapped:
                note(Note.NEWS, new, "imports %s and %s in another order now, and importing them does something" % swapped, ())
            shown = [q for q in new.docs if old.docs.get(q, new.docs[q]) != new.docs[q] and not new.reads_docs and new.is_shown(q)]
            if shown:
                note(Note.ASIDE, new, "the docstring of %s changed, and what stands above it may read it" % listed(shown), shown)
        fresh_star = new.star() - old.star()
        shadows = sorted(n for n in fresh_star if hasattr(builtins, n)) if "*" in used else []
        if shadows:
            note(Note.NEWS, new, "%s comes with * now, and %s gets it in place of Python's own" % (listed(shadows), used["*"]), shadows)
        shown = sorted(n for n in fresh_star if n in old.made and "__all__" in new.made)
        if shown:
            note(Note.ASIDE, new, "%s in __all__ now" % are(shown, "is", "are"), shown)
    for (old, new), names in moved.items():
        names = [n for n in names if n not in now[old].made and n not in users.get(old.file, ())]
        if names:
            note(Note.NEWS, old, are(names, "is", "are") + " now in " + new.file, names)
    for new, names in added.items():
        if new in fresh and (names or CODE in new.made or not arrived[new]):
            shadow = " and may take the place of Python's own module" if standard(at(root, new).module) else ""
            notes.append(Note(Note.NEWS if new.made or shadow else Note.ASIDE, new.file, "%s is new%s%s" % (
                new.file, shadow, ": " + listed(names) if names else ""), tuple(names)))
        elif new not in fresh:
            made = [n for n in names if n.rpartition(".")[0] not in names and (
                n in new.definitions or n in new.classes or not new.counts_fields(n.rpartition(".")[0]))]
            for n in [n for n in made if n.endswith("__") and ("." in n or n in new.definitions)]:
                note(Note.NEWS, new, "%s is new, and Python itself %s it" % (n, "calls" if n in new.definitions else "uses"), [n])
            handed_out = {n for names_, _, lines in new.calls for n in names_ if new.origins(lines) - {"project", "python"}}
            made = [n for n in made if (public(n) or n in handed_out and n not in new.functions) and not (n.endswith("__") and ("." in n or n in new.definitions))]
            if made:
                note(Note.ASIDE, new, are(made, "is new", "are new"), made)
    return notes


def standard(module):
    """Does this module come with Python?"""
    name, known = module.partition(".")[0], getattr(sys, "stdlib_module_names", None)
    if known is not None:
        return name in known
    home = sysconfig.get_paths()["stdlib"]
    ends = [".py", os.sep + "__init__.py"] + importlib.machinery.EXTENSION_SUFFIXES
    return name in sys.builtin_module_names or any(
        os.path.isfile(os.path.join(home, folder, name + end)) for folder in ("", "lib-dynload") for end in ends)


def at(root, source):
    """The place of a whole file."""
    root = root or source.root
    import_root, module = locate(root, source.file)
    return Place(source.file, module, import_root, "", source.tree, source)


def lost(old, new):
    """Constants, classes and fields that others may use and that are no longer there."""
    return [n for n in old.made if n not in new.homes and n not in old.functions and not n.endswith(CODE) and n != "*"
            and (n not in old.imports or n in old.exports) and ("." not in n or n.rpartition(".")[0] in new.classes)]


def alike(a, b):
    """Is it the same function or class in another file, or did only the name appear again? A main() that goes and another
    main() that comes have nothing to do with each other."""
    def words(n):
        return re.findall(r"\w+", ast.unparse(ast.arguments([], n.args.args, None, [], [], None, [])) + " ".join(map(ast.unparse, n.body))
                          if isinstance(n, FUNCTION) else ast.unparse(n))
    match = difflib.SequenceMatcher(None, words(a), words(b), autojunk=False)
    return dump(a) == dump(b) or (match.ratio() if isinstance(a, FUNCTION) else match.quick_ratio()) > 0.4


def public(name):
    last = name.rsplit(".", 1)[-1]
    return not last.startswith("_") or last.startswith("__") and last.endswith("__")


class Differences:
    """Which names do not stand for the same any more in the other version of a file."""

    def __init__(self, old, new, deep=False):
        self.old, self.new, self.deep, self.known = old, new, deep, {}
        # In a class: another line made it, or the class now has it from somewhere else.
        self.fields = {n for n in set(old.homes) | set(new.homes) if "." in n and (
            old.homes.get(n) != new.homes.get(n) or old.made[old.homes[n]] != new.made[new.homes[n]]
            or deep and old.stands_for(old.homes[n], True) != new.stands_for(new.homes[n], True))}

    def name(self, n):
        if n not in self.known:
            self.known[n] = self.old.stands_for(n, self.deep) != self.new.stands_for(n, self.deep)
        return self.known[n]

    def needs(self, qual, a, b):
        """What this function uses, directly, and what is not the same any more."""
        cls, names, fields = qual.rpartition(".")[0], names_in(a) | names_in(b), fields_in(a) | fields_in(b)

        def reaches(label):
            """A field that both versions have may turn up on any object. One that came or went only matters to a class that has it."""
            owner, _, last = label.rpartition(".")
            return last in fields and (label in self.old.homes and label in self.new.homes or any(
                owner in s.ancestors(c) for s in (self.old, self.new) for c in names | {cls}))
        return [n for n in sorted(names) if self.name(n)] + sorted(filter(reaches, self.fields))


def compare_files(old_root, new_root, old, new, everything):
    """The units of one file: every function that both versions have, if it changed or something that it uses."""
    units, differences = {}, Differences(old, new)

    def unit(q, reason="changed", a=None, b=None, **more):
        units[q] = Unit(place(old_root, old, q, a), place(new_root, new, q, b), reason, **more)
        return units[q]

    def last(name):
        return name.rsplit(".", 1)[-1]

    for q in dict.fromkeys(list(new.homes) + list(old.homes)):
        a, b, cls = old.homes.get(q), new.homes.get(q), q.rpartition(".")[0]
        one, two = old.functions.get(a), new.functions.get(b)
        if one and two:
            needs = differences.needs(q, one, two)
            if a == b != q:  # it comes from a base class, where it is compared. Here only what this class has of its own counts
                needs = [n for n in needs if n.rpartition(".")[0] == cls and (old.homes.get(n) != new.homes.get(n) or old.homes[n] == n)]
                own = [f for f in sorted(fields_in(one) | fields_in(two)) if old.homes.get(cls + "." + f) == cls + "." + f]
                if needs:
                    unit(q, "uses " + last(needs[0]))
                elif own and fingerprint(one) != fingerprint(two):  # "4 legs" instead of self.legs, and a bird has two
                    unit(q, "%s has its own %s" % (last(cls), own[0]))
                continue
            if old.made[a] != new.made[b] and "property" not in map(_last_name, one.decorator_list):
                needs.append(q)  # something else in the file adds to it: a registered variant, an assignment
            early, early_now = old.early.get(a, {}), new.early.get(b, {})
            before = {n for n in {**early, **early_now} if early.get(n) != early_now.get(n)}
            above = changed_above(old, new, q, one, two)
            lines = bool(above) or old.class_lines(q) != new.class_lines(q)
            changed = everything or dump(one) != dump(two)
            if changed or lines or needs or before or a != b:
                reason = "now inherited" if b != q else "inherited before" if a != q else "changed" if changed else \
                    "decorator or class line" if lines else "uses " + last((needs or sorted(before))[0])
                plain = not (changed or lines or before or a != b) and all(n in old.made and n in new.made and not any(
                    n in table for x in (old, new) for table in (x.functions, x.classes)) for n in needs)
                u = unit(q, reason, above=above, needs=tuple(needs) if plain else (), uses=tuple(map(last, needs)))
                u.same_code = not (everything or lines or needs or before) and fingerprint(one) == fingerprint(two)
        elif one and a == q and (b or q in new.made or "*" in new.made and "." not in q or public(q) and cls in new.classes and (
                new.takes_over(cls) or last(q) in dir(object))):
            unit(q, ELSEWHERE, b=one)
        elif two and b == q and (a or q in old.made or "*" in old.made and "." not in q or cls in old.classes and old.takes_over(cls)):
            unit(q, NEW_HERE, a=two)
    # A changed decorator shows in what it decorates.
    touched = {q for q, u in units.items() if not u.same_code}
    for q in set(new.functions) & set(old.functions) - touched:
        name = next((n for n in sorted(new._behind(new.functions[q].decorator_list + new.top(q)[0], follow=True)) if n in touched), None)
        if name:
            unit(q, "uses " + name, uses=(last(name),))
    # A changed private helper is judged through the functions that call it.
    front = {q for q in units if not units[q].same_code and last(q).startswith("_")}
    for _ in range(4):
        names, front = {last(q) for q in front}, set()
        for q in new.functions:
            hit = uses(new.functions[q], names - {last(q)}) if q in old.functions and (q not in units or units[q].same_code) else None
            if hit:
                unit(q, "calls " + hit, uses=(hit,))
                if last(q).startswith("_"):
                    front.add(q)
    return list(units.values())


def changed_above(old, new, qual, a=None, b=None):
    """In words, what changed above a function that a call may not show, or above a class. Empty: nothing."""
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


def left_over(old, new, units, everything=False, within=None):
    """What differs between two versions of a file and is not tested by any of these units. Or, between two files, only
    within these names."""
    rest = Rest(at(None, old), at(None, new))
    seen, said, names, differences = {id(n) for u in units for n in (u.old.node, u.new.node)}, rest.said, rest.names, Differences(old, new, bool(within))

    def looked_at(*tables):
        return dict.fromkeys(n for t in tables for n in t if within is None or n.partition(".")[0] in within)

    def unseen(ours, source, theirs, other):
        known = set() if everything else set(map(other.identity, theirs))
        return [n for n in ours if id(n) not in seen and source.identity(n) not in known]
    for name in looked_at(old.definitions, new.definitions):
        before, after = old.definitions.get(name, []), new.definitions.get(name, [])
        if before and after or name.rpartition(".")[2] == "_":
            open_ = unseen(after, new, before, old) or unseen(before, old, after, new)
            hidden = [n for n in after if id(n) not in seen and new.functions.get(name) is not n and differences.needs(name, n, n)]
            if open_:
                said.append("%s (line %d)" % (name, open_[0].lineno))
            elif hidden:
                said.append("what %s (line %d) uses" % (name, hidden[0].lineno))
    named = {s.partition(" (line")[0] for s in said}
    for n in looked_at(old.given, new.given):
        before, after = old.given.get(n, []), new.given.get(n, [])
        swapped, line = reordered(before, after), new.imports.get(n)
        if set(before) != set(after):
            said.append("what is registered with " + n)
        elif swapped and (not line or n in new.objects or new.leads(line)[0]):
            said.append("the order in which %s gets %s and %s" % (n, *swapped))
        elif swapped:
            rest.asides.append("%s gets %s and %s in another order now" % (n, *swapped))
        if (set(before) != set(after) or swapped) and old.own.get(n) == new.own.get(n):
            named.add(n)
    for n in looked_at(old.made, new.made):
        both, own = n in old.made and n in new.made, old.own.get(n) != new.own.get(n)
        if both and old.hints.get(n) != new.hints.get(n):
            said.append("the type hint of " + n)
        if n.endswith(CODE) or n == "*":
            if old.made.get(n) != new.made.get(n):
                said.append("what comes with *" if n == "*" else n if n == CODE else "code in the class " + n[:-len(CODE) - 1])
        elif n in old.functions or n in new.functions:
            if own and n in old.functions and n in new.functions and not all(  # f = functools.lru_cache(f) shows when f is called
                    m == n or PLAIN.match(x.imports.get(m, "")) for x in (old, new) for m in x.direct.get(n, ())):
                said.append("what is assigned to " + n)
        elif n == "__all__":
            unknown = [x for x in new.offered - old.offered if x not in new.made] if not {"*", "__getattr__"} & set(new.made) else []
            if both and old.made[n] != new.made[n] and None in (old.constants.get(n), new.constants.get(n)):
                names[n] = True  # it is worked out: ask for it
            elif own and unknown:
                said.append("__all__ (it names %s, which is not there)" % unknown[0])
            elif own and ((old.star() - new.star()) & set(new.made) or "*" in new.made and old.offered ^ new.offered):
                said.append(n)
        elif both and n not in named and (everything or old.stands_for(n, bool(within)) != new.stands_for(n, bool(within))):
            if n in old.classes and n in new.classes:
                fields, above = [x.parts.get(n, []) for x in (old, new)], changed_above(old, new, n + ".") if own else ""
                if above and not any(u.above and u.name.startswith(n + ".") for u in units):
                    said.append("%s (%s)" % (n, above))
                elif [f for f in fields[1] if f not in fields[0]] or [f for f in fields[0] if f not in fields[1] and not public(f)]:
                    said.append("the fields of " + n)
                elif [f for f in fields[0] if f in fields[1]] != fields[1]:
                    said.append("the order of the fields of " + n)
            else:
                names[n] = n in new.exports if n in new.imports else public(n)
    for n in names:  # a tested function shows what became of a private name, but not who listens to a logger of that name
        names[n] = names[n] or "getLogger" in new.own[n] or not any(covers(u, n, new) for u in units if not u.same_code)
    if within is None:
        rest.parts = changed_parts(old.tree, new.tree)
        rest.calls, rest.order = set_off(old, new)
        if old.hints_are_text != new.hints_are_text and any(getattr(n, "annotation", None) or getattr(n, "returns", None) for n in ast.walk(new.tree)):
            if old.hints_matter or new.hints_matter:
                said.append("what a type hint is at run time (%s from __future__ import annotations)" % ("with" if new.hints_are_text else "without"))
            else:
                rest.asides.append("the type hints are %s at run time now" % ("text" if new.hints_are_text else "no longer text"))
    rest.said = list(dict.fromkeys(said))
    return rest


def reordered(before, after):
    """The first two that changed places, among those that both lists have."""
    common = [[x for x in one if x in other] for one, other in ((before, after), (after, before))]
    return next((pair for pair in zip(*common) if pair[0] != pair[1]), None)


def set_off(old, new):
    """What runs while the file is loaded and leads out of it, where nobody can see what it does: {name: where to} for every
    call that is not the same any more, and [(two names, where to)] for calls that are and changed places."""
    before, after = ([(names, text) for names, text, _ in s.calls] for s in (old, new))
    if before == after:
        return {}, []
    changed, rows, common = {}, [{}, {}], collections.Counter(before) & collections.Counter(after)
    for s, one, other, row in ((old, before, after, rows[0]), (new, after, before, rows[1])):
        odd = collections.Counter(one) - collections.Counter(other)
        for names, text, lines in s.calls:
            if odd[names, text]:
                for n in names:
                    changed.setdefault(n, set()).update(s.origins(lines))
            elif common[names, text]:
                where = s.origins(lines)
                for place in where - {"project", "python"}:
                    row.setdefault(place, []).append(names[0])
                if where & {"project", "python"}:
                    row.setdefault("", []).append(names[0])
    swaps = {place: reordered(rows[0][place], rows[1].get(place, [])) for place in rows[0]}
    return changed, [(pair, {place} if place else {"project"}) for place, pair in swaps.items() if pair]


def covers(unit, name, source):
    """Does this function use a name, or something that was made from it? A field counts for the methods of its own class."""
    owner, _, last = name.rpartition(".")
    if owner:
        return unit.name.rpartition(".")[0] == owner and bool(uses(unit.new.node, {last}))
    return bool(uses(unit.new.node, {name} | {n.rpartition(".")[2] for n, behind in source.read.items() if name in behind}))


def settle(rest):
    """Notes on what is still open in a file, once both versions have said what the names stand for."""
    file, old, new, notes = rest.new.file, rest.old.source, rest.new.source, []
    differ, open_, derived = {Note.DIFFERS: [], Note.OPEN: []}, [], []
    for name, must in rest.names.items():
        a, b = (side.get(name) for side in rest.values)
        if a and b and a["d"] == b["d"] and old.own[name] != new.own[name] and (old.from_outside(name) or new.from_outside(name)):
            rest.said.append(name + ", which comes from the environment,")
        if not must or a and b and a["d"] == b["d"]:
            continue
        if a and b and a["v"] != b["v"]:
            sure = a["l"] and b["l"] and a["l"] != b["l"] and public(name) and not name.rpartition(".")[2].startswith("__")
            differ[Note.DIFFERS if sure else Note.OPEN].append((name, "%s was %s and is %s" % ((name,) + near(a["v"], b["v"], 90))))
        else:
            (open_ if old.own[name] != new.own[name] else derived).append(name)
    named = {n for pairs in differ.values() for n, _ in pairs} | set(open_)
    open_ += [n for n in derived if not (old.read[n] | new.read[n]) & named]  # its own line is the same: name what it was made from
    unseen = rest.left[0] is None or rest.left[0] != rest.left[1]
    for name, where in rest.calls.items():
        gave = [side[name] for side in rest.values if side.get(name)]
        packages, defined = where - {"project", "python"}, any(name in t for x in (old, new) for t in (x.definitions, x.classes))
        # What a package does with a call, nobody knows. `_ = atexit.register(f)` gives f, and `_ = go("a")` gives None whatever it did.
        if where & {"project", "python"} and unseen or packages and (name.endswith(CODE) or not defined and name in old.made and name in new.made) \
                or "python" in where and not defined and any(v["v"] == "None" or v["name"] for v in gave):
            open_.append(name if not name.endswith("." + CODE) else "code in the class " + name[:-len(CODE) - 1])
    for pair, where in rest.order:
        if where != {"project"}:
            rest.asides.append("%s and %s are in another order now, and %s gets them that way" % (*pair, *where))
        elif unseen:
            rest.said.append("the order of %s and %s" % pair)
    open_ = [n for n in dict.fromkeys(open_) if n not in rest.said and n not in {n for pairs in differ.values() for n, _ in pairs}]
    for kind, pairs in differ.items():
        if pairs:
            notes.append(Note(kind, file, "%s: %s" % (file, listed([text for _, text in pairs])), tuple(n for n, _ in pairs)))
    open_ = rest.said + open_
    if open_:
        notes.append(Note(Note.BROKEN if rest.broken else Note.OPEN, file, "%s: %s changed and %s not tested%s" % (
            file, listed(open_), "were" if len(open_) > 1 or open_[0].startswith(("the fields", "lines ")) else "was",
            ", because " + rest.error if rest.error else ""), tuple(open_)))
    elif rest.broken or rest.error and rest.names:
        notes.append(Note(Note.BROKEN if rest.broken else Note.OPEN, file, "%s: %s" % (file, rest.error)))
    notes += [Note(Note.BROKEN, file, "%s: an import fails now: %s" % (file, text)) for text in rest.not_there]
    return notes + [Note(Note.ASIDE, file, "%s: %s" % (file, text)) for text in rest.asides]


def near(a, b, width=260):
    """Two long texts, cut down to the place where they start to differ."""
    if max(len(a), len(b)) <= width:
        return a, b
    same = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    start = max(0, same - width // 3)
    head = a.split(" ", 1)[0] + " ... " if start and a.startswith(("returns ", "raises ")) else "..." if start else ""
    return tuple(head + t[start:start + width] + ("..." if len(t) > start + width else "") for t in (a, b))


def used_elsewhere(root, unit, callers):
    """Is a private helper used by anything but these functions of its file? By a setter, by the code at the top of the
    file, or by another file."""
    name = unit.name.rsplit(".", 1)[-1]

    def count(node):
        return sum(getattr(n, "id", getattr(n, "attr", None)) == name for n in ast.walk(node))
    return count(unit.new.source.tree) > sum(count(p.node) for p in [unit.new] + [c.new for c in callers]) \
        or bool(mentioned(root, unit.new.file, [unit.name]))


def takers(root, files):
    """{file: {name: another file}} for what other files, no tests, import from these ones. The name "" is the file itself."""
    found = {}
    stems = {(os.path.basename(f)[:-3] if not f.endswith("__init__.py") else os.path.basename(os.path.dirname(f))).encode() for f in files}
    for path, text in python_files(root) if files else ():
        if TESTS.search("/" + path) or not any(stem in text for stem in stems):
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            continue
        for file in files:
            for name in taken(tree, path, file, root) if path != file else ():
                found.setdefault(file, {}).setdefault(name, path)
    return found


def leads_to(root, path, module, level, file=None):
    """The file of the project that an import in the file at this path means, or None. ``file`` counts as if it was there."""
    here = os.path.dirname(path)
    for _ in range(level - 1):
        here = os.path.dirname(here)
    if not level and (not module or standard(module)):
        return None
    places = [os.path.normpath(os.path.join(p, module.replace(".", os.sep) + end)) for p in ([here] if level else ["", "src", here])
              for end in (".py", "/__init__.py")]
    return next((p for p in places if p == file or os.path.isfile(os.path.join(root, p))), None)


def taken(tree, path, file, root):
    """The names that the file at this path takes from the other one, with "from m import x" or as "m.x"."""
    def leads_there(module, level):
        found = leads_to(root, path, module, level, file)
        return found == file or not found and not level and not standard(module) and (
            module == locate(root, file)[1] or "." in module and ("/" + file).endswith("/" + module.replace(".", "/") + ".py"))
    names, modules = set(), set()
    optional = {id(n) for t in ast.walk(tree) if isinstance(t, ast.Try) and t.handlers for n in t.body}
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and id(n) not in optional:
            for a in n.names:
                if leads_there(n.module or "", n.level):
                    names.update({a.name, ""})
                elif leads_there(".".join(filter(None, [n.module, a.name])), n.level):
                    modules.add(a.asname or a.name)
        elif isinstance(n, ast.Import) and id(n) not in optional:
            modules.update(a.asname or a.name for a in n.names if leads_there(a.name, 0))
    return names | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute) and ast.unparse(n.value) in modules} | ({""} if modules else set())


def awake(source, seen=None):
    """The files that do something when this one is imported, in the order in which they do. It does not count itself."""
    out, seen = [], {source.file} if seen is None else seen
    for file in imported(source):
        other = known_file(source.root, file) if file.endswith(".py") and file not in seen else None
        seen.add(file)
        if isinstance(other, Source):
            out += awake(other, seen) + [file] * other.acts
    return out


@functools.lru_cache(None)
def imported(source):
    """{what a file imports as soon as it is loaded: the names it gives that}. A file of the project, or a package from
    elsewhere. Python's own modules are left out: importing one sets up nothing."""
    root, found = source.root, {}
    for node in _at_the_top(source.tree.body) if root else ():
        for a in node.names if isinstance(node, (ast.Import, ast.ImportFrom)) else ():
            level, inside = getattr(node, "level", 0), isinstance(node, ast.ImportFrom)
            module = (node.module or "") if inside else a.name
            file = inside and leads_to(root, source.file, ".".join(filter(None, [module, a.name])), level) \
                or leads_to(root, source.file, module, level)
            if file or not level and not standard(module):
                found.setdefault(file or module.partition(".")[0], set()).add(a.asname or a.name.partition(".")[0])
    return found


def looks_up(tree, name):
    """Is this name (or this method, this field) read anywhere?"""
    return any(name in (getattr(n, "id", None), getattr(n, "attr", None)) and isinstance(n.ctx, ast.Load)
               for n in ast.walk(tree) if isinstance(n, (ast.Name, ast.Attribute)))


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
    """Everything outside of itself that this function might change: the names of the file that it and the functions it
    calls mention, and what they set in modules from elsewhere, such as `decimal.setting`."""
    source, code, out = place.source, [place.node], set()
    for n in source.reached(place.home):
        if n in source.functions:
            code.append(source.functions[n])
        elif not n.endswith(CODE) and n != "*":
            out.add(n)
    for n in (n for fn in code for n in ast.walk(fn)):
        if isinstance(n, ast.Global):
            out.update(n.names)
        elif isinstance(n, ast.Attribute) and not isinstance(n.ctx, ast.Load) and _root(n) in source.made:
            if all(isinstance(x, (ast.Attribute, ast.Name, ast.expr_context)) for x in ast.walk(n)):
                out.add(ast.unparse(n))  # also f.calls = 1
        elif isinstance(n, ast.Name) and n.id in ("globals", "exec", "eval"):
            out.update(n for n in source.made if "." not in n and n not in source.functions and n not in (CODE, "*"))
    fields = fields_in(place.node) if isinstance(place.node, FUNCTION) else ()
    return out | {source.homes[n] for c in source.ancestors(place.qual.rpartition(".")[0]) for n in (c + "." + f for f in fields)
                  if n in source.homes and source.homes[n] not in source.functions}


def header(node):
    """A statement without the blocks below it, as text."""
    if not any(isinstance(getattr(node, word, None), list) for word in ("body", "handlers", "cases")):
        return dump(node)
    return type(node).__name__ + getattr(node, "name", "") + " ".join(dump(x) for x in ast.iter_child_nodes(node) if not isinstance(
        x, (ast.stmt, ast.excepthandler) + ((ast.match_case,) if hasattr(ast, "match_case") else ())))


def pieces(fn):
    """[(kind, line, column, text)] for every part of a function, or of the code at the top of a file, that may or may not run:
    its statements, "s", conditions, "c", the two sides of "a if b else c", "e", and handlers and cases, "h"."""
    out = []

    def conditions(node):
        if isinstance(node, ast.BoolOp):
            for v in node.values:
                conditions(v)
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            conditions(node.operand)
        else:
            out.append(("c", node.lineno, node.col_offset, dump(node)))
    for n in _loading(fn.body) if isinstance(fn, ast.Module) else (n for line in fn.body for n in ast.walk(line)):
        if isinstance(n, ast.stmt) and not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)):
            out.append(("s", n.lineno, n.col_offset, header(n)))
        for test in [n.test] if isinstance(n, (ast.If, ast.While, ast.IfExp, ast.Assert)) else getattr(n, "ifs", []) or filter(None, [getattr(n, "guard", None)]):
            conditions(test)
        if isinstance(n, ast.IfExp):
            out += [("e", x.lineno, x.col_offset, dump(x)) for x in (n.body, n.orelse)]
        elif isinstance(n, ast.excepthandler):
            out.append(("h", n.lineno, n.col_offset, dump(n.type) if n.type else ""))
        elif hasattr(n, "pattern") and hasattr(n, "guard"):
            out.append(("h", n.pattern.lineno, n.pattern.col_offset, dump(n.pattern)))
    return out


def changed_parts(old, new, names=()):
    """The (kind, line, column) of all that is written in only one of the two versions, or that mentions one of these names.
    Another name for a local variable is no change."""
    def ready(node, other):
        if isinstance(node, ast.Module):
            return pieces(node)
        node, mine, theirs = copy.deepcopy(node), *(_own_names(x) if isinstance(x, FUNCTION) else set() for x in (node, other))
        only, order = mine - theirs, {}
        for n in ast.walk(node) if not uses(node, OWN_NAMES) else ():
            if isinstance(n, ast.Name) and n.id in only:
                n.id = order.setdefault(n.id, str(len(order)))
        return pieces(node)
    (one, two), words = (ready(old, new), ready(new, old)), re.compile(r"(?:id|attr)='(?:%s)'" % "|".join(map(re.escape, names))) if names else None

    def odd(mine, theirs):
        there, out = collections.Counter(p[::3] for p in theirs), []
        for p in mine:
            there[p[::3]] -= 1
            if there[p[::3]] < 0 or words and words.search(p[3]):
                out.append(p[:3])
        return out
    return odd(one, two), odd(two, one)


def knows_nan(node):
    """Does this code care about "not a number" and infinity? Usually nobody passes them."""
    return bool(uses(node, {"nan", "inf", "isnan", "isinf", "isfinite"})) or any(
        isinstance(n, ast.Compare) and dump(n.left) == dump(n.comparators[0]) or isinstance(n, ast.Constant) and n.value in ("nan", "inf", "-inf")
        for n in ast.walk(node))


def asleep(parts, marks, ran, version=""):
    """What changed in the code at the top of a file and did not run when it was loaded here, in words: another system,
    another version of Python, a package that is there."""
    lines, said = [], []
    for kind, line, column in parts:
        i = marks.get("%s:%d:%d" % (kind, line, column))
        ways = [i * 2 + n in ran for n in (0, 1)] if i is not None else [True, True]
        if kind == "c" and ways[0] != ways[1]:
            said.append("the condition in line %d%s, which was %s here," % (line, version, "true" if ways[1] else "false"))
        elif not any(ways):
            lines.append(line)
    lines = sorted(set(lines))
    return ["line%s %s%s, which do%s not run here," % ("s" * (len(lines) > 1), listed(list(map(str, lines))), version, "es" * (len(lines) == 1))
            ] * bool(lines) + said


def code_behind(place):
    """The function, the functions of its file that it leads to, and the lines that make the names it uses."""
    source, names = place.source, place.source.reached(place.home)
    return [place.node] + [source.functions[n] for n in sorted(names) if n in source.functions and n != place.home] + [
        line for line in _at_the_top(source.tree.body) if _bound(line) & names] + [
        line for cls, node in source.classes.items() for line in node.body if {"%s.%s" % (cls, n) for n in _bound(line)} & names]


LOCKS = re.compile(r"(^|_)[rR]?(lock|LOCK)$|(^|[a-z])R?Lock$|(?i:mutex|semaphore|condition|(^|_)sem)$")
MAKES_LOCKS = re.compile(r"\b(R?Lock|(Bounded)?Semaphore|Condition)\b")
BIG = {"BaseException", "KeyboardInterrupt", "SystemExit", "GeneratorExit", "CancelledError"}


def unseen(old, new):
    """What only one of the two versions does, although calls one after the other cannot show it, in words. A helper that was
    written into the function that called it, or taken out of it, is no change."""
    def look(place, other):
        source, found = place.source, collections.Counter()
        for fn in [place.node] + [source.functions[n] for n in source.reached(place.home) if n in source.functions and n not in other.source.functions]:
            marks = set(map(_last_name, getattr(fn, "decorator_list", ())))
            for n in ast.walk(fn):
                if isinstance(n, (ast.With, ast.AsyncWith, ast.Try)) and not marks & {"contextmanager", "asynccontextmanager"} and uses_yield(n.body):
                    around = " ".join(map(dump, n.items if hasattr(n, "items") else n.finalbody + [h.type for h in n.handlers if h.type]))
                    found["what happens when the reader stops early is another thing now", around] += 1
                holders = [i.context_expr for i in getattr(n, "items", ())] + ([n.func.value] if isinstance(n, ast.Call) and _last_name(n) == "acquire" else [])
                for x in holders:
                    if LOCKS.search(_last_name(x)) or MAKES_LOCKS.search(source.own.get(_last_name(x), "")):
                        found["what a lock is for only shows when several threads or tasks call it at once", ast.unparse(x)] += 1
                if isinstance(n, ast.Call) and _last_name(n) in ("compare_digest", "fsync"):
                    found["what %s is for does not show in a call" % _last_name(n), ""] += 1
                if isinstance(n, ast.keyword) and n.arg == "timeout":
                    value = source.constants.get(n.value.id) if isinstance(n.value, ast.Name) else None
                    found["a timeout changed, and here nothing takes long", repr(value) if value is not None else dump(n.value)] += 1
                if isinstance(n, FUNCTION) and any(uses(d, OUTSIDE) for d in _heads(n)):
                    found["a default comes from the environment, and here that variable is not set", " ".join(map(dump, _heads(n)))] += 1
                if isinstance(n, ast.excepthandler):
                    caught = {getattr(x, "id", getattr(x, "attr", "")) for x in ast.walk(n.type)} & BIG if n.type else {"everything"}
                    if caught and not any(isinstance(x, ast.Raise) and not x.exc for x in ast.walk(n)):
                        found["it catches another set of interruptions now, such as KeyboardInterrupt, and here nothing interrupts it", ""] += 1
        return found
    def by_class(place):
        """How often it goes by the class it is called on, and how often by the name of its own class."""
        own, nodes = place.qual.rpartition(".")[0].rpartition(".")[2], list(ast.walk(place.node))
        return (sum(isinstance(n, ast.Name) and n.id == "cls" or isinstance(n, ast.Attribute) and n.attr == "__class__"
                    or isinstance(n, ast.Call) and getattr(n.func, "id", "") == "type" and len(n.args) == 1 and getattr(n.args[0], "id", "") == "self"
                    for n in nodes), sum(isinstance(n, ast.Name) and n.id == own for n in nodes))
    before, after = look(old, new), look(new, old)
    for words, _ in (before - after) + (after - before):
        return words
    (free, fixed), (free_now, fixed_now) = by_class(old), by_class(new)
    if (free - free_now) * (fixed - fixed_now) < 0:
        return "a subclass gets another class from it now, and no subclass was tried"
    for p in (old, new):
        alone = {s.value for s in ast.walk(p.node) if isinstance(s, ast.Expr)}
        if any(isinstance(n, ast.Yield) and n not in alone for line in p.node.body for n in _now(line)):
            return "it uses what is sent to it (x = yield), and here nothing is sent"
    return ""


def assigned(fn):
    """[(target, value)] for what a function assigns, also for a, b = 1, 2."""
    for s in ast.walk(fn):
        if isinstance(s, (ast.Assign, ast.AnnAssign)) and s.value is not None:
            for t in s.targets if isinstance(s, ast.Assign) else [s.target]:
                both = [x.elts if isinstance(x, (ast.Tuple, ast.List)) else [] for x in (t, s.value)]
                yield from zip(*both) if both[0] and len(both[0]) == len(both[1]) else [(t, s.value)]


def expected(code):
    """The built-in errors that this code is ready for, and ValueError if it catches others or cleans up after any."""
    found = set()
    for node in (n for part in code for n in ast.walk(part)):
        caught = [node.type] if isinstance(node, ast.excepthandler) else node.args if isinstance(node, ast.Call) and _last_name(node) == "suppress" else []
        names = {getattr(x, "id", getattr(x, "attr", "")) for c in caught if c for x in ast.walk(c)}
        kinds = [getattr(builtins, n, None) for n in names]
        found |= {k.__name__ for k in kinds if isinstance(k, type) and issubclass(k, Exception) and k not in (Exception, UnicodeDecodeError, UnicodeEncodeError)}
        if isinstance(node, ast.Try) and (node.finalbody or any(not h.type for h in node.handlers)) or names - found:
            found.add("ValueError")
    return sorted(found)


def uses_yield(body):
    """Does this code give a value to a reader, not counting the functions inside it?"""
    return any(isinstance(n, (ast.Yield, ast.YieldFrom)) for line in body for n in _now(line))


def binding(node):
    return next((name for name in map(_last_name, node.decorator_list) if name in ("staticmethod", "classmethod")), "")


def signature_note(unit):
    """What callers may no longer write. A call that is still allowed is tested, this one is only named."""
    a, b = unit.old.node.args, unit.new.node.args
    if unit.private or unit.new.home != unit.new.qual and unit.old.home != unit.old.qual:
        return None

    def names(*lists):
        return [x.arg for one in lists for x in one if x.arg not in ("self", "cls") and not x.arg.startswith("_")]
    said, was, now = [], binding(unit.old.node), binding(unit.new.node)
    if was and not now and not {"property", "cached_property"} & set(map(_last_name, unit.new.node.decorator_list)):
        said.append("is no @%s any more, so calls on an object or on the class break" % was)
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
    return Note(Note.NEWS, unit.new.file, "%s: %s %s" % (unit.new.file, unit.name, ", and ".join(said)), (unit.name,)) if said else None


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
