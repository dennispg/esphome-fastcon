#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")/.."
export TMPDIR="${FASTCON_SCRATCH_ROOT:-${TMPDIR:-$PWD/.cache}}"
mkdir -p "$TMPDIR"
BUILD="$(mktemp -d "$TMPDIR/fastcon-tests.XXXXXX")"
trap 'rm -rf "$BUILD"' EXIT
CXX="${CXX:-g++}"
FLAGS=(-std=c++17 -Wall -Wextra -Werror -Itests/stubs -Icomponents/fastcon)
if [[ "${FASTCON_SANITIZE:-0}" == 1 ]]; then
    FLAGS+=(-fsanitize=address,undefined -fno-omit-frame-pointer -g -O1)
fi
"$CXX" "${FLAGS[@]}" tests/test_radio_handoff.cpp components/fastcon/*.cpp -o "$BUILD/radio-handoff"
"$BUILD/radio-handoff" "$@"
printf 'Radio handoff tests passed\n'
"$CXX" "${FLAGS[@]}" -fsyntax-only components/fastcon/*.cpp
printf 'C++ syntax check passed (ESPHome/BLE test adapters)\n'
if [[ "${FASTCON_SANITIZE:-0}" == 1 ]]; then
    printf 'AddressSanitizer/UBSan runtime tests: exit 0\n'
fi
