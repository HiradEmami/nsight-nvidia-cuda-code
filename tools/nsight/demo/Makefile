# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

NVCC   ?= nvcc
CFLAGS := -O2 -std=c++17
# The GPU to build for: NSIGHT_CUDA_ARCH inside a nsight-run job, else this machine's GPU.
ARCH   ?= $(if $(NSIGHT_CUDA_ARCH),sm_$(NSIGHT_CUDA_ARCH),native)

.PHONY: all clean test

all: bench

# Compile and link as separate steps: a compiler cache stores only compiles (-c).
%.o: %.cu conv1d.h
	$(NVCC) $(CFLAGS) -arch=$(ARCH) -c -o $@ $<

bench: kernel.o bench.o
	$(NVCC) -arch=$(ARCH) -o bench kernel.o bench.o

test: bench
	./bench --test

clean:
	rm -f bench kernel.o bench.o
