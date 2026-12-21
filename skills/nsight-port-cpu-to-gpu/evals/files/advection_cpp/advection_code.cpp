// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.

// 1D linear advection, u_t + a u_x = 0, on a periodic domain with a
// first-order upwind scheme.
#include <algorithm>
#include <cmath>
#include <cstdio>
#include <vector>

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

int main() {
  const int n = 256;
  const double pi = 3.141592653589793;
  const double length = 1.0;
  const double a = 1.0;  // advection speed
  const double cfl = 0.5;
  const double t_final = 0.5;

  double dx = length / static_cast<double>(n);
  double dt = cfl * dx / std::fabs(a);

  std::vector<double> u(n), u_new(n), x(n);

  // Initial condition: one period of a sine wave
  for (int i = 0; i < n; ++i) {
    x[i] = i * dx;
    u[i] = std::sin(2.0 * pi * x[i] / length);
  }

  double t = 0.0;
  int nsteps = 0;
  while (t < t_final) {
    if (t + dt > t_final) dt = t_final - t;
    advection_kernel(u.data(), u_new.data(), n, dt, dx, a);
    u = u_new;
    t = t + dt;
    nsteps = nsteps + 1;
  }

  // Exact solution is the initial wave shifted by a*t_final
  double err = 0.0;
  for (int i = 0; i < n; ++i) {
    err = std::max(err, std::fabs(u[i] - std::sin(2.0 * pi * (x[i] - a * t_final) / length)));
  }

  double sum = 0.0;
  for (int i = 0; i < n; ++i) sum += u[i];

  std::printf("cells: %d  steps: %d\n", n, nsteps);
  std::printf("sum(u):        %14.6E\n", sum);
  std::printf("max |u-exact|: %14.6E\n", err);
  return 0;
}
