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

- **Commits** copy tracked files, even a tracked `.env`. Working trees and `--all` also include unignored new
  files unless hidden or named like a key. Unignored new Python files always count.
- **Two folders** follow the working tree rule. If git ignores all files in a folder, exit 2 prevents copying
  possibly private data. With `--ignored` for that folder, outside a repository or without git, only names decide.
  The copy skips `__pycache__` directories, hidden paths (any component starting with a dot),
  `*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.jks`, `*.keystore`,
  `*.kdbx`, and names like `id_rsa` or `id_work`. A password in a file with another name is copied.
- **Two files**: these two files only.
- Regular files keep their executable bit (755 or 644). Links that lead out of the copy are removed.

The GitHub action keeps temporary files under `$RUNNER_TEMP` and removes its directory on exit. It refuses
`--write-tests`. Every nonzero exit or empty report fails the step. Reports still go to the job summary.
Set `continue-on-error: true` for a report only.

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
