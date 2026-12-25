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
