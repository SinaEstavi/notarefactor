"""Make, change and simplify test inputs.

An input is a small tree, not a live object, because it has to exist in two processes and
be printed in a report. ``src`` turns a tree into the Python expression a person would type.

    ("lit", 3)                     3
    ("list", [node, ...])          [..]      also "tuple" and "set"
    ("dict", [(node, node), ...])  {..: ..}
    ("rec", {"price": node})       SimpleNamespace(price=..)
    ("new", "Order", {..})         Order(id=.., total=..)
    ("blank", "Order", {..})       an Order made without running __init__
    ("times", node, 256)           'a' * 256
    ("raw", "text")                anything else, already spelled as Python
"""
import ast
import calendar
import datetime
import math
import re
import warnings

STRINGS = [
    "", " ", "a", "abc", "Hello World", " padded ", "UPPER", "snake_case", "kebab-case", "camelCase",
    "a,b,c", "a, b", "0", "1", "-1", "1.5", "1,000", "007", "1e3", "é", "ß", "İ", "ñandú", "日本", "😀",
    "e\u0301", "\t\n", "line1\nline2", "a\r\nb", '"quoted"', "it's", "<b>x</b>", "&amp;", "100%",
    "http://example.com/a?b=1#c", "user@example.com", "../x", "/a/b.txt", "a.b.c", "None", "true",
    "2024-02-29", "null", "\u00a0", "\u200b", "a b  c", "--x=1", "#tag", "key=value", "a:b", "(a)", "[]",
    "{}", "{x}", "\\", "a/b/", "A1b2", "0x1f", "12:30", "Hello, World!", "a-b_c d", "$5.00", "٣", "²", "4111111111111111", "123456789012",
]
INTS = [0, 1, -1, 2, 3, 4, 5, 7, 10, 12, 16, 31, 60, 64, 99, 100, 101, 255, 256, 365, 1000, 1024, 1900,
        1999, 2000, 2024, 65535, -5, -100, 100000]
FLOATS = [0.0, 1.0, 0.5, -0.5, 1.5, 0.1, 2.675, 99.99, 3.14159, -1.0, 100.0, 1e-9, 1e6, 1e16, -0.0, 0.3]
ODD_FLOATS = [math.inf, -math.inf, math.nan]
DATES = ["datetime.datetime(2024, 2, 29, 23, 59, 59)", "datetime.datetime(2025, 1, 1)",
         "datetime.datetime(1999, 12, 31, 12, 30)", "datetime.datetime(2024, 3, 10, 2, 30)",
         "datetime.datetime(2024, 7, 5, 9, 5, 7, 123456)",
         "datetime.datetime(2024, 6, 15, tzinfo=datetime.timezone.utc)"]
DAYS = ["datetime.date(2024, 2, 29)", "datetime.date(2025, 1, 1)", "datetime.date(1999, 12, 31)",
        "datetime.date(2024, 7, 5)", "datetime.date(2023, 10, 31)"]
CALLABLES = ["(lambda *a, **k: a[0] if a else None)", "(lambda *a, **k: None)", "(lambda *a, **k: True)",
             "(lambda *a, **k: False)", "(lambda *a, **k: 1)", "(lambda *a, **k: str(a[0]) if a else '')",
             "(lambda *a, **k: len(str(a)))", "(lambda *a, **k: [1, 2])"]
JSONS = ["{}", "[]", "null", "1", '"a"', '{"a": 1}', '[1, 2, 3]', '{"a": {"b": [1, null]}}', "", "{", "true",
         '{"id": 1, "name": "x"}', '[{"a": 1}, {"a": 2}]']
KEYS = ["a", "b", "id", "name", "key", "x", "type", "value"]
WORDS = ["", "0", "1", "true", "False", "yes", "7", "x", "a,b", "y"]  # what people put into environment variables or type in
# What code that mentions one of these names can make sense of.
SAMPLES = [
    (("fromisoformat", "isoparse", "parse_date", "parse_datetime"),
     ["2024-02-29", "2024-06-15", "2024-06-16", "2024-06-15T09:05:07", "2024-06-15T09:05:07+02:00"]),
    (("UUID",), ["12345678-1234-5678-1234-567812345678", "{ABCDEF78-1234-5678-1234-567812345678}", "12345678123456781234567812345678"]),
    (("ip_address", "ip_network", "ip_interface", "IPv4Address", "IPv4Network", "IPv6Address", "inet_aton"),
     ["10.0.0.1", "192.168.1.1", "172.16.0.1", "8.8.8.8", "::1", "10.0.0.0/8"]),
    (("parse_qs", "parse_qsl"), ["a=1&a=2&b=", "a=1&b=2", "q=x%20y+z"]),
    (("urlparse", "urlsplit", "urljoin", "unquote"), ["https://user:pw@example.com:8080/a/b?x=1&x=2#top", "//example.com/a", "a%20b"]),
    (("b64decode", "standard_b64decode", "urlsafe_b64decode", "a2b_base64"), ["YWJj", "YWI=", "YW Jj", "YWJj\n", "_-8="]),
    (("unhexlify", "fromhex", "a2b_hex"), ["616263", "61 62", "0g"]),
    (("literal_eval",), ["1", "[1, 2]", "{'a': 1}", "'x'"]),
    (("Fraction",), ["1/3", "0.5"]),
    (("split", "shlex", "reader", "DictReader"), ['a "b c" d', 'a,"b,c",d', "a,b\n1,2\n3,4\n"]),
]
PATTERNS = {"compile", "match", "search", "fullmatch", "findall", "finditer", "sub", "subn", "split"}
MOMENTS = [datetime.datetime(2024, 2, 3, 4, 5, 6), datetime.datetime(1999, 12, 31, 23, 59, 58), datetime.datetime(2025, 10, 9, 15, 0, 0)]


def lit(value):
    return ("lit", value)


def from_python(value):
    """A tree for a literal found in the source (None when it is something else)."""
    if value is None or type(value) in (bool, int, float, str, bytes):
        return lit(value)
    if type(value) in (list, tuple, set):
        parts = [from_python(v) for v in value]
        return None if None in parts else (type(value).__name__, parts)
    if type(value) is dict:
        parts = [(from_python(k), from_python(v)) for k, v in value.items()]
        return None if any(k is None or v is None for k, v in parts) else ("dict", parts)
    return None


def src(node):
    tag, body = node[0], node[1]
    if tag == "lit":
        if type(body) is float and not math.isfinite(body):
            return "float('%s')" % body
        return repr(body)
    if tag == "list":
        return "[" + ", ".join(src(n) for n in body) + "]"
    if tag == "tuple":
        return "(" + ", ".join(src(n) for n in body) + ("," if len(body) == 1 else "") + ")"
    if tag == "set":
        return "{" + ", ".join(src(n) for n in body) + "}" if body else "set()"
    if tag == "dict":
        return "{" + ", ".join("%s: %s" % (src(k), src(v)) for k, v in body) + "}"
    if tag == "rec":
        return "SimpleNamespace(" + ", ".join("%s=%s" % (k, src(v)) for k, v in body.items()) + ")"
    if tag == "new":
        return body + "(" + ", ".join(_arg(k, v) for k, v in node[2].items()) + ")"
    if tag == "times":
        return "%s * %d" % (src(body), node[2])
    if tag == "blank":
        return "_blank(" + ", ".join([body] + ["%s=%s" % (k, src(v)) for k, v in node[2].items()]) + ")"
    return body


def samples(code, rng):
    """Text that this code can make sense of: what its patterns and its date formats accept, and what goes with the names in it."""
    found = []
    for node in (n for part in code for n in ast.walk(part)):
        name = getattr(node, "id", getattr(node, "attr", ""))
        found += [text for names, texts in SAMPLES if name in names for text in texts]
        if isinstance(node, ast.Call) and node.args and getattr(node.func, "id", getattr(node.func, "attr", "")) in PATTERNS \
                and isinstance(node.args[0], ast.Constant) and type(node.args[0].value) is str and re.search(r"[\\\[(*+?^$|.]", node.args[0].value):
            spaced = any(getattr(n, "attr", "") in ("X", "VERBOSE") for part in node.args[1:] + node.keywords for n in ast.walk(part))
            found += [accepted(node.args[0].value, rng, re.X if spaced else 0) for _ in range(5)]
        elif isinstance(node, ast.Constant) and type(node.value) is str and len(node.value) < 60 and re.search("%[YymdHMSbBjfIp]", node.value):
            try:
                found += [m.strftime(node.value) for m in MOMENTS]
            except ValueError:
                pass
    return [text for text in dict.fromkeys(found) if text][:60]


def accepted(pattern, rng, flags=0):
    """Text that a regular expression accepts, or nearly so."""
    groups = {}

    def part(items):
        return "".join(one(str(op), arg) for op, arg in items)

    def one(op, arg):
        if op in ("LITERAL", "NOT_LITERAL"):
            return chr(arg) if op == "LITERAL" else "a" if arg != 97 else "b"
        if op == "ANY":
            return rng.choice("ab1 -")
        if op == "IN":
            return letter(arg)
        if op == "BRANCH":
            return part(rng.choice(arg[1]))
        if op == "SUBPATTERN":
            groups[arg[0]] = text = part(arg[-1])
            return text
        if op == "ATOMIC_GROUP":
            return part(arg)
        if op.endswith("_REPEAT"):
            low, high, inner = arg
            return "".join(part(inner) for _ in range(min(int(high), int(low) + rng.choice([0, 0, 1, 1, 2, 3]), 40)))
        if op == "AT" and str(arg).startswith("AT_END"):
            return rng.choice(["", "", "\n"])  # "$" also accepts the last line break
        return groups.get(arg, "") if op == "GROUPREF" else ""

    def letter(items):
        kinds = {"DIGIT": "0123456789", "SPACE": " \t", "WORD": "aZ_59é"}
        chars, but = [], str(items[0][0]) == "NEGATE"
        for op, arg in items[but:]:
            name = str(arg).replace("CATEGORY_", "")
            if str(op) == "CATEGORY":
                chars += kinds.get(name) or [c for c in "aB1_ -.,/@" if c not in kinds.get(name.replace("NOT_", ""), "")]
            else:
                first, last = arg if str(op) == "RANGE" else (arg, arg)
                chars += map(chr, {first, last, rng.randint(first, last)})
        return rng.choice([c for c in "aB1_ -.,/@" if c not in chars] or ["~"]) if but else rng.choice(chars)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return part(_parser().parse(pattern, flags))[:120]
    except Exception:  # not a pattern after all
        return ""


def _parser():
    """The part of `re` that takes a pattern to pieces. It has another place in newer versions of Python."""
    try:
        from re import _parser as found
    except ImportError:
        import sre_parse as found
    return found


def _arg(key, node):
    return ("*" if key.startswith("*") else key + "=") + src(node)


class Maker:
    def __init__(self, rng, constants=(), subclasses=False):
        self.rng = rng
        self.subclasses = subclasses  # does the code look at type(x)? Then True is not just another number
        self.errors = []  # the errors that the code is ready for
        self.sizes = []  # the numbers in the code that may be a length: s[:255]
        self.wild = 0.04  # how often to ignore what the code suggests
        self.pool = {"str": list(STRINGS), "int": list(INTS), "float": list(FLOATS)}
        self.hot = {"str": [], "int": [], "float": []}
        for c in constants:
            self.learn(c)

    def learn(self, value):
        """Remember a constant from the code, or a value something was compared with."""
        kind = type(value).__name__
        self.sizes += [value] * (kind == "int" and 8 <= value <= 70000 and value not in self.sizes)
        hot = self.hot.get(kind)
        if hot is None or value in hot or len(hot) > 150 or kind == "str" and len(value) > 200:
            return
        hot.append(value)
        if kind == "int" and abs(value) < 10 ** 6:
            for near in (value - 1, value + 1):
                if near not in hot:
                    hot.append(near)

    def pick(self, kind):
        hot = self.hot[kind]
        if hot and self.rng.random() < 0.45:
            return self.rng.choice(hot)
        if kind == "int" and self.rng.random() < 0.15:  # some numbers that are not on any list
            limit = self.rng.choice([50, 1000])
            return self.rng.randint(-limit, limit)
        return self.rng.choice(self.pool[kind])

    # -- from a guessed shape
    def kinds(self, shape, depth):
        votes = {k: v for k, v in shape.votes.items() if k != "absent"}
        if shape.ret is not None:  # it is called, whatever its name suggests
            return dict({"callable": 3}, **{k: v for k, v in votes.items() if k == "none"})
        if not votes:
            return {"str": 1, "int": 1, "list": 0.6, "dict": 0.3, "float": 0.4, "none": 0.3, "bool": 0.2} \
                if depth < 2 else {"str": 1, "int": 1}
        return votes

    def shaped(self, shape, depth=0):
        if shape.like is not None:
            if depth > 2 or self.rng.random() < 0.3:
                return lit(None)
            shape = shape.like
        votes = self.kinds(shape, depth)
        if self.rng.random() < self.wild:
            kind = self.rng.choice(["none", "str", "int", "list", "dict"] if self.wild < 0.1 else [
                "bytes", "bytes", "str", "int", "float", "list", "dict", "tuple", "none", "bool", "date", "callable",
                "file", "path", "set"])
        else:
            kind = self.rng.choices(list(votes), [w ** 1.5 for w in votes.values()])[0]
        return self.of_kind(kind, shape, depth)

    def of_kind(self, kind, shape, depth):
        rng = self.rng
        if self.subclasses and kind in ("num", "int", "float") and rng.random() < 0.15:
            kind = "bool"
        if shape is not None and shape.consts and rng.random() < 0.35:
            wanted = {"num": (int, float), "int": (int,), "float": (int, float), "str": (str,),
                      "numstr": (str, int, float), "bool": (bool,)}.get(kind, ())
            options = [c for c in shape.consts if type(c) in wanted]
            if options:
                c = rng.choice(options)
                if type(c) is int and rng.random() < 0.4:
                    c += rng.choice([-1, 1])
                if kind == "numstr":
                    return lit(str(c))
                if type(c) is str:
                    return lit(rng.choice([c, c, c + "x", "x" + c, "a" + c + "b", c + c, c.upper()]))
                return lit(c)
        if kind == "num":
            kind = "int" if rng.random() < 0.6 else "float"
        if kind == "int":
            return lit(self.pick("int"))
        if kind == "float":
            return lit(rng.choice(ODD_FLOATS) if rng.random() < 0.05 else
                       round(rng.uniform(-100, 100), 2) if rng.random() < 0.3 else self.pick("float"))
        if kind == "str":
            return self.stretch(lit(self.string()), depth)
        if kind == "numstr" and rng.random() < 0.4:
            return lit(str(self.pick("int")))
        if kind == "numstr":
            return lit(rng.choice(["0", "1", "-1", "42", "1.5", " 7 ", "1,000", "1e3", "abc", "", "٣", "1_000",
                                   "+5", "$5", "0x10", "007"]))
        if kind == "bool":
            return lit(rng.random() < 0.5)
        if kind == "none":
            return lit(None)
        if kind == "bytes":
            return self.stretch(lit(self.string().encode("utf-8", "surrogatepass") if rng.random() < 0.7 else bytes(
                rng.choice([0, 9, 62, 127, 128, 191, 250, 251, 254, 255]) for _ in range(rng.randint(0, 5)))), depth)
        if kind == "json":
            return lit(rng.choice(JSONS))
        if kind in ("list", "tuple", "set", "iter"):
            return self.sequence(kind, shape, depth)
        if kind == "dict":
            return self.mapping(shape, depth)
        if kind == "rec":
            return self.record(shape, depth)
        if kind == "callable":
            return self.function(shape, depth)
        if kind == "date":
            return ("raw", rng.choice(DATES + DAYS) if rng.random() < 0.5 else self.moment(rng.random() < 0.6))
        if kind == "path":
            return ("raw", "Path(%r)" % rng.choice(["a.txt", "a/b.tar.gz", ".", "/x/y", ".hidden", "a b.md"]))
        if kind == "file":
            return ("raw", "%s(%r)" % (("BytesIO", self.string().encode("utf-8", "replace"))
                                       if rng.random() < 0.2 else ("StringIO", self.string())))
        return lit(self.pick("str"))

    def stretch(self, node, depth):
        """Now and then the same piece so often that it gets as long as a number in the code, or one longer."""
        rng = self.rng
        size = rng.choice(self.sizes) if self.sizes and depth < 3 and rng.random() < 0.12 else 0
        if not size or size > 500 and node[0] != "lit" and rng.random() < 0.7 or size > 10100 and node[0] != "lit":
            return node
        body = node[1][:rng.choice([1, 1, 2, 5])] if node[0] == "lit" else node[1][:1]
        body = body or (type(node[1])(*[b"a"] if type(node[1]) is bytes else "a") if node[0] == "lit" else [lit(0)])
        return ("times", (node[0], body), -(-rng.choice([size - 1, size, size + 1, size + 1, 2 * size + 1]) // len(body)))

    def moment(self, with_time):
        """Any day, and now and then one that the numbers in the code point to."""
        def part(low, high):
            wanted = [n for n in self.hot["int"] if low <= n <= high]
            return self.rng.choice(wanted) if wanted and self.rng.random() < 0.3 else self.rng.randint(low, high)
        year, month = part(1970, 2040), part(1, 12)
        day = min(part(1, 31), calendar.monthrange(year, month)[1])
        if not with_time:
            return "datetime.date(%d, %d, %d)" % (year, month, day)
        return "datetime.datetime(%d, %d, %d, %d, %d)" % (year, month, day, part(0, 23), part(0, 59))

    def string(self):
        rng = self.rng
        marks = [s for s in self.hot["str"] if 0 < len(s) < 3 and not s.isalnum()]
        if marks and rng.random() < 0.15:  # 1+2*3, a=b;c=
            numbers = rng.random() < 0.6
            text = "".join((str(rng.randint(0, 12)) if numbers else rng.choice(["a", "b", "x1", ""])) + rng.choice(marks) for _ in range(rng.randint(1, 5)))
            return text if rng.random() < 0.2 else text + (str(rng.randint(0, 12)) if numbers else "c")
        roll = rng.random()
        if roll < 0.6:
            return self.pick("str")
        if roll < 0.85:
            return rng.choice(["", " ", "-", ",", "_", ".", "\n", "/"]).join(
                self.pick("str") for _ in range(rng.randint(2, 3)))[:80]
        return "".join(rng.choice("abcXYZ019 _-.,:/\t\né%&=") for _ in range(rng.randint(0, 10)))

    def word(self):
        return lit(self.rng.choice(WORDS) if self.rng.random() < 0.6 else self.string().replace("\0", ""))

    def argument(self, flags):
        """One piece of a command line."""
        roll = self.rng.random() if flags else 1
        return lit(self.rng.choice(flags) + ("" if roll < 0.45 else "=" + self.word()[1])) if roll < 0.55 else self.word()

    def sequence(self, kind, shape, depth):
        rng = self.rng
        size = shape.size if shape is not None and shape.size and rng.random() < 0.8 else \
            rng.choice([0, 1, 1, 2, 2, 3, 3, 4, 6]) if depth < 3 else rng.choice([0, 1])
        elem = shape.elem if shape is not None and shape.elem is not None else None
        if elem is not None and (elem.votes or elem.like):
            if elem.like and depth > 2:
                return (kind, []) if kind != "iter" else ("raw", "iter([])")
            items = [self.shaped(elem, depth + 1) for _ in range(size)]
        else:
            one = rng.choice(["int", "int", "int", "str", "str", "str", "float", "list", "tuple", "dict", "mixed"])
            items = [self.of_kind(rng.choice(["int", "str", "float", "bool", "none", "list"]) if one == "mixed"
                                  else one, None, depth + 1) for _ in range(size)]
        if items and rng.random() < 0.3:
            items.append(rng.choice(items))  # duplicates matter: ties, grouping, sets
        if kind == "iter":
            return ("raw", "iter(%s)" % src(("list", items)))
        if kind == "set":
            items = [i for i in items if i[0] in ("lit", "tuple")]
        return self.stretch((kind, items), depth) if kind != "set" else (kind, items)

    def mapping(self, shape, depth):
        rng, pairs = self.rng, []
        for name, part in (shape.keys.items() if shape is not None else ()):
            if rng.random() < (0.45 if part.votes.get("absent") else 0.08):
                continue
            pairs.append((lit(name), self.shaped(part, depth + 1)))
        value = shape.value if shape is not None else None
        if not pairs or value is not None or rng.random() < 0.1:
            names = [self.pick("str") if rng.random() < 0.3 else rng.choice(KEYS)
                     for _ in range(rng.randint(0, 3))]
            have = {k[1] for k, _ in pairs if k[0] == "lit"}
            for name in dict.fromkeys(names):
                if name not in have:
                    part = self.shaped(value, depth + 1) if value is not None and value.votes else \
                        self.of_kind(rng.choice(["int", "str", "float", "none"]), None, depth + 1)
                    pairs.append((lit(name), part))
        if self.subclasses and rng.random() < 0.25:
            return ("raw", "OrderedDict(%s)" % src(("dict", pairs)))
        return ("dict", pairs)

    def record(self, shape, depth):
        fields = {}
        for name, part in (shape.attrs.items() if shape is not None else ()):
            if name.startswith("__"):
                continue
            fields[name] = self.function(part, depth) if part.ret is not None else self.shaped(part, depth + 1)
        return ("rec", fields)

    def function(self, shape, depth, answer=None):
        """A function to pass in. Where the code is ready for errors some of them fail, the first time or every time."""
        rng, ret = self.rng, shape.ret if shape is not None else None
        if answer is None and ret is not None:
            answer = self.shaped(ret, depth + 1) if ret.votes else self.of_kind(rng.choice(["none", "none", "bool", "int", "str", "list"]), None, depth + 1)
        kind = "AsyncMock" if shape is not None and shape.waits else "Mock"
        if self.errors and rng.random() < 0.4:
            error, times = "%s('no')" % rng.choice(self.errors), rng.choice([0, 1, 1, 2])
            answers = [error] * times + [src(answer or lit(1))] * 3
            return ("raw", "%s(side_effect=%s)" % (kind, "[%s]" % ", ".join(answers) if times else error))
        if kind == "AsyncMock":
            return ("raw", "AsyncMock(return_value=%s)" % src(answer))
        return ("raw", "(lambda *a, **k: %s)" % src(answer) if answer and rng.random() < 0.7 else rng.choice(CALLABLES))

    # -- from a type hint
    def typed(self, spec, shape=None, depth=0):
        rng = self.rng
        kind = spec["t"]
        if kind in ("any",):
            return self.shaped(shape, depth) if shape is not None else self.of_kind("str", None, depth)
        if kind == "union":
            options = [o for o in spec["o"]]
            choice = rng.choice(options) if options else None
            return self.typed(choice, shape, depth) if choice else self.shaped(shape, depth) \
                if shape is not None else lit(None)
        if kind == "literal":
            return ("raw", rng.choice(spec["v"]))
        if kind in ("int", "float", "str", "bool", "none", "bytes", "file", "path"):
            return self.of_kind(kind, shape, depth)
        if kind == "datetime":
            return ("raw", rng.choice(DATES) if rng.random() < 0.5 else self.moment(True))
        if kind == "date":
            return ("raw", rng.choice(DAYS) if rng.random() < 0.5 else self.moment(False))
        if kind == "time":
            return ("raw", rng.choice(["datetime.time(0, 0)", "datetime.time(23, 59, 59)", "datetime.time(9, 5)"]))
        if kind == "timedelta":
            return ("raw", rng.choice(["datetime.timedelta(0)", "datetime.timedelta(days=1)",
                                       "datetime.timedelta(seconds=%d)" % (self.pick("int") % 10 ** 7),
                                       "datetime.timedelta(minutes=%d)" % (self.pick("int") % 10 ** 5),
                                       "datetime.timedelta(seconds=3661)", "datetime.timedelta(days=-1, seconds=5)",
                                       "datetime.timedelta(weeks=60)"]))
        if kind == "decimal" and rng.random() < 0.4:  # a half at any place, because that is where ways of rounding differ
            return ("raw", "Decimal(%r)" % ("%s%d.%s5" % (rng.choice(["", "", "-"]), self.pick("int") % 1000, "".join(
                rng.choice("0123456789") for _ in range(rng.randint(0, 4))))))
        if kind == "decimal":
            return ("raw", "Decimal(%r)" % rng.choice(["0", "1", "1.10", "-2.5", "99.995", "1E+3"]))
        if kind == "fraction":
            return ("raw", rng.choice(["Fraction(1, 3)", "Fraction(0, 1)", "Fraction(-5, 2)"]))
        if kind == "uuid":
            return ("raw", "UUID(int=%d)" % rng.choice([0, 1, 2 ** 64]))
        if kind == "callable":
            return self.function(shape, depth, self.typed(spec["r"], None, depth + 1) if spec.get("r") else None)
        if kind in ("list", "set", "iter", "tuple"):
            if kind == "tuple" and spec.get("f") is not None:
                return ("tuple", [self.part(s, None, depth) for s in spec["f"]])
            elem = shape.elem if shape is not None else None
            if not spec.get("e"):
                return self.sequence(kind, shape, depth)
            size = rng.choice([0, 1, 2, 2, 3, 4, 6]) if depth < 3 else rng.choice([0, 1])
            items = [self.typed(spec["e"], elem, depth + 1) for _ in range(size)]
            if items and rng.random() < 0.3:
                items.append(rng.choice(items))
            if kind == "iter" or spec.get("once") and rng.random() < 0.3:
                return ("raw", "iter(%s)" % src(("list", items)))
            if kind == "set":
                return (kind, [i for i in items if i[0] in ("lit", "tuple", "raw")])
            return self.stretch((kind, items), depth)
        if kind == "dict":
            if not spec.get("v") or shape is not None and shape.keys and rng.random() < 0.8:
                return self.mapping(shape, depth)
            pairs = {}
            for _ in range(rng.randint(0, 3) if depth < 3 else 0):
                key = self.part(spec.get("k"), None, depth)
                pairs[src(key)] = (key, self.part(spec["v"], shape.value if shape else None, depth))
            return ("dict", list(pairs.values()))
        if kind == "fields":
            return ("dict", [(lit(k), self.part(s, shape.keys.get(k) if shape else None, depth))
                             for k, s in spec["f"].items()])
        if kind == "new":
            return self.instance(spec, depth)
        return self.of_kind("str", None, depth)

    def part(self, spec, shape, depth):
        if spec:
            return self.typed(spec, shape, depth + 1)
        return self.shaped(shape, depth + 1) if shape is not None and shape.votes else \
            self.of_kind(self.rng.choice(["str", "int"]), None, depth + 1)

    def instance(self, spec, depth, shapes=None):
        fields = {}
        for p in spec["p"]:
            if p["kind"] in ("VAR_POSITIONAL", "VAR_KEYWORD"):
                continue
            if p["optional"] and self.rng.random() < 0.6:
                continue
            fields[p["name"]] = self.part(p["spec"], (shapes or {}).get(p["name"]), depth)
        return ("new", spec["c"], fields)

    # -- small changes to something that already worked
    def mutate(self, node):
        rng, tag = self.rng, node[0]
        if tag == "lit":
            return lit(self.nudge(node[1]))
        if tag == "times":
            return ("times", node[1] if rng.random() < 0.5 else self.mutate(node[1]), max(1, node[2] + rng.choice([-1, 1, node[2]])))
        if tag in ("list", "tuple", "set"):
            items = list(node[1])
            roll = rng.random()
            if items and roll < 0.55:
                i = rng.randrange(len(items))
                items[i] = self.mutate(items[i])
            elif items and roll < 0.7:
                del items[rng.randrange(len(items))]
            elif items and roll < 0.85:
                items.insert(rng.randrange(len(items) + 1), rng.choice(items))
            elif len(items) > 1:
                rng.shuffle(items)
            else:
                items.append(self.mutate(items[0]) if items else lit(self.pick("int")))
            return (tag, items)
        if tag == "dict" and node[1]:
            pairs = list(node[1])
            i = rng.randrange(len(pairs))
            if rng.random() < 0.2:
                del pairs[i]
            else:
                pairs[i] = (pairs[i][0], self.mutate(pairs[i][1]))
            return ("dict", pairs)
        if tag in ("rec", "new", "blank"):
            where = 1 if tag == "rec" else 2
            fields = dict(node[where])
            if fields:
                name = rng.choice(list(fields))
                fields[name] = self.mutate(fields[name])
            return ("rec", fields) if tag == "rec" else (tag, node[1], fields)
        return node

    def nudge(self, value):
        rng = self.rng
        if type(value) is bool:
            return not value
        if type(value) is int:
            return rng.choice([value + 1, value - 1, -value, value * 2, value // 2, value + 10,
                               self.pick("int"), self.pick("int")])
        if type(value) is float:
            return rng.choice([-value, value + 1, value / 2, value * 10, self.pick("float"), float(self.pick("int"))])
        if type(value) is str:
            other = self.pick("str")
            i = rng.randint(0, len(value))
            j = rng.randint(i, len(value))
            return rng.choice([value[:i] + other + value[i:], value[:i] + value[j:], value + other, other,
                               value.upper(), value.lower(), value.strip(), " " + value, value + " ", value + value,
                               value[:i] + rng.choice(" -_.,:/\n\té0A") + value[i:], value[::-1]])[:200]
        if type(value) is bytes:
            return rng.choice([value + b"\x00", value[1:], b"\xff" + value, b"", value + value])[:200]
        return value


def simpler(node):
    """Smaller versions of one value, simplest first."""
    tag = node[0]
    if tag == "lit":
        v = node[1]
        if type(v) is int and v not in (0, 1):
            yield from (lit(x) for x in dict.fromkeys([0, 1, abs(v), v // 2 if v > 0 else -(-v // 2),
                                                       v - 1 if v > 0 else v + 1]) if x != v)
        elif type(v) is float and repr(v) != "0.0":
            for x in (0.0, 1.0, float(int(v)) if math.isfinite(v) else 0.0, round(v, 1) if math.isfinite(v) else 1.0):
                if repr(x) != repr(v):
                    yield lit(x)
        elif type(v) in (str, bytes) and v:
            n = len(v)
            yield lit(v[:0])
            for step in sorted({n >> i for i in range(1, n.bit_length())} | {3, 2}, reverse=True):
                for i in range(0, n, step) if step < n else ():
                    yield lit(v[:i] + v[i + step:])
            if type(v) is str:
                for i, c in enumerate(v[:24]):
                    if c not in "a0 " and c.isalnum():
                        yield lit(v[:i] + ("0" if c.isdigit() else "a") + v[i + 1:])
        return
    if tag == "times":
        yield node[1]
        yield from (("times", node[1], n) for n in dict.fromkeys([2, node[2] // 2, node[2] - 10, node[2] - 1]) if 1 < n < node[2])
        yield from (("times", part, node[2]) for part in simpler(node[1]) if part[1])
        return
    if tag in ("list", "tuple", "set"):
        items = node[1]
        if items:
            yield (tag, [])
        if len(items) > 3:
            yield (tag, items[:len(items) // 2])
            yield (tag, items[len(items) // 2:])
        for i in range(len(items)):
            yield (tag, items[:i] + items[i + 1:])
        for i, item in enumerate(items):
            for s in simpler(item):
                yield (tag, items[:i] + [s] + items[i + 1:])
        return
    if tag == "dict":
        pairs = node[1]
        for i in range(len(pairs)):
            yield ("dict", pairs[:i] + pairs[i + 1:])
        for i, (k, v) in enumerate(pairs):
            for s in simpler(v):
                yield ("dict", pairs[:i] + [(k, s)] + pairs[i + 1:])
        return
    if tag in ("rec", "new", "blank"):
        fields = node[1] if tag == "rec" else node[2]
        for name, value in fields.items():
            if tag == "new":
                yield (tag, node[1], {k: v for k, v in fields.items() if k != name})
            for s in simpler(value):
                changed = dict(fields)
                changed[name] = s
                yield ("rec", changed) if tag == "rec" else (tag, node[1], changed)


def has_odd_float(node):
    """nan and inf make sorting and rounding meaningless, so they never prove anything."""
    return "float('" in src(node)


def weight(node):
    """How hard a value is to read. Shrinking only accepts a lower weight."""
    text = src(node)
    return len(text) * 4 + sum(3 for c in text if ord(c) > 126 or c == "\\") + text.count("'") \
        + sum(1 for c in text if c.isalnum() and c not in "a01") + (node[2] / 1e6 if node[0] == "times" else 0)
