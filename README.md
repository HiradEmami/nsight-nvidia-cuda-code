<p align="center">
  <a href="https://developer.nvidia.com/tools-overview"><img alt="NVIDIA Nsight Developer Tools" src="https://img.shields.io/badge/NVIDIA-Nsight%20Developer%20Tools-76B900?logo=nvidia&logoColor=white"></a>
</p>

# NVIDIA Nsight Developer Tools

NVIDIA Nsight Developer Tools are a set of libraries, SDKs, and developer tools for building, debugging, profiling, and developing software for accelerated computing hardware.
This repository hosts agent-facing assets for Nsight developer workflows, including skills that help agents work with NVIDIA developer tools.

**[Explore NVIDIA Nsight Developer Tools on NVIDIA Developer →](https://developer.nvidia.com/tools-overview)**

## Skills

Nsight AI Skills can be found under `skills/`.

| Skill | Description |
| --- | --- |
| `nsight-systems` | Analyze NVIDIA Nsight Systems reports and investigate CPU, GPU, CUDA, and graphics performance using the native `nsys` CLI. |
| `nsight-port-cpu-to-gpu` | Port Fortran and C++ HPC applications to NVIDIA GPUs (Fortran: OpenACC, OpenMP offload, do concurrent, CUDA Fortran; C++: CUDA, Kokkos, OpenACC, OpenMP offload, standard parallelism) with an Nsight Systems profile-guided loop and per-function numerical verification against the original code. |
| `compute-sanitizer-diagnose-cuda-bugs` | Detect and diagnose CUDA correctness bugs with NVIDIA Compute Sanitizer, including memory errors, shared-memory races, uninitialized reads, and synchronization/barrier issues. |

## Tools

| Tool | Description |
| --- | --- |
| [`tools/nsight`](tools/nsight) | Nsight AI Agent: runs a coding agent (Claude Code or Codex) on a CUDA project inside a locked-down container, working toward a goal you set, such as making a kernel faster or porting code to the GPU. Each verified change is committed to a branch for you to review. |

## More Nsight on GitHub

| Repository | Description |
| --- | --- |
| [Nsight Visual Studio Code Edition](https://github.com/NVIDIA/nsight-vscode-edition) | A Visual Studio Code extension for building and debugging CUDA applications. |
| [Nsight Python](https://github.com/NVIDIA/nsight-python) | A Python interface for kernel profiling built on Nsight tools. |
| [Nsight Aftermath Samples](https://github.com/NVIDIA/nsight-aftermath-samples) | Samples for the Nsight Aftermath SDK. |
| [Nsight Systems Plugins](https://github.com/NVIDIA/NsightSystemsPlugins) | References to third-party Nsight Systems plugins. |
| [Nsight Training](https://github.com/NVIDIA/nsight-training) | Training material for Nsight developer tools. |

## Contributions

This project is currently not accepting contributions.
