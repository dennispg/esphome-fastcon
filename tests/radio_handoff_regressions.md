# Radio handoff regression evidence

Base: `6bf9ac13` (auto-discovery feature branch). Tests use native ESPHome/BLE
adapters and simulated time; they are not hardware latency measurements.
The native runner now forwards a test selector to the discovery test executable.

## Raw-config rejection budget (#49)

- `bash tests/run_native_tests.sh config-immediate`: RED on the assertion that
  three raw-config rejections remove the failed command and provisional repeats;
  GREEN after counting immediate errors against `MAX_START_REJECTIONS`.
- `bash tests/run_native_tests.sh config-cap`: RED on the shared rejection-cap
  assertion; GREEN after counting asynchronous raw failures as well. Exercises
  both completion orders and mixed raw/start errors, no false sent callback,
  and the later light actually transmitting.
- `FASTCON_SANITIZE=0 bash tests/run_native_tests.sh config-start-shared`: RED
  at `6bf9ac13` because a subsequent immediate raw-config rejection does not
  increment the shared count from one to two; GREEN after centralizing failure
  accounting. The test also checks that a synchronous start error plus failed
  raw completion in one advertisement consumes only one attempt. Every failed
  advertisement consumes one attempt at finalization,
  including asynchronous starts; immediate raw API errors are counted directly.
- Full native suite: GREEN after the change.

## Lost raw completion after rejected start (#50)

- `FASTCON_SANITIZE=0 bash tests/run_native_tests.sh start-missing-raw`: RED on
  the missing-completion expiry assertion; GREEN after adding a 1000 ms wait
  bound. The rejected start consumes the budget once, not again at timeout.
- Exercises the 999/1000 ms boundary across millis() wrap, three lost raw
  completions, capped drop, late completion before retry, no sent callback for
  rejected commands, no stop-event dependency, and light 2 transmitting.
- Full native suite: GREEN after the change.

## Target-scoped pending color (#52)

- `FASTCON_SANITIZE=0 bash tests/run_native_tests.sh color-scope`: RED on the
  unrelated active color forcing a full on command; GREEN with target scoping.
- Ten cases cover active/queued colors for the same bulb, another bulb, a
  covering group, an unrelated group and group 0. Checks group queries too.
- `FASTCON_SANITIZE=0 bash tests/run_native_tests.sh color-scope-members`: RED
  on group 0 with a declared mirror subset missing other targets; GREEN after
  retaining command membership snapshots. Also covers direct numbered-group
  sends without a registered group entity and active/replacement memberships.
- Branch difference: the base checked only the global active callback, not
  queued callbacks. Queued related colors are now included to preserve the
  full-color safety rule instead of incorrectly allowing a short command.
- Full native suite: GREEN after the change.

## Confirmed short group-on brightness (#53)

- `FASTCON_SANITIZE=0 bash tests/run_native_tests.sh short-group-brightness`:
  RED on confirmed short group-on brightness not being remembered; GREEN after
  extending the confirmed-send callback to update brightness only.
- Covers success, failed raw completion, failed start, no baseline update before
  both successful completions, preservation of member colors and unknown
  baselines, no extra member send, and the member's next plain off/on staying
  short. Brightness-only callbacks are excluded from pending-color checks.
- Discovery's one-shot telemetry mirror gating is unchanged. The existing
  discovery/not-ready mirror regression and both build configurations pass.

## Final gate battery

- Normal native suite: all four runtime executables and both compile checks pass.
- AddressSanitizer/UBSan: same suite passes, exit 0.
- `python tests/test_config.py` in the supplied ESPHome venv: 16 tests, OK.
- `esphome config`: all four test YAMLs pass.
- Arduino discovery and ESP-IDF discovery: full firmware builds both report
  `INFO Successfully compiled program.` with exit 0 (ESPHome 2026.11.1).
- Diff whitespace/security checks are recorded in the delivery summary.
