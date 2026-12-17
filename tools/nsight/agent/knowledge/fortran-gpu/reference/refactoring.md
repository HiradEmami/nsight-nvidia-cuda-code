# Preparing Fortran code to move to the GPU

The reasons to prepare a region and the transforms that expose parallelism are in
`/usr/local/share/nsight/knowledge/gpu-port/reference/refactoring.md`. These are their Fortran
forms. Standard Fortran only.

## Fortran forms

- **A host-parallel region spanning several calls** is usually an `!$OMP PARALLEL` region; the
  region is what a device version replaces.
- **Code that reads its enclosing scope** is an internal procedure relying on host association:
  routines under a `program ... contains` or a parent routine's `contains` read the parent's
  variables. Move them into a module with every variable they use as an explicit argument.
  When the routines share many scalars (dimensions, parameters), those move to a state module
  the routines `use`, while arrays stay explicit arguments so a test program can pass its own.
- **Structured data that cannot be flattened** is an array of derived types, a deeply nested
  allocatable component, or a polymorphic object.

## Strided blocks

```fortran
! before: driver owns i and j, callee owns k
do j = js, je
  do i = is, ie
    call column_work(a(i,:,j), b(i,:,j), ks, ke)
  end do
end do

! after: driver passes block bounds; callee loops i, j, k itself
do j0 = js, je, stride
  do i0 = is, ie, stride
    call column_work(a, b, ia,ib, ka,kb, ja,jb,           &   ! declared bounds
                     i0, min(i0+stride-1, ie), ks, ke,    &   ! loop bounds
                     j0, min(j0+stride-1, je))
  end do
end do
```

With `stride = 1` the CPU behaviour is the original. A device version replaces the whole
driver loop with one kernel over `(i, j)` (and `k`, where independent); the callee becomes a
device routine called per thread.

## Extracting a compute routine

```fortran
! before
subroutine step(state, n, dt)
  call read_forcing(...)                       ! I/O
  do j = 1, n; do i = 1, n
    state%rhs(i,j) = ...                       ! hot compute on derived-type components
  end do; end do
  if (mod(it,100) == 0) call write_restart(...)
end subroutine

! after
subroutine step(state, n, dt)
  call read_forcing(...)
  call compute_rhs(state%rhs, state%u, state%v, n, dt)
  if (mod(it,100) == 0) call write_restart(...)
end subroutine

subroutine compute_rhs(rhs, u, v, n, dt)        ! in a module, explicit arguments, no I/O
  real, intent(out) :: rhs(n,n)
  real, intent(in)  :: u(n,n), v(n,n)
  ...
end subroutine
```

`compute_rhs` can now be translated, tested in isolation against the original, and moved.

## A flat entry point for derived-type callers

```fortran
subroutine kernel_flat(a, b, is, ie, js, je, nk, dt)
  integer, intent(in) :: is, ie, js, je, nk
  real, intent(inout) :: a(is:ie, nk, js:je)
  real, intent(in)    :: b(is:ie, nk, js:je), dt
```

The original keeps its signature and calls the flat entry point with the components; every
non-1 lower bound crosses explicitly.
