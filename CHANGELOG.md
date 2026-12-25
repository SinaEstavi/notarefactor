# Changelog

## 0.1.0 (unreleased)

First version. An independent review before the release led to these changes:

- Only calls that both versions answered count towards "no difference found". When a package is missing for one version, or a
  skipped decorator differs in name, order or arguments on a function or class, the evidence may be too weak.
- Every way to read the clock shows the same pretended time. Whole numbers, and texts such as `0xff0000`, are compared exactly.
  A temporary file that is gone again is no difference.
- It works inside the sandbox of a coding agent on macOS, where the system refuses a second one.
- Copies keep the executable bit. Commits include tracked files. Working trees, `--all` and folders also include
  unignored new files except hidden or key-like names, with an exception for Python files.
  Wholly ignored folders stop with exit 2. With `--ignored` for those folders or outside git, names alone filter files.
- `--write-tests` no longer replaces a file (`--overwrite` allows it), checks that before the run, writes no file when
  there is no test to save, and names tests after module and function.
- The GitHub action fails on every nonzero exit or empty report and still posts the report to the job summary.
  It cleans up under `$RUNNER_TEMP` and refuses `--write-tests`. Use `continue-on-error: true` for a report only.
- Relative interpreter paths work, `--runs` and `--seconds` must be 1 or more, and the index of your repository is
  no longer refreshed.
