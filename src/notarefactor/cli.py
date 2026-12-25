"""Command line."""
import argparse
import dataclasses
import json
import os
import shutil
import signal
import sys
import tempfile
import threading
import traceback

from . import __version__, changes, engine, report
from .changes import Note

EPILOG = """\
examples:
  notarefactor                       uncommitted changes, or this branch against main
  notarefactor main                  the working tree against main
  notarefactor v1.2 v1.3             two commits, tags or branches
  notarefactor old.py new.py         two files
  notarefactor old/ new/             two folders, such as two versions of a package
  notarefactor --new-python .venv-new/bin/python --all src/billing.py
                                     same code, two environments (a dependency or Python upgrade)

exit codes:
  0  no difference found in what could be tested (read the rest of the report all the same)
  1  at least one function behaves differently, or a public value is another one
  2  nothing could be settled, a changed file could not be looked at or imported, something is missing that
     is still used or imported, or the command was wrong
  (--strict: 1 as well when anything is open: not settled, not tested, removed or renamed)
"""


def budget(kind):
    """An argument type: a number of at least 1. With less, nothing runs and nothing can be said."""
    def read(text):
        value = kind(text)
        if not value >= 1:  # written this way round, "nan" is refused as well
            raise argparse.ArgumentTypeError("must be 1 or more, not %s" % text)
        return value
    read.__name__ = kind.__name__
    return read


def parser():
    p = argparse.ArgumentParser(
        prog="notarefactor", formatter_class=argparse.RawDescriptionHelpFormatter, epilog=EPILOG,
        description="Find an input where your changed Python functions behave differently from the old ones.")
    p.add_argument("base", nargs="?", help="commit, branch or tag to compare with, or the old file")
    p.add_argument("head", nargs="?", help="newer commit, or the new file (default: the working tree)")
    p.add_argument("--only", action="append", default=[], metavar="NAME",
                   help="only this function, method or file (repeatable, * allowed)")
    p.add_argument("--all", action="append", default=[], metavar="FILE",
                   help="test every function in FILE, changed or not (for comparing two environments)")
    p.add_argument("--ignored", action="store_true", help="for two folders: also what git ignores there (it may hold private files)")
    p.add_argument("--runs", type=budget(int), default=2000, help="inputs per function (default 2000)")
    p.add_argument("--seconds", type=budget(float), default=6, help="time limit per function (default 6)")
    p.add_argument("--seed", type=int, default=0, help="change it to explore other inputs")
    p.add_argument("--jobs", type=int, default=0, help="modules tested at the same time")
    p.add_argument("--python", help="interpreter that can import the project (default: its virtualenv)")
    p.add_argument("--old-python", help="interpreter for the old side only")
    p.add_argument("--new-python", help="interpreter for the new side only")
    out = p.add_mutually_exclusive_group()
    out.add_argument("--json", action="store_true", help="machine-readable result")
    out.add_argument("--markdown", action="store_true", help="a block for a pull request")
    p.add_argument("--write-tests", metavar="FILE", help="save the counterexamples as pytest tests in a new file")
    p.add_argument("--overwrite", action="store_true", help="let --write-tests replace a file that exists")
    p.add_argument("--strict", action="store_true", help="exit 0 only if everything that changed was compared and is the same")
    p.add_argument("--no-sandbox", action="store_true",
                   help="do not use the operating system's sandbox (leaves only the checks inside Python)")
    p.add_argument("--version", action="version", version="notarefactor " + __version__)
    return p


def find_python(root):
    """The interpreter that has the project's packages."""
    names = ("Scripts/python.exe",) if os.name == "nt" else ("bin/python",)
    for folder in (os.environ.get("VIRTUAL_ENV"), os.path.join(root, ".venv"), os.path.join(root, "venv")):
        for name in names:
            if folder and os.path.exists(os.path.join(folder, name)):
                return os.path.join(folder, name)
    return sys.executable


def interpreter(name):
    """The absolute path of an interpreter. Workers start in a folder of their own, where a relative path
    leads nowhere. Links are kept: a virtual environment is recognised by the path it is started with."""
    path = shutil.which(name)
    if not path:
        raise changes.UserError("no interpreter called %r" % name)
    return os.path.abspath(path)


def check_target(args):
    """Refuse a test file that cannot be written before the long run, not after it."""
    path = args.write_tests
    if os.path.lexists(path) and (os.path.isdir(path) or not args.overwrite):
        raise changes.UserError("%s exists already. Name another file, or add --overwrite to replace it." % path)
    if not os.path.isdir(os.path.dirname(os.path.abspath(path))):
        raise changes.UserError("cannot write %s: its folder does not exist" % path)


def write_tests(path, text, overwrite):
    """Save the tests and return whether that went well. The report is shown either way."""
    if not text:
        print("notarefactor: no test to save, so %s was not written." % path, file=sys.stderr)
        return True
    try:
        with open(path, "w" if overwrite else "x", encoding="utf-8") as f:
            f.write(text)
    except OSError as e:
        print("notarefactor: the tests were not saved: %s" % e, file=sys.stderr)
        return False
    return True


@dataclasses.dataclass
class Job:
    """Two versions to compare: copies of them, and what is known without looking inside."""
    old_root: str
    new_root: str
    files: list                      # [(old path, new path)], None on the side that does not have it
    against: str                     # in words, what is compared with what
    root: str = ""                   # where the project's virtual environment may be
    only: list = ()
    notes: list = ()
    named: bool = False              # these very files were asked for
    originals: tuple = (None, None)  # the folders that the copies were made of


def two_files(args, folder):
    """old.py new.py: put both in folders of their own under the same name."""
    paths, only = [], list(args.only)
    for side in (args.base, args.head):
        path, _, name = side.partition(":")
        if name and name not in only:
            only.append(name)
        if not os.path.isfile(path):
            raise changes.UserError("no such file: %s" % path)
        paths.append(os.path.abspath(path))
    roots = []
    target = os.path.basename(paths[1])
    for label, path in zip("ab", paths):
        root = os.path.join(folder, label, "project")  # code that looks at its own path must see the same name
        os.makedirs(root)
        changes.copy_file(path, os.path.join(root, target))
        roots.append(root)
    return Job(*roots, [(target, target)], "%s against %s" % (args.head, args.base), os.getcwd(), only, named=True)


def two_folders(args, folder):
    """old/ new/: every Python file that differs or exists only once. Works on copies, see export_folder."""
    roots, files = [os.path.join(folder, label, "project") for label in "ab"], []
    sources = [os.path.realpath(p) for p in (args.base, args.head)]
    for source, root in zip(sources, roots):
        changes.export_folder(source, root, args.ignored)
    notes = changes.left_out(*sources, *roots)
    old, new = (dict(changes.python_files(root)) for root in roots)
    for path in sorted(set(old) | set(new)):
        if path in old and path in new:
            if old[path] != new[path]:
                files.append((path, path))
        elif not os.path.lexists(os.path.join(sources[path in old], path)):  # otherwise git left it out, see left_out
            files.append((path if path in old else None, path if path in new else None))
    return Job(*roots, files, "%s against %s" % (args.head, args.base), os.getcwd(), args.only, notes, originals=tuple(sources))


def named_files(args, root, snapshot):
    """The --all files, as paths inside the repository."""
    files = []
    for name in args.all:
        path = os.path.relpath(os.path.realpath(name), os.path.realpath(root))
        if not os.path.isfile(os.path.join(snapshot, path)):
            raise changes.UserError("%s: no such file in this version of the repository, or git ignores it" % name)
        files.append((path, path))
    return files


def from_git(args, folder):
    root = changes.git(["rev-parse", "--show-toplevel"], os.getcwd()).strip()
    base, head, said = args.base, args.head, None
    if base and not head and ".." in base:
        base, dots, head = base.partition("..." if "..." in base else "..")
        head = head or "HEAD"
        if dots == "...":
            base = changes.git(["merge-base", base or "HEAD", head], root).strip()
    old_root, new_root = (os.path.join(folder, label, os.path.basename(root)) for label in "ab")
    if args.all and not base:
        changes.export_working_tree(root, new_root)
        return Job(new_root, new_root, named_files(args, root, new_root), "the same code in two environments", root, args.only,
                   originals=(os.path.realpath(root),) * 2)
    if not base:
        base, said = changes.choose_base(root)
    for rev in filter(None, (base, head)):
        try:
            changes.git(["rev-parse", "--verify", "--quiet", rev + "^{commit}"], root)
        except changes.UserError:
            raise changes.UserError("no commit, branch, tag or file called %r" % rev)
    os.makedirs(old_root), os.makedirs(new_root)
    changes.export(root, base, old_root)
    if head:
        changes.export(root, head, new_root)
    else:
        changes.export_working_tree(root, new_root)
    for copied in [old_root, new_root][:2 if head else 1]:
        changes.unpack_lfs(copied, root)
    if args.all:
        files = named_files(args, root, new_root)
    else:
        files = changes.changed_files(root, base, head)
    return Job(old_root, new_root, files, said or "%s against %s" % (head or "the working tree", base), root, args.only,
               changes.hidden_files(root) if not head else [], originals=(os.path.realpath(root),) * 2)


def run(args):
    if args.write_tests:
        check_target(args)
    folder = os.path.realpath(tempfile.mkdtemp(prefix="notarefactor-"))
    try:
        with open(os.path.join(folder, ".gitignore"), "w") as f:
            f.write("*\n")  # TMPDIR may lead into the very project that is compared
        if args.base and args.head and args.base.partition(":")[0].endswith(".py"):
            job = two_files(args, folder)
        elif args.base and args.head and os.path.isdir(args.base) and os.path.isdir(args.head):
            job = two_folders(args, folder)
        else:
            job = from_git(args, folder)
        old_python, new_python = (interpreter(p or args.python or find_python(job.root))
                                  for p in (args.old_python, args.new_python))
        options = engine.Options(runs=args.runs, seconds=args.seconds, seed=args.seed, jobs=args.jobs, old_python=old_python,
                                 new_python=new_python, sandbox=not args.no_sandbox, originals=job.originals)
        units, rests, notes = changes.plan(job.old_root, job.new_root, job.files, job.only, everything=bool(args.all), named=job.named)
        loud = not (args.json or args.markdown) and sys.stderr.isatty()
        todo = sum(1 for u in units if not u.same_code)
        done = []

        def progress(result):
            done.append(result)
            sys.stderr.write("\r\033[K%d/%d %s" % (len(done), todo, result.unit.name))
            sys.stderr.flush()

        wall = engine.sandbox_name() if options.sandbox else None
        if (todo or rests) and not wall:
            print("notarefactor: no system sandbox in use; side effects are only blocked inside Python.", file=sys.stderr)
        results = engine.check(job.old_root, job.new_root, units, options, progress if loud else None, rests)
        notes = list(job.notes) + [n for rest in rests for n in changes.settle(rest)] + notes
        if loud and done:
            sys.stderr.write("\r\033[K")
        saved = True
        if args.write_tests:
            text = report.tests(results, lambda pieces: engine.try_tests(job.old_root, job.new_root, results, pieces, options))
            saved = write_tests(args.write_tests, text, args.overwrite)
        return results, notes, job.against, wall, saved
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def exit_code(results, notes, strict=False):
    verdicts, kinds = {r.verdict for r in results}, {n.kind for n in notes}
    if engine.DIFFERENT in verdicts or Note.DIFFERS in kinds:
        return 1
    open_ = verdicts & {engine.WEAK, engine.UNTESTED} or Note.OPEN in kinds
    if strict and (open_ or engine.INTERNAL in verdicts or kinds - {Note.ASIDE}):
        return 1
    # A file that could not even be looked at is never fine, and neither is a missing name that another file imports.
    # Otherwise it is enough that something was settled.
    if Note.BROKEN in kinds or open_ and not verdicts & {engine.SAME, engine.INTERNAL}:
        return 2
    return 0


def stop(_signal, _frame):
    """Being told to stop is no reason to leave copies of a project behind."""
    sys.exit(143)


def main(argv=None):
    args = parser().parse_args(argv)
    sys.setrecursionlimit(max(sys.getrecursionlimit(), 5000))  # a long chain of "elif" or "+" is a deep tree, see changes.read
    threading.stack_size(64 << 20)
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, stop)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")  # a terminal that knows only ASCII is no reason to stop
    try:
        return tell(args, *run(args))
    except changes.UserError as e:
        print("notarefactor: %s" % e, file=sys.stderr)
    except KeyboardInterrupt:
        return 130
    except Exception:  # exit code 1 would say that the behaviour changed
        traceback.print_exc()
        print("notarefactor: this is a mistake in notarefactor itself, so nothing was settled.", file=sys.stderr)
    return 2


def tell(args, results, notes, against, wall, saved):
    if args.json:
        print(json.dumps(dict(report.as_dict(results, notes, against), sandbox=wall), indent=2, ensure_ascii=False))
    elif args.markdown:
        print(report.markdown(results, notes, against))
    else:
        print("Comparing %s.\n" % against)
        print(report.text(results, notes, report.wants_color(sys.stdout)))
    return exit_code(results, notes, args.strict) if saved else 2
