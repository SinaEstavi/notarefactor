"""Refactors that really are refactors. A single alarm here is a bug."""
from helper import Case

OLD = '''
import logging
import random
import time
import uuid

LIMITS = {"a": 1, "b": 2}
_seen = {}


def names(rows):
    out = []
    for row in rows:
        if row["active"]:
            out.append(row["name"].strip())
    return out


def label(name, n):
    return "%s: %d items" % (name, n)


def price(order):
    total = 0
    for line in order["lines"]:
        total += line["qty"] * line["price"]
    if order.get("vip"):
        total = total * 0.9
    return round(total, 2)


def index(rows):
    result = {}
    for row in rows:
        result.setdefault(row["id"], []).append(row)
    return result


def tags(words):
    return set(w.lower() for w in words)


def ranked(rows):
    return sorted(rows, key=lambda r: -r["score"])


def token(prefix):
    return prefix + "-" + uuid.uuid4().hex[:8]


def pick(items):
    return random.choice(items)


def stamp(name):
    return "%s %s" % (name, time.strftime("%Y-%m-%d", time.localtime()))


def slow(n):
    if n in _seen:
        return _seen[n]
    _seen[n] = n * n
    return _seen[n]


def load(text):
    logging.warning("loading %s", text)
    try:
        return int(text)
    except ValueError:
        return None


def pairs(xs):
    for i in range(len(xs) - 1):
        yield xs[i], xs[i + 1]


class Account:
    def __init__(self, owner, balance=0):
        self.owner = owner
        self._balance = balance
        self._log = []

    def deposit(self, amount):
        if amount <= 0:
            raise ValueError("amount must be positive")
        self._balance = self._balance + amount
        self._log.append(("deposit", amount))
        return self._balance

    def history(self):
        return list(self._log)


class Plain:
    def __init__(self, x):
        self.x = x


def make(x):
    return Plain(x)


def parent_of(x):
    return {"id": id(x) and 1, "hash": hash("a") and 1, "value": x}
'''

NEW = '''
"""Now with a docstring."""
import logging
import random
import time
import uuid
from functools import lru_cache

LIMITS = {"a": 1, "b": 2}


def names(rows: list) -> list:
    """Names of the active rows."""
    return [row["name"].strip() for row in rows if row["active"]]


def label(name, n):
    return f"{name!s}: {int(n):d} items" if False else "{}: {:d} items".format(name, int(n))


def _subtotal(lines):
    return sum(line["qty"] * line["price"] for line in lines)


def price(order):
    total = _subtotal(order["lines"])
    if not order.get("vip"):
        return round(total, 2)
    return round(total * 0.9, 2)


def index(rows):
    result = {}
    for row in rows:
        key = row["id"]
        if key not in result:
            result[key] = []
        result[key] += [row]
    return result


def tags(words):
    return {word.lower() for word in words}


def ranked(rows):
    return sorted(rows, key=lambda r: r["score"], reverse=True)


def token(prefix):
    suffix = uuid.uuid4().hex
    return f"{prefix}-{suffix[:8]}"


def pick(items):
    chosen = random.choice(items)
    return chosen


def stamp(name):
    today = time.strftime("%Y-%m-%d", time.localtime())
    return "%s %s" % (name, today)


@lru_cache(maxsize=None)
def slow(n):
    return n * n


def load(text):
    logging.warning("reading %r", text)
    try:
        value = int(text)
    except ValueError:
        value = None
    return value


def pairs(xs):
    i = 0
    while i < len(xs) - 1:
        yield xs[i], xs[i + 1]
        i += 1


class Account:
    def __init__(self, owner, balance=0):
        self.owner = owner
        self._total = balance
        self._entries = []

    def _check(self, amount):
        if amount <= 0:
            raise ValueError("amount must be positive")

    def deposit(self, amount):
        self._check(amount)
        self._total += amount
        self._entries.append(("deposit", amount))
        return self._total

    def history(self):
        return self._entries[:]


class Plain:
    def __init__(self, x):
        self.x = x

    def __repr__(self):
        return "Plain(%r)" % self.x


def make(x):
    result = Plain(x)
    return result


def parent_of(x):
    known = id(x)
    return {"id": known and 1, "hash": hash("b") and 1, "value": x}
'''


class Harmless(Case):
    def test_no_false_alarm(self):
        code, found, _ = self.compare(OLD, NEW)
        alarms = {n: f["counterexample"] for n, f in found.items() if f["verdict"] == "different"}
        self.assertEqual(alarms, {})
        self.assertEqual(code, 0)
        for name in ("names", "price", "index", "tags", "pairs", "Account.deposit", "make", "token", "stamp"):
            self.assertEqual(found[name]["verdict"], "same", (name, found[name]["why"]))

    def test_comments_hints_docstrings_and_local_names_are_not_changes(self):
        code, found, _ = self.compare("def f(a):\n    x = a + 1\n    return x\n",
                                      'def f(a: int) -> int:\n    """Doc."""\n    # note\n    y = a + 1\n    return y\n')
        self.assertEqual((code, found["f"]["verdict"], found["f"]["runs"]), (0, "identical", 0))
