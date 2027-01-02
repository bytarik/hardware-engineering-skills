# 03 — 3-Layer Pre-Silicon Firmware Verification & IoT Factory Security

## Table of Contents
- [1. Three-Layer Pre-Silicon Embedded Verification](#1-three-layer-pre-silicon-embedded-verification)
- [2. Field-Proven Control & Safety Firmware Pitfalls](#2-field-proven-control--safety-firmware-pitfalls)
- [3. IoT Security, Remote Access & Factory Provisioning](#3-iot-security-remote-access--factory-provisioning)

---

## 1. Three-Layer Pre-Silicon Embedded Verification

To catch real firmware bugs *before* hardware arrives, run **all three layers together**:

1. **Layer 1 — Host pure-logic tests (`ASan/UBSan`):**
   - Decouple control loops, safety latches, and protocol parsers (e.g., Modbus, IR, BLE frames) from hardware registers; fuzz with millions of randomized frames/steps plus all 1- and 2-bit flips.
   - **`fault × condition` stress matrix:** Inject each single fault across operating combinations (e.g., `24 faults × 48 conditions = 1,152 runs`) and check numeric safety limits. **Assert that the triggering fault event actually occurred** before counting a pass.
2. **Layer 2 — Real compiled ELF (`Unicorn` / `QEMU` + physics model):**
   - Execute the real `.elf`/`.bin` image coupled to an external plant model (motor, battery, DC bus, thermal mass, brake).
   - **Dedicated vector-table & boot test:** Calling ISRs by symbol name misses corrupted vector tables; explicitly boot from the vector table and verify interrupt priorities.
3. **Layer 3 — Mutation testing & swallowed-code guards:**
   - Inject intentional faults into safety logic and parsers; confirm **pre-fix code fails the new test** and every mutant is killed.
   - Delete stale binaries whenever compilation fails; run long suites on a **frozen source copy**; use 64-bit time math (preventing 32-bit ms overflow). Scan for code accidentally swallowed by trailing `//` comments, verify tests never mutate live production databases (check row count/mtime unchanged after runs), compare fast paths against baselines **while state changes**, and automatically check schematic-to-firmware pin-map parity.

---

## 2. Field-Proven Control & Safety Firmware Pitfalls

- **Never let the main loop clear an ISR-latched fault:** Clear faults only on an explicit *"re-arm"* transition; assert both *"did it shut down?"* and ***"did it spuriously re-enable?"***.
- **A sleeping current sensor outputs `0 V`, not `0 A`:** Mid-rail (`VREF/2`) bidirectional sensors read phantom high amps while powered down, filling thermal/overload integrators falsely.
- **Separate desired state from last-sent command:** Holding a command for a 250 ms debounce window lets periodic control loops overwrite or swallow user actions unless desired vs. actual-sent states are tracked separately.
- **Infrared (IR) learning & timing pitfalls:**
  - Prompting users to press Power during learning swaps on/off state — teach using a temperature/mode key while powered on, then test Power Off at the end.
  - NEC (`560/1690 µs`) and Daikin (`420/1300 µs`) collide at `55%` tolerance — tighten matching to `40%`.
  - Verify long AC frames on real hardware when DMA/RMT ping-pong buffers approach documented symbol limits.
- **Cutting power is not always the safe state:** Free-wheeling a vehicle on a hill creates a runaway hazard; coordinate controlled regenerative/dynamic braking with mechanical brakes.
- **Safe power-outage & loop-cadence recovery:** After a blackout, never leave heaters/HVAC/actuators latched on indefinitely in an empty building; honor interlocks (e.g., open-window detection) over scheduled overrides. Schedule safety self-tests by **elapsed monotonic time** (`now - last >= T`), never `counter % N == 0`; track `last_valid_byte_ms` so silent sensors do not stay valid via cached `has_state()`; keep slew-rate limiters symmetric; use **polled UART** (with PC/LR) in HardFault handlers; store a **schema hash** in persistent settings so config updates never scramble parameters.

---

## 3. IoT Security, Remote Access & Factory Provisioning

- **Unique per-device NVS provisioning:** Flash a unique credential block (`web`, `setup AP`, `MQTT/remote`, `API`) onto every unit during manufacturing. Strip ambiguous characters (`l, i, o, 0, 1`) from human-readable passcodes, enforce `0600` file permissions on key stores, and reject duplicate-MAC provisioning.
- **Signed immutable OTA:** Sign updates with **RSA-3072 or ECDSA**, verify embedded version strings inside the binary (prevent cross-model flashing), publish release images write-once (never overwrite in place), and enable `safe_mode` / A/B rollback.
- **Local & remote hardening:**
  - Ban `authorizer: none` on BLE commissioning (neighbor hijack risk) — require **physical button confirmation**.
  - Prefer a single outbound encrypted channel (`MQTT over WSS/443`, `clean_session` + `QoS 0` so stale queued commands do not execute on reconnect); enforce device-side command allow-lists and server-side rate, payload-size, and alert caps.
  - Measure concurrent **SRAM/heap headroom** under simultaneous Wi-Fi + BLE + dual TLS on the factory test rig; tear down MQTT/TLS buffers during OTA.
  - Use short-lived, single/few-use pairing tokens (e.g., 10 min / `<= 3` uses) and minimize retained personal data (RAM-only transient state where possible, regional data residency).
  - **Proxy, broker & flash hardening:** These are settings for the person who runs the server. The agent proposes them and does not change a live broker or host. Read **only the rightmost proxy-appended `X-Forwarded-For`** (never trust client `X-Real-Ip`; bucket IPv6 `/64`); enable Mosquitto `use_username_as_clientid true`; cap HTTP ingress payload sizes before MQTT publish; load-test **above** default `max_queued_messages=1000` and raise `LimitNOFILE`; require explicit `POST` confirmation on pairing links (prevent GET CSRF) and wait for server ACK before showing `"deleted"`; run `mosquitto_passwd -U` **only** on new batch temp files (never twice on the live file); verify **signed-app boot** (`SECURE_SIGNED_ON_UPDATE` including any auto-enabled `captive_portal` web OTA) in the EOL rig; state TLS-relay / RAM-only privacy and APNs/FCM push transit honestly.
  - Gate box sealing on an automated end-of-line packaging/QR/connectivity smoke test.
