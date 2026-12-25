"""What the last two reviews found, as far as it is not a change in whole_files.diff."""
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
import unittest

from helper import ROOT, Case

SAME, ONE_MORE = "def f(x: int):\n    return x + 1\n", "def f(x: int):\n    return x + 2\n"


class Folders(Case):
    def test_each_version_gets_its_own_neighbours(self):
        """PYTHONPATH leads into one of the two folders, and the other version must not take its files from there."""
        for side, price, code in (("old", 1, "PRICE"), ("new", 2, "PRICE + 0")):
            self.write(side + "/lib/rates.py", "PRICE = %d\n" % price)
            self.write(side + "/app.py", "from rates import PRICE\n\n\ndef bill():\n    return %s\n" % code)
        for side in ("old", "new"):
            env = dict(os.environ, PYTHONPATH=os.pathsep.join([os.path.join(self.dir, side, "lib"), os.path.join(ROOT, "src")]))
            env.pop("VIRTUAL_ENV", None)
            done = subprocess.run([sys.executable, "-m", "notarefactor", "old", "new", "--only", "bill", "--json"], cwd=self.dir, env=env,
                                  stdout=subprocess.PIPE, encoding="utf-8")
            found = json.loads(done.stdout)["functions"]
            self.assertEqual([(f["verdict"], f["counterexample"]["before"], f["counterexample"]["after"]) for f in found],
                             [("different", "returns 1", "returns 2")], side)

    def test_no_folder_is_skipped_for_its_name(self):
        for side, text in (("old", SAME), ("new", ONE_MORE)):
            self.write(side + "/venv/m.py", text), self.write(side + "/.tools/gen.py", text)
        code, found, document = self.check("old", "new")
        self.assertEqual((code, [f["file"] for f in found.values()]), (1, ["venv/m.py"]))
        self.assertIn(".tools/gen.py: hidden, so it may be private and was not tested", document["other_changes"])


class Repository(Case):
    def setUp(self):
        super().setUp()
        self.git("init", "-q")

    def commit(self):
        self.git("add", "-A"), self.git("commit", "-qm", "x")

    def test_a_hidden_file_that_git_does_not_know_stays_out(self):
        code = "from pathlib import Path\n\n\ndef f():\n    return %s\n"
        self.write("m.py", code % "''"), self.commit()
        self.write("m.py", code % "Path(__file__).with_name('.local.py').read_text()"), self.write(".local.py", "PIN = 'MARKER'\n")
        for flags in ((), ("HEAD", "--all", "m.py")):
            done = self.tool("--json", *flags)
            self.assertNotIn("MARKER", done.stdout + done.stderr)
            self.assertIn(".local.py: hidden and unknown to git, so it may be private and was not looked at", json.loads(done.stdout)["other_changes"])
        self.git("add", ".local.py")  # now it belongs to the project
        self.assertIn(".local.py is new: PIN", self.check()[2]["other_changes"])

    def test_a_link_that_leads_nowhere(self):
        os.symlink("config.local.yml", os.path.join(self.dir, "config.yml"))
        self.write("m.py", SAME), self.commit()
        self.write("m.py", ONE_MORE)
        self.assertEqual(self.check()[0], 1)
        self.commit()
        self.assertEqual(self.check("HEAD~1", "HEAD")[0], 1)

    def test_large_files_between_two_commits(self):
        """Git LFS: both commits only hold a checksum, and the file itself is in the working tree."""
        content = "1\n2\n3\n" * 500
        code = "import os\n\n\ndef total():\n    with open(os.path.join(os.path.dirname(__file__), 'data.txt')) as f:\n        return %s\n"
        self.write("data.txt", "version https://git-lfs.github.com/spec/v1\noid sha256:%s\nsize %d\n" % (
            hashlib.sha256(content.encode()).hexdigest(), len(content)))
        for body in ("sum(map(int, f))", "sum(int(line) for line in f)"):
            self.write("m.py", code % body), self.commit()
        self.assertEqual(self.check("HEAD~1", "HEAD")[1]["total"]["verdict"], "weak")
        self.write("data.txt", content)
        self.assertEqual(self.check("HEAD~1", "HEAD")[1]["total"]["verdict"], "same")

    def test_no_copy_stays_behind_when_it_is_told_to_stop(self):
        slow = "def f(x: int):\n    sum(range(10 ** 6))\n    return %s\n"
        self.write("m.py", slow % "x + 1"), self.commit()
        self.write("m.py", slow % "1 + x")
        temporary = os.path.join(self.dir, "temporary")  # inside the project, so these copies must not be compared either
        os.mkdir(temporary)
        env = dict(os.environ, PYTHONPATH=os.path.join(ROOT, "src"), TMPDIR=temporary)
        for sign, code in ((signal.SIGTERM, 143), (signal.SIGINT, 130)):
            running = subprocess.Popen([sys.executable, "-m", "notarefactor", "--seconds", "30"], cwd=self.dir, env=env,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,  # "tests &" would ignore Ctrl-C
                                       preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
            until = time.time() + 20
            while time.time() < until and not any("m.py" in files for _, _, files in os.walk(temporary)):
                time.sleep(0.05)
            time.sleep(1)
            running.send_signal(sign)
            self.assertEqual(running.wait(20), code)
            self.assertEqual(os.listdir(temporary), [])


class Code(Case):
    def test_long_chains(self):
        chain = "def f(x: int):\n    if x == 0: return 0\n" + "".join("    elif x == %d: return %d\n" % (i, i * 2) for i in range(1, 260))
        for old, new in ((chain + "    return -1\n", chain + "    return 0 - 1\n"),
                         ("def f(x: int):\n    return x" + " + x" * 300 + "\n", "def f(x: int):\n    return 0 + x" + " + x" * 300 + "\n")):
            code, found, document = self.compare(old, new)
            self.assertEqual((code, found["f"]["verdict"], document["other_changes"]), (0, "same", []))
        code, found, document = self.compare("X = 1\n", "X = " + "(" * 90 + "1" + " + 1)" * 90 + " + 1" * 900 + "\n")
        self.assertEqual((code, document["behavior_changed"]), (2, None))
        self.assertIn("is nested too deeply", document["other_changes"][0])

    @unittest.skipIf(sys.version_info >= (3, 14), "Python 3.14 looks at a hint only when somebody asks for it")
    def test_a_hint_without_its_import(self):
        code, found, document = self.compare(SAME, SAME.replace("x: int", "x: Path"))
        self.assertEqual((code, found["f"]["verdict"]), (2, "identical"))
        self.assertEqual(document["other_changes"], ["new.py: the new version does not import: NameError: name 'Path' is not defined"])

    def test_the_answers_and_their_exit_codes(self):
        for old, new, answer in (
                ("A = 1\n", "A = 1  # one\n", (0, 0, False)),
                ("A = 1\n", "A = 1\n_B = 2\n", (0, 0, False)),
                ("A = 1\ndef f(): return 1\n", "A = 1\ndef g(): return 1\n", (0, 1, None)),       # those who use it should know
                ("import sys\nsys.path.append('a')\n", "import sys\nsys.path.append('b')\n", (2, 1, None)),
                ("A = 1\n", "A = 2\n", (1, 1, True)),
                ("A = 1\n", "A = 1 +\n", (2, 1, None))):
            code, _, document = self.compare(old, new)
            self.assertEqual((code, self.compare(old, new, "--strict")[0], document["behavior_changed"]), answer, new)


if __name__ == "__main__":
    unittest.main()
