# Device memory for arrays a Fortran program owns

The three ways to make host-owned arrays visible to kernels — managed, system-coherent and
explicit device memory — are in
`/usr/local/share/nsight/knowledge/gpu-port/reference/device-code.md`. System-coherent memory
changes no Fortran allocation; managed memory needs a Fortran shim.

## Managed memory from Fortran

A plain `allocate` gives host memory; the array a kernel touches must come from the managed
allocator, so the Fortran side gets a small allocation shim:

```fortran
module device_alloc
  use iso_c_binding
  implicit none
  interface
    integer(c_int) function cudaMallocManaged(ptr, bytes, flags) bind(C, name="cudaMallocManaged")
      import :: c_ptr, c_size_t, c_int
      type(c_ptr), intent(out) :: ptr
      integer(c_size_t), value :: bytes
      integer(c_int), value :: flags
    end function
  end interface
contains
  subroutine alloc_managed_3d(a, i0, i1, k0, k1, j0, j1)
    real(c_float), pointer, intent(out) :: a(:,:,:)
    integer, intent(in) :: i0, i1, k0, k1, j0, j1
    type(c_ptr) :: p
    real(c_float), pointer :: tmp(:,:,:)
    integer(c_size_t) :: bytes
    ! Each extent widened before the product, which overflows default integer past 2**31.
    bytes = int(i1-i0+1, c_size_t) * int(k1-k0+1, c_size_t) * int(j1-j0+1, c_size_t) &
            * c_sizeof(0.0_c_float)
    if (cudaMallocManaged(p, bytes, 1) /= 0) error stop "cudaMallocManaged failed"
    call c_f_pointer(p, tmp, [i1-i0+1, k1-k0+1, j1-j0+1])
    a(i0:, k0:, j0:) => tmp                       ! keep the original lower bounds
  end subroutine
end module
```

The array becomes `pointer` (not `allocatable`) and the allocation site is switched, so the CPU
build keeps its ordinary `allocate`. The shim is silently bypassed when the switch does not
reach the Fortran compiler, when the array stays `allocatable`, or when the array crosses a
`bind(C)` boundary as an array dummy and the compiler passes a temporary copy (pass
`c_loc(a)` as `type(c_ptr), value`). A managed build that gives correct results is not proof
the shim is in use; the allocation path being compiled in is.
