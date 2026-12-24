#!/usr/bin/env python3
"""Builds the same images with the Rust and the Blood kext2 and compares them byte for byte,
together with the exit status and the messages.

    diff.py RUST_BINARY BLOOD_BINARY [-k SUBSTRING]

Cases run in parallel, one per CPU. Needs e2fsck, GNU tar, gzip, bzip2, xz and zstd. As root it covers device nodes and owners too.
"""
import argparse
import concurrent.futures
import filecmp
import io
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile

MIB = 1 << 20


def write(path, data=b"", mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    if mode is not None:
        os.chmod(path, mode)


def make_tree(root):
    """A directory with every kind of entry and sizes around the block-map boundaries."""
    rnd = random.Random(1)
    for i, size in enumerate([0, 1, 4095, 4096, 4097, 12 * 4096, 12 * 4096 + 1, 1036 * 4096, 1036 * 4096 + 1, 9 * MIB]):
        write(f"{root}/sizes/f{i}", rnd.randbytes(size))
    for i in range(700):
        write(f"{root}/many/{'n' * (i % 200 + 1)}{i}", rnd.randbytes(rnd.randrange(0, 9000)))
    for d in range(40):
        write(f"{root}/deep/{'/'.join('d%d' % k for k in range(d))}/leaf", b"x" * d)
    for t in range(12):
        write(f"{root}/top{t}/file", b"t" * (t * 5000))
    with open(f"{root}/holes", "wb") as f:
        f.seek(5 * MIB)
        f.write(b"end")
        f.truncate(20 * MIB)
    write(os.fsencode(root).decode() + "/perm/suid", b"s", 0o4755)
    write(f"{root}/perm/none", b"n", 0)
    with open(os.fsencode(root) + b"/perm/\xff\xfe raw", "wb") as f:
        f.write(b"raw name")
    os.link(f"{root}/sizes/f4", f"{root}/perm/hard")
    os.link(f"{root}/sizes/f4", f"{root}/zhard")
    for n in (1, 59, 60, 61, 4000):
        os.symlink("t" * n, f"{root}/link{n}")
    os.mkfifo(f"{root}/fifo")
    s = socket.socket(socket.AF_UNIX)
    s.bind(f"{root}/sock")
    s.close()
    os.makedirs(f"{root}/lost+found")
    os.utime(f"{root}/sizes/f1", (1, 1))
    os.utime(f"{root}/sizes/f2", (5_000_000_000, 5_000_000_000))
    os.utime(f"{root}/sizes/f3", (-1000.5, -1000.5))
    if os.geteuid() == 0:
        os.chown(f"{root}/sizes/f3", 100000, 70000)
        for name, kind, dev in [("c", 0o020600, (1, 3)), ("b", 0o060640, (300, 70000))]:
            try:
                os.mknod(f"{root}/dev-{name}", kind, os.makedev(*dev))
            except PermissionError:
                print("no permission for device nodes: skipped")


def member(name, kind=tarfile.REGTYPE, data=b"", **fields):
    t = tarfile.TarInfo(name)
    t.type = kind
    t.size = len(data)
    for k, v in fields.items():
        setattr(t, k, v)
    return t, data


def pack(path, members, fmt=tarfile.GNU_FORMAT, **kw):
    with tarfile.open(path, "w", format=fmt, **kw) as t:
        for info, data in members:
            t.addfile(info, io.BytesIO(data))


def make_archives(w):
    """Archives with unusual members. Returns their names."""
    names = []

    def add(name, *args, **kw):
        pack(f"{w}/{name}.tar", *args, **kw)
        names.append(name)

    odd = [
        member("./", tarfile.DIRTYPE, mode=0o711, uid=5, gid=6, mtime=7),
        member("a/b/c", data=b"implicit"),
        member("a", tarfile.DIRTYPE, mode=0o700, uid=1, gid=2, mtime=3),
        member("a", tarfile.DIRTYPE, mode=0o755),
        member("a/b/c", data=b"duplicate"),
        member("dup", data=b"file"),
        member("dup", tarfile.DIRTYPE),
        member("dup/below", data=b"ignored"),
        member("../up", data=b"no"),
        member("/abs//./x", data=b"y" * 5000),
        member("hard", tarfile.LNKTYPE, linkname="a/b/c"),
        member("hardup", tarfile.LNKTYPE, linkname="../a"),
        member("sym", tarfile.SYMTYPE, linkname="q" * 150),
        member("chr", tarfile.CHRTYPE, devmajor=5, devminor=1),
        member("blk", tarfile.BLKTYPE, devmajor=8, devminor=300),
        member("fifo", tarfile.FIFOTYPE),
        member("n" * 200 + "/" + "m" * 255, data=b"long"),
        member("contiguous", b"7", b"seven"),
        member("strange", b"Z", b"zed"),
        member("neg", data=b"1", mtime=-1000),
        member("future", data=b"1", mtime=1 << 40, uid=1 << 31, gid=(1 << 32) - 2),
    ]
    add("odd-gnu", odd)
    add("odd-pax", odd, fmt=tarfile.PAX_FORMAT)
    pax = [member("p", data=b"pax", mtime=1234.75), member("q", data=b"pax2", mtime=-1.5)]
    pax[0][0].pax_headers = {"path": "renamed/\u00e9", "uid": "77"}
    add("pax", pax, fmt=tarfile.PAX_FORMAT, pax_headers={"gid": "4242", "mtime": "99.9"})
    add("empty", [])
    for name, bad in [
        ("bad-hardlink", [member("h", tarfile.LNKTYPE, linkname="missing")]),
        ("bad-hardlink-dir", [member("d", tarfile.DIRTYPE), member("h", tarfile.LNKTYPE, linkname="d")]),
        ("bad-parent", [member("f", data=b"1"), member("f/g", data=b"2")]),
        ("bad-uid", [member("f", data=b"1", uid=(1 << 32) - 1)]),
        ("bad-symlink", [member("s", tarfile.SYMTYPE, linkname="")]),
        ("bad-dev", [member("s", tarfile.CHRTYPE, devmajor=5000, devminor=0)]),
        ("bad-name", [member("x" * 256, data=b"1")]),
    ]:
        add(name, bad)
    data = open(f"{w}/odd-gnu.tar", "rb").read()
    write(f"{w}/bad-checksum.tar", data[:600] + b"\x55" + data[601:])
    write(f"{w}/bad-truncated.tar", data[:3000])
    write(f"{w}/bad-garbage.tar", b"garbage" * 300)
    return names + ["bad-checksum", "bad-truncated", "bad-garbage"]


DEVTABLE = b"""# comment
/dev d 755 0 0
/dev/null c 666 0 0 1 3
/dev/hda b 640 0 6 3 1 1 1 4
/dev/tty c 620 0 5 4 0 0 2 5
/dev/big b 600 0 0 4095 1048570 0 3 5
/dev/sock s 600
/dev/pipe p 600 1 2
/dev/link l 777
/dev/what z 600
/dev/hda1 b 600 9 9
/missing/x f 644
/a/../b f 644
/empty f 4755 100000 100001
/ d 700 3 4
/bad c
/bad c 9
/neg c 600 -1 0
/range c 600 0 0 4096 0
/tail c 600 0 0 12x 5
dev/tab\tc\t600 1 1 1 9
"""


class Compare:
    def __init__(self, rust, blood, work, only):
        self.binaries = [rust, blood]
        self.work = work
        self.only = only
        self.pool = concurrent.futures.ThreadPoolExecutor(os.cpu_count())
        self.cases = []

    def run(self, name, *args, **kw):
        if self.only in name:
            self.cases.append(self.pool.submit(self.check, len(self.cases), name, *args, **kw))

    def finish(self):
        passed = sum(case.result() for case in self.cases)
        print(f"{passed} passed, {len(self.cases) - passed} failed")
        return passed < len(self.cases)

    def check(self, number, name, args, stdin=None, env=None, image=True, messages=True):
        work = f"{self.work}/case{number}"
        os.mkdir(work)
        try:
            return self.compare(work, name, args, stdin, env, image, messages)
        finally:
            shutil.rmtree(work)

    def compare(self, work, name, args, stdin, env, image, messages):
        results = []
        for tag, binary in zip(("rust", "blood"), self.binaries):
            out = f"{work}/out"
            if os.path.exists(out):
                os.remove(out)
            feed = subprocess.Popen(["cat", stdin], stdout=subprocess.PIPE) if stdin else None
            r = subprocess.run(
                [binary, *args, out if image else "-"],
                stdin=feed.stdout if feed else subprocess.DEVNULL,
                capture_output=True,
                env={**os.environ, "SOURCE_DATE_EPOCH": "1700000000", **(env or {})},
            )
            if feed:
                feed.stdout.close()
                feed.wait()
            kept = f"{work}/{tag}.img"
            if image and os.path.exists(out):
                os.replace(out, kept)
            else:
                write(kept, r.stdout)
            err = re.sub(rb"kext2-\d+-", b"kext2-PID-", r.stderr)
            err = re.sub(rb"(scan|plan|write) [\d.]+ s", rb"\1 T s", err)
            results.append((r.returncode, err, os.stat(kept).st_size))
        (s1, e1, n1), (s2, e2, n2) = results
        problems = []
        if s1 != s2:
            problems.append(f"exit status {s1} and {s2}")
        if messages and e1 != e2:
            problems.append(f"messages differ:\n--- rust\n{e1.decode(errors='replace')}--- blood\n{e2.decode(errors='replace')}")
        if n1 != n2 or not filecmp.cmp(f"{work}/rust.img", f"{work}/blood.img", shallow=False):
            problems.append(f"images differ ({n1} and {n2} bytes)")
        if s1 == 0 and not problems:
            fsck = subprocess.run(["e2fsck", "-fn", f"{work}/blood.img"], capture_output=True)
            if fsck.returncode:
                problems.append("e2fsck: " + fsck.stdout.decode(errors="replace"))
        if any(".tmp" in f for f in os.listdir(work)):
            problems.append("a temporary file is left")
        print(f"FAIL {name}: " + "\n".join(problems) if problems else f"ok   {name} (status {s1}, {n1} bytes)", flush=True)
        return not problems


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("rust")
    ap.add_argument("blood")
    ap.add_argument("-k", default="")
    a = ap.parse_args()
    w = tempfile.mkdtemp(prefix="kext2-diff-")
    try:
        c = Compare(os.path.abspath(a.rust), os.path.abspath(a.blood), w, a.k)
        cases(c, w)
        return c.finish()
    finally:
        c.pool.shutdown()
        shutil.rmtree(w)


def cases(c, w):
    tree = f"{w}/tree"
    make_tree(tree)
    write(f"{w}/table", DEVTABLE)
    c.run("nothing", [])
    c.run("directory", ["-v", "-d", tree])
    for n in ("1", "2", "7"):
        c.run(f"directory with {n} threads", ["-d", tree], env={"KEXT2_THREADS": n})
    c.run("directory to stdout", ["-d", tree], image=False)
    c.run("directory in a path", ["-d", tree + ":/x/./y/"])
    c.run("squash", ["-q", "1234", "-d", tree])
    c.run("squash uids", ["-U", "100000", "-L", "a label that is too long", "-d", tree])
    c.run("faketime", ["-f", "-d", tree])
    c.run("timestamp", ["--timestamp", "12345", "-d", tree])
    c.run("clamp", ["--clamp-timestamps", "1000", "-d", tree])
    c.run("bad epoch", ["-d", tree], env={"SOURCE_DATE_EPOCH": "x1"})
    for size in ("1", "10M", "700M", "9G"):
        c.run(f"free space {size}", ["-v", "--free-space", size, "-d", tree])
    c.run("too much free space", ["--free-space", "17T", "-d", tree])
    c.run("device table", ["-D", f"{w}/table"])
    c.run("device table on a directory", ["-d", tree, "-D", f"{w}/table"])
    c.run("device table from stdin", ["-D", "-"], stdin=f"{w}/table")
    c.run("not a directory", ["-d", f"{w}/table"])
    c.run("directory over a file", ["-d", tree, "-d", f"{tree}/deep:sizes/f1/x"])
    for name in make_archives(w):
        c.run(f"tar {name}", ["-a", f"{w}/{name}.tar"])
        c.run(f"tar {name} from stdin", ["-a", "-:sub"], stdin=f"{w}/{name}.tar")

    formats = {"v7": [], "ustar": [], "oldgnu": [], "gnu": ["-S"], "posix": ["-S"]}
    for v in ("0.0", "0.1", "1.0"):
        formats[f"posix sparse {v}"] = ["-S", f"--sparse-version={v}"]
    for name, options in formats.items():
        path = f"{w}/{name.replace(' ', '-')}.tar"
        subprocess.run(["tar", "-C", tree, f"--format={name.split()[0]}", *options, "-cf", path, "."], stderr=subprocess.DEVNULL)
        c.run(f"GNU tar {name}", ["-a", path])
        c.run(f"GNU tar {name} from stdin", ["-a", "-"], stdin=path)
    c.run("layers", ["-a", f"{w}/odd-gnu.tar", "-d", f"{tree}/many:a/b", "-D", f"{w}/table", "-a", f"{w}/gnu.tar:etc"])

    gnu = f"{w}/gnu.tar"
    for tool, options in [("gzip", ["-1"]), ("gzip", ["-9"]), ("bzip2", ["-1"]), ("bzip2", ["-9"]), ("xz", ["-0"]),
                          ("xz", ["-6"]), ("xz", ["-T4", "--block-size=1MiB"]), ("zstd", ["-1"]), ("zstd", ["-19"]),
                          ("zstd", ["--long=27"])]:
        name = f"{tool} {' '.join(options)}"
        path = f"{w}/{name.replace(' ', '').replace('/', '')}"
        with open(path, "wb") as f:
            subprocess.run([tool, "-q", *options, "-c", gnu], stdout=f, check=True)
        c.run(name, ["-a", path])
        c.run(f"{name} from stdin", ["-a", "-"], stdin=path)
        # two streams: the archive cut in the middle
        path += ".two"
        data = open(gnu, "rb").read()
        with open(path, "wb") as f:
            for part in (data[: len(data) // 3], data[len(data) // 3:]):
                subprocess.run([tool, "-q", *options, "-c"], input=part, stdout=f, check=True)
        c.run(f"{name} concatenated", ["-a", path])
        packed = open(path, "rb").read()
        path += ".cut"
        write(path, packed[: len(packed) // 2])
        c.run(f"{name} truncated", ["-a", path], messages=False)
        path += ".bad"
        middle = len(packed) // 4
        write(path, packed[:middle] + bytes([packed[middle] ^ 0x55]) + packed[middle + 1:])
        c.run(f"{name} corrupt", ["-a", path], messages=False)

    # big directories, triple indirect blocks and many groups, all sparse
    big = f"{w}/big"
    os.makedirs(big)
    for name, size in (("double", 3 << 30), ("triple", 5 << 30)):
        with open(f"{big}/{name}", "wb") as f:
            f.truncate(size)
            f.seek(size - 5)
            f.write(b"tail")
    subprocess.run(["tar", "-C", big, "-S", "-cf", f"{w}/big.tar", "."], check=True)
    c.run("triple indirect", ["-v", "-a", f"{w}/big.tar"])
    pack(f"{w}/count.tar", [member(f"dir/{i:06}", data=b"z" * (i % 3)) for i in range(70000)])
    c.run("70000 files in a directory", ["-v", "-a", f"{w}/count.tar"])
    pack(f"{w}/links.tar", [member("f")] + [member(f"l{i}", tarfile.LNKTYPE, linkname="f") for i in range(32000)])
    c.run("too many links", ["-a", f"{w}/links.tar"])
    pack(f"{w}/subdirs.tar", [member(f"s/{i}", tarfile.DIRTYPE) for i in range(31999)])
    c.run("too many subdirectories", ["-a", f"{w}/subdirs.tar"])


if __name__ == "__main__":
    sys.exit(main())
