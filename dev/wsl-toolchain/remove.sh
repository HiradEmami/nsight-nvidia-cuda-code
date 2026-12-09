#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Undo dev/wsl-toolchain/install.sh: purge the apt packages that script added,
# delete the apt source and key it created, and delete its prefix (env.sh,
# state, Kokkos). It reads $PREFIX/state, so it removes only what install.sh
# recorded and leaves everything that was on the machine before.
#
# From Windows (repo root, PowerShell):
#   wsl -d Ubuntu -u root -- bash dev/wsl-toolchain/remove.sh          # shows the plan
#   wsl -d Ubuntu -u root -- bash dev/wsl-toolchain/remove.sh --yes    # does it

set -euo pipefail

PREFIX=/opt/nsight-skill-dev
YES=0

usage() {
    cat <<'EOF'
Usage: remove.sh [--yes] [--prefix <dir>]

  --yes           Actually remove. Without it, only the plan is printed.
  --prefix <dir>  Prefix given to install.sh (default /opt/nsight-skill-dev).
  -h, --help      Show this help.
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --yes) YES=1 ;;
        --prefix) PREFIX="${2:?--prefix needs a value}"; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

STATE="$PREFIX/state"
MARKER="$PREFIX/.nsight-skill-dev"
HPC_ROOT=/opt/nvidia/hpc_sdk

say()  { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

case "$PREFIX" in
    /*/*) ;;
    *) die "--prefix must be an absolute path at least two levels deep (got '$PREFIX')." ;;
esac

if [ ! -f "$MARKER" ]; then
    say "Nothing to remove: $MARKER does not exist, so install.sh has not run with this prefix."
    exit 0
fi

# ---------------------------------------------------------------------- plan --

PKGS=()
if [ -f "$STATE/pkgs.added" ]; then
    while IFS= read -r p; do
        [ -n "$p" ] || continue
        # Purge only what is still installed.
        if dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q 'install ok installed'; then
            PKGS+=("$p")
        fi
    done < "$STATE/pkgs.added"
fi

FILES=()
if [ -f "$STATE/files.added" ]; then
    while IFS= read -r f; do
        if [ -n "$f" ] && [ -e "$f" ]; then FILES+=("$f"); fi
    done < "$STATE/files.added"
fi

PKG_GB=0
if [ "${#PKGS[@]}" -gt 0 ]; then
    PKG_GB="$(dpkg-query -W -f='${Installed-Size}\n' "${PKGS[@]}" 2>/dev/null \
        | awk '{s+=$1} END{printf "%.1f", s/1048576}')"
fi
PREFIX_SIZE="$(du -sh "$PREFIX" 2>/dev/null | cut -f1)"

step "Removal plan"
say "  apt packages to purge (${#PKGS[@]}, about $PKG_GB GB):"
if [ "${#PKGS[@]}" -gt 0 ]; then printf '    %s\n' "${PKGS[@]}"; else say "    (none)"; fi
say "  files to delete:"
if [ "${#FILES[@]}" -gt 0 ]; then printf '    %s\n' "${FILES[@]}"; else say "    (none)"; fi
say "  directory to delete: $PREFIX ($PREFIX_SIZE)"
say "  $HPC_ROOT is deleted afterwards only if install.sh created it and no"
say "  nvhpc package remains installed."

if [ "$YES" -ne 1 ]; then
    say ""
    say "Nothing was removed. Re-run with --yes to carry out this plan."
    exit 0
fi

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
    if sudo -n true 2>/dev/null; then
        SUDO="sudo"
    else
        die "Needs root. From Windows: wsl -d <distro> -u root -- bash dev/wsl-toolchain/remove.sh --yes"
    fi
fi

FREE_BEFORE="$(df -Pk / | awk 'NR==2{print $4}')"

# -------------------------------------------------------------------- remove --

if [ "${#PKGS[@]}" -gt 0 ]; then
    step "Purge apt packages"
    $SUDO env DEBIAN_FRONTEND=noninteractive apt-get purge -y "${PKGS[@]}"
fi

if [ "${#FILES[@]}" -gt 0 ]; then
    step "Delete the apt source and key"
    for f in "${FILES[@]}"; do
        say "  rm $f"
        $SUDO rm -f -- "$f"
    done
    # Drop the now-missing repository from apt's package lists.
    $SUDO apt-get update >/dev/null 2>&1 || say "  (apt-get update failed; run it yourself later)"
fi

step "Delete leftovers"
if [ ! -f "$STATE/hpc_root.created" ]; then
    say "  keeping $HPC_ROOT: it existed before install.sh ran"
elif dpkg-query -W -f='${Package} ${Status}\n' 'nvhpc*' 2>/dev/null | grep -q 'install ok installed'; then
    say "  keeping $HPC_ROOT: another nvhpc package is still installed"
elif [ -d "$HPC_ROOT" ]; then
    say "  rm -rf $HPC_ROOT"
    $SUDO rm -rf -- "$HPC_ROOT"
    $SUDO rmdir /opt/nvidia 2>/dev/null || true   # only if now empty
fi
say "  rm -rf $PREFIX"
$SUDO rm -rf -- "$PREFIX"

# ------------------------------------------------------------------- summary --

FREE_AFTER="$(df -Pk / | awk 'NR==2{print $4}')"
step "Done"
say "  Freed inside Linux: $(awk -v a="$FREE_AFTER" -v b="$FREE_BEFORE" 'BEGIN{printf "%.1f", (a-b)/1048576}') GB"
if grep -qi microsoft /proc/version 2>/dev/null; then
    say "  On WSL the distro's disk file on Windows keeps its size after files are"
    say "  deleted; the freed space is reused by later installs. If you want Windows"
    say "  to get it back, one way from PowerShell is:"
    say "      wsl --shutdown                        # stops every distro, Docker Desktop included"
    say "      wsl --manage <distro> --set-sparse true"
fi
