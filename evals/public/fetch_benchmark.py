"""Download the pinned Aider polyglot benchmark and unpack its Python exercises into the cache.

    python evals/public/fetch_benchmark.py
    python evals/public/fetch_benchmark.py --write-task-list   # maintainers: regenerate task_ids.txt

The commit and the archive checksum are pinned in evals/public/benchmark.json. The exercises
go to evals/public/.cache/ (git-ignored); they are not part of this repository.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from bench import (  # noqa: E402
    CACHE_DIR,
    DEFAULT_SAMPLE_SIZE,
    DEFAULT_SEED,
    PIN_FILE,
    TASK_LIST_FILE,
    fetch_benchmark,
    list_exercises,
    load_pin,
    read_task_list,
    sample_task_ids,
    write_task_list,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="fetch the pinned public benchmark")
    parser.add_argument("--cache-dir", default=str(CACHE_DIR))
    parser.add_argument("--write-task-list", action="store_true",
                        help=f"regenerate {TASK_LIST_FILE.name} from the seeded shuffle")
    parser.add_argument("--size", type=int, default=DEFAULT_SAMPLE_SIZE)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    args = parser.parse_args(argv)
    pin = load_pin(PIN_FILE)
    try:
        practice, digest = fetch_benchmark(pin, args.cache_dir)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    ids = list_exercises(practice)
    print(f"{pin['repo']} at {pin['sha']}: archive sha256 {digest}")
    print(f"{len(ids)} Python exercises in {practice}")
    if args.write_task_list:
        chosen = sample_task_ids(ids, args.size, args.seed)
        write_task_list(TASK_LIST_FILE, chosen, pin=pin, seed=args.seed, population=len(ids))
        print(f"wrote {len(chosen)} task ids to {TASK_LIST_FILE}")
    elif TASK_LIST_FILE.exists():
        missing = [t for t in read_task_list(TASK_LIST_FILE) if t not in ids]
        if missing:
            print(f"error: task ids not in the benchmark: {missing}", file=sys.stderr)
            return 1
        print(f"all {len(read_task_list(TASK_LIST_FILE))} ids in {TASK_LIST_FILE.name} are present")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
