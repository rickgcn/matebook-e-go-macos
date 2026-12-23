#!/usr/bin/env bash
# Fetch pinned upstream repositories into refs/ using shallow commit checkouts.
#
# Usage:
#   tools/fetch-refs.sh [--scope all|efi|kernel]

set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
# shellcheck source=../config/profile-26c91.env
source "$ROOT/config/profile-26c91.env"

SCOPE="all"
while [ $# -gt 0 ]; do
  case "$1" in
    --scope)
      SCOPE="${2:-}"
      shift 2
      ;;
    -h|--help)
      sed -n '2,6p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "error: unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

case "$SCOPE" in
  all|efi|kernel) ;;
  *)
    echo "error: --scope must be all, efi, or kernel (got: $SCOPE)" >&2
    exit 1
    ;;
esac

REFS="$ROOT/refs"
mkdir -p "$REFS"

fetch_repo() {
  local name="$1"
  local url="$2"
  local commit="$3"
  local ref_hint="${4:-}"
  local sparse_dir="${5:-}"
  local dest="$REFS/$name"

  if [ -d "$dest/.git" ] && [ "$(git -C "$dest" rev-parse HEAD 2>/dev/null || true)" = "$commit" ]; then
    echo "== [cached] $name @ ${commit:0:12}"
    return 0
  fi

  echo "== [fetch]  $name @ ${commit:0:12}"
  rm -rf "$dest"
  mkdir -p "$dest"
  git -C "$dest" init -q
  git -C "$dest" remote add origin "$url"
  if [ -n "$sparse_dir" ]; then
    git -C "$dest" sparse-checkout init --cone
    git -C "$dest" sparse-checkout set "$sparse_dir"
    if ! git -C "$dest" fetch --depth 1 --filter=blob:none origin "$commit" 2>/dev/null; then
      git -C "$dest" fetch --depth 1 --filter=blob:none origin "${ref_hint:-HEAD}"
    fi
  else
    if ! git -C "$dest" fetch --depth 1 origin "$commit" 2>/dev/null; then
      if [ -n "$ref_hint" ]; then
        git -C "$dest" fetch --depth 1 origin "$ref_hint"
      else
        git -C "$dest" fetch --depth 1 origin
      fi
    fi
  fi
  git -C "$dest" checkout -q --detach "$commit"
  local actual
  actual=$(git -C "$dest" rev-parse HEAD)
  if [ "$actual" != "$commit" ]; then
    echo "error: $name HEAD mismatch (got $actual, expected $commit)" >&2
    exit 1
  fi
}

if [ "$SCOPE" = "all" ] || [ "$SCOPE" = "efi" ]; then
  # Only sparse-checkout package/ for UniXNUPkg (needed to build UniXNU.efi and DarwinBoot).
  fetch_repo "unixnu-package" "$UNIXNU_PKG_REPO" "$UNIXNU_PKG_COMMIT" "" "package"
  fetch_repo "DarwinBoot" "$DARWINBOOT_REPO" "$DARWINBOOT_COMMIT"
  fetch_repo "slbounce" "$SLBOUNCE_REPO" "$SLBOUNCE_COMMIT"
  git -C "$REFS/slbounce" submodule update --init --depth 1

  fetch_repo "mu_basecore" "$MU_BASECORE_REPO" "$MU_BASECORE_COMMIT" "$MU_BASECORE_BRANCH"
  git -C "$REFS/mu_basecore" submodule update --init --depth 1 \
    MdePkg/Library/BaseFdtLib/libfdt \
    MdePkg/Library/MipiSysTLib/mipisyst \
    BaseTools/Source/C/BrotliCompress/brotli \
    MdeModulePkg/Library/BrotliCustomDecompressLib/brotli \
    SecurityPkg/DeviceSecurity/SpdmLib/libspdm
fi

if [ "$SCOPE" = "all" ] || [ "$SCOPE" = "kernel" ]; then
  fetch_repo "XnuPrelink" "$XNUPRELINK_REPO" "$XNUPRELINK_COMMIT"
  fetch_repo "ArmDTPlatform" "$ARMDTPLATFORM_REPO" "$ARMDTPLATFORM_COMMIT"
  fetch_repo "ArmCpu" "$ARMCPU_REPO" "$ARMCPU_COMMIT"
  fetch_repo "xnu" "$XNU_REPO" "$XNU_COMMIT" "$XNU_TAG"
  fetch_repo "libplatform" "$LIBPLATFORM_REPO" "$LIBPLATFORM_COMMIT" "$LIBPLATFORM_TAG"
  fetch_repo "libdispatch" "$LIBDISPATCH_REPO" "$LIBDISPATCH_COMMIT" "$LIBDISPATCH_TAG"
  fetch_repo "AvailabilityVersions" "$AVAILABILITY_REPO" "$AVAILABILITY_COMMIT" "$AVAILABILITY_TAG"
  fetch_repo "libpthread" "$LIBPTHREAD_REPO" "$LIBPTHREAD_COMMIT" "$LIBPTHREAD_TAG"
  fetch_repo "corecrypto-2023" "$CORECRYPTO_REPO" "$CORECRYPTO_COMMIT"
fi

echo "== fetch-refs ($SCOPE) complete"
