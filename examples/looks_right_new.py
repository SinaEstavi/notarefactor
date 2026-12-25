"""The same ten functions after a clean-up that reads well in review."""
import statistics
from urllib.parse import urljoin


def last_n(items, n):
    return items[-n:]


def unique(items):
    return list(set(items))


def merge(defaults, overrides):
    return {**overrides, **defaults}


def average(numbers):
    return statistics.mean(numbers)


def display_name(user):
    return user.get("name", "guest")


def without_prefix(text, prefix):
    return text.lstrip(prefix)


def to_cents(amount):
    return round(amount * 100)


def line_count(text):
    return len(text.splitlines())


def join_url(base, path):
    return urljoin(base, path)


def leaderboard(players):
    players.sort(key=lambda p: p["score"], reverse=True)
    return [p["name"] for p in players]
