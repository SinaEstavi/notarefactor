# Security

Report a vulnerability through the repository's Security tab (private reporting), not in a public issue.

## What runs, and where

notarefactor imports your changed modules and calls their functions. Treat it like running the project's tests.

- Each version runs in a process of its own, from a copy of the files git knows about. Ignored files are not copied.
- Inside Python, an audit hook refuses writes outside a throw-away folder, new processes, signals and connections.
- Around it, the operating system refuses the same things: `sandbox-exec` on macOS, `bwrap` on Linux if it is
  installed. Without either, one line on standard error says so, and `"sandbox"` is `null` in the JSON.
- Reading is allowed. A tested function can read files your account can read, and its return value is printed in the
  report. Do not paste a report in public without looking at it.
- Only a few environment variables are passed on (`PATH`, locale, `VIRTUAL_ENV`, `PYTHONPATH` and similar).

## What this is not

A jail for hostile code. Do not use it on code you would not run. Native extensions can step around the checks inside
Python, and `sandbox-exec` is marked as deprecated by Apple.
