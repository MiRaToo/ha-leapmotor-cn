#!/usr/bin/env python3
"""Check one exported LeapMore history file offline. Never logs the file contents."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path


def require(condition: bool) -> None:
    if not condition:
        raise ValueError("invalid history")


def timestamp(value) -> bool:
    return type(value) is int and 0 <= value <= 8_640_000_000_000_000


def unique_pairs(pairs):
    result = dict(pairs)
    require(len(pairs) == len(result))
    return result


def check(path: Path) -> dict:
    counts = dict(samples=0, trips=0, charges=0, events=0, links=0, incomplete=0)
    first = last = summary = None
    digest = hashlib.sha256()
    stage = 0
    with path.open("rb") as source:
        for line in source:
            require(line.endswith(b"\n"))
            row = json.loads(line.decode("utf-8"), object_pairs_hook=unique_pairs)
            require(isinstance(row, dict))
            if summary is not None:
                require(row == {"sha256": digest.hexdigest()} and source.read(1) == b"")
                return {**summary, "sha256": digest.hexdigest()}
            digest.update(line)
            if stage == 0:
                require(set(row) == {"type", "version", "migration", "created", "location"})
                require(row["type"] == "leapmore-history" and type(row["version"]) is int and row["version"] == 1)
                require(row["migration"] in ("unknown", "pending", "partial", "complete"))
                require(row["location"] is False and timestamp(row["created"]))
                stage = 1
                continue
            kind = row["type"]
            if kind == "summary":
                summary = {"type": "summary", **counts, "first": first, "last": last}
                require(row == summary and all(type(row[k]) is type(v) for k, v in summary.items()))
                continue
            require(kind in ("sample", "trip", "charge", "event"))
            counts[kind + "s"] += 1
            require(type(row["n"]) is int and row["n"] == counts[kind + "s"])
            if kind == "sample":
                require(stage == 1 and set(row) == {"type", "n", "at", "source", "fidelity", "layout", "signals", "clocks"})
                at = row["at"]
                require(timestamp(at))
                if at:
                    first = at if first is None else min(at, first)
                    last = at if last is None else max(at, last)
                for field in ("signals", "clocks"):
                    require(isinstance(row[field], dict))
                    for value in row[field].values():
                        require((type(value) in (int, float) and math.isfinite(value))
                                or (field == "signals" and isinstance(value, bool)))
            elif kind in ("trip", "charge"):
                require(stage <= 2 and set(row) == {"type", "n", "phase", "coverage", "start", "end", "refs"})
                stage = 2
                refs = row["refs"]
                require(isinstance(refs, list) and all(type(i) is int and 1 <= i <= counts["samples"] for i in refs))
                require(len(set(refs)) == len(refs))
                require(row["phase"] in ("completed", "partial", "recording"))
                require(row["coverage"] in ("complete", "partial", "unavailable"))
                require(row["coverage"] != "unavailable" or not refs)
                require(all(t is None or timestamp(t) for t in (row["start"], row["end"])))
                require(not row["start"] or not row["end"] or row["start"] <= row["end"])
                counts["links"] += len(refs)
                if row["phase"] != "completed" or row["coverage"] != "complete" or not refs:
                    counts["incomplete"] += 1
            else:
                stage = 3
                require(set(row) == {"type", "n", "event", "at"} and timestamp(row["at"]))
    raise ValueError("missing checksum")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(check(args.file), sort_keys=True))
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        parser.exit(1, "文件不可读，或版本、校验值、数量、时间和采样关联未通过检查。\n")


if __name__ == "__main__":
    main()
