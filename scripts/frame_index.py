"""Local, versioned per-frame feature cache. One decoder, no JPEG exports."""
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
import tempfile

import av
import numpy as np


EXTENSIONS = set(".mp4 .mov .m4v .mkv .avi .webm .mts .m2ts .ts .mpg .mpeg .3gp .wmv .flv .mxf .vob".split())
SIDE = 12
RECORD = np.dtype([("time", "<f8"), ("rgb", "u1", (SIDE, SIDE, 3))])
FORMAT = f"csskill-rgb{SIDE}-v1-av{av.__version__}"


def discover(roots):
    def fail(error):
        raise error

    found = {}
    for root in roots:
        root = root.resolve(strict=True)
        if not root.is_dir():
            raise ValueError(f"Expected a source folder: {root}")
        paths = []
        for directory, dirs, names in os.walk(root, onerror=fail):
            for name in dirs:
                child = Path(directory, name)
                if child.is_symlink() or child.resolve() != child:
                    raise ValueError(f"Use physical source folders without nested links: {child}")
            for name in names:
                path = Path(directory, name)
                if path.suffix.lower() in EXTENSIONS:
                    if path.is_symlink() or not path.is_file():
                        raise ValueError(f"Expected a regular video file: {path}")
                    paths.append(path)
        if not paths:
            raise ValueError(f"No supported videos under {root}")
        for path in sorted(paths, key=lambda p: (str(p).casefold(), str(p))):
            found[path] = stamp(path)
    return found


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def stamp(path):
    s = path.stat()
    return [str(path), s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns]


def decode(path, output):
    count = 0
    first = last = None
    # Only the primary moving picture stream is part of a camera clip.
    with av.open(str(path), options={"protocol_whitelist": "file", "err_detect": "explode"}) as container:
        tracks = [s for s in container.streams.video if not (int(s.disposition) & 0x400)]
        if len(tracks) != 1:
            raise ValueError(f"Expected exactly one non-cover video stream: {path}")
        stream = tracks[0]
        stream.thread_count = 2
        for frame in container.decode(stream):
            if frame.is_corrupt or frame.pts is None or frame.time_base is None:
                raise ValueError(f"Damaged frame or missing timestamp at {path} #{count}")
            pts = frame.pts * frame.time_base
            if first is None:
                first = pts
            if last is not None and pts <= last:
                raise ValueError(f"Non-increasing presentation time at {path} #{count}")
            thumbnail = frame.reformat(width=SIDE, height=SIDE, format="rgb24",
                                       interpolation="AREA").to_ndarray()
            rotation = getattr(frame, "rotation", 0)
            if rotation % 90:
                raise ValueError(f"Unsupported display rotation at {path} #{count}")
            output.write(np.asarray(float(pts-first), dtype="<f8").tobytes())
            output.write(np.rot90(thumbnail, rotation // 90).tobytes())
            last_step = pts-last if last is not None else 0
            last = pts
            duration = (frame.duration or 0) * frame.time_base
            count += 1
        if not count or (stream.frames and count != stream.frames):
            raise ValueError(f"Incomplete decode at {path}: {count} frames vs {stream.frames} declared")
        tail = duration if duration > 0 else last_step
        if not tail and stream.average_rate:
            tail = 1 / stream.average_rate
        if tail <= 0:
            raise ValueError(f"No final frame duration: {path}")
        return count, float(last-first+tail)


@dataclass
class Clip:
    path: Path
    key: str
    times: np.ndarray  # frame boundaries, including end of last frame
    rgb: np.ndarray

    def __len__(self):
        return len(self.rgb)


def read_json(path):
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {}


def write_json(path, value):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)
    os.replace(f.name, path)


def index(paths, cache, rehash):
    cache = cache / FORMAT
    cache.mkdir(exist_ok=True, parents=True)
    unique, copies, decoded = {}, [], 0
    for path, signature in paths.items():
        pointer = cache / (hashlib.sha256(str(path).encode()).hexdigest() + ".source")
        saved = read_json(pointer)
        key = saved.get("hash") if saved.get("stamp") == signature and not rehash else None
        if not isinstance(key, str) or len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
            key = digest(path)
        if key in unique:
            copies.append((path, unique[key]))
        else:
            data, info = cache / (key+".bin"), cache / (key+".json")
            meta = read_json(info)
            if (not data.is_file() or data.stat().st_size != meta.get("count", -1) * RECORD.itemsize
                    or meta.get("checksum") != digest(data)):
                with tempfile.TemporaryDirectory(dir=cache) as tmp:
                    candidate = Path(tmp) / "frames"
                    with candidate.open("wb") as f:
                        count, end = decode(path, f)
                    if stamp(path) != signature:
                        raise ValueError(f"Changed during decode: {path}")
                    meta = {"count": count, "end": end, "checksum": digest(candidate)}
                    os.replace(candidate, data)
                    write_json(info, meta)
                    decoded += 1
            records = np.memmap(data, dtype=RECORD, mode="r")
            times = np.append(records["time"], meta["end"])
            if not np.all(np.isfinite(times)) or times[0] != 0 or np.any(np.diff(times) <= 0):
                raise ValueError(f"Invalid cached frame times: {path}")
            unique[key] = Clip(path, key, times, records["rgb"])
        if stamp(path) != signature:
            raise ValueError(f"Changed during indexing: {path}")
        if saved != {"stamp": signature, "hash": key}:
            write_json(pointer, {"stamp": signature, "hash": key})
    return list(unique.values()), copies, decoded
