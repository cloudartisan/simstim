# K151 standalone dual-radio firmware

This portable ESP-IDF application targets the ESP32-S3 K151/CoreS3 board. The default `dual` build includes the Wi-Fi TLS transport and BLE GATT/TLS fallback; `wifi` omits NimBLE. The application keeps board startup fail-closed: it first confirms the servo power gate is configured and read back low before declaring the board ready. The project does not flash, select a serial device, or activate firmware as part of a build.

## Source and third-party notices

Original SIMSTIM firmware is MIT-licensed by the repository `LICENSE`. The narrow Feetech `WritePos` excerpt at `main/vendor/feetech/write_pos.inc` **is bundled** with its accompanying `main/vendor/feetech/LICENSE` notice; do not remove or replace that notice. It remains bundled because replacing the include with a pinned build-time fetch would require changing the firmware build/source integration outside this task's permitted files. The upstream attribution and exact revision are recorded below. ESP-IDF and Espressif components are **not bundled**: they are resolved from the pinned ESP-IDF version and `dependencies.lock`. Their licenses/notices remain those of their respective distributions.

Three build-generated Kokoro cues (`Online`, `No update`, and `Check failed`) are linked into the firmware from generated C arrays. Their model and voice assets are not bundled; see [CUES.md](CUES.md) for exact upstream asset URLs, hashes and setup. Host-streamed speech/audio is unchanged. No SDK-generated config, ELF/BIN, flash dump, credential or device record belongs in this source tree.

## Pinned dependencies and clean-clone build

- ESP-IDF: **5.5.6** (exact; `dependencies.lock` pins component versions and native content hashes).
- Direct managed components: `espressif/esp_video` 2.6.0 and `espressif/esp_cam_sensor` 2.7.0. The managed dependency set is in `dependencies.lock`. The microphone also requires `espressif/esp_codec_dev` **1.5.11** as an external component via `SIMSTIM_CODEC_DIR`; it is not in that lock. Both online and offline builds need it.
- Target: `esp32s3`; board defaults retain the K151 camera/PSRAM, flash mode/size, partition layout, TLS-PSK and USB Serial/JTAG settings.

The project does not bundle Espressif component source. The IDF Component Manager downloads those dependencies using the lock file. An offline mirror is optional; when preparing one, the helper invokes the active IDF Component Manager's native directory-hash verifier against each lock hash before and after copying. It does not treat `.component_hash` as proof by itself. This requires the Python environment installed by ESP-IDF 5.5.6, so source `export.sh` before running the helper. Unsafe, broken, looping, absolute, or escaping symlinks are rejected.

### Clean checkout: install and build from scratch

Use a new checkout and install ESP-IDF 5.5.6 using Espressif's [versioned setup guide](https://docs.espressif.com/projects/esp-idf/en/v5.5.6/esp32s3/get-started/index.html). The Linux commands below also require `git`, `curl`, `unzip`, `sha256sum` and `uv` on `PATH`. Install the OS prerequisites from the guide first:

```sh
mkdir -p "$HOME/esp"
git clone --recursive --branch v5.5.6 https://github.com/espressif/esp-idf.git "$HOME/esp/esp-idf-v5.5.6"
cd "$HOME/esp/esp-idf-v5.5.6"
./install.sh esp32s3
. ./export.sh
```

The separately pinned codec archive is a ZIP from the Espressif Component Registry. On Linux, download and verify it before extraction; for offline use, transfer the same verified archive to the build host before this step. The final directory name must be `espressif__esp_codec_dev` because ESP-IDF uses it to resolve the component.

```sh
codec_stage=$(mktemp -d)
curl --fail --location --output "$codec_stage/codec.zip" \
  'https://components.espressif.com/api/downloads/?object_id=1fc3adfc-adef-47f9-bce3-12ac59c7b745&object_type=component'
(cd "$codec_stage" && printf '%s  %s\n' \
  '5d586f8fb66047d9c7d2740477dcb037e2271861d5a02f515a015c5dbc035259' codec.zip | sha256sum --check) || exit 1
unzip -q "$codec_stage/codec.zip" -d "$codec_stage" || exit 1
mv "$codec_stage/esp_codec_dev" "$codec_stage/espressif__esp_codec_dev" || exit 1
export SIMSTIM_CODEC_DIR="$codec_stage/espressif__esp_codec_dev"
```

Keep that export for component resolution and all builds below. Use a fresh build directory each time the source revision, dependency set or build mode changes.

Then use a clean checkout at the full Git commit selected for the release. Set `SIMSTIM_SOURCE_REV` to the full reviewed SHA from the release record, not the tip of a delivery branch. The cue-renderer dependencies/assets and the codec are external, and registry-managed dependencies are pinned in `dependencies.lock`. No sibling project source or pre-populated `managed_components` is required. The online build resolves registry-managed components against the committed lock.

```sh
git clone https://github.com/cloudartisan/simstim.git simstim-clean
cd simstim-clean
: "${SIMSTIM_SOURCE_REV:?set the full reviewed Git SHA from the release record}"
git switch --detach "$SIMSTIM_SOURCE_REV" || exit 1
test "$(git rev-parse HEAD)" = "$SIMSTIM_SOURCE_REV" || exit 1
test -z "$(git status --porcelain)" || exit 1
cd k151-standalone
export IDF_PATH="$HOME/esp/esp-idf-v5.5.6"   # set to your ESP-IDF 5.5.6 installation
. "$IDF_PATH/export.sh"
cd ..
uv venv "$HOME/.local/share/simstim/voice/render"
uv pip install --python "$HOME/.local/share/simstim/voice/render/bin/python" \
  --require-hashes -r k151-standalone/host/requirements-cues.lock
mkdir -p "$HOME/.local/share/simstim/voice"
curl --fail --location --output "$HOME/.local/share/simstim/voice/kokoro-v1.0.onnx" \
  https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx
curl --fail --location --output "$HOME/.local/share/simstim/voice/voices-v1.0.bin" \
  https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin
cd k151-standalone
unset IDF_COMPONENT_MANAGER SIMSTIM_COMPONENTS_DIR
SIMSTIM_BUILD_DIR="$HOME/.cache/simstim-k151-dual" ./build.sh dual
```

For Wi-Fi-only configuration, use a separate build directory:

```sh
SIMSTIM_BUILD_DIR="$HOME/.cache/simstim-k151-wifi" ./build.sh wifi
```

Builds compile only; they do not select a serial port, flash, or activate firmware. `build.sh` keeps `SDKCONFIG` under the selected build directory and uses checked-in defaults. Keep `sdkconfig`, `sdkconfig.old`, `build/`, `managed_components/`, and generated binaries out of source control. Provisioning-specific variables are unnecessary for the default compile and no live endpoint or secret is supplied here.

## Release evidence and hand-off

Record the source commit, build mode, ESP-IDF version and toolchain, hashes of the lock/defaults, codec archive and the two externally supplied cue assets, and the exact build command. Record the BIN and ELF digests separately, plus the app descriptor's ELF pin and the intended target/partition. Keep generated configs, provisioned binaries, private manifests and recovery images in protected storage; record a locator rather than copying their contents to Git. A successful portable build is not evidence that a commissioned image was reproduced.

[Host installation](HOST.md) and [provisioning](PROVISIONING.md) are separate from this compile. Use an approved device-specific preflight and recovery procedure before any write. Record offline tests, flash verification, authenticated reconnect and physical observations separately; one does not establish the others. The [hardware record](HARDWARE-ACCEPTANCE.md) is not a generic install or rollback approval.

### Optional component mirror

To prepare an offline mirror, resolve dependencies in a new online build first. Keep the resolver output and mirror outside the checkout.

```sh
cd simstim-clean/k151-standalone
export IDF_PATH="$HOME/esp/esp-idf-v5.5.6"
. "$IDF_PATH/export.sh"
unset IDF_COMPONENT_MANAGER
idf.py -B "$HOME/.cache/simstim-idf-deps-resolve" set-target esp32s3 reconfigure
python3 ../scripts/prepare-firmware-components.py --source "$HOME/.cache/simstim-idf-deps-resolve/managed_components" --destination "$HOME/.cache/simstim-idf-components"
```

Then build offline using the mirror:

```sh
cd simstim-clean/k151-standalone
export IDF_PATH="$HOME/esp/esp-idf-v5.5.6"
. "$IDF_PATH/export.sh"
export SIMSTIM_COMPONENTS_DIR="$HOME/.cache/simstim-idf-components"
export IDF_COMPONENT_MANAGER=0
SIMSTIM_BUILD_DIR="$HOME/.cache/simstim-k151-offline" ./build.sh dual
```

The resolver needs registry access. Do not substitute similarly named components or refresh `dependencies.lock` during routine setup; review lock-file changes as dependency updates.

### Historical patch disposition and provenance

The local history audit identified five patch artifacts with no source URL/sign-off provenance. They are **not redistributed** or applied by this project. The public firmware is the standalone implementation in this directory; the table records whether each historical behavior is already present, intentionally absent, or superseded so the old patches are not mistaken for build inputs.

| Historical artifact | Disposition in this public firmware | Public implementation / boundary |
|---|---|---|
| `simstim-k151-source.patch` | Superseded as a whole; it modifies a different StackChan/Xiaozhi application tree. | Standalone K151 app, board startup, wire protocol, host link and screen are implemented in `main/`; no alternate application patch is required. |
| `simstim-k151-tls-unprovisioned.patch` | Superseded as a patch; its secure local-link intent is independently implemented. | `wifi_link.c` and `ble_channel.c` use TLS-PSK; no production endpoint/key is embedded. Public defaults are deliberately unusable. See configuration/provisioning docs. |
| `simstim-k151-offline-trial.patch` | Historical trial patch, not a public patch input. | Standalone firmware independently includes read-only proximity status and camera/motor commands; proximity does not autonomously trigger speech or movement. No trial image, selector operation or device-specific calibration is included. |
| `ltr553-proximity.patch` | Patch superseded; sensor readout behavior is independently implemented. | `board.c` validates the LTR-553 identity/configuration and exposes sampled counts/status. Missing or invalid sensor state is reported unavailable; this does not establish calibrated distance or presence. |
| `k151-clock-commissioning.delta.patch` | Superseded commissioning delta; not part of the standalone release. | The public app reports uptime, not wall-clock time. No RTC/NTP/clock commissioning behavior is claimed or included. Add a separately reviewed clock feature only if a public use case requires it. |

For motion timing, the narrow `FeetechScs::WritePos` implementation in `main/vendor/feetech/write_pos.inc` is retained with its MIT notice and pinned source comment: [kisaragi-mochi/stackchan-mcp at `03fbd92774c37844e11ea097e632df28f2a5f4e5`](https://github.com/kisaragi-mochi/stackchan-mcp/tree/03fbd92774c37844e11ea097e632df28f2a5f4e5/firmware/components/feetech_scs). SIMSTIM's echo-aware servo transport and validation are separate local code; this attribution does not cover other historical patch content. Do not copy vendor patches or calibration values from a particular device into a public build.

For host-native source checks, run from the repository root:

```sh
python3 -m unittest discover -s k151-standalone/host -p 'test_*.py' -v
```

These host checks and a successful compile do not prove physical Wi-Fi/BLE operation, board safety on an arbitrary clone, or real actuator/media acceptance. This staged copy has not been flashed or activated.

## Configuration contract (firmware and host worker)

The firmware build reads these environment variables when CMake configures. Defaults are deliberately non-production: `example.invalid`, port `1`, identity/hostname `simstim-device`, and BLE peer `00:00:00:00:00:00`. The default endpoint and peer cannot be treated as a deployable configuration.

| Variable | Used by | Meaning |
|---|---|---|
| `SIMSTIM_LINK_HOST` | firmware build | DNS hostname or IPv4 address the device connects to for TLS. Must route to the configured host-worker listener. |
| `SIMSTIM_LINK_PORT` | firmware build | Device-side TCP port (1–65535); set equal to host `SIMSTIM_PORT`. |
| `SIMSTIM_LINK_IDENTITY` | firmware build | Device TLS-PSK identity for Wi-Fi and BLE; set equal to host `SIMSTIM_PEER_IDENTITY`. |
| `SIMSTIM_DEVICE_HOSTNAME` | firmware build | Device DHCP hostname (one DNS label). |
| `SIMSTIM_BLE_PEER_ADDRESS` | firmware build | The host BLE gateway adapter address, six colon-separated octets. Firmware uses the BLE public-address type; supply the host adapter's public address, not a random/private BLE address. NimBLE byte ordering is converted in firmware. |
| `SIMSTIM_BIND` | host worker (`wireless-control/service.py`) | Local address on which the TLS-PSK service listens; expose only on an authorized interface/network. |
| `SIMSTIM_PORT` | host worker | TLS-PSK listener port; set equal to firmware `SIMSTIM_LINK_PORT`. |
| `SIMSTIM_PEER_IDENTITY` | host worker | Expected TLS-PSK peer identity; set equal to firmware `SIMSTIM_LINK_IDENTITY`. |
| `SIMSTIM_KEY_PATH` | host worker / BLE gateway | Path to the protected per-device PSK key file. The provisioning workflow must install the matching secret on the device; never put the key in source, build variables, logs or receipts. |
| `SIMSTIM_SERIAL_PORT` | optional host-side physical observation tool | Authorized USB Serial/JTAG device path; defaults to `/dev/ttyUSB0`, with no device-specific ID in source. Not used by the build. |
| `SIMSTIM_WIFI_SSID` / `SIMSTIM_WIFI_PASSWORD` | private provisioning caller (if used) | Inputs to the bounded USB Wi-Fi provisioning protocol, not firmware build variables. This source tree does not implement an environment-variable provisioning CLI. Keep these values in a secret-safe provisioning system; never commit them. |

### Per-unit motor calibration

Motor motion is disabled in an unconfigured build. Before the first CMake configure, a device owner must provide **all ten** calibration values below via the build environment; a partial set is rejected. These are device-specific measurements, not defaults to copy from another unit. The CMake checks reject malformed/out-of-range values, and firmware repeats runtime validation. If calibration is missing or invalid, every motor-capable `LOOK_*` operation (including `LOOK_SURVEY` and `LOOK_PROBE`) is rejected in the command dispatcher before cue playback, camera setup/capture, servo power, or other operation work. Camera-only `LOOK_FRAME` remains independent. A sampled starting pose outside the calibrated axis limits is rejected without an automatic correction move.

| Variable | Meaning |
|---|---|
| `SIMSTIM_MOTOR_YAW_ZERO_RAW` / `SIMSTIM_MOTOR_PITCH_ZERO_RAW` | Raw servo position measured at that axis's chosen 0-degree reference (0–1023). |
| `SIMSTIM_MOTOR_RAW_PER_DEG_NUM` / `SIMSTIM_MOTOR_RAW_PER_DEG_DEN` | Positive rational raw-counts-per-degree scale (each 1–1024). |
| `SIMSTIM_MOTOR_YAW_DIRECTION` / `SIMSTIM_MOTOR_PITCH_DIRECTION` | Sign mapping from positive logical degrees to raw counts; each must be `1` or `-1`. |
| `SIMSTIM_MOTOR_YAW_MIN_DEG` / `SIMSTIM_MOTOR_YAW_MAX_DEG` | Inclusive safe logical yaw range, within -180..180 degrees. |
| `SIMSTIM_MOTOR_PITCH_MIN_DEG` / `SIMSTIM_MOTOR_PITCH_MAX_DEG` | Inclusive safe logical pitch range, within -180..180 degrees. |

Calibrate with the actuator mechanically supported and the approved device-specific procedure; determine the reference, direction, scale and safe limits from that unit rather than inferred/example values. Never use a source checkout or build to discover calibration by moving an uncalibrated device. Calibration enables only the existing bounded motion behavior; it does not establish that the measured range is mechanically safe. Survey and relative-look spans (30-degree pan and 8-degree tilt) are behavior limits, additionally clipped by the configured logical limits and start-pose checks; they are not calibration measurements.

Example variable names only (replace every placeholder with measurements for the target unit; these are not values):

```sh
export SIMSTIM_MOTOR_YAW_ZERO_RAW='<measured integer>'
export SIMSTIM_MOTOR_PITCH_ZERO_RAW='<measured integer>'
export SIMSTIM_MOTOR_RAW_PER_DEG_NUM='<measured numerator>'
export SIMSTIM_MOTOR_RAW_PER_DEG_DEN='<measured denominator>'
export SIMSTIM_MOTOR_YAW_DIRECTION='<1 or -1>'
export SIMSTIM_MOTOR_PITCH_DIRECTION='<1 or -1>'
export SIMSTIM_MOTOR_YAW_MIN_DEG='<measured safe minimum>'
export SIMSTIM_MOTOR_YAW_MAX_DEG='<measured safe maximum>'
export SIMSTIM_MOTOR_PITCH_MIN_DEG='<measured safe minimum>'
export SIMSTIM_MOTOR_PITCH_MAX_DEG='<measured safe maximum>'
```

Set firmware endpoint variables in the build worker's protected environment **before first CMake configure**; changing them requires reconfiguration/rebuild. Configure host-worker `SIMSTIM_BIND`, `SIMSTIM_PORT`, `SIMSTIM_PEER_IDENTITY`, and `SIMSTIM_KEY_PATH` in its protected service environment. `SIMSTIM_LINK_HOST` must resolve/reach the host listener; `SIMSTIM_LINK_PORT` must match `SIMSTIM_PORT`; and the TLS identity and PSK must match on both ends. Provision Wi-Fi credentials and the PSK through an authorized caller of the bounded USB provisioning protocol (credentials are stored in NVS); provisioning is separate from compilation and is not performed here. The source never contains Wi-Fi credentials, a live endpoint, a device BLE address, or a production PSK.

Example for a private test environment (replace placeholders in a secret-safe shell/session; do not commit them):

```sh
export SIMSTIM_LINK_HOST='firmware-host.example'
export SIMSTIM_LINK_PORT='18767'
export SIMSTIM_LINK_IDENTITY='simstim-device'
export SIMSTIM_DEVICE_HOSTNAME='simstim-device'
export SIMSTIM_BLE_PEER_ADDRESS="${HOST_BLE_PUBLIC_ADDRESS:?set to the authorized host BLE public address}"
./build.sh dual
```

On the host worker, set `SIMSTIM_BIND`, `SIMSTIM_PORT`, `SIMSTIM_PEER_IDENTITY`, and `SIMSTIM_KEY_PATH` in its protected service environment; use the same port/identity and matching secret as the device. Only non-secret values belong in build logs. Network credentials and PSKs must stay out of shell history and generated/public files. No production values are prescribed here.

## Hardware / safety boundary

This is board-specific code for the K151/CoreS3 ESP32-S3 design, not a generic ESP32 image. Keep the original board power gate, I2C/SPI/I2S pin assignments, flash layout and actuator bounds intact when adapting. The build does not select an attached device or write flash. Do not infer that compile-time checks validate the actual module revision, wiring, servo calibration, transport peer, or safe operation; perform separate authorized preflight and physical acceptance before any installation.
