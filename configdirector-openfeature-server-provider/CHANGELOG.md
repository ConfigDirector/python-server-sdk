# Changelog

All notable changes to `configdirector-openfeature-server-provider` are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Releases are tagged `configdirector-openfeature-server-provider-v<version>`.

## [Unreleased]

## [1.10.0] - 2026-12-30

### Added

- Configs can now have prerequisites. A config with prerequisites runs its targeting rules only for
  a context that meets every one of them: each prerequisite names another config and the values it
  has to serve that context, or must not serve it. The provider checks them locally, before any
  targeting rule. A context that fails a prerequisite resolves to the config's not-met value with the
  OpenFeature reason `DEFAULT`, as a skipped percentage rollout does, and with the not-met value's
  `variant`: its variation's name, or its value ID for an unnamed variation or a config without
  variations. A prerequisite is also not met when its config is not among the configs the provider
  was sent, or when checking it would evaluate a sixth config of a chain of prerequisites. Checking a
  prerequisite is not an evaluation of the config it names, and ConfigDirector counts no evaluation
  of it.

  ConfigDirector sends a config's prerequisites only to provider versions that evaluate them. An
  earlier version is sent the config with no targeting rules and the not-met value as its default
  targeting rule value, so it serves every context the not-met value: upgrading is what makes the
  config's targeting rules apply to the contexts that meet its prerequisites. The change is in
  `configdirector-server-sdk`, which this release will require.

### Changed

- `PROVIDER_CONFIGURATION_CHANGED` now lists in `flags_changed` the flags that depend on a config an
  update carried: every config that has it as a prerequisite, directly or through a chain, beside
  the configs the update included. The same holds when an update carries a segment that the
  targeting rules of a prerequisite config use, and when an update gives a prerequisite config's key
  to another config or no longer includes the prerequisite config. The change is in
  `configdirector-server-sdk`, which this release will require.

## [1.9.0] - 2026-12-15

### Changed

- The provider now computes the IDs it reports to ConfigDirector for in-code default values with
  SHA-384 instead of SHA-256. ConfigDirector resolves IDs reported under either algorithm, so nothing
  changes in what you call or in the values served. The change is in `configdirector-server-sdk`,
  which this release will require.
- A telemetry report is now at most 10,485,760 bytes, the most ConfigDirector accepts, so a report is
  no longer refused whole for its size. A report fills up with the tracked events first, then the
  evaluations, then the captured contexts, and what does not fit is dropped at that flush and counted
  in the report's dropped counts; the provider logs one warning per report that drops entries this
  way, naming how many evaluations and captured contexts were left out. A report under the limit is
  sent exactly as before. The provider also no longer sends a captured context whose identifier or
  name has more than 256 characters or whose traits are more than 64 KB of JSON: the config is still
  evaluated with the context, and the report counts an invalid context submission with the reason,
  as ConfigDirector counted it on arrival until now. The change is in `configdirector-server-sdk`,
  which this release will require.
- A streaming connection or a poll that ConfigDirector rejects, meaning it answers with a 4xx status
  other than 429 such as a 401 for a server SDK key it does not accept or a 404, no longer ends the
  connection for the life of the provider. The provider now keeps retrying on a rejection schedule
  whose steps are 1, 2, 4, 8, 16 and 32 minutes, then 60 minutes every time, counted by the
  rejections in a row, and it starts over at the first step once a connection or a poll succeeds. In
  polling mode the next poll after a rejected one waits the longer of the polling interval and the
  rejection wait, and polling returns to its interval once a poll is accepted. When a retry is
  accepted OpenFeature reports `READY` and the provider serves the configs' values, so an
  application recovers without a restart once the cause is repaired. The change is in
  `configdirector-server-sdk`, which this release will require.
- The first rejection in a row is reported as before: `set_provider_and_wait` raises
  `ProviderNotReadyError`, OpenFeature reports the `ERROR` status and an error is logged. The logged
  message now names the status and the next wait, for example 'Connection failed with status: 401.
  The client will try again in 45 seconds.', where it said the error was unrecoverable. In polling
  mode the message still carries ConfigDirector's answer in parentheses. Each later rejection in a
  row logs one warning naming the next wait. The change is in `configdirector-server-sdk`, which this
  release will require.
- Every wait before a new streaming connection attempt, after a rejection or after any other
  failure, is now a random length between half its step and the whole step, so clients that lost
  their connection together do not all come back together: the first reconnect after a network
  failure comes after 1 to 2 seconds where it came after exactly 2. The change is in
  `configdirector-server-sdk`, which this release will require.
- A telemetry report that ConfigDirector rejects, meaning it answers with a 4xx status other than 413
  and 429, no longer ends telemetry for the life of the provider. The provider now pauses telemetry
  for the wait of the same schedule, counted by the rejected reports in a row: it discards the
  telemetry it holds, collects and sends nothing during the pause, then collects again and reports
  at its next flush. The count starts over once a report is accepted. Evaluations and tracked events
  during a pause are not reported and are not counted as dropped. Each rejected report logs one
  warning naming the pause, for example 'A telemetry report was rejected with status 401. Telemetry
  is paused for 45 seconds.' A report rejected while the provider is closing logs the warning
  without a pause. While telemetry is paused, the error for a context with an invalid kind is logged
  once per kind for the pause, and again after it; it was logged once for the rest of the process
  after telemetry ended. The change is in `configdirector-server-sdk`, which this release will
  require.

### Fixed

- Telemetry now reports a value as its text only up to 500 UTF-16 code units, and by its value ID
  beyond that, as the other ConfigDirector SDKs do. An emoji, or any other character outside the
  Basic Multilingual Plane, counts as two code units, so a value that holds such characters can now
  be reported by its value ID where it was reported as its text before. ConfigDirector then shows
  the value the same way whichever SDK reported it. A value without such characters is reported as
  before. The fix is in `configdirector-server-sdk`, which this release will require.
- A provider in polling mode no longer stops polling for good when a poll fails in a way the SDK did
  not expect, such as a connection that breaks or times out while ConfigDirector's answer is being
  read. It now polls again at its polling interval, as after any other failed poll. The fix is in
  `configdirector-server-sdk`, which this release will require.

## [1.8.2] - 2026-11-22

### Fixed

- A provider set before its process forked now keeps resolving current values in the forked
  process, with nothing for the application to call. Before, a server that loads the application
  and then forks its workers, such as Gunicorn with `--preload`, left every worker resolving the
  values it held at the fork, without updates or telemetry. Each forked process now opens its own
  connection to ConfigDirector and reports what it evaluates and tracks. The fix is in
  `configdirector-server-sdk`, and installing the SDK release that carries it is enough. Under
  uWSGI, set `py-call-osafterfork`. Handlers added through the OpenFeature API can still be called
  late in a forked process: with `openfeature-sdk` 0.10.0, the first handler calls there wait until
  a later event. Flag values are not affected.
- Requires `configdirector-server-sdk` 1.9.2 or later, which carries the fix.

## [1.8.1] - 2026-11-07

### Fixed

- An evaluation context with neither a targeting key nor an `id` attribute that skips a percentage
  rollout is now resolved by the targeting rules after it, as it is after a conditional rule it
  does not match. Since 1.8.0 the skipped rollout ended the evaluation and the flag resolved to the
  default targeting rule value, even when a later rule matched the context. A later rule that
  applies resolves with the reason `TARGETING_MATCH`; `DEFAULT` stays for a context resolved to the
  default targeting rule value after a skipped rollout.
- Requires `configdirector-server-sdk` 1.9.1 or later, which carries the fix.

## [1.8.0] - 2026-11-06

### Added

- The provider now implements OpenFeature's tracking. `client.track(event_name, context, details)`
  reports to ConfigDirector that something happened, such as a completed checkout, so ConfigDirector
  can show it on the live feed and count it for each variation of a running experiment. Before, a
  `track` call did nothing. The details' `value` is sent as the event's value, their other attributes
  as the event's details, and the `targeting_key` (or `id` attribute) and `kind` of the merged
  evaluation context as the context the event happened for.
- An event counts for an experiment only when its evaluation context has the `targeting_key` the
  experiment's flag was evaluated with. Without one, the event is still reported. The
  `targeting_key` of a context marked `anonymous` is not sent.
- Tracked events are sent with the next telemetry batch, at most 1,000 per batch; events beyond that
  are not reported. An event whose name does not have 1 to 150 characters is not reported. Details
  with more than 20 top-level keys or larger than 1 KB as JSON, and a `value` that is not a finite
  number, are left out and the event is still reported. Each of these logs one warning per telemetry
  batch. `track` never raises, and does nothing in `offline` mode.
- The evaluation counts the provider sends to ConfigDirector now say which variation was served,
  and which percentage rollout and share served it, so ConfigDirector can count the contexts each
  variation of an experiment reached.

### Changed

- The `variant` in evaluation details is now the variation's name when the config has variations
  and the variation served has a name, such as `treatment`. Before, it was always the value ID. It
  stays the value ID for a config without variations and for an unnamed variation. If you send
  `variant` to an analytics tool, an experiment's evaluations now show up under the variation
  names.
- An evaluation context with neither a `targeting_key` nor an `id` attribute now skips percentage
  rollouts. The flag resolves to the default targeting rule value with the reason `DEFAULT`, and
  the targeting rules after the rollout are not tried. Before, every such context was served the
  rollout's first share. Give an anonymous context a stable `targeting_key`, such as a session ID,
  to keep it in a rollout. A rule that serves a single value still applies to a context without
  one.
- Telemetry reports now write text outside ASCII as UTF-8 rather than as escape sequences, so they
  are smaller.
- Requires `configdirector-server-sdk` 1.9.0 or later, which has the `evaluate` and `track` methods
  the provider now calls.

### Fixed

- A telemetry report larger than ConfigDirector accepts is now discarded with a warning, and the
  next report is still sent. Before, the provider stopped sending telemetry until the process
  restarted.
- A telemetry report holding text that UTF-8 cannot represent, such as an unpaired surrogate in a
  targeting key, is now sent with a replacement character in its place.

## [1.7.0] - 2026-10-28

### Changed

- When no config arrives within the connection timeout, initialization now fails:
  `set_provider_and_wait` raises, and the provider reports the `ERROR` status until config
  arrives, then `READY`. Before, it reported `READY` while serving in-code default values, then
  `READY` again once config arrived. To start without waiting for ConfigDirector, call
  `set_provider` instead, or catch the exception.
- Requires `openfeature-sdk` 0.10 or newer.

### Fixed

- An object flag whose in-code default value is a dict now resolves to the config's value only
  when that value is a JSON object, and one whose in-code default value is a list only when it is
  a JSON list. Any other value gives the in-code default value with `TYPE_MISMATCH`, and the
  dashboard shows the Config type mismatch alert for the config, as it does for other mismatches.
  Before, a JSON list reached a flag read with a dict, or a JSON object one read with a list, with
  `TARGETING_MATCH`, and `get_object_value_async` returned a bare `42`, `"text"`, `true` or
  `null` as the flag's value. Requires `configdirector-server-sdk` 1.8.1 or later, which carries
  the same fix.

## [1.6.0] - 2026-10-22

### Added

- Offline mode, through the SDK's `ConnectionOptions(mode="offline")`: the provider never connects
  to ConfigDirector and serves the values of a JSON file given with `file`, or of a mapping given
  inline with `values`, to every evaluation, sending nothing. An offline provider needs no server
  SDK key, so
  `ConfigDirectorProvider(connection=ConnectionOptions(mode="offline", values={"new-checkout": True}))`
  takes the options alone. If the offline values cannot be loaded, `file` and `values` are both
  given, or either is given in `streaming` or `polling` mode, the provider's `initialize` raises
  `ConfigDirectorInitializationError`, which `set_provider_and_wait` raises in turn, and
  OpenFeature leaves the provider in the error state. Requires `configdirector-server-sdk` 1.8.0
  or later, which adds offline mode.

### Changed

- The `server_sdk_key` of `ConfigDirectorProvider` is optional and can be left out in offline
  mode. Outside offline mode a missing or blank key still raises `ConfigDirectorValidationError`,
  which `ConfigDirectorProvider()` called with no arguments now raises instead of a `TypeError`.
- An unknown connection mode, such as `"stream"`, raises `ConfigDirectorValidationError` when the
  provider is created instead of streaming.

## [1.5.0] - 2026-10-14

### Added

- The provider reads a top-level `kind` attribute of the evaluation context, beside the targeting
  key, as the ConfigDirector context kind, for example
  `EvaluationContext("kiosk-7", {"kind": "device"})`. Leaving it out means `user`, and a `kind`
  inside `traits` stays an ordinary trait. A kind has 1 to 64 characters, using only lowercase
  letters, digits, `-` and `_`. With any other kind, including one that is not a string, the whole
  context is ignored: the evaluation still resolves successfully, to the value for no context and
  without an error code, and the SDK logs an error. Requires `configdirector-server-sdk` 1.7.0 or
  later, which adds `Context.kind`.

### Changed

- A top-level `kind` attribute in the evaluation context was ignored before. An application that
  already sets one now has it evaluated as the context kind, and if it is not a valid kind the
  whole context is ignored as described above.

## [1.4.1] - 2026-10-05

### Fixed

- A segment change now emits `PROVIDER_CONFIGURATION_CHANGED` with the affected flags in
  `flags_changed`: every flag whose targeting rules use the changed segment. Before, editing a
  segment or one of its environment overrides emitted the event with an empty `flags_changed`.
  Requires `configdirector-server-sdk` 1.6.1 or later, which reports those flags in
  `ConfigsUpdatedEvent.keys`.

## [1.4.0] - 2026-10-05

### Added

- Targeting rules can now use segments: the provider evaluates segment conditions through the
  server SDK. Requires `configdirector-server-sdk` 1.6.0 or later, which reads the payload's
  segments. ConfigDirector only sends rules with segment conditions to provider versions that
  evaluate them, so upgrading is what makes rules that use segments apply to this application.

## [1.3.0] - 2026-10-01

### Changed

- `PROVIDER_CONFIGURATION_CHANGED` now lists the flags a full update removed in `flags_changed`,
  after the flags the update carried. Before, a removed flag was not reported as changed. Requires
  `configdirector-server-sdk` 1.5.0 or later, which adds `ConfigsUpdatedEvent.removed_keys`.

## [1.2.1] - 2026-09-26

### Changed

- Bump the dependency on the server SDK to 1.4.1 in order to pick up the telemetry fix.

## [1.2.0] - 2026-09-25

### Changed

- Bump the dependency on the server SDK to 1.4.0 in order to pick up the type mismatch update.

## [1.1.0] - 2026-09-23

### Fixed

- Bump the dependency on the server SDK to 1.3.0 in order to pick up the conditional evaluation fix.

## [1.0.0] - 2026-09-21

### Added

- `ConfigDirectorProvider`, an OpenFeature server provider backed by the ConfigDirector Python server SDK. It resolves boolean, string, integer, float, and object flags, maps the OpenFeature evaluation context onto the ConfigDirector context, reports evaluation reasons, variants, and error codes, and emits `PROVIDER_READY` and `PROVIDER_CONFIGURATION_CHANGED` events.
