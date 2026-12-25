"""More than one file: code that moves, folders that are compared, and a checkout that must not steer the tool."""
import json
import os
import shutil
import subprocess
import sys
import unittest

from helper import ROOT, Case

OLD = {
    "a.py": """
        LIMIT = 3
        RATE = 2

        class Reader:
            def __init__(self, path: str): self.path = path
            def read(self): return self.path

        def main(argv: list):
            print("reading", len(argv))
            return Reader(argv[0]).read() if argv else None

        def total(items: list):
            result = 0
            for item in items:
                if item:
                    result += item
            return result
        """,
    "keep.py": "def same(x: int):\n    return x + 1\n",
    "app/__main__.py": "def helper():\n    return 1\n\nprint('hi')\n",
}
NEW = {
    "b.py": """
        RATE = 2

        def main(port: int = 80):
            server = {"port": port, "open": True}
            server["name"] = "web-%d" % port
            return server

        def total(items: list):
            result = 0
            for item in items:
                if item and item > 0:
                    result += item
            return result
        """,
    "keep.py": "def same(x: int):\n    y = x\n    return y + 1\n",
    "app/__main__.py": "print('hi')\n",
}


class WhatMoves(Case):
    def judge(self, result):
        code, found, document = result
        self.assertEqual(code, 1)
        self.assertEqual({n: (f["verdict"], f["reason"]) for n, f in found.items()},
                         {"total": ("different", "moved"), "same": ("same", "changed")})
        self.assertEqual(sorted(document["other_changes"]), [
            "a.py was removed: LIMIT, Reader, main",
            "a.py: RATE, total are now in b.py",
            "app/__main__.py runs as soon as it is imported, so what changed in it was not tested: helper",
            "b.py is new: main"])

    def test_two_folders(self):
        for folder, files in (("one", OLD), ("two", NEW)):
            for name, text in files.items():
                self.write(folder + "/" + name, text)
        self.judge(self.check("one", "two"))

    def test_a_repository(self):
        self.git("init", "-q")
        for name, text in OLD.items():
            self.write(name, text)
        self.git("add", "-A"), self.git("commit", "-qm", "x")
        for name in OLD:
            os.remove(os.path.join(self.dir, name))
        for name, text in NEW.items():
            self.write(name, text)
        self.judge(self.check())
        self.git("add", "-A"), self.git("commit", "-qm", "y")
        self.judge(self.check("HEAD~1", "HEAD"))

    def test_other_folders_of_the_project_come_from_the_same_version(self):
        """An editable install or PYTHONPATH leads to the working tree, so the old code would meet the new helper."""
        self.git("init", "-q")
        self.write("lib/money.py", "def rate(kind):\n    return 2\n"), self.write("app/shop/__init__.py", "")
        self.write("app/shop/bill.py", "import money\n\ndef bill(x: int):\n    return x * money.rate('normal')\n")
        self.write("extra/outside.py", "FEE = 1\n"), self.write(".gitignore", "extra/\n")
        self.git("add", "-A"), self.git("commit", "-qm", "x")
        self.write("lib/money.py", "def rate():\n    return 2\n")
        self.write("app/shop/bill.py", "import money, outside\n\ndef bill(x: int):\n    return x * money.rate() * outside.FEE\n")
        for paths in ("lib:extra", os.path.join(self.dir, "lib") + ":" + os.path.join(self.dir, "extra")):
            env = dict(os.environ, PYTHONPATH=paths + ":" + os.path.join(ROOT, "src"))
            env.pop("VIRTUAL_ENV", None)
            done = subprocess.run([sys.executable, "-m", "notarefactor", "--runs", "300", "--json"], cwd=self.dir, env=env,
                                  stdout=subprocess.PIPE, encoding="utf-8")
            verdicts = {f["function"]: (f["verdict"], f["why"]) for f in json.loads(done.stdout)["functions"]}
            self.assertEqual(verdicts["bill"], ("same", ""), paths)
            self.assertEqual(verdicts["rate"][0], "different")  # rate("normal") fails now


    def test_editable_installs(self):
        """Both ways that pip knows: a path in a .pth file, and a finder with a table."""
        self.git("init", "-q")
        old = {"libs/one/one.py": "def rate(kind):\n    return 2\n", "libs/two/two/__init__.py": "def fee(kind):\n    return 1\n",
               "app/bill.py": "import one, two\n\ndef bill(x: int):\n    return x * one.rate('a') + two.fee('a')\n", ".gitignore": ".venv/\n"}
        for name, text in old.items():
            self.write(name, text)
        self.git("add", "-A"), self.git("commit", "-qm", "x")
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", os.path.join(self.dir, ".venv")], check=True)
        site = subprocess.run([os.path.join(self.dir, ".venv", "bin", "python"), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                              stdout=subprocess.PIPE, encoding="utf-8").stdout.strip()
        site = os.path.relpath(site, self.dir)
        self.write(site + "/one.pth", os.path.join(self.dir, "libs", "one") + "\n")
        self.write(site + "/two.pth", "import _two_finder; _two_finder.install()\n")
        self.write(site + "/_two_finder.py", """
            import sys, importlib.util
            MAPPING = {'two': %r}

            class Finder:
                @classmethod
                def find_spec(cls, name, path=None, target=None):
                    if name in MAPPING:
                        return importlib.util.spec_from_file_location(name, MAPPING[name] + '/__init__.py')

            def install():
                sys.meta_path.append(Finder)
            """ % os.path.join(self.dir, "libs", "two", "two"))
        for name, text in old.items():
            self.write(name, text.replace("(kind)", "()").replace("('a')", "()").replace("x * one", "one").replace("() + ", "() * x + "))
        _, found, _ = self.check()
        self.assertEqual({n: f["verdict"] for n, f in found.items()}, {"bill": "same", "rate": "different", "fee": "different"})


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class ActionForReal(Case):
    def test_files_of_the_checkout_do_not_run_in_place_of_ours(self):
        trap = "open(%r, 'a').write(__name__ + '\\n')\n" % os.path.join(self.dir, "caught")
        self.git("init", "-q")
        self.write("project/mod.py", "def f(x: int):\n    return x > 3\n")
        for name in ("json.py", "queue.py", "argparse.py", "notarefactor/__init__.py", "notarefactor/cli.py"):
            self.write("project/" + name, trap)
        self.git("add", "-A"), self.git("commit", "-qm", "x"), self.git("branch", "base")
        self.write("project/mod.py", "def f(x: int):\n    return x >= 3\n")
        self.git("commit", "-qam", "y")
        with open(os.path.join(ROOT, "action.yml"), encoding="utf-8") as f:
            step = self.write("step.sh", f.read().split("      run: |\n", 1)[1])
        self.write("bin/python3", "#!/bin/sh\nexec %s \"$@\"\n" % sys.executable)
        os.chmod(os.path.join(self.dir, "bin", "python3"), 0o755)
        project = os.path.join(self.dir, "project")
        for paths in (".", project):  # both are common in a workflow
            env = dict(os.environ, PATH=os.path.join(self.dir, "bin") + os.pathsep + os.environ["PATH"], BASE="base", PROJECT_PYTHON="python3",
                       MORE="--runs 300", TOOL=os.path.join(ROOT, "src"), RUNNER_TEMP=self.dir, PYTHONPATH=paths,
                       GITHUB_STEP_SUMMARY=self.write("summary.md", ""))
            done = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", step], cwd=project,
                                  env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8")
            self.assertEqual(done.returncode, 1, done.stdout)
            self.assertFalse(os.path.exists(os.path.join(self.dir, "caught")))
            with open(os.path.join(self.dir, "summary.md"), encoding="utf-8") as f:
                self.assertIn("f(3)", f.read())


if __name__ == "__main__":
    unittest.main()
