#!/usr/bin/env python3
"""Times programs that take kext2's options on the same inputs: a directory, and that directory
as a tar archive, plain and compressed.

    bench.py [-n RUNS] [-k SUBSTRING] DIRECTORY WORK NAME=BINARY...

WORK keeps the archives between calls. Runs alternate between the programs, after one untimed
run each. Prints the median wall time, the fastest, the CPU time and the peak memory.
"""
import argparse
import os
import statistics
import subprocess
import time

PACKERS = {
    "tar": None,
    "tar.gz": ["gzip", "-6"],
    "tar.bz2": ["bzip2", "-9"],
    "tar.xz": ["xz", "-6", "-T4"],
    "tar.zst": ["zstd", "-q", "-3"],
}


def prepare(directory, work):
    os.makedirs(work, exist_ok=True)
    inputs = {"directory": ["-d", directory]}
    tar = f"{work}/in.tar"
    if not os.path.exists(tar):
        subprocess.run(["tar", "-C", directory, "--sort=name", "-cf", tar, "."], check=True)
    for name, packer in PACKERS.items():
        path = f"{work}/in.{name}"
        if packer and not os.path.exists(path):
            with open(path, "wb") as f:
                subprocess.run([*packer, "-c", tar], stdout=f, check=True)
        inputs[name] = ["-a", path]
    return inputs


def measure(argv, env):
    start = time.perf_counter()
    pid = os.posix_spawn(argv[0], argv, env)
    _, status, usage = os.wait4(pid, 0)
    wall = time.perf_counter() - start
    if status:
        raise SystemExit(f"{argv} failed")
    return wall, usage.ru_utime + usage.ru_stime, usage.ru_maxrss / 1024


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-n", type=int, default=7)
    ap.add_argument("-k", default="")
    ap.add_argument("directory")
    ap.add_argument("work")
    ap.add_argument("programs", nargs="+")
    a = ap.parse_args()
    programs = dict(p.split("=", 1) for p in a.programs)
    env = {**os.environ, "SOURCE_DATE_EPOCH": "1700000000"}
    out = f"{a.work}/out.img"
    print(f"{'input':10} {'program':12} {'median s':>9} {'best s':>8} {'CPU s':>7} {'peak MiB':>9}")
    for name, args in prepare(a.directory, a.work).items():
        if a.k not in name:
            continue
        runs = {p: [] for p in programs}
        for i in range(a.n + 1):
            for p, binary in programs.items():
                result = measure([os.path.abspath(binary), *args, out], env)
                if i:
                    runs[p].append(result)
        for p, results in runs.items():
            wall, cpu, memory = zip(*results)
            print(f"{name:10} {p:12} {statistics.median(wall):9.3f} {min(wall):8.3f} {statistics.median(cpu):7.2f} {max(memory):9.1f}", flush=True)
    os.remove(out)


if __name__ == "__main__":
    main()
