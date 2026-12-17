# C and C++ data structures on the device

The three ways to make host-owned arrays visible to kernels — managed, system-coherent and
explicit device memory — are in
`/usr/local/share/nsight/knowledge/gpu-port/reference/device-code.md`. These are the C and C++
forms.

## What the device can read

- A kernel reads flat arrays through raw pointers. Containers, strings, maps, lists and trees are
  host structures: their storage is reached through pointers the host owns, and a node-based
  structure is a chain of host allocations.
- An object whose members point to other allocations (a `std::vector` member, an array of
  pointers, `double**`) needs every allocation it points to made device-accessible, and the
  pointers inside rewritten — a deep copy. Flattening it is usually smaller: one array per field
  plus index arrays (CSR offsets for jagged data, integer indices for links).
- An array of structs whose kernel reads one or two fields loads whole structs per thread. A
  struct of arrays, one contiguous array per field, lets neighbouring threads read neighbouring
  elements.
- C and C++ arrays are row-major: the last index is the contiguous one and goes on
  `threadIdx.x`.

## Owning device memory from C++

- `thrust::device_vector` owns device memory from host code and is passed to a kernel as
  `thrust::raw_pointer_cast(v.data())`. It is a host object: it cannot be used inside a kernel,
  and each `v[i]` read or written from the host is its own transfer.
- An RAII wrapper that frees in its destructor ties device memory to an object's lifetime. A
  static or global one is destroyed after the CUDA runtime may already be shut down at exit, and
  its `cudaFree` then returns an error.

## Managed memory from C++

A `std::vector` with an allocator that calls `cudaMallocManaged` keeps its interface on the host
and its storage readable by kernels:

```cpp
template <class T> struct managed_allocator {
  using value_type = T;
  managed_allocator() = default;
  template <class U> managed_allocator(const managed_allocator<U>&) {}
  T* allocate(std::size_t n) {
    void* p = nullptr;
    if (cudaMallocManaged(&p, n * sizeof(T)) != cudaSuccess) throw std::bad_alloc();
    return static_cast<T*>(p);
  }
  void deallocate(T* p, std::size_t) { cudaFree(p); }
};
template <class T, class U>
bool operator==(const managed_allocator<T>&, const managed_allocator<U>&) { return true; }
template <class T, class U>
bool operator!=(const managed_allocator<T>&, const managed_allocator<U>&) { return false; }

template <class T> using managed_vector = std::vector<T, managed_allocator<T>>;
// managed_vector<double> a(n); kernel<<<grid, block>>>(a.data(), a.size());
```

- The vector's constructor initializes its elements on the host, so the pages start there and
  migrate on the kernel's first touch.
- The allocator changes the vector's type: every function that takes the array as
  `std::vector<T>&` changes with it, or takes a pointer and a size instead.
- A managed build that gives correct results is not proof the managed allocation is in use — on
  a system where the GPU reads host memory, an ordinary `std::vector` gives the same results.
  `cudaPointerGetAttributes` on the pointer reports `cudaMemoryTypeManaged` when it is.
