# A focused test program in Fortran

The test program is Fortran: it calls the original routine directly and the translation
through the same `bind(C)` interface the production call site uses, so the interface layer —
argument passing, kinds, array copies at the boundary — is under test too. The statistics and
tolerances it reports are in `/usr/local/share/nsight/knowledge/gpu-port/reference/comparison.md`.

```fortran
program test_region
  use iso_c_binding
  use original_module, only: region               ! the original, called directly
  implicit none
  interface
    subroutine region_c(a, b, n, dt) bind(C, name="region_c")   ! the translation, through
      import :: c_ptr, c_int, c_float                            ! the production interface
      type(c_ptr), value :: a, b
      integer(c_int), value :: n
      real(c_float), value :: dt
    end subroutine
  end interface
  real(c_float), allocatable, target :: a_ref(:), a_new(:), b(:)
  ! read captured inputs (written at the call site during a real run)
  ! copy inputs that the routine modifies so both start from the same state
  call region(a_ref, b, n, dt)
  call region_c(c_loc(a_new), c_loc(b), n, dt)
  ! compare a_new against a_ref with the statistics above; print them; stop 1 on failure
end program
```

## Capturing inputs

Unformatted stream I/O (`access='stream'`) writes arrays exactly: the capture point at the call
site writes every input argument (and the outputs after the call) with it, and the test reads
the same file back.
