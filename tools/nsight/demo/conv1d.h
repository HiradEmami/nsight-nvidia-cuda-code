/*
 * SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * 1D convolution with a 33-tap box filter: the interface between the kernel (kernel.cu)
 * and its harness (bench.cu).
 */
#pragma once

#include <cuda_runtime.h>

static const int RADIUS     = 16;
static const int FILTER_LEN = 2 * RADIUS + 1;  /* 33 taps */

/* out[i] = sum over k in [-RADIUS, RADIUS] of filter[k + RADIUS] * in[i + k], with in[j] = 0
 * outside [0, n). Device pointers; launches on the default stream and returns its error. */
cudaError_t conv1d_launch(float* out, const float* in, const float* filter, int n);

/* The same on the CPU, for the correctness check. */
void conv1d_cpu(float* out, const float* in, const float* filter, int n);
