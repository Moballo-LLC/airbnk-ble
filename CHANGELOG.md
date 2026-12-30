# Changelog

## 2.2.10 - 2026-12-30

- Add **Request active BLE scans** to setup and Configure for each lock.
  It defaults to on. Turn it off to listen for advertisements without asking
  Home Assistant to schedule active scans for that lock. Manual lock and
  unlock commands, connectivity checks and shared scanner settings are
  unchanged (#47).

## 2.2.9 - 2026-12-30

- Keep the lock and optional cover controls available when Bluetooth updates
  stop after a suspected lock restart. The position stays `unknown` with
  `state_is_stale: true`, so you can still try a manual `lock.lock` action
  if the lock is reachable. No automatic recovery command is sent (#47, #55).
- If your dashboard recovery button appears only for `jammed`, also show it
  when `advert_jam_unconfirmed` is true. Keep manual confirmation enabled.
  The README includes an example. This fix restores manual recovery in
  Home Assistant. The cause of the reported M532 restarts remains unknown.

## 2.2.8 - 2026-12-17

- Accept real battery readings from locks powered by three CR123A cells
  (about 9 V), such as some M532 locks. 2.2.7 treated 9.00 V and anything
  above 7.75 V as a restart placeholder. Only 0.00 V is now treated as a
  placeholder, and readings up to about 12.4 V are accepted (#47).
- After a lock restarts, keep its position unknown until it next moves,
  even once it reports its real battery voltage again. A jam already
  confirmed before the 0.00 V reading stays jammed. A jammed advertisement
  whose counter went back is also treated as a restart, in case the 0.00 V
  advertisement was missed. Reloading the integration or restarting Home
  Assistant keeps this, and for 30 seconds after a command, a repeat of
  the advertisement it was sent against no longer undoes its result (#47).
- Only the 0.00 V reading counts as restart evidence. Other out-of-range
  readings are ignored for the battery sensors but do not hide a jam.

## 2.2.7 - 2026-12-15

- When a lock restarts it can report "jammed" with a placeholder battery
  reading (0.00 V, 9.00 V, or far above the battery's full voltage). Show
  the lock position as unknown instead of jammed until a measured
  advertisement, a command reply, or a later lock event that still reports
  jammed (#47). A counter that steps back during the restart is not treated
  as a later lock event. A reported jam stays jammed, but a jam restored from
  before a Home Assistant restart does not block this. The lock shows an
  `advert_jam_unconfirmed` attribute while this applies.
- Ignore placeholder voltages for the voltage and battery level sensors.
  The low-battery flag still updates from every accepted advertisement.
- Command replies now follow the lock's event counter when it goes
  backwards after a restart, as advertisements already did, so later
  commands are signed with the counter the lock expects. Diagnostics record
  how often this happened and the last step back, and show whether a
  restart jam is being held.
- Order command replies by when they were read, using the Bluetooth clock
  that advertisements use. A reply wins a timestamp tie, and an
  advertisement received after the reply is no longer rolled back by it,
  unless that advertisement still shows the lock from before the command.
- Keep the firmware version, board model and opening direction when the
  integration reloads right after a command (#48).
- Keep the lock state from a command reply when the integration reloads,
  instead of replacing it with the entity's previously saved state (#46).

## 2.2.6 - 2026-12-13

- Fix reversed M531 Bluetooth state updates after successful commands. A
  per-lock option, **Use alternate Bluetooth state decoding**, is available
  for every model. It applies automatically to existing M531 entries without
  a saved preference and defaults to off for other profiles. Turn it off in
  **Configure** to restore the previous decoding.
- Keep an older cached Bluetooth update from overwriting a newer command
  result when settings reload. Preserve the battery voltage, percentage and
  low-battery indicator while waiting for a fresh advertisement.
- Use the advertisement parser and model defaults from `pyairbnk==1.2.2`.
- Enable the Lock command for new M531 setups. Keep existing command settings.

## 2.2.5 - 2026-12-11

- At startup, use the newest valid cached Bluetooth advertisement from any
  scanner, and keep a connectable device for lock commands when another
  scanner reports lock state.
- Ignore advertisements older than the last one already applied, so a
  replayed cached packet cannot roll back lock state or the event counter.
- Make HACS CI wait for and confirm the exact merge commit run of a merged
  pull request, and recheck branch deletion after a failed HACS action.

## 2.2.4 - 2026-12-07

- Preserve the original observation time of cached Bluetooth advertisements.
  After an integration reload, a stale advertisement no longer makes an
  offline lock appear available.
- Make connectivity probe tests independent of CI runner uptime and check how
  Home Assistant reports an unset firmware version.
- Require a passing HACS check on the exact merge commit before skipping
  validation for a merged pull request whose branch was deleted.

## 2.2.3 - 2026-12-06

- Fix Airbnk BLE device registration on Home Assistant 2026.12 when lock
  firmware information is available.
- Fix a HACS CI race when a pull request merges before validation can look up
  its branch. The merge commit is still validated on `main`.

## 2.2.2 - 2026-11-28

- Fix device registration on current Home Assistant while keeping compatibility
  with older Core releases. Test the integration against five Core releases.
- Preserve Bluetooth disconnect cleanup when a command is cancelled or a
  config entry is unloaded, and release subscriptions when setup fails.
- Redact sensitive legacy setup values and transport errors from diagnostics.
- Pin the runtime and test dependency to `pyairbnk==1.2.1` for improved BLE
  timeout handling and validation of cloud and bootstrap data.
- Home Assistant 2026.10 compatibility: config flow schemas type as
  `probatio` (falling back to `voluptuous` on older releases), and the test
  requirements add `serialx` and `dbus-fast`, which the newer `usb` and
  `bluetooth` components need outside Linux CI.

## 2.2.1 - 2026-06-30

- Clarified lock capability and optional cover wording in setup, options,
  runtime errors, and documentation so users know when to enable per-lock
  locking support.

## 2.2.0 - 2026-06-30

- Added per-lock advanced options to override remote lock/unlock command
  support and optionally expose a cover entity whose open/close services map to
  unlock/lock commands.
- Default remote lock/unlock capability choices now flow from matching
  `pyairbnk` profile fields when those fields exist, while preserving
  compatibility with the current `pyairbnk==1.2.0` profile shape.

## 2.1.0 - 2026-06-29

- Updated the Home Assistant runtime and test dependency pin to `pyairbnk==1.2.0`.
- Added provisional `M521` communication-layer support from `pyairbnk`.
- Added the new generic Airbnk fallback profile for newly observed lock models
  that appear to use the shared Airbnk protocol.

## 2.0.3 - 2026-06-29

- Updated the Home Assistant runtime and test dependency pin to `pyairbnk==1.1.0`.
- Added the `pyairbnk` communication-layer support for the live-validated `M532`
  model profile, including remote-lock command support.
- Included the `pyairbnk` checksum-buffer type-check fix and its new release
  consistency checks.

## 2.0.2 - 2026-04-23

- Switched `Airbnk BLE` from the temporary GitHub tag archive bridge to the
  published `pyairbnk==1.0.1` PyPI package
- Updated test and validation dependencies to install `pyairbnk` from PyPI as
  well
- Marked dependency transparency complete in the integration quality-scale
  notes now that the extracted communication library is publicly published

## 2.0.1 - 2026-04-23

- Fixed the extracted `pyairbnk` direct dependency string so Hassfest accepts the manifest requirement and HACS can install the split library bridge correctly

## 2.0.0 - 2026-04-23

- Extracted the protocol, cloud, and active BLE transport logic into the new standalone `pyairbnk` repository under `Moballo-LLC`, keeping Home Assistant-specific setup, discovery, and entity orchestration in `Airbnk BLE`
- Updated the integration to consume the external communication library instead of carrying its own duplicate protocol and cloud implementation
- Added the first core-readiness bridge for the extracted dependency and updated contributor guidance around the split-library workflow

## 1.0.7 - 2026-04-23

- Added a per-lock custom `mdi:` icon option in setup and the Settings UI, including mailbox-style state-aware icon handling for users who want the old mailbox visuals back
- Added a per-lock `Publish extra diagnostic entities` option so users can keep the entity list clean by default while still opting into extra BLE health diagnostics when needed
- Kept the useful battery health entities available by default while trimming the diagnostic surface to the minimal set: Battery and Battery Low always, plus optional Connectivity, Battery Voltage, and Signal Strength
- Removed the raw/internal advert and status debug entities from the published entity surface, leaving deeper troubleshooting details to downloaded diagnostics instead of cluttering the registry

## 1.0.6 - 2026-04-23

- Added the full local Home Assistant brand asset set (`logo`, `dark_logo`, and `@2x` variants) alongside the existing icon files so every current brand-image filename is present in the repo
- Expanded the brand-asset regression test to validate the full shipped brand set instead of only the icon files

## 1.0.5 - 2026-04-23

- Moved the cloud verification-code and auth flow back onto Home Assistant's native aiohttp client stack after the earlier `requests` detour did not resolve real-world timeout failures
- Added a dedicated IPv4-only Home Assistant client-session fallback for Airbnk / WeHere cloud calls when the shared session hits a connection timeout
- Kept retry handling and sanitized transport errors while removing the test-only `types-requests` dependency that is no longer needed

## 1.0.4 - 2026-04-23

- Restored narrow Bluetooth auto-discovery matching for Airbnk / WeHere locks by matching the Airbnk vendor ID or the known Airbnk advert service UUID instead of requiring a stricter manufacturer payload prefix
- Removed the redundant `requests` manifest requirement so the custom integration only declares non-Core runtime dependencies
- Documented the remaining Home Assistant Core blockers in the repo guidance and `quality_scale.yaml`, including the future external async library extraction and brand migration path

## 1.0.3 - 2026-04-23

- Switched the Airbnk / WeHere cloud bootstrap flow onto an executor-backed HTTP transport, matching the older working integration style more closely than the previous `aiohttp` path
- Updated the cloud app signature used for verification-code requests and auth to `A_FD_2.1.8`, which the live Airbnk / WeHere endpoints no longer reject as an outdated app version
- Added retry handling for transient cloud transport failures during verification-code requests and authentication
- Sanitized cloud transport errors so timeout logs no longer echo the full request URL or the account email address
- Declared the runtime/test dependencies needed for the new cloud transport path

## 1.0.2 - 2026-04-23

- Updated the Airbnk cloud client signature to match current app-version requirements when requesting verification codes
- Improved cloud error handling so server-side `info` messages surface in logs and tests instead of collapsing into a generic rejection
- Preserved the entered email address in the setup flow when verification-code requests fail, making retries less frustrating
- Clarified in the cloud setup UI that Airbnk cloud access is needed only for setup or bootstrap refresh and normal lock control remains local over Bluetooth
- Broadened Bluetooth discovery matching so locks can still be discovered when they advertise the Airbnk payload under alternate company IDs but keep the expected Airbnk service UUID or model/brand local name
- Clarified the docs and setup wording so both Airbnk- and WeHere-branded users can find the integration and know to search for `Airbnk BLE`

## 1.0.1 - 2026-04-23

- Fixed the Bluetooth auto-discovery setup dialog so the `Cloud` and `Manual` setup options render correctly instead of showing a blank menu
- Improved Bluetooth discovery naming so newly discovered locks show a more specific lock title during setup
- Normalized local brand assets for current Home Assistant custom-integration packaging and added brand-asset regression tests

## 1.0.0 - 2026-04-23

- Initial standalone `Airbnk BLE` custom integration scaffold
- Local BLE runtime ported from the original private Home Assistant component
- Cloud-assisted bootstrap flow, manual bootstrap flow, diagnostics, tests, and CI scaffolding
- Bluetooth auto-discovery and rediscovery support for connectable Airbnk locks
- Plus-address cloud login compatibility
- Public docs, branding, HACS packaging, and CI validation for first release
