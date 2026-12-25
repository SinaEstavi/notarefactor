"""Guess what a parameter looks like from how the code uses it.

Most Python that needs checking has no type hints. The body still gives the answer away:
``row["price"] * row.get("qty", 1)`` inside ``for row in rows`` says that ``rows`` is a
list of dicts with a numeric ``price`` and an optional ``qty``. This module reads that
from the syntax tree, for both versions of a function, without running anything.
"""
import ast
import inspect
import re

STR = set(dir(str)) - set(dir(object))
BYTES = set(dir(bytes)) - set(dir(object))
LIST = set(dir(list)) - set(dir(object))
DICT = set(dir(dict)) - set(dir(object))
SET = set(dir(set)) - set(dir(object))
DATE = {"year", "month", "day", "strftime", "isoformat", "weekday", "isoweekday", "toordinal",
        "timetuple", "date", "hour", "minute", "second", "tzinfo", "astimezone", "timestamp"}
FILE = {"read", "readline", "readlines", "write", "seek", "close", "flush", "tell"}
PATH = {"exists", "read_text", "write_text", "parent", "name", "stem", "suffix", "is_dir",
        "is_file", "joinpath", "with_suffix", "resolve", "iterdir", "parts", "as_posix"}
MATCH = {"group", "groups", "groupdict", "start", "end", "span"}
SAME_STR = {"strip", "lstrip", "rstrip", "lower", "upper", "title", "replace", "casefold", "format",
            "capitalize", "swapcase", "expandtabs", "zfill", "ljust", "rjust", "center",
            "removeprefix", "removesuffix", "translate", "encode"}
NUM_FUNCS = {"abs", "round", "range", "chr", "divmod", "pow", "bin", "hex", "oct"}

BY_NAME = [
    (r"^(is|has|can|should|use|allow|enable|include|with|no)_|^(verbose|strict|force|reverse|debug"
     r"|recursive|dry_run|quiet|flag|ascending|inclusive|ensure_ascii)$", "bool"),
    (r"(^|_)(n|i|j|k|num|count|size|width|height|limit|index|idx|page|offset|year|month|day|hours?"
     r"|minutes?|seconds?|days|length|len|depth|level|max|min|step|start|stop|port|digits|places"
     r"|precision|ndigits|age|qty|quantity|position|pos|indent|number|int)$", "int"),
    (r"(^|_)(price|amount|total|rate|ratio|weight|score|x|y|z|lat|lon|lng|value|val|percent|pct"
     r"|fraction|alpha|beta|temperature|distance|speed|cost|tax|discount|balance|a|b)$", "num"),
    (r"(^|_)(items|rows|values|lst|list|xs|ys|users|records|words|lines|tokens|nums|numbers|args"
     r"|elements|entries|parts|names|keys|ids|seq|sequence|iterable|arr|array|points|orders|tags"
     r"|children|nodes|results|messages|files|paths|columns|fields|chunks|it)$", "list"),
    (r"(^|_)(dict|mapping|map|config|cfg|options|opts|params|payload|headers|settings|meta"
     r"|metadata|attrs|env|context|ctx|row|record|kwargs|query|body|obj)$", "dict"),
    (r"(^|_)(fn|func|function|callback|cb|predicate|pred|handler|key_func|f)$", "callable"),
    (r"(^|_)(date|when|since|until|dt|datetime|timestamp|created|updated|birthday|now)$", "date"),
    (r"(^|_)(s|text|name|title|path|url|email|line|word|key|slug|msg|message|content|html|string"
     r"|str|label|prefix|suffix|sep|separator|delimiter|char|c|filename|file|code|token|username"
     r"|password|description|raw|input|source|src|lang|language|currency|unit|format|fmt|pattern"
     r"|expr|expression|domain|host|address|phone|id|uid|type|kind|mode|status|country|city|data"
     r"|value)$", "str"),
]
BY_NAME = [(re.compile(p), kind) for p, kind in BY_NAME]


class Shape:
    """Votes for what a value may be, plus what is known about its parts."""

    __slots__ = ("votes", "elem", "keys", "attrs", "consts", "ret", "value", "size", "waits", "calls", "like")

    def __init__(self):
        self.votes, self.keys, self.attrs, self.consts = {}, {}, {}, []
        self.elem = self.ret = self.value = self.size = None
        self.like = None  # it goes back into the same parameter: the child of a node is a node
        self.waits = False  # it is a function, and its calls are awaited
        self.calls = set()  # the methods of it that are called: (name, how many arguments, the names of others)

    def vote(self, kind, weight=1.0):
        self.votes[kind] = self.votes.get(kind, 0) + weight
        return self

    def item(self):
        if self.elem is None:
            self.elem = Shape()
        return self.elem

    def val(self):
        if self.value is None:
            self.value = Shape()
        return self.value

    def key(self, name):
        return self.keys.setdefault(name, Shape())

    def attr(self, name):
        return self.attrs.setdefault(name, Shape())

    def const(self, value):
        if len(self.consts) < 60 and not any(type(c) is type(value) and c == value for c in self.consts):
            self.consts.append(value)

    def result(self):
        if self.ret is None:
            self.ret = Shape()
        return self.ret

    def absorb(self, other, depth=0):
        if other is None or other is self or depth > 4:
            return
        self.waits = self.waits or other.waits
        self.like = self.like or other.like
        self.calls |= other.calls
        for kind, weight in other.votes.items():
            self.vote(kind, weight)
        for c in other.consts:
            self.const(c)
        for name, shape in list(other.keys.items()):
            self.key(name).absorb(shape, depth + 1)
        for name, shape in list(other.attrs.items()):
            self.attr(name).absorb(shape, depth + 1)
        for field in ("elem", "ret", "value"):
            theirs = getattr(other, field)
            if theirs is not None and theirs is not getattr(self, field):
                if getattr(self, field) is None:
                    setattr(self, field, Shape())
                getattr(self, field).absorb(theirs, depth + 1)


def const_kind(value):
    return {bool: "bool", int: "int", float: "float", str: "str", bytes: "bytes",
            type(None): "none"}.get(type(value))


def literal(node):
    try:
        return True, ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return False, None


class Reader(ast.NodeVisitor):
    def __init__(self, functions, depth=0):
        self.functions, self.depth, self.env, self.constants = functions, depth, {}, {}
        self.fn, self.top = None, {}  # the function that is read, and the shapes of its parameters

    # -- what shape does this expression refer to, if any
    def shape(self, node):
        if isinstance(node, ast.Name):
            return self.env.get(node.id)
        if isinstance(node, (ast.Await, ast.Starred)):
            return self.shape(node.value)
        if isinstance(node, ast.NamedExpr):
            return self.shape(node.value)
        if isinstance(node, ast.BoolOp):
            return self.shape(node.values[0])
        if isinstance(node, ast.IfExp):
            return self.shape(node.body) or self.shape(node.orelse)
        if isinstance(node, ast.BinOp):
            return self.shape(node.left) or self.shape(node.right)
        if isinstance(node, ast.UnaryOp) and not isinstance(node.op, ast.Not):
            return self.shape(node.operand)
        if isinstance(node, ast.Attribute):
            base = self.shape(node.value)
            return None if base is None else base.attr(node.attr)
        if isinstance(node, ast.Subscript):
            base = self.shape(node.value)
            if base is None:
                return None
            if isinstance(node.slice, ast.Slice):
                return base
            ok, key = literal(node.slice)
            if ok and isinstance(key, str):
                return base.key(key)
            if ok and isinstance(key, int):
                return base.item()
            return base.val() if base.votes.get("dict") else base.item()
        if isinstance(node, ast.Call):
            return self.call_shape(node)
        return None

    def call_shape(self, node):
        func = node.func
        if isinstance(func, ast.Attribute):
            base = self.shape(func.value)
            if base is None:
                return None
            if func.attr in base.attrs and base.attrs[func.attr].waits:
                return base.attrs[func.attr].result()
            if func.attr in SAME_STR:
                return base
            if func.attr in ("get", "pop", "setdefault") and node.args:
                ok, key = literal(node.args[0])
                if ok and isinstance(key, str):
                    return base.key(key)
                return base.val() if func.attr != "pop" else base.item()
            if func.attr in ("split", "rsplit", "splitlines", "partition", "rpartition"):
                parts = Shape()
                parts.elem = base
                return parts
            if func.attr == "copy":
                return base
            if func.attr in ("keys", "items", "values"):
                return None
            if func.attr not in STR | LIST | DICT | SET | DATE | FILE | MATCH:
                return base.attr(func.attr).result()
            return None
        if isinstance(func, ast.Name) and node.args:
            if func.id in ("sorted", "list", "tuple", "set", "frozenset", "reversed", "iter", "str",
                           "int", "float", "abs", "round", "dict", "deepcopy", "copy"):
                return self.shape(node.args[0])
            if func.id in ("max", "min", "next", "sum"):
                base = self.shape(node.args[0])
                return base.item() if base is not None and len(node.args) == 1 else base
        if isinstance(func, ast.Name) and func.id in self.env:
            return self.env[func.id].result()
        return None

    # -- binding names
    def bind(self, target, shape):
        if isinstance(target, ast.Name):
            if shape is not None:
                self.env[target.id] = shape
            else:
                self.env.pop(target.id, None)
        elif isinstance(target, (ast.Tuple, ast.List)) and shape is not None:
            shape.vote("tuple", 2)
            shape.size = len(target.elts)
            for part in target.elts:
                self.bind(part, shape.item())
        elif isinstance(target, (ast.Tuple, ast.List)):
            for part in target.elts:
                self.bind(part, None)

    def bind_loop(self, target, source):
        if isinstance(source, ast.Call):
            func = source.func
            if isinstance(func, ast.Attribute) and func.attr in ("items", "keys", "values"):
                base = self.shape(func.value)
                if base is not None:
                    base.vote("dict", 3)
                    names = base.attr("__keys__")
                    if func.attr == "items" and isinstance(target, ast.Tuple) and len(target.elts) == 2:
                        self.bind(target.elts[0], names)
                        self.bind(target.elts[1], base.val())
                    else:
                        self.bind(target, base.val() if func.attr == "values" else names)
                    return
            if isinstance(func, ast.Name) and func.id == "enumerate" and source.args:
                base = self.shape(source.args[0])
                if base is not None:
                    base.vote("list", 1)
                if isinstance(target, ast.Tuple) and len(target.elts) == 2:
                    self.bind(target.elts[0], None)
                    self.bind(target.elts[1], None if base is None else base.item())
                return
            if isinstance(func, ast.Name) and func.id in ("zip", "zip_longest") \
                    and isinstance(target, ast.Tuple) and len(target.elts) == len(source.args):
                for part, arg in zip(target.elts, source.args):
                    base = self.shape(arg)
                    if base is not None:
                        base.vote("list", 1)
                    self.bind(part, None if base is None else base.item())
                return
        base = self.shape(source)
        if base is not None:
            base.vote("list", 1.5)
            base.vote("str", 0.2)
            self.bind(target, base.item())
        else:
            self.bind(target, None)

    # -- statements and expressions that say something about a type
    def visit_FunctionDef(self, node):
        inner = dict(self.env)
        for arg in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
            inner.pop(arg.arg, None)
        saved, self.env = self.env, inner
        for stmt in node.body:
            self.visit(stmt)
        self.env = saved

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node):
        saved, self.env = self.env, dict(self.env)
        for arg in node.args.args:
            self.env.pop(arg.arg, None)
        self.visit(node.body)
        self.env = saved

    def visit_Assign(self, node):
        self.visit(node.value)
        shape = self.shape(node.value)
        for target in node.targets:
            if isinstance(target, ast.Subscript):
                self.visit(target)
                base = self.shape(target.value)
                if base is not None:
                    base.vote("dict", 0.5)
            elif isinstance(target, ast.Attribute) and getattr(target.value, "id", "") not in ("self", "cls"):
                self.visit(target)
            self.bind(target, shape)

    def visit_AnnAssign(self, node):
        if node.value is not None:
            self.visit(node.value)
            self.bind(node.target, self.shape(node.value))

    def visit_Await(self, node):
        func = getattr(node.value, "func", None)
        base = self.shape(func.value) if isinstance(func, ast.Attribute) else None
        waits = base.vote("rec", 5).attr(func.attr) if base is not None else self.env.get(func.id) if isinstance(func, ast.Name) else None
        if waits is not None:
            waits.waits = True
            waits.result()
        self.visit(node.value)

    def visit_NamedExpr(self, node):
        self.visit(node.value)
        self.bind(node.target, self.shape(node.value))

    def visit_AugAssign(self, node):
        self.visit(node.value)
        shape = self.shape(node.value)
        if shape is not None and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult)):
            shape.vote("num", 0.7)

    def visit_For(self, node):
        self.visit(node.iter)
        self.bind_loop(node.target, node.iter)
        for stmt in node.body + node.orelse:
            self.visit(stmt)

    visit_AsyncFor = visit_For

    def comprehension(self, node):
        saved, self.env = self.env, dict(self.env)
        for gen in node.generators:
            self.visit(gen.iter)
            self.bind_loop(gen.target, gen.iter)
            for test in gen.ifs:
                self.visit(test)
        for field in ("elt", "key", "value"):
            part = getattr(node, field, None)
            if part is not None:
                self.visit(part)
        self.env = saved

    visit_ListComp = visit_SetComp = visit_GeneratorExp = visit_DictComp = comprehension

    def visit_Compare(self, node):
        self.generic_visit(node)
        sides = [node.left] + node.comparators
        for op, left, right in zip(node.ops, sides, sides[1:]):
            membership = isinstance(op, (ast.In, ast.NotIn))
            for a, b, flipped in ((left, right, False), (right, left, True)):
                shape = self.shape(a)
                if shape is None:
                    continue
                ok, value = literal(b)
                if not ok and isinstance(b, ast.Name) and b.id in self.constants:
                    ok, value = True, self.constants[b.id]
                if not ok:
                    if membership and flipped:
                        shape.vote("list", 0.6).vote("str", 0.4).vote("dict", 0.4)
                    continue
                if membership and flipped:  # "x" in shape
                    if isinstance(value, str):
                        shape.vote("str", 1).vote("dict", 0.6).vote("list", 0.4)
                        shape.const(value)
                        shape.key(value)
                    elif value is not None:
                        shape.vote("list", 1).item().const(value)
                    continue
                values = value if membership and isinstance(value, (list, tuple, set, dict, str)) \
                    else [value]
                for v in list(values)[:20]:
                    kind = const_kind(v)
                    if kind == "none":
                        shape.vote("none", 0.4)
                    elif kind:
                        shape.vote("num" if kind in ("int", "float") else kind, 2)
                        shape.const(v)
                if isinstance(value, (list, tuple)) and not membership:
                    shape.vote("list" if isinstance(value, list) else "tuple", 2)

    def visit_BinOp(self, node):
        self.generic_visit(node)
        for a, b in ((node.left, node.right), (node.right, node.left)):
            shape = self.shape(a)
            if shape is None or isinstance(a, ast.BinOp):
                continue
            ok, value = literal(b)
            kind = const_kind(value) if ok else None
            if kind in ("int", "float"):
                shape.vote("num", 1.5)
                shape.const(value)
            elif kind == "str" and isinstance(node.op, ast.Add):
                shape.vote("str", 2)
            elif ok and isinstance(value, list):
                shape.vote("list", 2)
            elif isinstance(node.op, (ast.Sub, ast.Div, ast.FloorDiv, ast.Pow, ast.Mult)):
                shape.vote("num", 1.2)
            elif isinstance(node.op, (ast.BitAnd, ast.BitOr, ast.BitXor, ast.LShift, ast.RShift)):
                shape.vote("int", 1)
            elif isinstance(node.op, ast.Add):
                shape.vote("num", 0.4).vote("str", 0.3)

    def visit_UnaryOp(self, node):
        self.visit(node.operand)
        shape = self.shape(node.operand)
        if shape is not None and isinstance(node.op, (ast.USub, ast.UAdd, ast.Invert)):
            shape.vote("num", 2)

    def visit_FormattedValue(self, node):
        self.visit(node.value)
        shape = self.shape(node.value)
        if shape is not None and node.format_spec is not None:
            spec = "".join(str(v.value) for v in node.format_spec.values if isinstance(v, ast.Constant))
            if re.search(r"[fdeg%,x]$", spec):
                shape.vote("num", 2)

    def visit_With(self, node):
        for item in node.items:
            self.visit(item.context_expr)
        for stmt in node.body:
            self.visit(stmt)

    visit_AsyncWith = visit_With

    def visit_Subscript(self, node):
        self.generic_visit(node)
        shape = self.shape(node.value)
        if shape is None:
            return
        if isinstance(node.slice, ast.Slice):
            shape.vote("str", 1).vote("list", 1)
            return
        ok, key = literal(node.slice)
        if ok and isinstance(key, str):
            shape.vote("dict", 3)
            shape.key(key)
        elif ok and isinstance(key, int):
            shape.vote("list", 1).vote("tuple", 0.5).vote("str", 0.5)
            shape.size = max(shape.size or 0, key + 1 if key >= 0 else -key)
        else:
            shape.vote("list", 0.7).vote("dict", 0.7).vote("str", 0.3)

    def visit_Attribute(self, node):
        self.visit(node.value)
        shape = self.shape(node.value)
        if shape is not None:
            self.attribute(shape, node.attr, called=False)

    def attribute(self, shape, name, called):
        known = False
        groups = [(STR, "str", 1.0), (LIST, "list", 1.0), (DICT, "dict", 1.0), (SET, "set", 0.6),
                  (BYTES, "bytes", 0.15)] if called else []
        for names, kind, weight in groups:
            if name in names:
                shape.vote(kind, weight)
                known = True
        for names, kind in ((DATE, "date"), (FILE, "file"), (MATCH, "match"), (PATH, "path")):
            if name in names:
                shape.vote(kind, 0.8)
                known = True
        if not known or not called:
            shape.vote("rec", 1.5 if not known else 0.5)
        field = shape.attr(name)
        if called:
            field.vote("callable", 3).result()

    def key_function(self, node):
        """sorted(rows, key=lambda r: r["score"]) says what one row looks like."""
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        keys = [k.value for k in node.keywords if k.arg == "key"]
        source = node.args[0] if node.args else None
        if name in ("map", "filter", "reduce", "takewhile", "dropwhile", "starmap") and len(node.args) > 1:
            keys, source = [node.args[0]], node.args[1]
        elif name == "sort" and isinstance(func, ast.Attribute):
            source = func.value
        elif name not in ("sorted", "min", "max", "groupby", "nlargest", "nsmallest"):
            return
        base = self.shape(source) if source is not None else None
        for key in keys:
            if base is None:
                break
            base.vote("list", 1.5)
            if isinstance(key, ast.Lambda) and key.args.args:
                saved, self.env = self.env, dict(self.env)
                for arg in key.args.args:
                    self.env[arg.arg] = base.item()
                self.visit(key.body)
                self.env = saved
            elif isinstance(key, ast.Call) and key.args:
                getter = getattr(key.func, "attr", getattr(key.func, "id", ""))
                for part in key.args:
                    ok, field = literal(part)
                    if ok and getter == "itemgetter" and isinstance(field, str):
                        base.item().vote("dict", 3).key(field)
                    elif ok and getter == "itemgetter":
                        base.item().vote("tuple", 2)
                    elif ok and getter == "attrgetter":
                        base.item().vote("rec", 3).attr(str(field))

    def visit_Call(self, node):
        func = node.func
        self.key_function(node)
        for arg in node.args:
            self.visit(arg)
        for kw in node.keywords:
            self.visit(kw.value)
        name = getattr(func, "id", getattr(func, "attr", ""))
        for part in [k.value for k in node.keywords if k.arg in ("key", "target", "default_factory")] + node.args[:1] * (name in ITSELF_CALLS):
            shape = self.shape(part) if isinstance(part, ast.Name) else None
            if shape is not None:
                shape.vote("callable", 3).result()
        shapes = [self.shape(a) for a in node.args]
        first = shapes[0] if shapes else None
        if isinstance(func, ast.Attribute):
            self.visit(func.value)
            base = self.shape(func.value)
            if base is not None:
                self.attribute(base, func.attr, called=True)
                base.calls.add((func.attr, len(node.args), tuple(k.arg or "" for k in node.keywords)))
                if func.attr in ("get", "pop", "setdefault") and node.args:
                    ok, key = literal(node.args[0])
                    if ok and isinstance(key, str):
                        base.vote("dict", 2)
                        entry = base.key(key)
                        entry.vote("absent", 0.7)
                        if len(node.args) > 1:
                            ok, default = literal(node.args[1])
                            kind = const_kind(default) if ok else None
                            if kind:
                                entry.vote("num" if kind in ("int", "float") else kind, 2)
                                entry.const(default)
                if func.attr in ("startswith", "endswith", "split", "replace", "strip", "partition",
                                 "find", "count", "index", "removeprefix", "removesuffix", "rsplit"):
                    for arg in node.args:
                        ok, value = literal(arg)
                        for v in value if ok and isinstance(value, tuple) else [value]:
                            if isinstance(v, str):
                                base.const(v)
            module = func.value.id if isinstance(func.value, ast.Name) else ""
            if func.attr == "join" and first is not None and base is None:
                if module in ("path", "posixpath") or isinstance(func.value, ast.Attribute):
                    for s in shapes:
                        if s is not None:
                            s.vote("str", 2)
                else:
                    first.vote("list", 1.5).item().vote("str", 2)
            elif module in ("re", "regex") or func.attr in ("match", "search", "fullmatch", "findall",
                                                            "finditer", "sub") and base is None:
                for s in shapes:
                    if s is not None:
                        s.vote("str", 2)
            elif module == "json" and func.attr == "loads" and first is not None:
                first.vote("json", 3)
            elif module in ("math", "statistics", "cmath") and first is not None:
                first.vote("list" if module == "statistics" else "num", 2)
            elif module in ("os", "path", "shutil", "Path") and first is not None:
                first.vote("str", 2)
            elif base is None or module in ("self", "cls"):
                self.follow(func.attr, node, shapes, method=True)
        elif isinstance(func, ast.Name):
            base = self.env.get(func.id)
            if base is not None:
                base.vote("callable", 3).result()
                return
            if first is not None:
                self.builtin(func.id, first, node)
            self.follow(func.id, node, shapes)
        else:
            self.visit(func)

    def builtin(self, name, shape, node):
        if name == "len":
            shape.vote("str", 0.6).vote("list", 0.8).vote("dict", 0.2)
        elif name in ("int", "float"):
            shape.vote("numstr", 1.5).vote("num", 0.8)
        elif name in ("sum", "max", "min") and len(node.args) == 1:
            shape.vote("list", 1.5).item().vote("num", 1)
        elif name in ("sum", "max", "min") or name in NUM_FUNCS:
            shape.vote("num", 1.5)
        elif name in ("sorted", "list", "tuple", "set", "enumerate", "reversed", "any", "all", "iter",
                      "zip", "frozenset", "Counter"):
            shape.vote("list", 1.2)
        elif name == "dict":
            shape.vote("dict", 1.5)
        elif name in ("ord", "open", "Path", "urlparse", "urlsplit", "quote", "unquote", "escape"):
            shape.vote("str", 2)
        elif name == "Decimal":
            shape.vote("numstr", 1.5).vote("num", 1)
        elif name == "isinstance" and len(node.args) == 2:
            wanted = node.args[1].elts if isinstance(node.args[1], ast.Tuple) else [node.args[1]]
            table = {"str": "str", "int": "int", "float": "float", "list": "list", "tuple": "tuple",
                     "dict": "dict", "set": "set", "bytes": "bytes", "bool": "bool", "Mapping": "dict",
                     "datetime": "date", "date": "date", "Path": "path", "Decimal": "num"}
            for w in wanted:
                label = w.id if isinstance(w, ast.Name) else getattr(w, "attr", "")
                if label in table:
                    shape.vote(table[label], 1.5)

    def follow(self, name, node, shapes, method=False):
        """A call into the same module: its parameter tells us about our argument."""
        target = self.functions.get(name)
        if target is None or self.depth >= 3 or not any(s is not None for s in shapes):
            return
        params = [a.arg for a in target.args.posonlyargs + target.args.args]
        if params and params[0] in ("self", "cls"):
            params = params[1:]
        if target is self.fn:
            for shape, param in zip(shapes, params):
                if shape is not None and shape is not self.top.get(param):
                    shape.like = self.top.get(param)
            return
        inner = infer(target, self.functions, self.constants, self.depth + 1)
        for shape, param in zip(shapes, params):
            if shape is not None:
                shape.absorb(inner.get(param))


ITSELF_CALLS = {"map", "filter", "reduce", "takewhile", "dropwhile", "starmap", "filterfalse", "partial", "submit", "to_thread"}
TYPES = {"str": str, "list": list, "dict": dict, "set": set, "bytes": bytes}
OTHERS = {"date": DATE, "file": FILE, "path": PATH, "match": MATCH}


def has_method(kind, call):
    """Can this method be called like that on a value of this kind?"""
    name, count, by_name = call
    if kind in OTHERS:
        return name in OTHERS[kind]
    if not hasattr(TYPES[kind], name):
        return False
    try:
        inspect.signature(getattr(TYPES[kind], name)).bind(None, *[None] * count, **dict.fromkeys(by_name))
        return True
    except ValueError:  # nobody knows what it takes
        return True
    except TypeError:
        return "" in by_name


def decide(shape, depth=0):
    """Methods that no built-in type has together belong to an object of its own kind: db.add(x) and db.commit()."""
    if shape is None or depth > 5:
        return
    if shape.calls and not any(all(has_method(kind, c) for c in shape.calls) for kind in (*TYPES, *OTHERS)):
        shape.vote("rec", 3 + 3 * sum(v for k, v in shape.votes.items() if k not in ("none", "absent", "rec")))
    for part in (shape.elem, shape.value, shape.ret, *shape.keys.values(), *shape.attrs.values()):
        decide(part, depth + 1)


def by_name(name, shape):
    for pattern, kind in BY_NAME:
        if pattern.search(name.lower()):
            shape.vote(kind, 0.8)
            return


def infer(fn, functions, constants, depth=0):
    """{parameter name: Shape} for one function definition."""
    reader = Reader(functions, depth)
    reader.constants = constants
    a = fn.args
    params = a.posonlyargs + a.args + a.kwonlyargs
    shapes = {}
    for arg in params + [x for x in (a.vararg, a.kwarg) if x is not None]:
        shapes[arg.arg] = reader.env[arg.arg] = Shape()
    reader.fn, reader.top = fn, shapes
    if a.vararg is not None:
        shapes[a.vararg.arg].vote("list", 5)
    if a.kwarg is not None:
        shapes[a.kwarg.arg].vote("dict", 5)
    for stmt in fn.body:
        try:
            reader.visit(stmt)
        except RecursionError:
            break
    defaults = list(zip((a.posonlyargs + a.args)[::-1], a.defaults[::-1]))
    defaults += [(arg, d) for arg, d in zip(a.kwonlyargs, a.kw_defaults) if d is not None]
    for arg, default in defaults:
        ok, value = literal(default)
        kind = const_kind(value) if ok else None
        if kind:
            shapes[arg.arg].vote("num" if kind == "float" else kind, 0.5 if kind == "none" else 2)
            shapes[arg.arg].const(value)
        elif ok and isinstance(value, (list, tuple, dict, set)):
            shapes[arg.arg].vote(type(value).__name__, 2)
            for item in list(value)[:20]:
                if not isinstance(value, dict) and const_kind(item):
                    shapes[arg.arg].item().vote(const_kind(item), 1)
                    shapes[arg.arg].item().const(item)
    for name, shape in shapes.items():
        if depth == 0:
            by_name(name, shape)
            decide(shape)
    return shapes


FAMILIES = {
    "str": {"str", "numstr", "json", "path", "iter", "list"}, "int": {"int", "num", "numstr", "float", "bool"},
    "float": {"float", "num", "numstr", "int"}, "bool": {"bool", "int", "num"},
    "bytes": {"bytes", "file"}, "list": {"list", "iter", "tuple", "set"}, "tuple": {"list", "iter", "tuple", "set"},
    "set": {"list", "iter", "set"}, "dict": {"dict", "iter", "json", "rec"}, "rec": {"rec"}}


def fits(shape, node):
    """Is this value of a kind the code seems to expect?"""
    tag, body = node[0], node[1]
    if tag == "times":
        return fits(shape, body)
    if shape is not None and shape.ret is not None and tag != "raw" and not (tag == "lit" and body is None):
        return False  # it is called
    if shape is not None and shape.calls and shape.votes.get("rec", 0) >= 3 and tag not in ("raw", "new", "rec") and body is not None:
        return False  # it has methods that no list, dictionary or text has
    if tag == "lit" and body is None and shape is not None and (shape.ret is not None or shape.calls and shape.votes.get("rec", 0) >= 3):
        return "none" in shape.votes  # nobody passes None for a function or a database, unless the code is ready for it
    if tag in ("raw", "new") or tag == "lit" and body is None:
        return True
    kind = type(body).__name__ if tag == "lit" else tag
    votes = {k: v for k, v in shape.votes.items() if k not in ("absent", "none")} if shape is not None else {}
    if votes:
        if not FAMILIES.get(kind, {kind}) & {k for k, v in votes.items() if v * 4 >= max(votes.values())}:
            return False
    elif shape is None or not shape.elem:
        return kind in ("str", "int")
    if tag in ("list", "tuple", "set") and shape is not None and shape.elem is not None and shape.elem.votes:
        return all(fits(shape.elem, n) for n in body)
    if tag == "dict" and shape is not None:
        return all(fits(shape.keys.get(k[1]), v) for k, v in body if k[0] == "lit" and k[1] in shape.keys
                   and shape.keys[k[1]].votes)
    return True
