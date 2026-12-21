#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Install the toolchain used to verify the Nsight skills' flavor packs on a
# real GPU: the NVIDIA HPC SDK (nvc, nvc++, nvfortran, nvcc, compute-sanitizer,
# Nsight Systems `nsys`) and, optionally, Kokkos 4.
#
# Target: Ubuntu / Debian on x86_64, including WSL 2. Needs root.
# Everything this script adds is recorded under $PREFIX/state so that
# remove.sh can undo exactly that and nothing else.
#
# From Windows (repo root, PowerShell):
#   wsl -d Ubuntu -u root -- bash dev/wsl-toolchain/install.sh --dry-run
#   wsl -d Ubuntu -u root -- bash dev/wsl-toolchain/install.sh --accept-nvidia-license
# compute-sanitizer under WSL also needs, once, from an elevated PowerShell:
#   powershell -ExecutionPolicy Bypass -File dev\wsl-toolchain\sanitizer-debug-interface.ps1 -Enable

set -euo pipefail

PREFIX=/opt/nsight-skill-dev
HPCSDK=auto
WITH_KOKKOS=0
KOKKOS_TAG=4.7.04
SKIP_SMOKE=0
DRY_RUN=0
ACCEPT_LICENSE=0

EULA_URL=https://docs.nvidia.com/hpc-sdk/eula/index.html
REPO_URL=https://developer.download.nvidia.com/hpc-sdk/ubuntu
KEYRING=/usr/share/keyrings/nvidia-hpcsdk-archive-keyring.gpg
SOURCES=/etc/apt/sources.list.d/nvhpc.list

# Sizes in GB, read from NVIDIA's apt index (Size / Installed-Size) on
# 2026-12-09. BASE_CUDA is the CUDA major the base package bundles.
declare -A DL_GB=([25.7]=5.58 [26.11]=5.62)
declare -A INST_GB=([25.7]=18.22 [26.11]=16.02)
declare -A BASE_CUDA=([25.7]=12 [26.11]=13)

usage() {
    cat <<'EOF'
Usage: install.sh --accept-nvidia-license [options]

  --accept-nvidia-license  Required. You accept the NVIDIA HPC SDK Software
                           License Agreement:
                           https://docs.nvidia.com/hpc-sdk/eula/index.html
  --hpcsdk <auto|25.7|26.11>
                           HPC SDK release. auto (default) picks by GPU driver:
                           driver >= 580 -> 26.11 (CUDA 13.4)
                           driver <  580 -> 25.7  (CUDA 12.9)
  --with-kokkos            Also build Kokkos 4 with the CUDA backend into
                           $PREFIX/kokkos (about 10 minutes).
  --kokkos-tag <tag>       Kokkos release tag (default 4.7.04).
  --prefix <dir>           Where env.sh, state and Kokkos go
                           (default /opt/nsight-skill-dev).
  --skip-smoke             Skip the compile-and-run GPU smoke test.
  --dry-run                Print what would happen; change nothing. No root needed.
  -h, --help               Show this help.
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --accept-nvidia-license) ACCEPT_LICENSE=1 ;;
        --hpcsdk) HPCSDK="${2:?--hpcsdk needs a value}"; shift ;;
        --with-kokkos) WITH_KOKKOS=1 ;;
        --kokkos-tag) KOKKOS_TAG="${2:?--kokkos-tag needs a value}"; shift ;;
        --prefix) PREFIX="${2:?--prefix needs a value}"; shift ;;
        --skip-smoke) SKIP_SMOKE=1 ;;
        --dry-run) DRY_RUN=1 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

STATE="$PREFIX/state"
MARKER="$PREFIX/.nsight-skill-dev"

say()  { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# Print a command, and run it unless this is a dry run.
run() {
    printf '  $ %s\n' "$*"
    if [ "$DRY_RUN" -eq 0 ]; then "$@"; fi
}

# ---------------------------------------------------------------- preflight --

step "Preflight"

[ "$(uname -s)" = Linux ] || die "Linux only (got $(uname -s))."
[ "$(uname -m)" = x86_64 ] || die "x86_64 only (got $(uname -m))."
command -v apt-get >/dev/null 2>&1 || die "apt-get not found: Ubuntu or Debian is required."
case "$PREFIX" in
    /*/*) ;;
    *) die "--prefix must be an absolute path at least two levels deep (got '$PREFIX')." ;;
esac
# remove.sh deletes the whole prefix, so never adopt a directory that already
# holds something this script did not put there.
if [ -e "$PREFIX" ] && [ ! -f "$MARKER" ]; then
    [ -d "$PREFIX" ] || die "--prefix $PREFIX exists and is not a directory."
    [ -z "$(ls -A "$PREFIX")" ] || die "--prefix $PREFIX already exists and is not empty; pick a new or empty directory."
fi

IS_WSL=0
if grep -qi microsoft /proc/version 2>/dev/null; then IS_WSL=1; fi

SMI="$(command -v nvidia-smi || true)"
if [ -z "$SMI" ] && [ -x /usr/lib/wsl/lib/nvidia-smi ]; then
    SMI=/usr/lib/wsl/lib/nvidia-smi   # root on WSL does not have it on PATH
fi
[ -n "$SMI" ] || die "nvidia-smi not found: no NVIDIA GPU driver is visible."

DRIVER="$("$SMI" --query-gpu=driver_version --format=csv,noheader 2>/dev/null | head -1 | tr -d '[:space:]')"
GPU_NAME="$("$SMI" --query-gpu=name --format=csv,noheader 2>/dev/null | head -1)"
[[ "$DRIVER" =~ ^[0-9]+\.[0-9]+ ]] || die "Could not read the GPU driver version from nvidia-smi."
DRIVER_MAJOR="${DRIVER%%.*}"

if [ "$HPCSDK" = auto ]; then
    if [ "$DRIVER_MAJOR" -ge 580 ]; then HPCSDK=26.11; else HPCSDK=25.7; fi
fi
[ -n "${DL_GB[$HPCSDK]:-}" ] || die "Unsupported --hpcsdk '$HPCSDK' (use auto, 25.7 or 26.11)."

# CUDA 13.x needs driver >= 580; CUDA 12.x needs driver >= 525 (CUDA Toolkit
# release notes, "Minimum Required Driver Version").
[ "$DRIVER_MAJOR" -ge 525 ] || die "Driver $DRIVER is older than 525: no supported CUDA 12 or 13 toolkit runs on it."
WANT_CUDA="${BASE_CUDA[$HPCSDK]}"
if [ "$WANT_CUDA" -eq 13 ] && [ "$DRIVER_MAJOR" -lt 580 ]; then
    die "HPC SDK $HPCSDK bundles CUDA 13, which needs driver >= 580; this machine has $DRIVER.
       Either update the NVIDIA driver or use --hpcsdk 25.7."
fi

PKG="nvhpc-${HPCSDK/./-}"
NEED_GB="$(awk -v d="${DL_GB[$HPCSDK]}" -v i="${INST_GB[$HPCSDK]}" 'BEGIN{printf "%.1f", d+i}')"
DISK_GB="${INST_GB[$HPCSDK]}"
DOWNLOAD_GB="${DL_GB[$HPCSDK]}"
AVAIL_GB="$(df -Pk / | awk 'NR==2{printf "%.1f", $4/1048576}')"

say "  GPU:            $GPU_NAME (driver $DRIVER)"
say "  Platform:       $(. /etc/os-release && echo "$PRETTY_NAME")$([ "$IS_WSL" -eq 1 ] && echo ' on WSL 2')"
say "  HPC SDK:        $HPCSDK  (package: $PKG; GPU builds use CUDA $WANT_CUDA.x)"
say "  Download:       $DOWNLOAD_GB GB (deleted after install)"
say "  On disk after:  $DISK_GB GB under /opt/nvidia/hpc_sdk"
say "  Peak during:    $NEED_GB GB    Free on /: $AVAIL_GB GB"
if [ "$IS_WSL" -eq 1 ] && [ -d /mnt/c ]; then
    # "/" is a virtual disk that can grow to its full nominal size; the real
    # limit is the Windows drive holding the distro's disk file (usually C:).
    WIN_GB="$(df -Pk /mnt/c 2>/dev/null | awk 'NR==2{printf "%.1f", $4/1048576}')"
    say "  Free on Windows C: ${WIN_GB:-unknown} GB (the WSL disk file grows there)"
    if [ -n "$WIN_GB" ]; then
        awk -v a="$WIN_GB" -v n="$NEED_GB" 'BEGIN{exit !(a >= n + 2)}' \
            || die "Not enough free space on Windows C: need about $NEED_GB GB plus 2 GB margin, have $WIN_GB GB."
    fi
fi
if [ -f "$PREFIX/kokkos/lib/cmake/Kokkos/KokkosConfig.cmake" ]; then
    KOKKOS_PLAN="already in $PREFIX/kokkos, kept as it is"
elif [ "$WITH_KOKKOS" -eq 1 ]; then
    KOKKOS_PLAN="$KOKKOS_TAG -> $PREFIX/kokkos"
else
    KOKKOS_PLAN='no (--with-kokkos to add)'
fi
say "  Kokkos:         $KOKKOS_PLAN"
say "  Prefix:         $PREFIX"

awk -v a="$AVAIL_GB" -v n="$NEED_GB" 'BEGIN{exit !(a >= n + 2)}' \
    || die "Not enough free space on /: need about $NEED_GB GB plus 2 GB margin, have $AVAIL_GB GB."

if [ "$ACCEPT_LICENSE" -ne 1 ]; then
    say ""
    say "Nothing was installed. Installing the HPC SDK means accepting NVIDIA's"
    say "license: $EULA_URL"
    say "Re-run with --accept-nvidia-license once you have read it."
    [ "$DRY_RUN" -eq 1 ] || exit 2
fi

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
        SUDO="sudo"
    elif sudo -n true 2>/dev/null; then
        SUDO="sudo"
    else
        die "Needs root. From Windows: wsl -d <distro> -u root -- bash dev/wsl-toolchain/install.sh ..."
    fi
fi

# -------------------------------------------------------------------- state --

record_pkgs() {   # merge what apt added since pkgs.before into pkgs.added
    dpkg-query -W -f='${Package}\n' | LC_ALL=C sort -u | $SUDO tee "$STATE/pkgs.after" >/dev/null
    LC_ALL=C comm -13 "$STATE/pkgs.before" "$STATE/pkgs.after" \
        | LC_ALL=C sort -u - "$STATE/pkgs.added" | $SUDO tee "$STATE/pkgs.added.new" >/dev/null
    $SUDO mv -f "$STATE/pkgs.added.new" "$STATE/pkgs.added"
    $SUDO rm -f "$STATE/pkgs.after" "$STATE/pkgs.pending"
}

step "Record the starting state"
run $SUDO mkdir -p "$STATE"
run $SUDO touch "$MARKER"
if [ "$DRY_RUN" -eq 0 ]; then
    # A run that stopped before recording its packages (killed, or an older
    # version of this script that failed in apt) left its snapshot behind:
    # record against it before it is replaced.
    if [ -f "$STATE/pkgs.before" ] && { [ ! -f "$STATE/pkgs.added" ] || [ -f "$STATE/pkgs.pending" ]; }; then
        LC_ALL=C sort -u "$STATE/pkgs.before" | $SUDO tee "$STATE/pkgs.before.new" >/dev/null
        $SUDO mv -f "$STATE/pkgs.before.new" "$STATE/pkgs.before"
        $SUDO touch "$STATE/pkgs.added"
        record_pkgs
    fi
    # A fresh snapshot each run: packages installed by hand since the last run
    # are not ours. What earlier runs added stays in pkgs.added.
    dpkg-query -W -f='${Package}\n' | LC_ALL=C sort -u | $SUDO tee "$STATE/pkgs.before" >/dev/null
    # remove.sh deletes /opt/nvidia/hpc_sdk only if this script created it.
    [ -e /opt/nvidia/hpc_sdk ] || $SUDO touch "$STATE/hpc_root.created"
    $SUDO touch "$STATE/files.added" "$STATE/pkgs.added"
fi

record_file() {   # remember a file this script created, for remove.sh
    [ "$DRY_RUN" -eq 1 ] && return 0
    grep -qxF "$1" "$STATE/files.added" || printf '%s\n' "$1" | $SUDO tee -a "$STATE/files.added" >/dev/null
}

# ----------------------------------------------------------------- apt repo --

step "Add NVIDIA's HPC SDK apt repository"
if [ -f "$KEYRING" ]; then
    say "  keyring already present: $KEYRING"
else
    say "  \$ curl -fsSL $REPO_URL/DEB-GPG-KEY-NVIDIA-HPC-SDK | gpg --dearmor -o $KEYRING"
    if [ "$DRY_RUN" -eq 0 ]; then
        # Build it aside and move it in whole: an interrupted download must not
        # leave a broken keyring that a re-run would take as "already present".
        record_file "$KEYRING"
        KEY_TMP="$($SUDO mktemp)"
        curl -fsSL "$REPO_URL/DEB-GPG-KEY-NVIDIA-HPC-SDK" | $SUDO gpg --batch --yes --dearmor -o "$KEY_TMP"
        $SUDO chmod 0644 "$KEY_TMP"
        $SUDO mv -f "$KEY_TMP" "$KEYRING"
    fi
fi
if [ -f "$SOURCES" ]; then
    say "  source list already present: $SOURCES"
else
    say "  \$ write $SOURCES"
    if [ "$DRY_RUN" -eq 0 ]; then
        printf 'deb [signed-by=%s] %s/amd64 /\n' "$KEYRING" "$REPO_URL" | $SUDO tee "$SOURCES" >/dev/null
        record_file "$SOURCES"
    fi
fi
run $SUDO apt-get update

# ------------------------------------------------------------------ install --

step "Install $PKG (this downloads $DOWNLOAD_GB GB)"
# If apt fails or is interrupted part-way, still record what it put on disk.
# pkgs.pending covers a kill that skips the trap: the next run records then,
# and remove.sh plans from the snapshot while the file is there.
if [ "$DRY_RUN" -eq 0 ]; then
    $SUDO touch "$STATE/pkgs.pending"
    trap record_pkgs EXIT
fi
run $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "$PKG"

step "Delete the downloaded packages from the apt cache"
say "  \$ rm -f /var/cache/apt/archives/nvhpc-*.deb"
if [ "$DRY_RUN" -eq 0 ]; then $SUDO rm -f /var/cache/apt/archives/nvhpc-*.deb; fi

if [ "$DRY_RUN" -eq 0 ]; then
    record_pkgs
    trap - EXIT
    say "  apt packages added by this script: $(tr '\n' ' ' < "$STATE/pkgs.added")"
fi

# ---------------------------------------------------------------------- env --

step "Write $PREFIX/env.sh"
SDK_ROOT="/opt/nvidia/hpc_sdk/Linux_x86_64/$HPCSDK"
ENV_FILE="$PREFIX/env.sh"
KOKKOS_CFG="$PREFIX/kokkos/lib/cmake/Kokkos/KokkosConfig.cmake"
kokkos_env() {   # env.sh lines for Kokkos: its root, and nvcc_wrapper on PATH
    echo "export Kokkos_ROOT=\"$PREFIX/kokkos\""
    echo "export PATH=\"$PREFIX/kokkos/bin:\$PATH\""
}
if [ "$DRY_RUN" -eq 1 ]; then
    say "  would locate nvc++, nvcc, compute-sanitizer and nsys under $SDK_ROOT"
    say "  and write their directories to PATH in $ENV_FILE"
else
    [ -x "$SDK_ROOT/compilers/bin/nvc++" ] || die "nvc++ not found under $SDK_ROOT/compilers/bin after install."
    # "|| true": find fails on a missing directory and head can make it die of
    # SIGPIPE; under pipefail either would end the script before the message.
    CUDA_DIR="$(find "$SDK_ROOT/cuda" -maxdepth 1 -mindepth 1 -type d -name "${WANT_CUDA}.*" 2>/dev/null | sort -V | tail -1 || true)"
    [ -n "$CUDA_DIR" ] || die "No CUDA $WANT_CUDA.x directory under $SDK_ROOT/cuda."
    SAN="$CUDA_DIR/compute-sanitizer/compute-sanitizer"
    [ -x "$SAN" ] || SAN="$(find "$CUDA_DIR" -type f -name compute-sanitizer 2>/dev/null | head -1 || true)"
    # Nsight Compute ships a different nsys of its own: take Nsight Systems' only.
    # Its bin/nsys is a symlink, which a "find -type f" would skip.
    NSYS="$SDK_ROOT/profilers/Nsight_Systems/bin/nsys"
    [ -x "$NSYS" ] || NSYS="$(find "$SDK_ROOT/profilers/Nsight_Systems" -type f -name nsys 2>/dev/null | head -1 || true)"

    PATH_ADD="$SDK_ROOT/compilers/bin:$CUDA_DIR/bin"
    [ -n "$SAN" ] && PATH_ADD="$PATH_ADD:$(dirname "$SAN")"
    [ -n "$NSYS" ] && PATH_ADD="$PATH_ADD:$(dirname "$NSYS")"
    [ "$IS_WSL" -eq 1 ] && PATH_ADD="$PATH_ADD:/usr/lib/wsl/lib"
    {
        echo "# Generated by dev/wsl-toolchain/install.sh on $(date -u +%Y-%m-%dT%H:%MZ)."
        echo "# Use:  . $ENV_FILE"
        echo "export NVHPC_ROOT=\"$SDK_ROOT\""
        echo "export NSIGHT_SKILL_CUDA_DIR=\"$CUDA_DIR\""
        echo "export PATH=\"$PATH_ADD:\$PATH\""
        # A Kokkos already installed is kept, with or without --with-kokkos;
        # one built by this run is added after the build succeeds.
        if [ -f "$KOKKOS_CFG" ]; then
            kokkos_env
        fi
    } | $SUDO tee "$ENV_FILE" >/dev/null
    say "  wrote $ENV_FILE"
    [ -n "$SAN" ]  || say "  WARNING: compute-sanitizer not found under $CUDA_DIR"
    [ -n "$NSYS" ] || say "  WARNING: nsys not found under $SDK_ROOT/profilers"
    # shellcheck disable=SC1090
    . "$ENV_FILE"
fi

# ------------------------------------------------------------------- kokkos --

KOKKOS_FAIL=0
if [ "$WITH_KOKKOS" -eq 1 ]; then
    step "Build Kokkos $KOKKOS_TAG (CUDA backend) into $PREFIX/kokkos"
    if [ "$DRY_RUN" -eq 1 ]; then
        say "  would clone https://github.com/kokkos/kokkos.git at $KOKKOS_TAG, configure with"
        say "  nvcc_wrapper, -DKokkos_ENABLE_CUDA=ON -DKokkos_ENABLE_SERIAL=ON, C++17, and install."
    elif [ -f "$KOKKOS_CFG" ]; then
        say "  already installed"
    else
        BUILD="$(mktemp -d)"
        # Joined with &&: bash ignores set -e inside an if condition.
        if (
            git clone --quiet --depth 1 --branch "$KOKKOS_TAG" https://github.com/kokkos/kokkos.git "$BUILD/kokkos" &&
            cmake -S "$BUILD/kokkos" -B "$BUILD/build" \
                -DCMAKE_BUILD_TYPE=Release -DCMAKE_CXX_STANDARD=17 \
                -DCMAKE_CXX_COMPILER="$BUILD/kokkos/bin/nvcc_wrapper" \
                -DKokkos_ENABLE_CUDA=ON -DKokkos_ENABLE_SERIAL=ON \
                -DCMAKE_INSTALL_PREFIX="$PREFIX/kokkos" > "$BUILD/configure.log" 2>&1 &&
            cmake --build "$BUILD/build" -j"$(nproc)" > "$BUILD/build.log" 2>&1 &&
            $SUDO cmake --install "$BUILD/build" > "$BUILD/install.log" 2>&1 &&
            [ -f "$KOKKOS_CFG" ]
        ); then
            say "  installed"
            rm -rf "$BUILD"
            kokkos_env | $SUDO tee -a "$ENV_FILE" >/dev/null
        else
            KOKKOS_FAIL=1
            say "  Kokkos build failed; the HPC SDK install is unaffected."
            say "  Logs are kept in $BUILD"
        fi
    fi
fi

# -------------------------------------------------------------------- smoke --

SMOKE_FAIL=0
check() {   # check <label> <command...>
    local label="$1"; shift
    if "$@" > "$SMOKE_DIR/last.log" 2>&1; then
        say "  [OK]   $label"
    else
        say "  [FAIL] $label"
        sed 's/^/           /' "$SMOKE_DIR/last.log" | tail -8
        SMOKE_FAIL=$((SMOKE_FAIL + 1))
    fi
}

if [ "$SKIP_SMOKE" -eq 0 ]; then
    step "Smoke test: compile for the GPU, run, sanitize"
    if [ "$DRY_RUN" -eq 1 ]; then
        say "  would compile a small OpenACC C++ program with: nvc++ -acc=gpu -gpu=lineinfo"
        say "  run it on the GPU, run it again under compute-sanitizer, and check nsys --version"
    else
        SMOKE_DIR="$(mktemp -d)"
        cat > "$SMOKE_DIR/smoke.cpp" <<'EOF'
#include <openacc.h>
#include <cstdio>
int main() {
    const int n = 1 << 20;
    double sum = 0.0;
    #pragma acc parallel loop reduction(+:sum)
    for (int i = 0; i < n; ++i) sum += 1.0;
    const int on_gpu = acc_get_device_type() != acc_device_host;
    std::printf("smoke: sum=%.0f on_gpu=%d\n", sum, on_gpu);
    return (sum == n && on_gpu) ? 0 : 1;
}
EOF
        check "nvc++ found"      nvc++ --version
        check "nvc found"        nvc --version
        check "nvfortran found"  nvfortran --version
        check "nvcc found"       nvcc --version
        check "OpenACC C++ builds with -acc=gpu -gpu=lineinfo" \
            nvc++ -acc=gpu -gpu=lineinfo "$SMOKE_DIR/smoke.cpp" -o "$SMOKE_DIR/smoke"
        check "OpenACC program runs on the GPU" "$SMOKE_DIR/smoke"
        check "compute-sanitizer reports 0 errors" \
            bash -c "compute-sanitizer '$SMOKE_DIR/smoke' 2>&1 | tee /dev/stderr | grep -q 'ERROR SUMMARY: 0 errors'"
        if grep -q 'WDDM debugger interface' "$SMOKE_DIR/last.log"; then
            say "           Hint: on WSL the sanitizer needs Windows' GPU debugger interface."
            say '           From an elevated PowerShell at the repo root, run'
            say '             powershell -ExecutionPolicy Bypass -File dev\wsl-toolchain\sanitizer-debug-interface.ps1 -Enable'
            say '           then re-run install.sh.'
        fi
        check "nsys found"       nsys --version
        rm -rf "$SMOKE_DIR"
    fi
fi

# ------------------------------------------------------------------ summary --

step "Done"
if [ "$DRY_RUN" -eq 1 ]; then
    say "  Dry run: nothing was changed."
    exit 0
fi
say "  HPC SDK:   $(du -sh "$SDK_ROOT" 2>/dev/null | cut -f1) in $SDK_ROOT"
say "  Prefix:    $(du -sh "$PREFIX" 2>/dev/null | cut -f1) in $PREFIX"
say "  Load it:   . $ENV_FILE"
say "  Remove it: bash dev/wsl-toolchain/remove.sh --yes"
if [ "$KOKKOS_FAIL" -eq 1 ]; then
    say "  The Kokkos build failed (logs in $BUILD); env.sh does not set Kokkos_ROOT."
fi
if [ "$SMOKE_FAIL" -gt 0 ]; then
    say "  $SMOKE_FAIL smoke check(s) failed: the packages are installed, but see the output above."
    exit 3
fi
[ "$KOKKOS_FAIL" -eq 0 ] || exit 4
