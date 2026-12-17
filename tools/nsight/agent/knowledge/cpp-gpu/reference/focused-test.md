# A focused test program in C or C++

The statistics and tolerances it reports are in
`/usr/local/share/nsight/knowledge/gpu-port/reference/comparison.md`.

## The reference

The test calls the original and the port on the same inputs. In C and C++ the two can share a
source file, so the reference is one that no device change can reach:

- the original function kept untouched under its own name (`region_reference`) beside the port,
  compiled by the host compiler with the original build's flags; or
- outputs captured from the original build at the call site, compared against the device
  build's on the same captured inputs.

A `__host__ __device__` function called on the host in the device build is not a reference: it
is the port's source.

## The test program

```cpp
#include "region.h"            // the production entry point: region(a, b, n, dt)
#include "region_reference.h"  // the untouched original: region_reference(a, b, n, dt)

int main() {
  std::vector<float> b = read_capture<float>("region.b.bin");   // captured inputs
  std::vector<float> a_in = read_capture<float>("region.a.bin");
  std::vector<float> a_ref = a_in, a_new = a_in;  // in-place arguments start from the same state
  region_reference(a_ref.data(), b.data(), n, dt);
  region(a_new.data(), b.data(), n, dt);          // the port, through the production interface
  // compare a_new against a_ref with the statistics; print them; return 1 on failure
}
```

When the device build makes the region's arrays managed or device-resident, the test allocates
them the way the production call site does, so it passes the port the kind of memory the run
does.

## Capturing inputs

A capture point at the call site, behind a build switch or an environment variable, writes each
input array with `fwrite` (and the outputs after the call, for the reference) on a chosen call;
`fread` in the test reads the same bytes back, so every value is exact.
