# Building a mixed Fortran / C++ / device program

The build facts every port shares are in
`/usr/local/share/nsight/knowledge/gpu-port/reference/building.md`. These are Fortran's.

## Preprocessing

- C, C++ and CUDA sources are preprocessed by default; the configuration that enables a
  switch passes `-D<SWITCH>` to them.
- Fortran sources are preprocessed only when the compiler is told to (`-cpp` for gfortran,
  `-Mpreprocess` for nvfortran, `-fpp` for ifx) or when the file has an uppercase suffix
  (`.F`, `.F90`). With preprocessing off, a `#ifdef` in a lowercase `.f90` stops the compile —
  in every configuration that compiles the file, including a CPU baseline that never sets the
  switch. The silent case is preprocessing on and `-D<SWITCH>` missing: the Fortran call-site
  dispatch compiles out, and the program runs the original.

## One compiler family for every configuration

The CPU and device configurations use the same Fortran compiler (nvfortran for both, say, not
gfortran for one). Module files from different compilers are incompatible, and a comparison
across compilers mixes the compiler's differences with the port's.

## Linking

- A Fortran main linked by gfortran adds `-lstdc++` for C++ objects and `-lcudart` (with the
  CUDA library path) for device objects; nvfortran uses `-c++libs` and `-cuda`.

## Module files

Fortran module files (`.mod`) belong to the build tree of their configuration: a changed module
interface with a stale `.mod` from another configuration compiles against the wrong interface.
Changing a widely used module recompiles everything that uses it.

## NVTX ranges from Fortran

A small module binds `nvtxRangePushA`/`nvtxRangePop` through `bind(C)`:

```fortran
module nvtx_ranges
  use iso_c_binding
  interface
    integer(c_int) function nvtx_push(name) bind(C, name="nvtxRangePushA")
      import :: c_char, c_int
      character(kind=c_char) :: name(*)
    end function
    integer(c_int) function nvtx_pop() bind(C, name="nvtxRangePop")
      import :: c_int
    end function
  end interface
end module
! ierr = nvtx_push("step"//c_null_char) ... ierr = nvtx_pop()
```

The NVTX v3 header-only API exports no symbols to bind to; the toolkit's interop library does:
link `-lnvtx3interop`. CUDA 13 does not ship `libnvToolsExt`.
