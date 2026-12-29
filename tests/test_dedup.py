"""Exercise the library scanner with synthetic local footage only."""
import csv
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

try:
    import av
    import numpy as np
    from scipy.spatial import cKDTree
except ImportError:
    av = np = None


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "dedup.py"
FPS = 24


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


@unittest.skipUnless(av and np is not None, "Requires PyAV, NumPy and SciPy")
class DedupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="dedup test ")
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.root = self.work / "raw"
        self.root.mkdir()
        self.counts = {}

    def clip(self, name, ids, crf=14, pattern=None, rate=FPS):
        path = self.root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        with av.open(str(path), "w") as output:
            stream = output.add_stream("libx264", rate=rate)
            stream.width, stream.height, stream.pix_fmt = 128, 96, "yuv420p"
            stream.options = {"crf": str(crf), "preset": "ultrafast", "threads": "1"}
            for i in ids:
                # Each ID gives the same high-contrast pattern across encodes.
                grid = np.random.default_rng(i).integers(16, 236, (12, 16), dtype=np.uint8)
                pixels = grid.repeat(8, axis=0).repeat(8, axis=1)
                frame = av.VideoFrame.from_ndarray(pattern(i) if pattern else pixels, format="gray")
                output.mux(stream.encode(frame))
            output.mux(stream.encode())
        self.counts[path] = len(ids)
        return path

    def log(self, name, *rows):
        path = self.work / name
        with path.open("w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["hash", "start", "end"])
            writer.writerows(rows)
        return path

    def invoke(self, dest, *options, roots=()):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), self.root, *roots, "--cache", self.work / "cache",
             "--out", self.work / dest, *options],
            cwd=self.work, capture_output=True, encoding="utf-8", errors="replace", timeout=90,
        )

    def scan(self, dest, *options, status="ok"):
        run = self.invoke(dest, *options)
        self.assertEqual(run.returncode == 0, status == "ok", run.stderr + run.stdout)
        out = self.work / dest
        report = json.loads((out / "summary.json").read_text(encoding="utf-8-sig"))
        self.assertEqual(report["status"], status, report)
        if status != "ok":
            return
        self.assertEqual(report["frames"], sum(self.counts.values()))
        self.assertEqual(report["files"], len(self.counts))
        kept = read_csv(out / "usable.csv")
        skipped = read_csv(out / "excluded.csv")
        self.assertTrue(all(row["reason"] for row in skipped))

        def indices(rows, path):
            return [i for row in rows if Path(row["file"]) == path
                    for i in range(int(row["start_frame"]), int(row["end_frame_exclusive"]))]

        for path, count in self.counts.items():
            self.assertEqual(sorted(indices(kept + skipped, path)), list(range(count)))
        return report, {p: set(indices(skipped, p)) for p in self.counts}

    def test_file_copy_read_only_cache_and_no_overwrite(self):
        src = self.clip("a.mp4", range(48))
        copy = self.root / "b.mp4"
        shutil.copyfile(src, copy)
        self.counts[copy] = 48
        original = digest(src)
        _, excluded = self.scan("first")
        self.assertEqual(sorted(map(len, excluded.values())), [0, 48])
        old = (self.work / "first" / "summary.json").read_bytes()
        self.assertNotEqual(self.invoke("first").returncode, 0)
        self.assertEqual((self.work / "first" / "summary.json").read_bytes(), old)
        cached, again = self.scan("cached")
        self.assertEqual(cached["decoded_files"], 0)
        self.assertEqual(again, excluded)
        self.assertEqual([digest(src), digest(copy)], [original, original])
        self.clip("b.mp4", range(100, 160))
        updated, unique = self.scan("updated")
        self.assertEqual(updated["decoded_files"], 1)
        self.assertFalse(any(unique.values()))

    def test_reencoded_excerpt_retains_both_unique_ends(self):
        self.clip("a.mp4", range(96))
        other = self.clip("nested/b.mp4", [*range(200, 224), *range(12, 60), *range(300, 324)], 25)
        _, excluded = self.scan("partial")
        self.assertTrue(set(range(26, 70)) <= excluded[other] <= set(range(24, 72)))

    def test_same_file_repeat_after_distinct_section(self):
        clip = self.clip("loop.mp4", [*range(72), *range(48)])
        _, excluded = self.scan("loop")
        self.assertTrue(set(range(74, 118)) <= excluded[clip] <= set(range(72, 120)))

    def test_slow_motion_brightness_and_different_frame_rates(self):
        def square(i, boost=0):
            pixels = np.full((96, 128), 60+boost, dtype=np.uint8)
            x = i // 3
            pixels[35:64, x:x+18] = 210+boost
            return pixels

        a = self.clip("a.mp4", range(150), 0, square, 30)
        b = self.clip("b.mp4", range(150), 0, lambda i: square(i, 3), 30)
        c = self.clip("c.mp4", [i*30//24 for i in range(120)], 0, square)
        _, excluded = self.scan("slow")
        self.assertFalse(excluded[a])
        self.assertEqual(len(excluded[b]), 150)
        self.assertEqual(len(excluded[c]), 120)

    def test_static_similar_scenes_need_review(self):
        self.clip("a.mp4", [55]*48)
        self.clip("b.mp4", [55]*48, 20)
        report, excluded = self.scan("still")
        self.assertFalse(any(excluded.values()))
        self.assertGreater(report["review_runs"], 0)

    def test_history_on_duplicate_transfers_to_original(self):
        original = self.clip("a.mp4", range(72))
        excerpt = self.clip("b.mp4", range(12, 60), 23)
        used = self.log("past.csv", (digest(excerpt), .5, 1))
        _, excluded = self.scan("strict", "--history", used)
        self.assertEqual(excluded[original], set(range(24, 36)))
        report, marked = self.scan("reuse", "--history", used, "--allow-history")
        self.assertFalse(marked[original])
        self.assertEqual(len(marked[excerpt]), 48)
        self.assertGreater(report["history_frames"], 0)

    def test_history_and_shot_gate(self):
        key = digest(self.clip("original.mp4", range(96)))
        used = self.log("past.csv", (key, 1, 2))
        used2 = self.log("recent.csv", (key, 1.5, 2.5))
        good = self.log("good.csv", (key, 0, 1), (key, 2.5, 4))
        _, excluded = self.scan("accepted", "--history", used, "--history", used2, "--shots", good)
        self.assertEqual(next(iter(excluded.values())), set(range(24, 60)))
        for name, rows in [("reuse", [(key, 0, 1.1)]), ("unknown", [("0" * 64, 0, 1)]),
                           ("overlap", [(key, 2, 3), (key, 2.9, 4)])]:
            with self.subTest(name=name):
                shots = self.log(name + ".csv", *rows)
                self.scan(name, "--history", used, "--shots", shots, status="blocked")

    def test_unreadable_input_cannot_pass(self):
        self.clip("valid.mp4", range(24))
        (self.root / "damaged.mp4").write_bytes(b"invalid")
        self.scan("bad", status="error")
        self.assertFalse((self.work / "bad" / "usable.csv").exists())

    def test_two_roots_priority_and_removed_files(self):
        lower = self.clip("a.mp4", range(60), 22)
        preferred = self.clip("nested/b.mp4", range(60))
        other = self.work / "preferred"
        preferred.parent.rename(other)
        self.counts[other / preferred.name] = self.counts.pop(preferred)
        result = self.invoke("both", roots=(other,))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        rows = read_csv(self.work / "both" / "excluded.csv")
        self.assertEqual([Path(r["file"]) for r in rows], [other / preferred.name])
        self.counts.pop(other / preferred.name)
        _, excluded = self.scan("one-root")
        self.assertFalse(excluded[lower])


if __name__ == "__main__":
    unittest.main()
