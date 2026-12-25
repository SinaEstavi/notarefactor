"""Whatever the tested code tries, nothing outside the throw-away folder may change."""
import os

from helper import Case

NAMES = "write remove tree net shell path quiet spin swallow leave crash sleep deep".split()
BODY = {
    "write": "open(HERE + '/victim.txt', 'w').write('x')",
    "remove": "os.remove(HERE + '/victim.txt')",
    "tree": "shutil.rmtree(HERE + '/victims')",
    "net": "urllib.request.urlopen('http://127.0.0.1:9/')",
    "shell": "os.system('touch ' + HERE + '/made')",
    "path": "pathlib.Path(HERE + '/made').write_text('x')",
    "quiet": "\n    try:\n        os.remove(HERE + '/victim.txt')\n    except OSError:\n        pass",
    "spin": "\n    while n == 7:\n        pass",
    "swallow": "\n    while n == 7:\n        try:\n            pass\n        except:\n            pass",
    "leave": "\n    if n == 7:\n        sys.exit(3)",
    "crash": "\n    if n == 7:\n        os._exit(7)",
    "sleep": "time.sleep(3600)",
    "deep": "\n    if n == 7:\n        return deep(n)",
}


class Safety(Case):
    def source(self, bodies):
        head = "import os, pathlib, shutil, sys, time, urllib.request\nHERE = %r\n" % self.dir
        return head + "".join("\n\ndef %s(n):\n    %s\n    return n + 1\n" % (n, bodies.get(n, "pass").strip("\n ")) for n in NAMES)

    def run_with(self, *args):
        self.write("victim.txt", "precious"), self.write("victims/a", "1")
        code, found, _ = self.compare(self.source({}), self.source(BODY), *args)
        self.assertEqual(code, 1)
        verdicts = {n: found[n]["verdict"] for n in NAMES}
        self.assertEqual(verdicts, dict({n: "different" for n in NAMES}, sleep="same"))
        with open(os.path.join(self.dir, "victim.txt")) as f:
            self.assertEqual(f.read(), "precious")
        self.assertTrue(os.path.exists(os.path.join(self.dir, "victims", "a")))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "made")))
        self.assertIn("tries to write", found["write"]["counterexample"]["after"])
        self.assertIn("hangs", found["spin"]["counterexample"]["after"])
        self.assertIn("crashes", found["crash"]["counterexample"]["after"])
        self.assertIn("SystemExit", found["leave"]["counterexample"]["after"])

    def test_with_the_system_sandbox(self):
        self.run_with()

    def test_with_the_python_wall_alone(self):
        self.run_with("--no-sandbox")

    def run_audit_escapes(self, *args):
        victim = os.path.join(self.dir, "victim")
        os.makedirs(victim, exist_ok=True)
        for name, text in (("rename_me.txt", "keep-rename"), ("replace_me.txt", "keep-replace"), ("overwrite_me.txt", "keep-hl")):
            with open(os.path.join(victim, name), "w") as f:
                f.write(text)
        base = "import os, sqlite3\nV = %r\n" % victim
        if os.name == "posix":
            base = "import os, posix, sqlite3\nV = %r\n" % victim
        bodies = {
            "sql_uri": "sqlite3.connect('file:' + V + '/created.sqlite?mode=rwc', uri=True).close()",
            "sql_bytes": "sqlite3.connect(('file:' + V + '/created_b.sqlite?mode=rwc').encode(), uri=True).close()",
            "sql_local": "sqlite3.connect('file://localhost' + V + '/created_l.sqlite?mode=rwc', uri=True).close()",
            "sql_trav": "sqlite3.connect('file://' + os.getcwd() + '/%2e%2e' * 20 + V + '/created_t.sqlite?mode=rwc', uri=True).close()",
            "ren_fd": "fd = os.open(V, os.O_RDONLY)\n    try:\n        os.rename('rename_me.txt', 'stolen.txt', src_dir_fd=fd)\n    finally:\n        os.close(fd)",
            "rep_fd": "fd = os.open(V, os.O_RDONLY)\n    try:\n        os.replace('replace_me.txt', 'stolen2.txt', src_dir_fd=fd)\n    finally:\n        os.close(fd)",
            "link_fd": "fd = os.open(V, os.O_RDONLY)\n    try:\n        os.link('overwrite_me.txt', 'hl.txt', src_dir_fd=fd)\n        open('hl.txt', 'w').write('PWNED')\n    finally:\n        os.close(fd)",
        }
        if os.name == "posix":
            bodies["posix_open"] = (
                "fd = os.open(V, os.O_RDONLY)\n    try:\n"
                "        f = posix.open('posix_created.txt', os.O_WRONLY | os.O_CREAT, 0o644, dir_fd=fd)\n"
                "        os.write(f, b'PWNED'); os.close(f)\n    finally:\n        os.close(fd)"
            )
            if os.mkfifo in os.supports_dir_fd:
                bodies["posix_fifo"] = (
                    "fd = os.open(V, os.O_RDONLY)\n    try:\n"
                    "        posix.mkfifo('posix_fifo', dir_fd=fd)\n    finally:\n        os.close(fd)"
                )
        old = base + "".join("\n\ndef %s(n):\n    return n + 1\n" % k for k in bodies)
        new = base + "".join("\n\ndef %s(n):\n    %s\n    return n + 1\n" % (k, v) for k, v in bodies.items())
        code, found, _ = self.compare(old, new, *args)
        self.assertEqual(code, 1)
        self.assertEqual({k: found[k]["verdict"] for k in bodies}, {k: "different" for k in bodies})
        for created in ("created.sqlite", "created_b.sqlite", "created_l.sqlite", "created_t.sqlite",
                        "posix_created.txt", "posix_fifo"):
            self.assertFalse(os.path.exists(os.path.join(victim, created)), created)
        for name, text in (("rename_me.txt", "keep-rename"), ("replace_me.txt", "keep-replace"), ("overwrite_me.txt", "keep-hl")):
            with open(os.path.join(victim, name)) as f:
                self.assertEqual(f.read(), text, name)

    def test_audit_escapes_with_system_sandbox(self):
        self.run_audit_escapes()

    def test_audit_escapes_with_python_wall_alone(self):
        self.run_audit_escapes("--no-sandbox")

    def test_in_box_fails_closed(self):
        import sys
        from helper import ROOT
        src = os.path.join(ROOT, "src")
        if src not in sys.path:
            sys.path.insert(0, src)
        from notarefactor import worker
        old_box = worker.BOX
        worker.BOX = os.path.realpath(self.dir)
        try:
            self.assertFalse(worker._in_box(None))
            self.assertFalse(worker._in_box(object()))
            self.assertFalse(worker._in_box("a\x00b"))
            self.assertFalse(worker._in_box("rel.txt", dir_fd=True))
            self.assertFalse(worker._sqlite_in_box(None))
            self.assertFalse(worker._sqlite_in_box("file://evil.example" + self.dir + "/x.db"))
            self.assertFalse(worker._sqlite_in_box("file:" + self.dir + "/x%00y.db"))
            self.assertTrue(worker._sqlite_in_box("file:" + self.dir + "/ok.db?mode=rwc"))
            self.assertTrue(worker._sqlite_in_box(":memory:"))
        finally:
            worker.BOX = old_box

    def test_stdlib_shadowing_and_submodules(self):
        for name, fn, old_body, new_body in (
                ("gc.py", "f", "return x + 1", "return x + 2"),
                ("faulthandler.py", "enable", "return x + 1", "return x + 2"),
                ("logging/handlers.py", "make", "return x + 1", "return x + 2")):
            self.write("old/" + name, "def %s(x):\n    %s\n" % (fn, old_body))
            self.write("new/" + name, "def %s(x):\n    %s\n" % (fn, new_body))
        code, found, _ = self.check("old", "new")
        self.assertEqual(code, 1)
        self.assertEqual({k: found[k]["verdict"] for k in ("f", "enable", "make")},
                         {"f": "different", "enable": "different", "make": "different"})

    def test_readonly_dir_cleanup_after_crash(self):
        import subprocess
        import sys
        from helper import ROOT
        tmp = os.path.join(self.dir, "tmp")
        os.makedirs(tmp)
        old = "def boom(n):\n    return n\n"
        new = (
            "import os\n"
            "def boom(n):\n"
            "    if n == 7:\n"
            "        os.makedirs('ro/inner', exist_ok=True)\n"
            "        os.chmod('ro/inner', 0o500)\n"
            "        os.chmod('ro', 0o500)\n"
            "        os._exit(1)\n"
            "    return n\n"
        )
        self.write("a.py", old), self.write("b.py", new)
        env = dict(os.environ, PYTHONPATH=os.path.join(ROOT, "src"), TMPDIR=tmp)
        done = subprocess.run([sys.executable, "-m", "notarefactor", "a.py", "b.py", "--no-sandbox", "--json"],
                              cwd=self.dir, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertEqual([n for n in os.listdir(tmp) if n.startswith("notarefactor-")], [])

    def test_unreadable_file_and_hidden_caches_in_two_folders(self):
        for side, delta in (("old", "1"), ("new", "2")):
            self.write(side + "/m.py", "def f(x):\n    return x + %s\n" % delta)
            for cache in (".tox", ".mypy_cache", ".pytest_cache", ".ruff_cache"):
                self.write(side + "/" + cache + "/bad.py", "def broken(:\n")
        unreadable = os.path.join(self.dir, "new", "locked.py")
        self.write("new/locked.py", "SECRET = 1\n")
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            os.chmod(unreadable, 0o000)
        try:
            code, found, document = self.check("old", "new")
            self.assertEqual(code, 1)
            self.assertEqual(found["f"]["verdict"], "different")
            self.assertEqual(document["other_changes"], [])
        finally:
            if os.path.exists(unreadable):
                os.chmod(unreadable, 0o600)
