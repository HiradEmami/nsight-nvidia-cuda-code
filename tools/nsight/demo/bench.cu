/*
 * SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * Benchmark and correctness check for conv1d_launch (kernel.cu).
 *
 * Usage:
 *   ./bench              benchmark, reports ms/iter and throughput
 *   ./bench --test       correctness check, exits 0 (PASS) or 1 (FAIL)
 *   ./bench --iters N    N measurement iterations (default 50)
 */

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <cmath>
#include <cuda_runtime.h>

#include "conv1d.h"

#define CHECK(call) do {                                                       \
    cudaError_t _e = (call);                                                   \
    if (_e != cudaSuccess) {                                                   \
        fprintf(stderr, "CUDA error %s:%d: %s\n",                             \
                __FILE__, __LINE__, cudaGetErrorString(_e));                   \
        exit(1);                                                               \
    }                                                                          \
} while (0)

/* ---------- CPU reference ---------- */

void conv1d_cpu(float* out, const float* in, const float* filter, int n)
{
    for (int i = 0; i < n; i++) {
        float sum = 0.0f;
        for (int k = -RADIUS; k <= RADIUS; k++) {
            int j = i + k;
            sum += filter[k + RADIUS] * (j >= 0 && j < n ? in[j] : 0.0f);
        }
        out[i] = sum;
    }
}

/* ---------- main ---------- */

int main(int argc, char** argv)
{
    int test_mode = 0;
    int iters     = 50;
    for (int a = 1; a < argc; a++) {
        if      (strcmp(argv[a], "--test")  == 0) test_mode = 1;
        else if (strcmp(argv[a], "--iters") == 0) iters = atoi(argv[++a]);
    }

    const int N = 1 << 24;   /* 16M elements */

    float* h_in     = (float*)malloc(N          * sizeof(float));
    float* h_filter = (float*)malloc(FILTER_LEN * sizeof(float));
    for (int i = 0; i < N;          i++) h_in[i]     = sinf((float)i * 0.001f);
    for (int k = 0; k < FILTER_LEN; k++) h_filter[k] = 1.0f / FILTER_LEN;

    float *d_in, *d_filter, *d_out;
    CHECK(cudaMalloc(&d_in,     N          * sizeof(float)));
    CHECK(cudaMalloc(&d_filter, FILTER_LEN * sizeof(float)));
    CHECK(cudaMalloc(&d_out,    N          * sizeof(float)));
    CHECK(cudaMemcpy(d_in,     h_in,     N          * sizeof(float), cudaMemcpyHostToDevice));
    CHECK(cudaMemcpy(d_filter, h_filter, FILTER_LEN * sizeof(float), cudaMemcpyHostToDevice));

    /* correctness */
    if (test_mode) {
        CHECK(conv1d_launch(d_out, d_in, d_filter, N));
        CHECK(cudaDeviceSynchronize());

        float* h_out = (float*)malloc(N * sizeof(float));
        CHECK(cudaMemcpy(h_out, d_out, N * sizeof(float), cudaMemcpyDeviceToHost));

        const int CHECK_N = 1 << 16;
        float* h_ref = (float*)malloc(CHECK_N * sizeof(float));
        conv1d_cpu(h_ref, h_in, h_filter, CHECK_N);

        int pass = 1;
        for (int i = RADIUS; i < CHECK_N - RADIUS; i++) {
            if (fabsf(h_out[i] - h_ref[i]) > 1e-4f) {
                fprintf(stderr, "MISMATCH at %d: got %f expected %f\n",
                        i, h_out[i], h_ref[i]);
                pass = 0;
                break;
            }
        }
        printf("%s\n", pass ? "PASS" : "FAIL");
        free(h_ref); free(h_out);
        free(h_in); free(h_filter);
        cudaFree(d_in); cudaFree(d_filter); cudaFree(d_out);
        return pass ? 0 : 1;
    }

    /* benchmark */
    const int WARMUP = 5;
    cudaEvent_t t0, t1;
    CHECK(cudaEventCreate(&t0));
    CHECK(cudaEventCreate(&t1));

    for (int i = 0; i < WARMUP; i++)
        CHECK(conv1d_launch(d_out, d_in, d_filter, N));
    CHECK(cudaDeviceSynchronize());

    CHECK(cudaEventRecord(t0));
    for (int i = 0; i < iters; i++)
        conv1d_launch(d_out, d_in, d_filter, N);
    CHECK(cudaEventRecord(t1));
    CHECK(cudaEventSynchronize(t1));
    CHECK(cudaGetLastError());

    float ms;
    CHECK(cudaEventElapsedTime(&ms, t0, t1));
    printf("%.3f ms/iter  (%.0f Melems/s)\n",
           ms / iters, (N / 1e6f) / (ms / iters / 1000.0f));

    free(h_in); free(h_filter);
    cudaFree(d_in); cudaFree(d_filter); cudaFree(d_out);
    return 0;
}
