# Security

Report a vulnerability through the repository's Security tab (private reporting), not in a public issue.

## What runs, and where

notarefactor imports your changed modules and calls their functions. Treat it like running the project's tests.

- Each version runs in a process of its own, on a copy of the code. See "What is copied".
- Inside Python, an audit hook refuses writes outside a throw-away folder, new processes, signals and connections.
  Around it, the operating system refuses part of the same things. See "Who refuses what".
- Reading is allowed. A tested function can read every file your account can read if it knows the path, such as
  `~/.aws/credentials`, and what it returns is printed in the report. Look at a report before you paste it in public.
- Only a few environment variables are passed on (`PATH`, `HOME`, locale, `VIRTUAL_ENV`, `PYTHONPATH` and similar).

## What is copied

- **Commits and branches**: every tracked file, also a tracked `.env`.
- **The working tree and `--all`**: tracked files, and new files that git does not ignore. New files are left out as well when
  they are hidden or named like a key (see below), unless they are Python files.
- **Two folders inside a repository**: the same rule. When git ignores everything in a folder, it may be private: the command
  stops with exit code 2, unless you add `--ignored`.
- **Two folders outside a repository**, without git installed, or with `--ignored`: only names decide. Everything is copied
  except `__pycache__`, hidden files and folders (`.env`, `.netrc`, `.aws`, `.ssh` and every other name that starts with a dot),
  `*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.jks`, `*.keystore`, `*.kdbx`, and names like `id_rsa` or `id_work`. A password in a file
  with another name is copied.
- **Two files**: these two files only.
- Regular files keep their executable bit (755 or 644). Links that lead out of the copy are removed.

The GitHub action keeps its files in a folder of its own under `$RUNNER_TEMP`, removes it at the end, and writes nothing into
your checkout.

## Who refuses what

| | Python's audit hook | macOS, `sandbox-exec` | Linux, `bwrap` |
| --- | --- | --- | --- |
| Writing outside the throw-away folder | refused | refused | refused |
| Opening a connection | refused | refused | refused, but not to a Unix socket that is a file, such as Docker's |
| Starting a process | refused | refused | **allowed**; it stays behind the same walls and ends with the worker |
| Signalling other processes | refused | refused | the others cannot be seen |
| Reading files | allowed | allowed | allowed |

On both systems the worker could still turn into another program (`exec`) if it got past Python; that program would be
behind the same walls. Only the first column is there when the operating system has no usable sandbox: on Windows, on Linux
without `bwrap`, on systems that forbid `bwrap` to make namespaces (Ubuntu 24.04 does by default), on macOS inside another
sandbox (such as the one a coding agent runs its commands in), and with `--no-sandbox`. Then one line on standard error says
so, and `"sandbox"` is `null` in the JSON.

## What this is not

A jail for hostile code. Do not use it on code you would not run. Native extensions can step around the checks inside
Python; what they do is then limited by the system's column alone. `sandbox-exec` is marked as deprecated by Apple.
