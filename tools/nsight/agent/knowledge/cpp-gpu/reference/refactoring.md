# Preparing C and C++ code to move to the GPU

The reasons to prepare a region and the transforms that expose parallelism are in
`/usr/local/share/nsight/knowledge/gpu-port/reference/refactoring.md`. These are their C and C++
forms. Each change compiles with the program's existing compiler and flags, without `nvcc`.

## C and C++ forms

- **A host-parallel region spanning several calls** is a `#pragma omp parallel` region, a TBB
  `parallel_for` body, or a `std::for_each` with an execution policy; the region is what a
  device version replaces.
- **Code that reads its enclosing scope** is a member function reading `this`'s members, or a
  lambda capturing by reference. Extract a free function that takes the members it uses as
  arguments.
- **Structured data that cannot be flattened** is an array of objects with container or pointer
  members, an object reached through a base-class pointer, or a node-based container. The
  fields become arrays (`/usr/local/share/nsight/knowledge/cpp-gpu/reference/data.md`).
- **Virtual dispatch in the hot loop.** A call through a base-class pointer per element becomes
  a template parameter, a `switch` over a type tag, or a loop per type after grouping the
  elements by type.
- **Exceptions in the hot loop.** A `throw` per element becomes an error flag or count checked
  after the loop.
- **Allocation in the hot loop.** A container or `new` per element or per call becomes scratch
  allocated once and passed in.

## Extracting a compute routine

```cpp
// before: the hot loop lives in a member function that also does I/O
void Solver::step(double dt) {
  read_forcing();
  for (std::size_t j = 0; j < ny_; ++j)
    for (std::size_t i = 0; i < nx_; ++i)
      rhs_[j * nx_ + i] = /* ... u_, v_ ... */;
  if (it_ % 100 == 0) write_restart();
}

// after: a free function with explicit arguments, in a header a test program can include
void compute_rhs(double* rhs, const double* u, const double* v,
                 std::size_t nx, std::size_t ny, double dt);

void Solver::step(double dt) {
  read_forcing();
  compute_rhs(rhs_.data(), u_.data(), v_.data(), nx_, ny_, dt);
  if (it_ % 100 == 0) write_restart();
}
```

`compute_rhs` takes raw pointers and extents, holds no I/O and reads no members, so it can be
tested in isolation against the original and moved.
