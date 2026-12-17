# Checking a fusion claim

A change that fuses kernels is compared as the fused kernel against the **sum** of the kernels
it replaced, on the nsys timeline. When the analysis credits the speedup to the intermediate no
longer crossing device memory, report DRAM bytes (`dram__bytes.sum`) for those kernels on both
sides; they fall by about the intermediate's write and read.

**Adversary:** a bytes mechanism with no DRAM bytes on both sides is `judgment`-level for that
mechanism — FLAG it at Q0. DRAM bytes that did not fall while the time did is a Q4 finding: the
speedup came from something other than the fusion's mechanism.
