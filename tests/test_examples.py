"""The ten refactors in examples/ look right and are all wrong."""
import os
import shutil

from helper import Case, ROOT


class Examples(Case):
    def test_every_one_is_caught_and_the_generated_tests_hold_the_old_behaviour(self):
        old, new = (os.path.join(ROOT, "examples", "looks_right_%s.py" % side) for side in ("old", "new"))
        tests = os.path.join(self.dir, "test_generated.py")
        code, found, document = self.check(old, new, "--write-tests", tests)
        self.assertEqual(code, 1)
        self.assertEqual({name: f["verdict"] for name, f in found.items()}, {name: "different" for name in found})
        self.assertEqual(len(found), 10)
        self.assertTrue(document["behavior_changed"])
        for side, expected in ((old, "pass"), (new, "fail")):
            root = os.path.join(self.dir, expected)
            os.makedirs(root)
            shutil.copy(side, os.path.join(root, "looks_right_new.py"))
            results = self.run_generated(tests, root)
            self.assertGreaterEqual(len(results), 10)
            self.assertEqual({n: r.split()[0] for n, r in results.items()}, {n: expected for n in results})
