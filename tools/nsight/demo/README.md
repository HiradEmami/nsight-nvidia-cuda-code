# nsight demo

A deliberately naive CUDA kernel for demonstrating nsight end-to-end.

## What it does

`kernel.cu` implements a 1D convolution with a 33-tap box filter over 16 M floats.
The naive implementation has every thread independently load all 33 filter-neighbourhood
elements from global memory.  Adjacent threads in the same warp cover heavily overlapping
windows, so the kernel issues roughly 33× the minimum DRAM traffic — a textbook candidate
for shared-memory tiling.

| File | What it holds |
|---|---|
| `kernel.cu` | the kernel and its launch (`conv1d_launch`): the code to optimize |
| `bench.cu` | the benchmark, the CPU reference and the correctness check (`--test`) |
| `conv1d.h` | the interface between them |

## Build and run

```sh
cd demo
make
./bench              # reports ms/iter and Melems/s
./bench --iters 10   # fewer measurement iterations
make test            # correctness check — prints PASS and exits 0, or FAIL and exits 1
```

## Run with nsight

A session works on a clone of the repository it is given. From the root of this checkout, make the
demo a repository of its own and start a session on it:

```sh
cp -r demo ~/nsight-demo
git -C ~/nsight-demo init -q
git -C ~/nsight-demo add .
git -C ~/nsight-demo commit -qm "naive conv1d"
nsight session create ~/nsight-demo --environment nvcr.io/nvidia/cuda:13.2.1-devel-ubuntu24.04
```

`--environment` is the image every build, benchmark and profile runs in. Any image with the
CUDA toolkit (`nvcc`), `bash` and `tar` works, named with its registry (`nvcr.io/...`,
`docker.io/...`).

The agent scans the repo, finds `kernel.cu`, profiles it, identifies the
bottleneck (excess DRAM traffic from redundant loads), and implements a fix.

Expected outcome: shared-memory tiling, so each block loads
its input window once, reducing DRAM traffic by roughly the filter length.
