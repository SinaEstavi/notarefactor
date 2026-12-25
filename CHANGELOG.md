# Changelog

## 0.1.0 (unreleased)

First version. An independent review before the release led to these changes:

- Only calls that both versions answered count towards "no difference found". When a package is missing for one version, or a
  decorator from such a package changed in any way, the answer is "not enough evidence".
- Every way to read the clock shows the same pretended time. Whole numbers, and texts such as `0xff0000`, are compared exactly.
  A temporary file that is gone again is no difference.
- It works inside the sandbox of a coding agent on macOS, where the system refuses a second one.
- Folder comparisons and `--all` work on a copy without the files that git ignores or that are named like a secret. A folder
  that git ignores as a whole needs `--ignored`. Copies keep the executable bit.
- `--write-tests` no longer replaces a file (`--overwrite` allows it), checks that before the run, writes no file when
  there is no test to save, and names tests after module and function.
- The GitHub action fails on every exit code but 0, still puts the report into the job summary, and writes nothing into the
  checkout. The `fail` input is gone: GitHub's own `continue-on-error: true` does the same.
- Relative interpreter paths work, `--runs` and `--seconds` must be 1 or more, and the index of your repository is
  no longer refreshed.
