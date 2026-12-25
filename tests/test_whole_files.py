"""Changes to whole files, see whole_files.diff. Whatever changed is compared or named: silence is the worst answer."""
import concurrent.futures
import json
import os
import re
import sys
import unittest

from helper import Case

RIGHT = {
    "different": lambda changed, said: changed is True,
    "open": lambda changed, said: changed is not False,
    "named": lambda changed, said: said,
    "quiet": lambda changed, said: changed is False,
    "not true": lambda changed, said: changed is not True,
}


def cases():
    """(the right answer, name, {file: [lines of the old version, lines of the new one], None where there is no such file})"""
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "whole_files.diff"), encoding="utf-8") as f:
        parts = re.split(r"^diff ", re.sub(r"^#.*\n", "", f.read(), flags=re.M), flags=re.M)[1:]
    for part in parts:
        title, *lines = part.rstrip("\n").split("\n")
        right, name = title.split(": ", 1)
        files, sides = {}, None
        for line in lines:
            if line[:4] in ("@@@ ", "+++ ", "--- "):
                sides = files[line[4:]] = [None if line[0] == "+" else [], None if line[0] == "-" else []]
            for side in {" ": (0, 1), "-": (0,), "+": (1,)}.get(line[:1], ()) if line[:4] not in ("+++ ", "--- ") else ():
                sides[side].append(line[1:])
        yield right, name, files


class WholeFiles(Case):
    def answer(self, number, files):
        for file, sides in files.items():
            for side, lines in zip(("old", "new"), sides):
                os.makedirs(os.path.join(self.dir, str(number), side), exist_ok=True)
                if lines is not None:
                    self.write("%d/%s/%s" % (number, side, file), "".join(line + "\n" for line in lines))
        done = self.tool("old", "new", "--json", "--runs", "500", "--seconds", "3", cwd=os.path.join(self.dir, str(number)))
        return json.loads(done.stdout) if done.stdout and "Traceback" not in done.stderr else done.stderr

    def test_every_change_gets_its_answer(self):
        todo = [(right, name, files) for right, name, files in cases()
                if sys.version_info >= tuple(map(int, (re.findall(r"\((\d+)\.(\d+)\+\)", name) or [(3, 0)])[0]))]
        self.assertGreater(len(todo), 200)
        with concurrent.futures.ThreadPoolExecutor(min(6, os.cpu_count() or 2)) as pool:
            answers = pool.map(self.answer, range(len(todo)), [files for _, _, files in todo])
            for (right, name, _), answer in zip(todo, answers):
                with self.subTest(change=name):
                    self.assertIsInstance(answer, dict, answer)
                    said = answer["other_changes"] or [f for f in answer["functions"] if f["verdict"] != "identical"]
                    self.assertTrue(RIGHT[right](answer["behavior_changed"], said), "should be %s, but: %s" % (right, json.dumps(
                        [answer["behavior_changed"], answer["functions"], answer["other_changes"]], indent=1)))


if __name__ == "__main__":
    unittest.main()
