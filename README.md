# notarefactor

[![CI](https://github.com/SinaEstavi/notarefactor/actions/workflows/ci.yml/badge.svg)](https://github.com/SinaEstavi/notarefactor/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/notarefactor.svg)](https://pypi.org/project/notarefactor/)
[![Python >=3.9](https://img.shields.io/badge/python-%3E%3D3.9-blue.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Zero Dependencies](https://img.shields.io/badge/runtime_deps-0-brightgreen.svg)](pyproject.toml)

**"Just a refactor", says the agent. This finds the input that proves it wrong.**

![notarefactor runs on two commits and prints NOT A REFACTOR with a counterexample](docs/demo.svg)

`git diff` shows what changed in the text. `notarefactor` shows what changed in the behaviour. It runs the
old and the new version of every changed Python function side by side, on inputs it works out from the code,
until the two disagree. Then it shrinks the input and hands it to you.

No tests, no type hints, no configuration, no API key. Nothing leaves your machine.

## Quickstart

**PyPI (once `0.1.0` is published):**

```sh
uvx notarefactor            # or: pipx install notarefactor
```

**From Git or a local checkout (works now):**

```sh
uvx --from git+https://github.com/SinaEstavi/notarefactor notarefactor
# or install once:
uv tool install git+https://github.com/SinaEstavi/notarefactor    # or: pipx install git+https://...
cd your-repo
notarefactor                # uncommitted changes, or this branch against main
```

From a cloned checkout without installing:

```sh
PYTHONPATH=src python3 -B -m notarefactor --seed 404 \
  --only last_n --only average --only display_name --only leaderboard \
  examples/looks_right_old.py examples/looks_right_new.py
```

```text
Comparing examples/looks_right_new.py against examples/looks_right_old.py.

looks_right_new.py
  last_n        NOT A REFACTOR  160 runs

    last_n('!', 0)
      before  returns ''
      after   returns '!'

  average       NOT A REFACTOR  640 runs, 2/2 branches

    average([])
      before  returns 0
      after   raises StatisticsError: mean requires at least one data point

  display_name  NOT A REFACTOR  220 runs

    display_name({'name': 0})
      before  returns 'guest'
      after   returns 0

  leaderboard   NOT A REFACTOR  160 runs

    leaderboard([{'score': 0, 'name': 0}, {'score': 1, 'name': 1}])
      before  returns [1, 0], argument left as it was
      after   returns [1, 0], and changes its argument to [{'score': 1, 'name': 1}, {'score': 0, 'name': 0}]


4 of 4 functions changed behaviour.
```

## Ten clean-ups that would pass review

All ten read well. All ten change what the function does. One run finds an input for each
([before](examples/looks_right_old.py), [after](examples/looks_right_new.py)).

| Clean-up | Call it found | Before | After |
| --- | --- | --- | --- |
| `items[len(items) - n:]` → `items[-n:]` | `last_n(',', 0)` | `''` | `','` |
| order-keeping loop → `list(set(items))` | `unique([1, 0])` | `[1, 0]` | `[0, 1]` |
| `dict(a); .update(b)` → `{**b, **a}` | `merge({'value': 1}, {'value': 0})` | `{'value': 0}` | `{'value': 1}` |
| `sum(x) / len(x) if x else 0` → `statistics.mean(x)` | `average([])` | `0` | `StatisticsError` |
| `u.get("name") or "guest"` → `u.get("name", "guest")` | `display_name({'name': None})` | `'guest'` | `None` |
| `startswith` and slice → `lstrip(prefix)` | `without_prefix('0', ' 0')` | `'0'` | `''` |
| `int(x * 100)` → `round(x * 100)` | `to_cents(2.675)` | `267` | `268` |
| `text.count("\n") + 1` → `len(text.splitlines())` | `line_count('')` | `1` | `0` |
| joined by hand → `urljoin(base, path)` | `join_url('', '')` | `'/'` | `''` |
| sorted copy → `players.sort()` | `leaderboard([{'score': 0, …}, {'score': 1, …}])` | argument untouched | your list is reordered |

```sh
notarefactor examples/looks_right_old.py examples/looks_right_new.py
```

## What it found in Python itself

Python 3.14 has faster and tidier versions of many standard-library functions. We gave notarefactor the 3.13.2
and 3.14.6 files and nothing else. These are some of the calls it came back with. We checked each one by hand
in both interpreters.

| Call | Python 3.13.2 | Python 3.14.6 |
| --- | --- | --- |
| `TextWrapper(width=3).wrap('a1\naaa0')` | `['a1 ', 'aaa', '0']` | `['a1', 'aaa', '0']` |
| `textwrap.dedent('\xa0')` | `'\xa0'` | `''` |
| `urllib.parse.urldefrag('http:#')` | url is `'http://'` | url is `'http:'` |
| `urllib.parse.urljoin('#', '#')` | `''` | `'#'` |
| `difflib.unified_diff([], '')` | no lines | `TypeError` |
| `TopologicalSorter().prepare()`, twice | `ValueError` | allowed |
| `fnmatch.translate('*.py')` | ends in `\Z` | ends in `\z` |

The first one comes from a one-line change that also caused
[gh-140627](https://github.com/python/cpython/issues/140627). A user ran into that and reported it by hand. "This corner case
was not foreseen", a core developer answered, and took the old answer for the bug. Most of the others look intended. That is
the point: the list is what an upgrade means for *behaviour*, whether or not someone remembered to write it down. (`wrap`
needed `--seconds 20`, the rest came up within 3 seconds per function.)

Package upgrades work the same way: give it two folders. Between `idna` 3.10 and 3.22 it reports, among others:

| Call | idna 3.10 | idna 3.22 |
| --- | --- | --- |
| `encode('ß', uts46=True, transitional=True)` | `b'ss'` | `b'xn--zca'` |
| `check_label(b'\xff')` | `UnicodeDecodeError` | `IDNAError` |

So with that option `straße.de` is now a different domain name. The change is deliberate, and good to know before you ship it.

You can also keep your code as it is and compare two environments, before you upgrade Python or a dependency:

```sh
notarefactor --old-python .venv/bin/python --new-python .venv-new/bin/python --all src/billing.py
```

## For coding agents

Agents often end a change with "no behaviour change". Let them check it. The [skill](skills/notarefactor/SKILL.md) tells an
agent when to run the tool and how to read the answer.

- **Claude Code**: `claude --plugin-dir /path/to/notarefactor`, or copy `skills/notarefactor` into `.claude/skills/`.
- **Codex, Cursor, Gemini CLI and others**: add this to `AGENTS.md`:

```md
Before you call a Python change a refactor, or write "no behaviour change", run `notarefactor --json`.
If a verdict is "different", fix it or name the change and its counterexample in the pull request.
```

`--markdown` prints a block for the pull request. `--write-tests FILE` turns the counterexamples into pytest
tests that hold the old behaviour. Each of those tests is run first: it is only written if it passes on the old
version and fails on the new one. Without such a test no file is written, and a file that exists is only replaced
if you add `--overwrite`.

In GitHub Actions the report goes to the job summary, and the step fails on every exit code but 0 (the list is
[below](#reading-the-answer)). If you only want the report, add `continue-on-error: true` to the step.
The action writes nothing into your checkout, so it does not take `--write-tests`.

```yaml
- uses: actions/checkout@v4
  with: { fetch-depth: 0 }
- uses: SinaEstavi/notarefactor@main    # better: the full commit SHA of the version you looked at
```

## How it works

1. **Pair.** Git gives the old and new files. Functions that differ only in comments, hints, docstrings or local
   names are skipped. Functions that use something of the same file that changed, came or went are included: a private
   helper, a constant, a decorator, a method of a base class. A moved function is followed. Everything else that changed, down
   to the order of two routes, is compared by its value or named: nothing is passed over without a word.
2. **Guess.** Your code says what it wants: `row["price"] * 2` needs a mapping with a numeric `price`. Hints and
   defaults are used when they exist, and so are the literal arguments in your tests, docs and README.
3. **Run.** Each version runs in its own process with the same clock, the same random numbers and the same input.
4. **Aim.** Small probes report which branches ran and which values were compared. If the code asks `total > 500`,
   the next input has a total of 500.
5. **Compare** the result, the exception and what it tells a program (a status, an exit code), changed arguments, public
   state, printed output, attempted side effects, and for objects, what the next call returns. Also what the call leaves
   behind: the variables of your modules, the environment, the working folder, log levels and the like.
   A coroutine is awaited, an iterator is read, a context manager is entered, and a returned function is called.
6. **Shrink and confirm.** The input is cut down, then repeated in fresh processes with other hash seeds, another clock
   and other random numbers. If it does not hold every time, it is not reported as a difference.

## Reading the answer

| Verdict | Meaning |
| --- | --- |
| `NOT A REFACTOR` | Here is a call that behaves differently. |
| `no difference found` | Evidence, not proof. The number of runs and branches is shown. |
| `internal change` | A private helper differs, but the functions that use it do not. |
| `not enough evidence`, `not tested` | It could not build good enough inputs, or a call cannot show what changed. It says why. |

Not everything that changed is a function that can be called. Both versions are asked for the value of a constant or a class
attribute: `TIMEOUT was 10 and is 30` is a difference too. What has no value to compare is named below the functions: code
that runs when the file is imported, an import that registers something, a new order of fields or routes, a function or
parameter that was removed or renamed, a file that cannot be parsed. In `--json`, `behavior_changed` is `true` when a
difference was found, `false` when everything that changed was compared and nothing differed, and `null` when something is
still open or those who use the code should know about it, such as a removed function.

| Exit code | |
| --- | --- |
| `0` | No difference found in what could be tested. Read the rest of the report all the same. |
| `1` | A function behaves differently, or a public value is another one. With `--strict` also: something is open, was removed or was renamed. |
| `2` | Nothing could be settled, a changed file could not be looked at or imported, something is missing that is still used or imported, or the command was wrong. |

A difference is not always a bug. Sometimes it is the reason for the change. Then the counterexample is the sentence
your pull request was missing.

## Measured

The standard library again, because we did not write it. The benchmark takes one function, makes one small edit to it
(`<` for `<=`, a dropped branch, an index off by one) and asks notarefactor what changed. It gets no hints. The sample below was re-run with seed 404 after the last change to the search, and was not used to tune it.

| Edit | Functions | Reported as different | "Not enough evidence" | "No difference found" |
| --- | --- | --- | --- | --- |
| One planted bug, 46 modules that work on ordinary data | 100 | **79** | 14 | 7 |
| One planted bug, 17 modules that work on syntax trees, frames and archives | 30 | **16** | 14 | 0 |
| An edit that cannot change behaviour | 100 | **0** | 24 | 76 |

Read the last column of the first row as the honest price: about one planted bug in fourteen got past it. Some of those cannot be
seen from outside at all, and we did not count how many. When it did find one, the confirmed counterexample took 3.0 seconds
in the middle case and 5.9 seconds or less in nine of ten (Apple M5 Max, Python 3.14.6, 5 workers, 2 seconds of search per function).

```sh
python benchmarks/mutants.py --count 100 --seed 404
python benchmarks/mutants.py --count 30 --seed 404 --population language
python benchmarks/mutants.py --count 100 --seed 404 --controls
```

## Safety

The changed functions really run, so they are fenced in. Writing outside a throw-away folder, starting a process, opening
a connection or signalling another process is refused inside Python. Refused actions are recorded, so a changed side effect
shows up as a difference. The operating system adds a second wall where it can: `sandbox-exec` on macOS refuses the same
four things; `bwrap` on Linux, when it is installed and allowed to work, refuses writing and the network and hides other
processes, but does not stop a new process from starting. You are told when there is no second wall.

The functions run on a copy. A commit gives its tracked files, all of them, so also a tracked `.env`. The working tree, or a
folder inside a repository, adds new files, but not what git ignores and nothing hidden or named like a key (`*.pem`,
`id_rsa`). A Python file that changed and stays out for one of these reasons may be private: it is named, not looked at. For
two folders you can add `--ignored`. Then, and outside a repository, only the names decide.

Reading is not blocked. `~` leads to the throw-away folder, but code that opens `/Users/you/.aws/credentials` by its full path
can read it, and the value can end up in the report. So look at a report before you share it.
Environment variables are not passed on, apart from a short list such as `PATH`.

This protects you from ordinary code doing its ordinary job. It is not a jail for hostile code.
[SECURITY.md](SECURITY.md) lists what is copied and who refuses what on each platform.

## Limits

- Python 3.9 or newer, on macOS or Linux. Windows is untested. Only Python files are looked at, and no submodules.
- It finds differences. It never proves that there are none.
- Functions that need a database, a live service, a framework request or a large object graph usually end as
  `not enough evidence`. The tool says so instead of guessing.
- A change is followed inside its own file, not into the files that import it, and not into subclasses in other files. What a
  decorator or a base class from another package sets up elsewhere (a route, a limit) cannot be seen from a call: when one
  of those changes, the answer is `not enough evidence`.
- What a function changes inside an installed package is only compared for a plain `package.name = value` and for a list of
  settings of Python itself: the environment, the working folder, `sys.path`, log levels, warning filters and a few more.
- A docstring counts when the file itself reads `__doc__`. When only something from elsewhere may read it (a command line, a
  tool for an AI), it is mentioned.
- Inputs are arguments, the state of the object, and — when the code asks for them — environment variables, command-line
  arguments (`sys.argv`) and standard input (`sys.stdin`). The contents of files and other modules are not varied.
- Removed or renamed functions, parameters and fields are listed, not judged: whether someone needs them, you know better.
- Speed and memory use are not compared. Log lines, warnings, the wording of errors, waiting times, and whether you get the
  same object or a copy of it are mentioned as details.
- `1` and `1.0`, a list and a tuple, or two floats that agree to about ten digits count as the same value, again with a note.

## Related work

Running two implementations against each other is an old idea (McKeeman, *Differential Testing for Software*, 1998). We did
not find a tool that does it for any commit with nothing to set up, so we wrote one.

### How it compares

| Tool | Diffs two commits/versions directly? | Needs existing tests? | Needs type hints or specs? | Synthesizes & shrinks counterexamples? | Primary question answered |
| --- | --- | --- | --- | --- | --- |
| **`notarefactor`** | **Yes** (git diff, two files/folders, or two Python envs) | **No** | **No** | **Yes** | *"Is there an input where old and new disagree?"* |
| **`pytest`** | No (runs one version) | Yes | No | No | *"Do the cases we already wrote still pass?"* |
| **`mypy`** | No (checks one version statically) | No | Yes (annotations) | No | *"Do the static types match?"* |
| **`mutmut`** | No (mutates current code against tests) | Yes | No | No | *"Does my test suite catch synthetic mutants?"* |
| **`Hypothesis`** | Only if you write a harness calling both | Yes (property tests) | Strategies / properties | Yes | *"Does this property hold across generated inputs?"* |

If you want something else:

- [Hypothesis](https://github.com/HypothesisWorks/hypothesis) is the right tool when you can state a property yourself.
- [CrossHair](https://github.com/pschanely/CrossHair) has `diffbehavior`, which compares two typed functions symbolically.
- [Pynguin](https://github.com/se2p/pynguin) generates regression tests for a module.
- [Testora](https://arxiv.org/abs/2503.18597) uses a language model to judge pull requests.
- BeTell and RealDiff compare what your *existing* tests record before and after.

## Licence

[MIT](LICENSE). Made by [Sina Estavi](https://sinaestavi.com).

*Ceci n'est pas un refactor.*
