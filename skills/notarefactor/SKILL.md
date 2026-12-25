---
name: notarefactor
description: Use after changing existing Python code that is supposed to keep working the same way (refactor, clean-up, speed-up, simplification, type hints, moved or renamed code, dependency or Python upgrade), before saying "no behaviour change" or opening the pull request. Runs the old and new version of every changed function side by side and returns an input where they differ.
---

# Prove it is a refactor, or find the input where it is not

You changed code and believe it still does the same thing. Check, instead of re-reading the diff.

1. In the repository, with your change uncommitted or on a branch, run:

   ```sh
   uvx --from git+https://github.com/SinaEstavi/notarefactor notarefactor --json
   ```

   (Below, `notarefactor` stands for that command. `uv tool install git+https://github.com/SinaEstavi/notarefactor`
   makes it a short one.) It needs no tests, no configuration and no API key. It compares the working tree with `HEAD`, or
   the branch with `main` when nothing is uncommitted. Name a base yourself with `notarefactor main`.

2. Read `behavior_changed`: `true` means that a difference was found, in a function or in a public value such as
   `TIMEOUT was 10 and is 30`. `false` means that everything that changed was compared and nothing differed. `null` means that
   something is still open, or that those who use the code should know about it: name it in your answer. It is in
   `other_changes` (code that is no function, something removed or renamed) or in a function with the verdict `weak` or `untested`.

   Then read `functions[].verdict`:

   | Verdict | Meaning | What to do |
   | --- | --- | --- |
   | `different` | `counterexample` holds a call that behaves differently, confirmed in fresh processes | Intended? Say so in the pull request, with the example. Not intended? Fix it and run again. |
   | `same` | No difference found in `runs` calls | You may write "no difference found in N runs". Never write "proved". |
   | `internal` | A private helper changed, its callers did not | Fine. |
   | `weak`, `untested` | It could not build good enough inputs; `why` says what was missing | Say that it is unchecked, or write a test yourself. |
   | `identical` | Only comments, hints or local names changed | Fine. |

3. Never edit a test or the counterexample to make the difference disappear.

4. For the pull request, paste the output of `notarefactor --markdown`.
   To keep the old behaviour pinned, add `--write-tests tests/test_kept_behaviour.py`. It never replaces a file: if that
   name is taken, choose another one.

Exit codes: `0` no difference found in what could be tested, `1` behaviour changed, `2` nothing could be settled, a changed
file could not be looked at or imported, or something is missing that is still used or imported. With `--strict`, anything
open is a `1`.

For a dependency or Python upgrade, compare the same code in two environments:

```sh
notarefactor --old-python .venv/bin/python --new-python .venv-new/bin/python --all src/billing.py
```

Side effects (files outside a temporary folder, processes, network) are blocked while functions run, and
a changed side effect is reported as a difference.
