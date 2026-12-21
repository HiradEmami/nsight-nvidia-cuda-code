/*
 * SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * 1D convolution — 33-tap box filter (the interface is conv1d.h).
 *
 * Naive implementation: every thread independently loads FILTER_LEN
 * elements from global memory. Adjacent threads load heavily overlapping
 * regions, flooding DRAM with redundant reads (~33× the minimum traffic).
 */

#include "conv1d.h"

static const int BLOCK = 256;

__global__ void conv1d(
        float* __restrict__ out,
        const float* __restrict__ in,
        const float* __restrict__ filter,
        int n)
{
    int i = blockIdx.x * blockDim.x + threadIdx.x;
    if (i >= n) return;

    float sum = 0.0f;
    for (int k = -RADIUS; k <= RADIUS; k++) {
        int j = i + k;
        sum += filter[k + RADIUS] * (j >= 0 && j < n ? in[j] : 0.0f);
    }
    out[i] = sum;
}

cudaError_t conv1d_launch(float* out, const float* in, const float* filter, int n)
{
    conv1d<<<(n + BLOCK - 1) / BLOCK, BLOCK>>>(out, in, filter, n);
    return cudaGetLastError();
}
