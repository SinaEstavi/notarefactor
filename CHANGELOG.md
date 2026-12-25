# Changelog

## 0.1.0 (unreleased)

First version. The independent reviews before the release, and thousands of random edits (`benchmarks/unsaid.py`), led to these
changes:

- Whatever changed is either compared or named. Constants, fields and other names are asked for their value in both versions,
  and another public value counts as a difference. Named are decorators and base classes from other packages, code that runs
  when a file is imported, imports that do something, the order of fields, routes and lines where it can matter, definitions
  after `else:`, setters, registered variants called `_`, and what came, went or was renamed, also whole files.
  `behavior_changed` is `null`, not `false`, while something is open.
- Functions are compared as well when only something they use changed, came or went: a removed helper, a new function called
  `sum`, a method that a subclass now overrides, an attribute that a subclass has its own of. Something that is gone while it is
  still used or imported gives exit code 2, and so does a new version that cannot be imported.
- New in the comparison: what a call leaves behind in any module of the project, in the environment, the working folder, the
  search path or the log settings, coroutines and iterators, context managers, what an error tells a program (`errno`,
  `status`, an exit code), a second look at the same object, equality and hashing, environment variables that are
  looked for. `x.__eq__(1)` is judged as `x == 1`.
- What depends on chance or on the clock is tried with other random numbers and at other times of the day.
- Folders: files that exist only once are named, and moved functions are followed. Files that git ignores are named too, and
  so are new Python files that are hidden. Those are never looked at.
- A folder of the project in `PYTHONPATH`, or one that `pip install -e` points to, means the copy of the version under test.
- Files in Git LFS are taken from the working tree when they are the same. Nothing is downloaded.
- Only calls that both versions answered count towards "no difference found". When a package is missing for one version, or a
  decorator from such a package changed in any way, the answer is "not enough evidence".
- Every way to read the clock shows the same pretended time. Whole numbers, and texts such as `0xff0000`, are compared exactly.
  A temporary file that is gone again is no difference.
- It works inside the sandbox of a coding agent on macOS, where the system refuses a second one.
- Folder comparisons and `--all` work on a copy without the files that git ignores or that are named like a secret, unless
  `--ignored` asks for them. Copies keep the executable bit.
- `--write-tests` no longer replaces a file (`--overwrite` allows it), checks that before the run, writes no file when
  there is no test to save, and names tests after module and function.
- The GitHub action fails on every exit code but 0, still puts the report into the job summary, and writes nothing into the
  checkout. The `fail` input is gone: GitHub's own `continue-on-error: true` does the same.
- Relative interpreter paths work, `--runs` and `--seconds` must be 1 or more, and the index of your repository is
  no longer refreshed.
