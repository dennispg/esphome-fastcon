# Native radio handoff tests

Run from the repository root:

```sh
bash tests/run_native_tests.sh
FASTCON_SANITIZE=1 bash tests/run_native_tests.sh
```

The runner builds the real component sources against small ESPHome/BLE test
adapters with `-Wall -Wextra -Werror`, executes the queue/light/radio regressions,
and syntax-checks every C++ source. The second invocation enables AddressSanitizer
and UndefinedBehaviorSanitizer. Set `CXX` to choose another C++17 compiler.
A single test can be selected by its function name as an argument to the runner.

Tests cover simultaneous light transitions, overlapping group ordering,
round-robin repeats, failed raw-data configuration, rejected starts, command
supersession, confirmed-send color baselines, atomic group effects, and rejected,
failed or missing stop completions. Start failures (synchronous or asynchronous)
retry at 250 ms intervals with at most three attempts per command. Stop requests
retry at 250 ms intervals with at most 24 attempts per advertising session; after
that watchdog limit the controller logs that it is assuming idle and releases
the queue. This fallback is not proof that the radio stopped.

These are host-side behavioral tests, not firmware builds or hardware radio tests.
The existing `test-arduino.yaml` and `test-esp-idf.yaml` remain the firmware build
configurations. On-air framing and command generation are unchanged from main.
