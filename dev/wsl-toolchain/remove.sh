#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Undo dev/wsl-toolchain/install.sh: purge the apt packages that script added,
# delete the apt source and key it created, and delete its prefix (env.sh,
# state, Kokkos). It reads $PREFIX/state, so it removes only what install.sh
# recorded and leaves everything that was on the machine before. After an
# install.sh run that stopped inside apt before recording its packages, it
# takes them from that run's snapshot instead and says so in the plan.
#
# From Windows (repo root, PowerShell):
#   wsl -d Ubuntu -u root -- bash dev/wsl-toolchain/remove.sh          # shows the plan
#   wsl -d Ubuntu -u root -- bash dev/wsl-toolchain/remove.sh --yes    # does it

set -euo pipefail

PREFIX=/opt/nsight-skill-dev
YES=0
UNRECORDED_OK=0

usage() {
    cat <<'EOF'
Usage: remove.sh [--yes [--unrecorded-ok]] [--prefix <dir>]

  --yes            Actually remove. Without it, only the plan is printed.
  --unrecorded-ok  With --yes, after an install.sh run that stopped inside apt:
                   also purge the packages the plan took from that run's
                   snapshot. The plan says when this is needed.
  --prefix <dir>   Prefix given to install.sh (default /opt/nsight-skill-dev).
  -h, --help       Show this help.
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --yes) YES=1 ;;
        --unrecorded-ok) UNRECORDED_OK=1 ;;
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

# True if dpkg has any package matching $1 on disk, fully installed or not
# (unpacked, half-configured, ...); false for removed or unknown packages.
pkg_present() {
    local s
    for s in $(dpkg-query -W -f='${db:Status-Status}\n' "$1" 2>/dev/null || true); do
        case "$s" in not-installed|config-files) ;; *) return 0 ;; esac
    done
    return 1
}

case "$PREFIX" in
    /*/*) ;;
    *) die "--prefix must be an absolute path at least two levels deep (got '$PREFIX')." ;;
esac

if [ ! -f "$MARKER" ]; then
    say "Nothing to remove: $MARKER does not exist, so install.sh has not run with this prefix."
    exit 0
fi

# ---------------------------------------------------------------------- plan --

# install.sh records its packages when apt finishes. A run killed inside apt
# leaves pkgs.pending behind, and an older install.sh that failed there left no
# pkgs.added: either way the packages are on disk and not recorded. Take them
# from that run's snapshot then: every package installed since pkgs.before.
ADDED="$(mktemp)"
trap 'rm -f "$ADDED" "$ADDED.new"' EXIT
if [ -f "$STATE/pkgs.added" ]; then cat "$STATE/pkgs.added" > "$ADDED"; fi
UNRECORDED=0
if [ -f "$STATE/pkgs.before" ] && { [ ! -f "$STATE/pkgs.added" ] || [ -f "$STATE/pkgs.pending" ]; }; then
    UNRECORDED=1
    dpkg-query -W -f='${Package}\n' | LC_ALL=C sort -u \
        | LC_ALL=C comm -13 <(LC_ALL=C sort -u "$STATE/pkgs.before") - \
        | LC_ALL=C sort -u - "$ADDED" > "$ADDED.new"
    mv -f "$ADDED.new" "$ADDED"
fi

PKGS=()
while IFS= read -r p; do
    [ -n "$p" ] || continue
    # Purge only what is still installed.
    if pkg_present "$p"; then PKGS+=("$p"); fi
done < "$ADDED"

# apt also removes every package that depends on the ones purged. Ask it what
# it would really remove, and refuse if that reaches beyond the list above.
if [ "${#PKGS[@]}" -gt 0 ]; then
    SIM="$(apt-get -s purge "${PKGS[@]}" 2>&1)" \
        || die "apt-get -s purge failed, so the removal cannot be checked:
$SIM"
    EXTRA=()
    while read -r verb p _; do
        case "$verb" in Purg|Remv) ;; *) continue ;; esac
        grep -qxF "$p" "$ADDED" || EXTRA+=("$p")
    done <<< "$SIM"
    if [ "${#EXTRA[@]}" -gt 0 ]; then
        die "Purging these packages would also remove packages install.sh did not add:
$(printf '    %s\n' "${EXTRA[@]}")
       Nothing was removed. Remove those yourself first, or purge by hand."
    fi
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
say "  apt packages to purge (${#PKGS[@]}, about $PKG_GB GB; checked with apt-get -s purge):"
if [ "${#PKGS[@]}" -gt 0 ]; then printf '    %s\n' "${PKGS[@]}"; else say "    (none)"; fi
if [ "$UNRECORDED" -eq 1 ]; then
    say "    NOTE: an install.sh run stopped inside apt before it recorded its"
    say "    packages, so this list is every package installed since that run's"
    say "    snapshot ($STATE/pkgs.before). That includes any you installed"
    say "    yourself since then. Purging them needs --yes --unrecorded-ok."
fi
say "  files to delete:"
if [ "${#FILES[@]}" -gt 0 ]; then printf '    %s\n' "${FILES[@]}"; else say "    (none)"; fi
say "  directory to delete: $PREFIX ($PREFIX_SIZE)"
say "  $HPC_ROOT is deleted afterwards only if install.sh created it and no"
say "  nvhpc package remains installed."

if [ "$YES" -ne 1 ]; then
    say ""
    if [ "$UNRECORDED" -eq 1 ]; then
        say "Nothing was removed. Check the package list, then re-run with --yes --unrecorded-ok."
    else
        say "Nothing was removed. Re-run with --yes to carry out this plan."
    fi
    exit 0
fi
# A list taken from the snapshot may hold packages the user installed: purging
# it is a separate decision from --yes.
if [ "$UNRECORDED" -eq 1 ] && [ "$UNRECORDED_OK" -ne 1 ]; then
    die "Nothing was removed: the package list comes from a snapshot, not from install.sh's own record. Check it, then re-run with --yes --unrecorded-ok."
fi

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
    if sudo -n true 2>/dev/null; then
        SUDO="sudo"
    else
        die "Needs root. From Windows, with the options you gave here: wsl -d <distro> -u root -- bash dev/wsl-toolchain/remove.sh --yes"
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
elif pkg_present 'nvhpc*'; then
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
    say "  If you ran sanitizer-debug-interface.ps1 -Enable, its -Disable turns the GPU debugger interface off."
fi
