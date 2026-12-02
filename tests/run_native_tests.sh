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
"$CXX" "${FLAGS[@]}" tests/test_protocol.cpp components/fastcon/protocol.cpp components/fastcon/utils.cpp -o "$BUILD/protocol"
"$BUILD/protocol"
printf 'Protocol tests passed\n'
"$CXX" "${FLAGS[@]}" -DUSE_FASTCON_DISCOVERY -DUSE_BINARY_SENSOR tests/test_discovery.cpp components/fastcon/*.cpp -o "$BUILD/discovery"
"$BUILD/discovery" "$@"
"$CXX" "${FLAGS[@]}" -DUSE_ESP32_BLE_TRACKER tests/test_explicit_tracker.cpp components/fastcon/*.cpp -o "$BUILD/explicit-tracker"
"$BUILD/explicit-tracker"
"$CXX" "${FLAGS[@]}" -DUSE_ESP32_BLE_TRACKER -DUSE_FASTCON_DISCOVERY tests/test_explicit_tracker.cpp components/fastcon/*.cpp -o "$BUILD/mixed-tracker"
"$BUILD/mixed-tracker"
cp -R tests/stubs "$BUILD/explicit-stubs"
rm -rf "$BUILD/explicit-stubs/esphome/components/text_sensor" "$BUILD/explicit-stubs/esphome/components/button"
"$CXX" -std=c++17 -Wall -Wextra -Werror -I"$BUILD/explicit-stubs" -Icomponents/fastcon -fsyntax-only components/fastcon/fastcon_discovery_entity.cpp
printf 'Explicit-key include-guard check passed\n'
"$CXX" "${FLAGS[@]}" -fsyntax-only components/fastcon/*.cpp
printf 'Explicit-key C++ syntax check passed (ESPHome/BLE test adapters)\n'
if [[ "${FASTCON_SANITIZE:-0}" == 1 ]]; then
    printf 'AddressSanitizer/UBSan runtime tests: exit 0\n'
fi
