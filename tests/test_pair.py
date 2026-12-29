"""Offline CLI integration checks. All fixtures are synthetic and temporary."""
import csv
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


RENDER = Path(__file__).resolve().parents[1] / "scripts" / "render_pair.py"
PHONE = "+12025550123"  # Reserved fictional number, used only in these tests.
FRAMES = (9, 12, 27)
SPLIT = sum(FRAMES[:2])
TOTAL = sum(FRAMES)
CAPTIONS = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,52,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,2,0,2,40,40,200,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.00,0:00:00.70,Default,,0,0,0,,Compare the opening shots
Dialogue: 0,0:00:00.70,0:00:01.60,Default,,0,0,0,,WhatsApp {phone}
"""


def run(*args, cwd, expect_success=True):
    result = subprocess.run(
        args, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
        encoding="utf-8", errors="replace", timeout=120,
    )
    if expect_success and result.returncode:
        raise AssertionError(f"{args[0]} failed\n{result.stderr[-3000:]}")
    return result


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "FFmpeg and ffprobe are required")
class PairTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="pair test ")
        cls.addClassCleanup(tmp.cleanup)
        cls.work = Path(tmp.name)

        def generate(source, *output):
            run("ffmpeg", "-nostdin", "-v", "error", "-n", "-f", "lavfi",
                "-i", source, "-threads", "2", *output, cwd=cls.work)

        # Unequal shots catch incorrect timeline offsets. The moving square
        # keeps the shared tail visibly active for the freeze detector.
        generate(
            "color=c=0x214c8a:s=270x480:r=30:d=1.6,"
            "drawbox=color=0xc55230:t=fill:enable='between(n,9,20)',"
            "drawbox=color=0x25846b:t=fill:enable='gte(n,21)'[bg];"
            "color=white:s=42x42:r=30:d=1.6[square];"
            "[bg][square]overlay=x='4*n':y='54+2*n':shortest=1,"
            "scale=1080:1920:flags=neighbor,format=yuv420p",
            "-an", "-c:v", "libx264", "-preset", "ultrafast", "silent.mp4",
        )
        generate("color=black@0:s=1080x1920,format=rgba", "-frames:v", "1", "shade.png")
        generate("sine=frequency=1000:sample_rate=48000:duration=1.6",
                 "-af", "volume=1.6", "-c:a", "aac", "-b:a", "128k", "tone.m4a")
        (cls.work / "captions.ass").write_text(CAPTIONS.format(phone=PHONE), encoding="utf-8")
        checksum = hashlib.sha256((cls.work / "silent.mp4").read_bytes()).hexdigest()
        for name, gap in [("shots.csv", 0), ("broken.csv", 1)]:
            with (cls.work / name).open("w", newline="", encoding="utf-8") as f:
                log = csv.writer(f)
                log.writerow(["hash", "start", "end", "frames", "start_frame", "end_frame_exclusive"])
                start = 0
                for index, frames in enumerate(FRAMES):
                    end = start + frames
                    log.writerow([checksum, start / 30, end / 30, frames,
                                  start + (gap if index == 1 else 0), end])
                    start = end

    def render(self, name, *, phone=PHONE, log="shots.csv", success=True, extra=()):
        return run(sys.executable, "-B", str(RENDER), "silent.mp4", log,
                   "captions.ass", "shade.png", "tone.m4a", name, "--phone", phone,
                   *extra, cwd=self.work, expect_success=success)

    def test_wrong_dedup_log_stops_before_output(self):
        (self.work / "stale.json").write_text(json.dumps({"status":"ok", "shots_sha256":"0"*64}))
        result = self.render("stale", success=False, extra=("--dedup", "stale.json"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("dedup", result.stderr)
        self.assertFalse((self.work / "stale").exists())

    def test_swapped_hooks_preserve_tail_audio_and_ranges(self):
        key = hashlib.sha256((self.work / "shots.csv").read_bytes()).hexdigest()
        (self.work / "passed.json").write_text(json.dumps({"status":"ok", "shots_sha256":key}))
        self.render("result", extra=("--dedup", "passed.json"))
        out = self.work / "result"
        qa = json.loads((out / "qa" / "verified.json").read_text(encoding="utf-8"))
        self.assertTrue(qa["sameAAC"])
        self.assertEqual(qa["A"]["audio"], qa["B"]["audio"])
        self.assertNotEqual(qa["A"]["sha256"], qa["B"]["sha256"])
        self.assertEqual(qa["sameTailFrames"], TOTAL - SPLIT)
        self.assertGreater(qa["changedFrames"], 0)
        self.assertLess(qa["lastDifferent"], SPLIT)
        self.assertGreater((out / "cover.jpg").stat().st_size, 0)
        logs = {}
        for tag in ("A", "B"):
            video = (out / f"{tag}.mp4").read_bytes()
            self.assertEqual(hashlib.sha256(video).hexdigest(), qa[tag]["sha256"])
            self.assertEqual(qa[tag]["frames"], TOTAL)
            self.assertGreater((out / "qa" / f"{tag}-cuts.jpg").stat().st_size, 0)
            with (out / f"{tag}.csv").open(encoding="utf-8-sig", newline="") as f:
                logs[tag] = list(csv.DictReader(f))
        self.assertEqual([int(r["start_frame"]) for r in logs["B"]], [0, FRAMES[1], SPLIT])
        for field in ("hash", "start", "end", "frames"):
            self.assertEqual([r[field] for r in logs["B"]], [logs["A"][i][field] for i in (1, 0, 2)])

    def test_wrong_receiver_stops_before_output(self):
        result = self.render("wrong-number", phone="+12025550124", success=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertRegex(result.stderr.lower(), "receiver|phone")
        self.assertFalse((self.work / "wrong-number").exists())

    def test_shot_log_gap_stops_before_output(self):
        result = self.render("bad-timeline", log="broken.csv", success=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertRegex(result.stderr.lower(), "in point|frame|gap|timeline")
        self.assertFalse((self.work / "bad-timeline").exists())


if __name__ == "__main__":
    unittest.main()
