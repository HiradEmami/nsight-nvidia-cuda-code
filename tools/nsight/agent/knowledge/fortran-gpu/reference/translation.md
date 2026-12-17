# Translating Fortran compute for the GPU

A moved region gets a second implementation that the build can select instead of the
original; the original stays in the tree, unchanged except at the call site, and remains the
reference every translation is checked against. The GPU programming model is whatever the
job environment's toolchain provides — CUDA C++ called from Fortran through C interoperability is
the route described here; directive and Fortran-native routes are in
`/usr/local/share/nsight/knowledge/fortran-gpu/reference/other-routes.md`.

## Selecting the implementation

A preprocessor switch at the call site selects the original or the translation. When the
translation has a CPU form and a device form (below), a second switch inside the translation
selects between them, so three configurations are buildable: original, translated-on-CPU, and
on-device. The switch names follow any convention the repository already has. A switch only
works if it reaches every compiler that compiles a file containing it — see
`/usr/local/share/nsight/knowledge/fortran-gpu/reference/building.md`.

## The translation's two symbols

When a region is translated to C++ before being moved to the device, it has two entry points:

- `<name>_host` — the translated CPU body. It never contains the device switch.
- `<name>_c` (the name the Fortran call site binds to) — a dispatcher that calls the device
  implementation when the device switch is on and `<name>_host` otherwise.

A test that checks the device implementation against the CPU translation calls `<name>_host`
directly. If the two collapse into one symbol, the "CPU reference" in a device build dispatches
to the device, the comparison is the device against itself, and it passes with a difference of
exactly zero. When the region goes straight to the device without a CPU C++ stage, the
original Fortran is the reference and there is one translated symbol. The Fortran test program
that compares them is in `/usr/local/share/nsight/knowledge/fortran-gpu/reference/focused-test.md`.

## Going through CPU C++ first

Translating to C++ on the CPU before writing device code separates two kinds of error:
translation mistakes (indexing, intrinsics, precision) show up against the Fortran on the CPU,
where they are easy to localize; device mistakes (races, bounds, synchronization) show up
afterwards against a C++ version already known to match. For a small, regular loop nest the
intermediate step adds a cycle for little benefit; for a long routine with many branches,
intrinsics, or precision-sensitive arithmetic it is the faster path to a correct device
version.

## Interface across the language boundary

- **Binding.** The Fortran side declares an `interface` with `bind(C, name="...")` and
  `iso_c_binding` kinds; the C++ side declares the function `extern "C"`. No name mangling to
  guess.
- **Scalars** pass by value (`value` attribute); arrays pass as pointers to the caller's
  storage.
- **Arrays across the boundary without copies.** An array dummy in a `bind(C)` interface
  (`real(c_float) :: a(*)` or `a(:)`) lets the compiler pass a contiguous temporary copy
  instead of the caller's storage — and some compilers do. The kernel then works on the copy,
  and device-resident or managed allocations are silently bypassed. Passing the address
  explicitly avoids it: the dummy is `type(c_ptr), value`, the actual is `c_loc(a)`, and the
  array carries the `target` (or `pointer`) attribute.
- **`c_loc` takes a contiguous array.** Given a strided section or a non-contiguous
  assumed-shape dummy, C receives the first element's address and stride-1 indexing reads the
  wrong elements. A section passes as a contiguous copy made explicitly, or with its stride as an
  argument; an assumed-shape dummy that must be contiguous is declared `contiguous`.
- **Intent.** `intent(in)` arrays become `const T*` and `intent(in)` scalars pass by value;
  `intent(out)` and `intent(inout)` become `T*`.
- **Types.** `real(4)`/`real` → `float`; `real(8)`/`double precision` → `double`; `integer` →
  `int`; `logical` → an integer with the compiler's `.true.` value stated explicitly, never a
  C `bool` by reference. A code compiled with real-promotion flags (`-fdefault-real-8`, `-r8`)
  has `real` = `double`; the build flags decide the C type.
- **Derived types** do not cross the boundary. Their components are passed as separate arrays
  and scalars.

## Layout and bounds

- Fortran arrays are column-major. The translation indexes the caller's flat buffer the
  Fortran way and never transposes: for `a(i,k,j)` declared `a(i0:i1, k0:k1, j0:j1)`, the
  0-based offset is `(i-i0) + (i1-i0+1)*((k-k0) + (k1-k0+1)*(j-j0))`. A transposed or
  mis-strided index shows up as large, structured differences.
- **Declared extent and loop extent are different.** Many codes declare arrays over a memory
  range larger than the range they compute on (halo or tile padding). The strides come from
  the declared bounds; the loops run over the narrower compute bounds. Both sets cross the
  boundary as explicit integers, along with every non-1 lower bound.
- A loop `do i = is, ie` maps to `for (int i = is; i <= ie; ++i)` with the offset formula
  above, or to 0-based loops with the bounds shifted consistently — one convention per
  translation.

## Intrinsics and expressions that change meaning in C

| Fortran | Naive C | Correct C | Differs where |
|---|---|---|---|
| `modulo(a,p)` (floored) | `a % p` | `((a % p) + p) % p` | negative `a` |
| `mod(a,p)` (truncated) | — | `a % p` (correct as is) | do not "fix" it to floored |
| `a/b` (integers) | — | `a / b` (correct as is; both truncate, `-7/2` is `-3`) | do not "fix" it to floored |
| `sign(a,b)` | `(b<0?-1:1)*fabs(a)` | `copysign(a,b)` | `b = -0.0` |
| `nint(x)` | `(int)(x+0.5)`, `rint(x)` | `lround(x)` | negative `x`; `rint` rounds half to even |
| `x**2`, `x**3` (integer power) | `pow(x,2)` | `x*x`, `x*x*x` | rounding; speed |
| `x**y` (real power, single) | `pow(x,y)` | `powf(x,y)` | `pow` promotes to double |
| `max(a,b)`, `min` with NaN | `a>b?a:b` | `fmaxf`/`fminf` or the same comparison order as the compiler emits | NaN operands |
| `dim(a,b)` | — | `fmaxf(a-b, 0.f)` | — |
| `aint`, `anint`, `int(x)` | `(int)x` for `int` only | `truncf`, `roundf` | `aint`/`anint` return reals |

A wrapped index used in several places goes through one helper with one correct
implementation. A wrong intrinsic in an index expression reads valid memory at the wrong place
and corrupts a value instead of crashing.

## Single precision

Fortran `real` code compiled at single precision changes meaning when translated naively:

- **Literal promotion.** In C, `0.5` is a `double`; `x * 0.5` evaluates in double and rounds
  back. Fortran `0.5` is single. Single-precision translations write `0.5f`, use `sqrtf`,
  `expf`, `logf`, `powf`, `fabsf`, and declare temporaries `float`. A double literal in a
  single-precision expression changes the result in the last bits and, in a loop that is
  memory-bound, the speed.
- **Fortran-specific constants.** `1.e-9`, `3.e8` and the like are single in Fortran; a
  constant written with `d` exponent (`1.d-9`) or kind suffix (`_8`) is double and stays double.
- **Mixed-precision intent.** Some routines deliberately accumulate in double (`real(8)`
  temporaries, `dble()` conversions); those stay double.

## Module state and other Fortran constructs

- **Module variables read by the region** — constants computed once at initialization
  (`save` variables set by an `init` routine, lookup tables) — become explicit arguments, a
  struct of parameters passed by value, or device-global constants (`__constant__` memory for
  small read-only sets, device arrays for tables) initialized once after the Fortran init has
  run. Values that change between calls are arguments.
- **Statement functions** (`f(x) = expr` declared in the specification part) are inlined
  expressions; they become `inline` device functions with the same argument types.
- **`save` locals, `data` statements** — per-routine static state; a device version needs it
  as an explicit array or constant, initialized once.
- **`goto`, computed control flow, early `return`** inside a loop body translate to structured
  `if`/`continue`/`break` in the per-element body; a `goto` that leaves the whole loop nest is a
  per-thread early exit.
- **`where`/`forall`, array syntax, `sum`/`maxval`** — elementwise array statements are loops;
  reductions are reductions on the device
  (`/usr/local/share/nsight/knowledge/gpu-port/reference/device-code.md`).

## Device code

The device code for a translated region follows
`/usr/local/share/nsight/knowledge/gpu-port/reference/device-code.md`. From Fortran, the first
index `i` is the contiguous one and maps to `threadIdx.x`. A loop over `k` that carries a
dependency (a downward sweep, a tridiagonal solve, sedimentation) stays sequential inside one
thread per `(i,j)` column. Arrays the Fortran program owns are made device-accessible as
`/usr/local/share/nsight/knowledge/fortran-gpu/reference/device-memory.md` describes.

## Large routines

A long routine is translated after it has been split into pieces of manageable size
(`/usr/local/share/nsight/knowledge/gpu-port/targeting.md`), each piece behind the same switch
convention. Within a piece, translate and check in chunks — one loop nest or process at a time,
building and comparing after each — so a mismatch is localized to the chunk just added.
