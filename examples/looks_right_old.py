"""Ten small functions before a clean-up."""


def last_n(items, n):
    return items[len(items) - n:]


def unique(items):
    out = []
    for item in items:
        if item not in out:
            out.append(item)
    return out


def merge(defaults, overrides):
    result = dict(defaults)
    result.update(overrides)
    return result


def average(numbers):
    return sum(numbers) / len(numbers) if numbers else 0


def display_name(user):
    return user.get("name") or "guest"


def without_prefix(text, prefix):
    if text.startswith(prefix):
        return text[len(prefix):]
    return text


def to_cents(amount):
    return int(amount * 100)


def line_count(text):
    return text.count("\n") + 1


def join_url(base, path):
    return base.rstrip("/") + "/" + path.lstrip("/")


def leaderboard(players):
    ranked = list(players)
    ranked.sort(key=lambda p: p["score"], reverse=True)
    return [p["name"] for p in ranked]
