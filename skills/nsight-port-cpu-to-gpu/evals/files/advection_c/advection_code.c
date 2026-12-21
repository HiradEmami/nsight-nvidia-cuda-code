// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.

// 1D linear advection, u_t + a u_x = 0, on a periodic domain with a
// first-order upwind scheme.
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

// Returns a periodic index (0 <= idx < n)
int periodic_index(int i, int n) {
  return ((i % n) + n) % n;
}

void advection_kernel(const double* u_in, double* u_out, int n, double dt,
                      double dx, double a) {
  double c = a * dt / dx;
  for (int i = 0; i < n; ++i) {
    if (a >= 0.0) {
      int im = periodic_index(i - 1, n);
      u_out[i] = u_in[i] - c * (u_in[i] - u_in[im]);
    } else {
      int ip = periodic_index(i + 1, n);
      u_out[i] = u_in[i] - c * (u_in[ip] - u_in[i]);
    }
  }
}

int main(void) {
  const int n = 256;
  const double pi = 3.141592653589793;
  const double length = 1.0;
  const double a = 1.0;  // advection speed
  const double cfl = 0.5;
  const double t_final = 0.5;

  double dx = length / (double)n;
  double dt = cfl * dx / fabs(a);

  double* u = malloc((size_t)n * sizeof *u);
  double* u_new = malloc((size_t)n * sizeof *u_new);
  double* x = malloc((size_t)n * sizeof *x);
  if (u == NULL || u_new == NULL || x == NULL) {
    fprintf(stderr, "allocation failed\n");
    return 1;
  }

  // Initial condition: one period of a sine wave
  for (int i = 0; i < n; ++i) {
    x[i] = i * dx;
    u[i] = sin(2.0 * pi * x[i] / length);
  }

  double t = 0.0;
  int nsteps = 0;
  while (t < t_final) {
    if (t + dt > t_final) dt = t_final - t;
    advection_kernel(u, u_new, n, dt, dx, a);
    memcpy(u, u_new, (size_t)n * sizeof *u);
    t = t + dt;
    nsteps = nsteps + 1;
  }

  // Exact solution is the initial wave shifted by a*t_final
  double err = 0.0;
  for (int i = 0; i < n; ++i) {
    err = fmax(err, fabs(u[i] - sin(2.0 * pi * (x[i] - a * t_final) / length)));
  }

  double sum = 0.0;
  for (int i = 0; i < n; ++i) sum += u[i];

  printf("cells: %d  steps: %d\n", n, nsteps);
  printf("sum(u):        %14.6E\n", sum);
  printf("max |u-exact|: %14.6E\n", err);

  free(x);
  free(u_new);
  free(u);
  return 0;
}
