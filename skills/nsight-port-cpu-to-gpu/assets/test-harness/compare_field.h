/* SPDX-License-Identifier: Apache-2.0
 * Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. */

/* Numerical comparison harness for Nsight AI Porting Agent standalone tests
 * of a C project (config.json:source_dialect "c"). C99, header-only.
 *
 * The C form of compare_field.hpp: the same gate, the same environment
 * overrides and the same printed lines, under a nsight_ai_port_ prefix. Copy
 * this header once per port, to the directory the active pack names, and
 * include it from the C test main. The gate is `wmad`, the normalized
 * weighted mean absolute difference against the reference field; `n_exceed`
 * and the worst element are reported so an outlier failure is reviewable
 * rather than merely a number to loosen. See references/verification-guide.md.
 *
 * Every tolerance is read from the environment (WMAD_TOL, ABS_TOL,
 * REL_TOL, REL_FLOOR, MAX_REL_CHECK) so a test never hardcodes one.
 *
 * It calls no function of the math library, so a test that includes it
 * links without -lm. */

#ifndef NSIGHT_AI_PORT_COMPARE_FIELD_H
#define NSIGHT_AI_PORT_COMPARE_FIELD_H

#include <ctype.h>
#include <math.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* Outcome of one field comparison. `wmad` gates; the rest is diagnosis. */
typedef struct {
  double wmad;
  double max_rel;
  long long n_exceed;
  long long n_total;
  size_t worst; /* flat index, 0-based */
  int nonfinite;
  /* A zero-element comparison. Every metric is trivially 0 over an empty
   * field, so it would otherwise pass while proving nothing. */
  int empty_field;
} nsight_ai_port_compare_result;

/* Gate thresholds. Defaults depend on the field's element size and are
 * then overridden from the environment. */
typedef struct {
  double wmad;
  double abs_tol;
  double rel_tol;
  double rel_floor;
  int max_rel_check;
} nsight_ai_port_tolerances;

static inline double nsight_ai_port_env_real(const char *name,
                                             double fallback) {
  const char *raw = getenv(name);
  char *end = NULL;
  double parsed;
  if (raw == NULL || raw[0] == '\0') return fallback;
  parsed = strtod(raw, &end);
  if (end == raw) return fallback;
  /* Require the whole value, not just a numeric prefix, as the C++ and
   * Fortran harnesses do: WMAD_TOL=1e-3oops keeps the default. */
  while (isspace((unsigned char)*end)) ++end;
  return (*end == '\0') ? parsed : fallback;
}

static inline int nsight_ai_port_env_flag(const char *name, int fallback) {
  const char *raw = getenv(name);
  char v[8];
  size_t i;
  if (raw == NULL || raw[0] == '\0') return fallback;
  /* Lowercase first, so MAX_REL_CHECK=FALSE means the same thing here as in
   * the C++ and Fortran harnesses. A value longer than any accepted word
   * matches none of them and keeps the default. */
  for (i = 0; raw[i] != '\0'; ++i) {
    if (i + 1 >= sizeof v) return fallback;
    v[i] = (char)tolower((unsigned char)raw[i]);
  }
  v[i] = '\0';
  if (strcmp(v, "0") == 0 || strcmp(v, "off") == 0 ||
      strcmp(v, "false") == 0 || strcmp(v, "no") == 0)
    return 0;
  if (strcmp(v, "1") == 0 || strcmp(v, "on") == 0 ||
      strcmp(v, "true") == 0 || strcmp(v, "yes") == 0)
    return 1;
  return fallback;
}

/* Element-size defaults, then environment overrides. Pass the size of the
 * field's element type: sizeof(double) or sizeof(float). */
static inline nsight_ai_port_tolerances nsight_ai_port_tolerances_for(
    size_t elem_size) {
  nsight_ai_port_tolerances tol;
  tol.wmad = 1e-12;
  tol.abs_tol = 1e-12;
  tol.rel_tol = 1e-10;
  tol.rel_floor = 1e-10;
  tol.max_rel_check = 1;
  if (elem_size <= sizeof(float)) {
    tol.wmad = 1e-6;
    tol.abs_tol = 1e-5;
    tol.rel_tol = 1e-4;
  }
  tol.wmad = nsight_ai_port_env_real("WMAD_TOL", tol.wmad);
  tol.abs_tol = nsight_ai_port_env_real("ABS_TOL", tol.abs_tol);
  tol.rel_tol = nsight_ai_port_env_real("REL_TOL", tol.rel_tol);
  tol.rel_floor = nsight_ai_port_env_real("REL_FLOOR", tol.rel_floor);
  tol.max_rel_check =
      nsight_ai_port_env_flag("MAX_REL_CHECK", tol.max_rel_check);
  return tol;
}

static inline double nsight_ai_port_abs_(double x) { return x < 0.0 ? -x : x; }

/* Shared body of the typed entry points: element i of each array is read
 * through the getter, so float and double fields use one implementation
 * and accumulate in double. */
static inline nsight_ai_port_compare_result nsight_ai_port_compare_core_(
    const void *a, const void *ref, const void *w, size_t n,
    const nsight_ai_port_tolerances *tol,
    double (*get)(const void *, size_t)) {
  nsight_ai_port_compare_result c;
  double peak = 0.0, floor_v, num = 0.0, den = 0.0;
  size_t i;
  c.wmad = 0.0;
  c.max_rel = 0.0;
  c.n_exceed = 0;
  c.n_total = (long long)n;
  c.worst = 0;
  c.nonfinite = 0;
  c.empty_field = 0;
  if (n == 0) {
    c.empty_field = 1;
    return c;
  }

  /* Non-finite anywhere is an unconditional failure, never waivable. */
  for (i = 0; i < n; ++i) {
    const double ai = get(a, i), ri = get(ref, i);
    if (!isfinite(ai) || !isfinite(ri)) {
      c.nonfinite = 1;
      c.worst = i;
      c.wmad = HUGE_VAL;
      c.max_rel = HUGE_VAL;
      c.n_exceed = -1;
      return c;
    }
    if (nsight_ai_port_abs_(ri) > peak) peak = nsight_ai_port_abs_(ri);
  }

  /* Magnitude floor: cells far below the field peak cannot manufacture a
   * huge relative error out of numerical dust. */
  floor_v = tol->rel_floor * peak;

  for (i = 0; i < n; ++i) {
    const double wi = (w != NULL) ? get(w, i) : 1.0;
    const double ai = get(a, i), ri = get(ref, i);
    const double ad = nsight_ai_port_abs_(ai - ri);
    const double rd = ad / (nsight_ai_port_abs_(ri) + floor_v);
    num += wi * ad;
    den += wi * nsight_ai_port_abs_(ri);
    if (rd > c.max_rel) {
      c.max_rel = rd;
      c.worst = i;
    }
    /* An element passes if EITHER tolerance is met, so it counts as an
     * exceedance only when both are exceeded. */
    if (ad > tol->abs_tol && rd > tol->rel_tol) ++c.n_exceed;
  }

  c.wmad = (den > 0.0) ? num / den : num;
  return c;
}

static inline double nsight_ai_port_get_f64_(const void *p, size_t i) {
  return ((const double *)p)[i];
}

static inline double nsight_ai_port_get_f32_(const void *p, size_t i) {
  return (double)((const float *)p)[i];
}

/* Compare `a` against reference `ref` over `n` elements. `w` carries the
 * physical weight of each element (cell volume or area on a non-uniform
 * mesh) and may be NULL, meaning 1. */
static inline nsight_ai_port_compare_result nsight_ai_port_compare_field_f64(
    const double *a, const double *ref, size_t n,
    const nsight_ai_port_tolerances *tol, const double *w) {
  return nsight_ai_port_compare_core_(a, ref, w, n, tol,
                                      nsight_ai_port_get_f64_);
}

/* The same for a float field (pass sizeof(float) to tolerances_for). */
static inline nsight_ai_port_compare_result nsight_ai_port_compare_field_f32(
    const float *a, const float *ref, size_t n,
    const nsight_ai_port_tolerances *tol, const float *w) {
  return nsight_ai_port_compare_core_(a, ref, w, n, tol,
                                      nsight_ai_port_get_f32_);
}

/* Print the four required numbers and apply the gate. Returns 1 when the
 * comparison passes, 0 when it fails; the caller decides how to fail
 * (typically `if (!nsight_ai_port_report_and_gate(...)) return 1;`). */
static inline int nsight_ai_port_report_and_gate(
    const nsight_ai_port_compare_result *c,
    const nsight_ai_port_tolerances *tol, const char *label) {
  if (c->empty_field) {
    printf("EMPTY FIELD: zero elements compared, so the result would "
           "prove nothing\n");
    printf("VERIFICATION FAILED (empty field): %s\n", label);
    return 0;
  }

  if (c->nonfinite) {
    printf("NON-FINITE VALUES in %s at flat index %zu\n", label, c->worst);
    printf("VERIFICATION FAILED (non-finite): %s\n", label);
    return 0;
  }

  printf("compare %s: wmad %.5e  max_rel %.5e\n", label, c->wmad,
         c->max_rel);
  printf("  n_exceed %lld of %lld  worst_idx %zu\n", c->n_exceed,
         c->n_total, c->worst);

  if (c->wmad > tol->wmad) {
    printf("VERIFICATION FAILED (wmad): %s\n", label);
    return 0;
  }

  /* The outlier bound IS reviewable: see verification-guide.md,
   * "Reviewing an outlier failure". */
  if (tol->max_rel_check && c->n_exceed > 0) {
    printf("VERIFICATION FAILED (outliers) - review before waiving: %s\n",
           label);
    return 0;
  }

  printf("VERIFICATION PASSED: %s\n", label);
  return 1;
}

#endif /* NSIGHT_AI_PORT_COMPARE_FIELD_H */
