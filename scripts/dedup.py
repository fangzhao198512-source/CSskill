"""Build a non-destructive cut list from every frame of local source libraries."""
import argparse
import csv
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import sys

import numpy as np
from scipy.spatial import cKDTree

from frame_index import discover, index, write_json, digest


MIN_SECONDS = 0.4
MAX_RMSE = 6.0
SHARD = 65536
NEIGHBORS = 16
FIELDS = ["file", "hash", "start", "end", "start_frame", "end_frame_exclusive"]
EPS = 1e-6


def coarse(frames):
    # Average 4x4 blocks. Use colour as well as structure to separate similar scenes.
    keys = frames.reshape(-1, 3, 4, 3, 4, 3).mean(axis=(2, 4)).reshape(-1, 27)
    # Suppress global brightness only in retrieval. Verify the original colours.
    return keys - keys.mean(axis=1, keepdims=True)


def rmse(a, b):
    delta = a.astype(np.float32) - b
    return np.sqrt(np.mean(delta*delta, axis=(1, 2, 3)))


def follow(src, i, ref, j):
    """Verify a contiguous run, aligning by presentation time, not nominal FPS."""
    stop = i if src is ref else len(ref)
    limit = ref.times[stop] - ref.times[j]
    if min(limit, src.times[-1] - src.times[i]) < MIN_SECONDS-EPS:
        return None
    pos, ref_end, peak, movement = i, j, 0., 0.
    sum_x = np.zeros(src.rgb.shape[1:])
    sum_y = np.zeros_like(sum_x)
    xx = yy = xy = 0.
    while pos < len(src):
        times = src.times[pos:min(pos+256, len(src))] - src.times[i]
        times = times[times < limit-1e-9] + ref.times[j]
        if not times.size:
            break
        right = np.minimum(np.searchsorted(ref.times, times), stop-1)
        left = np.maximum(right-1, j)
        other = np.where(times-ref.times[left] < ref.times[right]-times, left, right)
        pixels = src.rgb[pos:pos+len(times)]
        if src is not ref:
            # A converted frame rate can repeat the previous picture until
            # the next presentation time. Do not round across a cut.
            preceding = np.maximum(np.searchsorted(ref.times, times+1e-9, side="right")-1, j)
            preceding = np.minimum(preceding, stop-1)
            other = np.where(rmse(pixels, ref.rgb[preceding]) < rmse(pixels, ref.rgb[other]),
                             preceding, other)
        errors = rmse(pixels, ref.rgb[other])
        bad = np.flatnonzero(errors > MAX_RMSE)
        n = int(bad[0]) if bad.size else len(errors)
        if not n:
            break
        peak = max(peak, float(errors[:n].max()))
        movement = max(movement, float(rmse(pixels[:n], src.rgb[i]).max()))
        x, y = pixels[:n].astype(float), ref.rgb[other[:n]].astype(float)
        sum_x += x.sum(axis=0)
        sum_y += y.sum(axis=0)
        xx += (x*x).sum()
        yy += (y*y).sum()
        xy += (x*y).sum()
        ref_end = int(other[n-1])+1
        pos += n
        if bad.size:
            break
    if (pos-i < 4 or src.times[pos]-src.times[i] < MIN_SECONDS-EPS
            or ref_end-j < 4 or ref.times[ref_end]-ref.times[j] < MIN_SECONDS-EPS):
        return None
    # Insist on matching motion after subtracting the static background.
    count = pos-i
    var_x = max(0., xx-(sum_x*sum_x).sum()/count)
    var_y = max(0., yy-(sum_y*sum_y).sum()/count)
    correlation = (xy-(sum_x*sum_y).sum()/count) / max(math.sqrt(var_x*var_y), 1e-9)
    action = "exclude" if movement >= 6 and correlation >= .95 else "review"
    if action == "review" and src is ref and src.times[i]-src.times[ref_end] < MIN_SECONDS:
        # Two adjacent windows of a steady pan or a still are usually one shot.
        return None
    return pos, ref_end, action, peak


@dataclass
class Match:
    src: int
    start: int
    end: int
    ref: int
    ref_start: int
    ref_end: int
    action: str
    peak: float


def blocks(clips):
    """Bound tree size. Every library frame enters a reference tree once."""
    keys = np.empty((SHARD, 27))
    ids = np.empty(SHARD, np.int32)
    offsets = np.empty(SHARD, np.int64)
    n = 0
    for k, clip in enumerate(clips):
        start = 0
        while start < len(clip):
            take = min(2048, SHARD-n, len(clip)-start)
            keys[n:n+take] = coarse(clip.rgb[start:start+take])
            ids[n:n+take] = k
            offsets[n:n+take] = np.arange(start, start+take)
            n += take
            start += take
            if n == SHARD:
                yield cKDTree(keys), ids, offsets
                n = 0
    if n:
        yield cKDTree(keys[:n]), ids[:n], offsets[:n]


def matches(clips):
    # Search every frame. Ignore continuous neighbouring frames in the same take.
    # Closest neighbours seed a run. Verification can cross tree boundaries.
    covered = [np.zeros(len(c), bool) for c in clips]
    for tree, ids, offsets in blocks(clips):
        # Give starts of clips their own candidates. Otherwise nearby pictures
        # in a slow pan can crowd the other take out of the nearest neighbours.
        starts = np.flatnonzero(offsets == 0)
        openings = cKDTree(tree.data[starts]) if len(starts) else None
        radius = MAX_RMSE*math.sqrt(27)+EPS
        for k in range(int(ids[0]), len(clips)):
            src = clips[k]
            resume = 0
            for lo in range(0, len(src), 512):
                hi = min(lo+512, len(src))
                features = coarse(src.rgb[lo:hi])
                _, nearest = tree.query(features, k=NEIGHBORS, distance_upper_bound=radius)
                if openings is not None:
                    _, first = openings.query(features, k=4, distance_upper_bound=radius)
                    extra = np.append(starts, tree.n)[first]
                    nearest = np.column_stack((extra, nearest))
                for i, candidates in enumerate(nearest, lo):
                    if i < resume or covered[k][i]:
                        continue
                    match = None
                    for p in dict.fromkeys(candidates[candidates < tree.n]):
                        r, j = int(ids[p]), int(offsets[p])
                        if r > k or (r == k and src.times[i]-src.times[j] < MIN_SECONDS-EPS):
                            continue
                        result = follow(src, i, clips[r], j)
                        if result:
                            end, ref_end, action, peak = result
                            if match is None or action == "exclude" or end > match.end:
                                match = Match(k, i, end, r, j, ref_end, action, peak)
                            if action == "exclude" or end == len(src):
                                break
                    if match:
                        yield match
                        if match.action == "exclude":
                            covered[k][i:match.end] = True
                        resume = match.end


def interval(clip, start, end):
    return dict(zip(FIELDS, [str(clip.path), clip.key, round(float(clip.times[start]), 9),
                             round(float(clip.times[end]), 9), start, end]))


def read_log(path):
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        raise ValueError(f"Empty log: {path}")
    for n, row in enumerate(rows, 2):
        try:
            key = row["hash"].lower().strip()
            a, b = float(row["start"]), float(row["end"])
            if not re.fullmatch("[0-9a-f]{64}", key) or not 0 <= a < b < math.inf:
                raise ValueError
        except (ValueError, KeyError, AttributeError, TypeError):
            raise ValueError(f"Invalid hash/start/end in {path}, line {n}") from None
        yield key, a, b


def bounds(clip, a, b):
    # Include partially overlapping frames, tolerating microsecond CSV rounding.
    start = int(np.searchsorted(clip.times, a+EPS, side="right"))-1
    end = min(len(clip), int(np.searchsorted(clip.times, b-EPS)))
    return max(0, start), min(len(clip), max(start+1, end))


def runs(mask):
    points = np.flatnonzero(mask[1:] != mask[:-1])+1
    start = 0
    for end in [*points.tolist(), len(mask)]:
        yield start, end, mask[start]
        start = end


def save_csv(dest, fields, rows):
    with dest.open("x", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def log_history(paths, clips, ids, history):
    for path in paths:
        for key, a, b in read_log(path):
            if key not in ids:
                raise ValueError(f"History source outside library: {path}, {key}")
            k = ids[key]
            if b > clips[k].times[-1]+EPS:
                raise ValueError(f"History outside clip: {path}, {key}, {a}-{b}")
            i, j = bounds(clips[k], a, b)
            history[k][i:j] = True


def project_history(clips, history, match):
    # A used excerpt may point to a re-encode that occurs later in the library.
    if match.action != "exclude":
        return
    src, ref = clips[match.src], clips[match.ref]
    shift = ref.times[match.ref_start] - src.times[match.start]
    for a, b, used in runs(history[match.src][match.start:match.end]):
        if used:
            left, right = bounds(ref, src.times[a+match.start]+shift, src.times[b+match.start]+shift)
            history[match.ref][max(match.ref_start, left):min(match.ref_end, right)] = True


def check_shots(path, clips, ids, reasons):
    problems, chosen = [], {}
    for n, (key, a, b) in enumerate(read_log(path), 1):
        if key not in ids:
            problems.append(f"Shot {n}: missing source {key}")
            continue
        k = ids[key]
        if b > clips[k].times[-1]+EPS:
            problems.append(f"Shot {n}: outside source")
            continue
        i, j = bounds(clips[k], a, b)
        if np.any(reasons[k][i:j]):
            problems.append(f"Shot {n}: intersects excluded frames")
        if any(a < y-EPS and b > x+EPS for x, y in chosen.get(key, [])):
            problems.append(f"Shot {n}: overlaps an earlier shot")
        chosen.setdefault(key, []).append((a, b))
    return problems


def scan(args):
    log_files = [*args.history, *([args.shots] if args.shots else [])]
    inputs = {p: digest(p) for p in log_files}
    paths = discover(args.roots)
    clips, copies, decoded = index(paths, args.cache, args.rehash)
    ids = {c.key: k for k, c in enumerate(clips)}
    history = [np.zeros(len(c), bool) for c in clips]
    log_history(args.history, clips, ids, history)
    found = list(matches(clips))
    reasons = [np.zeros(len(c), np.uint8) for c in clips]
    pairs = []
    for m in reversed(found):
        if m.action == "exclude":
            reasons[m.src][m.start:m.end] = 1
        project_history(clips, history, m)
        ref = interval(clips[m.ref], m.ref_start, m.ref_end)
        pairs.append(dict(**interval(clips[m.src], m.start, m.end), action=m.action,
                          peak_rmse=round(m.peak, 4), **{"ref_"+k: v for k, v in ref.items()}))
    usable, excluded, used = [], [], []
    for k, clip in enumerate(clips):
        for a, b, value in runs(history[k]):
            if value:
                used.append(interval(clip, a, b))
        if not args.allow_history:
            reasons[k][history[k]] |= 2
        for a, b, value in runs(reasons[k]):
            row = interval(clip, a, b)
            if value:
                excluded.append(dict(row, reason=("", "visual", "history", "visual+history")[value]))
            else:
                usable.append(row)
    for path, original in copies:
        item = interval(original, 0, len(original))
        excluded.append(dict(item, file=str(path), reason="file_copy"))
        pairs.append(dict(item, file=str(path), action="file_copy", peak_rmse=0,
                          **{"ref_"+k: v for k, v in item.items()}))
    problems = check_shots(args.shots, clips, ids, reasons) if args.shots else []
    if discover(args.roots) != paths or any(digest(p) != h for p, h in inputs.items()):
        raise ValueError("Sources or logs changed during scan")
    save_csv(args.out/"usable.csv", FIELDS, usable)
    save_csv(args.out/"excluded.csv", FIELDS+["reason"], excluded)
    save_csv(args.out/"history.csv", FIELDS, used)
    save_csv(args.out/"matches.csv", FIELDS+["action", "peak_rmse"]+["ref_"+f for f in FIELDS],
             reversed(pairs))
    inventory = [dict(interval(c, 0, len(c)), file_copy_of="") for c in clips]
    inventory += [dict(interval(c, 0, len(c)), file=str(p), file_copy_of=str(c.path))
                  for p, c in copies]
    save_csv(args.out/"inventory.csv", FIELDS+["file_copy_of"], inventory)
    frames = sum(row["end_frame_exclusive"] for row in inventory)
    dropped = sum(row["end_frame_exclusive"]-row["start_frame"] for row in excluded)
    return dict(status="blocked" if problems else "ok", problems=problems,
                files=len(paths), frames=frames, decoded_files=decoded,
                unique_files=len(clips), file_copies=len(copies), usable_frames=frames-dropped,
                excluded_frames=dropped, history_frames=sum(int(h.sum()) for h in history),
                excluded_runs=sum(m.action == "exclude" for m in found),
                review_runs=sum(m.action == "review" for m in found),
                min_seconds=MIN_SECONDS, max_rmse=MAX_RMSE, neighbors=NEIGHBORS,
                history_policy="mark" if args.allow_history else "exclude",
                history_files=[str(p.resolve()) for p in args.history],
                roots=[str(p.resolve()) for p in args.roots],
                shots_sha256=inputs.get(args.shots))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("roots", nargs="+", type=Path, help="Ordered local source folders, recursive")
    p.add_argument("--cache", required=True, type=Path, help="Private persistent feature directory")
    p.add_argument("--out", required=True, type=Path, help="New report directory")
    p.add_argument("--history", action="append", default=[], type=Path, help="Prior source CSV, repeatable")
    p.add_argument("--allow-history", action="store_true", help="Mark previous use without vetoing it")
    p.add_argument("--shots", type=Path, help="Gate one proposed source CSV")
    p.add_argument("--rehash", action="store_true", help="Recompute SHA-256 even when file stats match")
    args = p.parse_args()
    for dest in (args.cache, args.out):
        if any(dest.resolve().is_relative_to(r.resolve()) for r in args.roots):
            p.error("Keep cache and reports outside the source folders")
    try:
        args.out.mkdir(parents=True, exist_ok=False)
    except OSError as e:
        p.error(str(e))
    try:
        result = scan(args)
    except Exception as e:
        result = {"status": "error", "error": f"{type(e).__name__}: {e}"}
    write_json(args.out/"summary.json", result)
    print(json.dumps(result, ensure_ascii=True))
    return {"ok": 0, "blocked": 2, "error": 1}[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
