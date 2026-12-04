#pragma once

// ESPHome generates this header with the build's USE_* defines. The native tests build
// the radio bridge's send side against stubs of the API. The receive side
// (USE_FASTCON_BRIDGE_RX) needs the Bluetooth tracker and is only compiled by the
// ESPHome test configs.
#define USE_FASTCON_BRIDGE
