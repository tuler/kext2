# kext2 in Blood

A port of the `kext2` command line tool to [Blood](https://github.com/anomalyco/blood) 0.0.21. It
takes the same options, prints the same messages and writes the same images, byte for byte, as the
Rust implementation in [`crates/kext2`](../crates/kext2), which stays the reference. The Rust
library and the Node.js binding have no counterpart here.

```bash
cd blood
blood build . -o kext2       # an optimized build
blood test .                 # unit tests
compare/diff.py ../target/release/kext2 ./kext2    # both programs on 122 inputs, about 80 s
compare/bench.py DIRECTORY WORK rust=../target/release/kext2 blood=./kext2
```

`compare/diff.py` compares images, exit status and messages, and checks the images with `e2fsck`.
It covers directories, device tables, tar formats, sparse files, compression, damaged archives,
triple indirect blocks and thread counts. For damaged compressed data it does not compare the
wording of the message.

## Performance

Median wall time and highest peak memory on a 4-core x86_64 virtual machine (Xeon at 2.1 GHz),
Linux, with inputs and images in a tmpfs and default release builds of both (rustc 1.97.0).

| Input | Rust | Blood | Blood / Rust | Peak memory, Rust | Blood |
|---|---|---|---|---|---|
| directory, 1.3 GB, 38 000 entries | 0.69 s | 0.68 s | 0.98 | 37 MiB | 36 MiB |
| the same as tar | 0.85 s | 0.88 s | 1.03 | 36 MiB | 37 MiB |
| the same as tar.gz | 4.55 s | 3.81 s | 0.84 | 39 MiB | 41 MiB |
| the same as tar.zst | 2.78 s | 2.45 s | 0.88 | 39 MiB | 36 MiB |
| 47 MB tar as tar.bz2 | 1.13 s | 1.18 s | 1.05 | 31 MiB | 29 MiB |
| 189 MB tar as tar.xz, 8 blocks (`xz -T4`) | 1.99 s | 0.83 s | 0.42 | 29 MiB | 144 MiB |
| 189 MB tar as tar.xz, one block (`xz -T1`) | 2.06 s | 2.81 s | 1.37 | 29 MiB | 35 MiB |

The Blood version decodes the blocks of an xz archive in parallel, which takes memory for each block
in progress (`KEXT2_THREADS=1` turns it off). Multithreaded `xz`, the default since version 5.6, writes
such blocks. Blocks over 64 MiB, as from `xz -9`, are decoded one after the other.

Differences of a few percent are within the noise of this machine. The Rust version decompresses xz
with the C library liblzma and the other formats with `zlib-rs`, `libbz2-rs-sys` and the C library
zstd. The Blood version uses its standard library for gzip and zstd, and decoders written here for
bzip2 and xz: Blood has none for bzip2, and its `xz` package needs the whole archive in memory. The
executables have 1.6 MB (Rust) and 1.0 MB (Blood).

## Differences from the Rust version

* xz archives with filters other than LZMA2 (`xz --x86`, `--delta` and so on) are refused.
* The messages for damaged compressed data have other words.
* A compressed archive on standard input is read until the writer closes it, even if data follows
  the end of the archive.
* It has not been tried on anything but x86_64 Linux. Windows drive prefixes are not handled.
