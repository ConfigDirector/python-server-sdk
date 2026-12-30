# Changelog

All notable changes to `configdirector-server-sdk` are recorded here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the package uses
[semantic versioning](https://semver.org/spec/v2.0.0.html). Releases are tagged
`configdirector-server-sdk-v<version>`; releases up to 1.1.0 were tagged `v<version>`.

## [Unreleased]

## [1.11.0] - 2026-12-30

### Added

- Configs can now have prerequisites. A config with prerequisites runs its targeting rules only for
  a context that meets every one of them: each prerequisite names another config and the values it
  has to serve that context, or must not serve it. The SDK checks them locally, before any targeting
  rule. A context that fails a prerequisite is served the config's not-met value: `get_value`,
  `evaluate`, watchers and `get_all_configs` return it with its value ID and variation, and
  `evaluate` and the `config_evaluated` event report it with the new reason `prerequisite-not-met`
  and `is_default=False`. A not-met value that cannot be read as the requested type returns the
  in-code default value with the reason any other such value gets, for example `type-mismatch`. A
  prerequisite is also not met when its config is not among the configs the SDK was sent, or when
  checking it would evaluate a sixth config of a chain of prerequisites. A prerequisite on a
  renamed config is checked against the newest definition the SDK was sent for that config, under
  its current key or an old one.

  Checking a prerequisite is not an evaluation of the config it names: no `config_evaluated` event
  is emitted for that config, and ConfigDirector counts no evaluation of it. The evaluation
  ConfigDirector receives for the config that was read carries the not-met value and the reason, and
  no percentage rollout or share.

  ConfigDirector sends a config's prerequisites only to SDK versions that evaluate them. An earlier
  version is sent the config with no targeting rules and the not-met value as its default targeting
  rule value, so it serves every context the not-met value: upgrading is what makes the config's
  targeting rules apply to the contexts that meet its prerequisites.
- `EvaluationReason` gains `prerequisite-not-met`: code that handles every reason exhaustively needs
  a case for it.

### Changed

- A change to a config now reaches the watchers of the configs that depend on it. When an update
  from the server carries a config, the watchers of every config that has it as a prerequisite,
  directly or through a chain, are called with the newly evaluated value, and
  `ConfigsUpdatedEvent.keys` lists those configs beside the configs the update included. The same
  holds when an update carries a segment that the targeting rules of a prerequisite config use, and
  when an update gives a prerequisite config's key to another config or no longer includes the
  prerequisite config.

## [1.10.0] - 2026-12-15

### Changed

- The SDK now computes the IDs it reports to ConfigDirector for in-code default values with SHA-384
  instead of SHA-256. ConfigDirector resolves IDs reported under either algorithm, so nothing changes
  in what you call or in the values served.
- A telemetry report is now at most 10,485,760 bytes, the most ConfigDirector accepts, so a report is
  no longer refused whole for its size. A report fills up with the tracked events first, then the
  evaluations, then the captured contexts, and what does not fit is dropped at that flush and counted
  in the report's dropped counts; the SDK logs one warning per report that drops entries this way,
  naming how many evaluations and captured contexts were left out. A report under the limit is sent
  exactly as before. The SDK also no longer sends a captured context whose identifier or name has
  more than 256 characters or whose traits are more than 64 KB of JSON: the config is still evaluated
  with the context, and the report counts an invalid context submission with the reason, as
  ConfigDirector counted it on arrival until now.
- A streaming connection or a poll that ConfigDirector rejects, meaning it answers with a 4xx status
  other than 429 such as a 401 for a server SDK key it does not accept or a 404, no longer ends the
  connection for the life of the client. The client now keeps retrying on a rejection schedule whose
  steps are 1, 2, 4, 8, 16 and 32 minutes, then 60 minutes every time, counted by the rejections in a
  row, and it starts over at the first step once a connection or a poll succeeds. In polling mode the
  next poll after a rejected one waits the longer of the polling interval and the rejection wait, and
  polling returns to its interval once a poll is accepted. When a retry is accepted the client
  becomes ready and the `client_ready` handlers run, so an application recovers without a restart
  once the cause is repaired. A process forked from a client that was rejected now connects again
  in the forked process, as it does after any other failure.
- The first rejection in a row is reported as before: `initialize` returns at once with the client
  not ready and an error is logged. The error message now names the status and the next wait, for
  example 'Connection failed with status: 401. The client will try again in 45 seconds.', where it
  said the error was unrecoverable. In polling mode the message still carries ConfigDirector's answer
  in parentheses. Each later rejection in a row logs one warning naming the next wait; a rejection
  that follows a successful connection is reported in full again. Calling `initialize` again tries at
  once, and a rejection of that attempt is reported in full and counts as the next rejection in a
  row. The warning logged when a streaming `initialize` times out now reads 'The client will
  continue to retry.' where it added 'since there were no fatal errors detected'.
- Every wait before a new streaming connection attempt, after a rejection or after any other
  failure, is now a random length between half its step and the whole step, so clients that lost
  their connection together do not all come back together: the first reconnect after a network
  failure comes after 1 to 2 seconds where it came after exactly 2.
- A telemetry report that ConfigDirector rejects, meaning it answers with a 4xx status other than 413
  and 429, no longer ends telemetry for the life of the client. The client now pauses telemetry for
  the wait of the same schedule, counted by the rejected reports in a row: it discards the telemetry
  it holds, collects and sends nothing during the pause, then collects again and reports at its next
  flush. The count starts over once a report is accepted. Evaluations and tracked events during a
  pause are not reported and are not counted as dropped. Each rejected report logs one warning naming
  the pause, for example 'A telemetry report was rejected with status 401. Telemetry is paused for 45
  seconds.' A report rejected while the client is closing logs the warning without a pause. While
  telemetry is paused, the error for a context with an invalid kind is logged once per kind for the
  pause, and again after it; it was logged once for the rest of the process after telemetry ended.
  A process forked while telemetry is paused collects and reports telemetry from the start.

### Fixed

- Telemetry now reports a value as its text only up to 500 UTF-16 code units, and by its value ID
  beyond that, as the other ConfigDirector SDKs do. An emoji, or any other character outside the
  Basic Multilingual Plane, counts as two code units, so a value that holds such characters can now
  be reported by its value ID where it was reported as its text before. ConfigDirector then shows
  the value the same way whichever SDK reported it. A value without such characters is reported as
  before.
- A polling client no longer stops polling for good when a poll fails in a way the SDK did not
  expect, such as a connection that breaks or times out while ConfigDirector's answer is being read.
  The client now polls again at its polling interval, as after any other failed poll. When this
  happens to the first poll, `initialize` now logs a `ConfigDirectorConnectionError` where it logged
  the network library's own error.

## [1.9.2] - 2026-11-22

### Fixed

- An `app_name` or `app_version` in `Metadata` that is not a `str`, such as the build number in
  `Metadata(app_version=2)`, is now read as its text, `"2"`, both when the `Metadata` is built and
  through `dataclasses.replace`. That text is what the client sends and what app name and app
  version conditions compare. Before, the number was sent as given, ConfigDirector refused the
  connection, and the client never became ready, so every read returned its in-code default
  value. The annotations stay `str | None`, so a type checker still reports a number.
- A client created before its process forked now keeps working in the forked process, with
  nothing for the application to call. Before, a server that loads the application and then forks
  its workers, such as Gunicorn with `--preload`, uWSGI without `lazy-apps`, Celery's prefork pool
  or `multiprocessing` with the fork start method, left every worker serving the values it held at
  the fork: it received no update and sent no telemetry, and nothing was logged. Now, at the fork:
  - A streaming or polling client on which `initialize()` was called serves the copied values at
    once and opens its own connection in the background: a stream, or a poll at the fork and then
    on the polling interval. `os.fork()` does not wait for that connection. Each forked process
    counts as one more connection.
  - Watches and handlers registered before the fork keep being called in the forked process. In
    streaming mode it calls the `configs_updated` handlers with every key, and every watch, once
    shortly after the fork, even when nothing changed. `client_ready` is not emitted again for a
    client that was ready.
  - The forked process reports what it evaluates and tracks, first 5 seconds after the fork and
    then on the flush interval. What was collected before the fork is reported once, by the
    process that forked. This also holds for a client that was created before the fork and
    initialized after it.
  - `close()` and a second `initialize()` in the forked process act on that process's own
    connection. Before, either one ended the stream of the process that forked, which then
    reconnected.
  - A client that was never initialized, was closed, runs in offline mode or was refused by
    ConfigDirector opens no connection in the forked process, and neither does a test client.
  - A client that restarts logs `Restarting the connection in forked process <pid>` at debug level,
    and an error if the connection or the telemetry could not be restarted.

  uWSGI runs this only with `py-call-osafterfork` set, because without it uWSGI does not tell
  Python that a worker was forked. Nothing changes on Windows, which cannot fork a process.

## [1.9.1] - 2026-11-07

### Fixed

- A context without an `id` that skips a percentage rollout is now served by the targeting rules
  after it, as it is after a conditional rule it does not match. Since 1.9.0 the skipped rollout
  ended the evaluation and the default targeting rule value was served, even when a later rule,
  such as one on the app version, matched the context. `get_value`, `evaluate`, watchers and
  `get_all_configs` serve the later rule's value with the reason `found-match`; the reason
  `rollout-skipped-no-identifier` stays for a context served the default targeting rule value
  after a skipped rollout.
- A `datetime` inside the `details` of `track`, at any depth, is now sent as ISO 8601 text, keeping
  its UTC offset if it has one, and counts toward the 1 KB limit as that text. Before, the details
  were left out with a warning. `TrackedEventDetailValue` now includes `datetime`, and the test
  client's `tracked_events` holds the text. A plain `date`, a `Decimal` and any other type of value
  still leave the details out with the warning.

## [1.9.0] - 2026-11-06

### Added

- `track(event_name, context=None, *, value=None, details=None)` on the client reports to
  ConfigDirector that something happened, such as a completed checkout, so ConfigDirector can show
  it on the live feed and count it for each variation of a running experiment. `value` is a number
  of any kind, such as an amount of money, a count or a duration: an `int`, a `float` or a
  `Decimal`, which is sent with every digit. `details` is a mapping whose values are strings,
  numbers, booleans, or nested mappings and lists. The new `TrackedEventDetails` and
  `TrackedEventDetailValue` types are exported.
- An event counts for an experiment only when it is tracked for a context with an `id`, the one the
  experiment's config was evaluated for. Without a context, or for a context without an `id`, the
  event is still reported. The `id` of a context marked `anonymous` is not sent. When a context's
  kind is invalid, the SDK logs an error as it does for an evaluation and sends the event without a
  context.
- Tracked events are sent with the next telemetry batch, at most 1,000 per batch; events beyond that
  are not reported. An event whose name does not have 1 to 150 characters is not reported. Details
  with more than 20 top-level keys, larger than 1 KB as JSON, or holding any other type of value,
  and a `value` that is not a finite number, are left out and the event is still reported. Each of
  these logs one warning per telemetry batch. `track` never raises, and does nothing in `offline`
  mode or after `close`.
- The test client from `configdirector.testing` records the events the code under test tracked in
  `test_client.tracked_events`, in call order, as `TrackedEvent(name, context, value, details)`. An
  event whose name the SDK would not report is not recorded, and a value or details the SDK would
  leave out are missing from the record. The limit of 1,000 events per telemetry batch does not
  apply to the record. The new `TrackedEvent` type is exported from `configdirector.testing`.
- `evaluate(config_key, default, context=None)` on the client returns a `ConfigEvaluation`: the
  value, the reason it was served, its value ID and its variation. Its `value` is what `get_value`
  returns, and like every read it fires `config_evaluated` and is counted in telemetry.
- `ConfigEvaluation.variation`, on `evaluate` and the `config_evaluated` event: the `id` and `name`
  of the variation that was served. It is `None` when the config has no variations or the in-code
  default value is returned, and an unnamed variation has a `name` of `None`. The new `Variation`
  type is exported.
- Each `get_all_configs` entry now carries the `variation` of the value served, and the `rule_id`
  and `share_id` of the percentage rollout that served it.
- The evaluation counts the SDK sends to ConfigDirector now say which variation was served, and
  which percentage rollout and share served it, so ConfigDirector can count the contexts each
  variation of an experiment reached.

### Changed

- A context without an `id` now skips percentage rollouts. `get_value`, `evaluate`, watchers and
  `get_all_configs` serve it the default targeting rule value, and the targeting rules after the
  rollout are not tried. This includes a call without a context and a context ignored for an
  invalid kind. `evaluate` and the `config_evaluated` event report it with the new reason
  `rollout-skipped-no-identifier` and `is_default=False`. Before, every context without an `id` was
  served the rollout's first share. Give an anonymous context a stable `id`, such as a session or
  device ID, to keep it in a rollout. A rule that serves a single value still applies to a context
  without an `id`.
- `ConfigDirectorClient` has two new methods, `evaluate` and `track`, so a class of your own that
  implements it, such as a fake in your tests, needs them too.
- Telemetry reports now write text outside ASCII as UTF-8 rather than as escape sequences, so they
  are smaller.

### Fixed

- A telemetry report larger than ConfigDirector accepts is now discarded with a warning, and the
  next report is still sent. Before, the SDK stopped sending telemetry until the process restarted.
- A telemetry report holding text that UTF-8 cannot represent, such as an unpaired surrogate in a
  context `id`, is now sent with a replacement character in its place.

## [1.8.1] - 2026-10-28

### Fixed

- `get_value(key, {})` now returns the config's value only when the config holds a JSON object,
  and `get_value(key, [])` only when it holds a JSON list. Any other value, such as `42`,
  `"text"`, `true` or `null`, gives the in-code default value with the reason `invalid-json`, as
  malformed JSON does. Before, that value came back with `found-match`, although the type of the
  in-code default value decides how a config is read. These reads are reported to ConfigDirector
  with that reason, so the dashboard shows the Config type mismatch alert for the config, as it
  does for other mismatches.

## [1.8.0] - 2026-10-22

### Added

- Offline mode: `ConnectionOptions(mode="offline")` runs the client without connecting to
  ConfigDirector, for example in UI tests that pin every flag to a known value. Give the values in
  a JSON file with `file`, a `str` or `os.PathLike` resolved against the working directory, or
  inline with `values`; with neither, every config returns its in-code default value. An offline
  client needs no server SDK key, opens no connection, starts no thread and sends no telemetry, so
  the application does not appear in the dashboard. `initialize()` makes it ready at once, fires
  `client_ready` once, and serves each value to every context with the reason `found-match`; a
  watch registered before `initialize()` is called with its offline value. `polling_interval`,
  `timeout`, `url` and the `timeout` argument of `initialize()` are not used. Calling
  `initialize()` again loads the values again, reading the file again, and calls watches again.
- `initialize()` raises `ConfigDirectorInitializationError` when the offline values cannot be
  loaded: the file is missing, cannot be read, is not valid JSON or does not hold a JSON object; a
  value is `None` or another value a config cannot hold; `file` and `values` are both given; or
  either is given in `streaming` or `polling` mode. The client stays not ready, or, when an
  earlier `initialize()` loaded values, keeps serving those.

### Changed

- The `server_sdk_key` of `create_client` is optional and can be left out in offline mode. Outside
  offline mode a missing or blank key still raises `ConfigDirectorValidationError`, which
  `create_client()` called with no arguments now raises instead of a `TypeError`.
- An unknown connection mode, such as `"stream"`, raises `ConfigDirectorValidationError` from
  `create_client` instead of streaming.
- The test client's errors for a value it cannot serve say "Invalid value" instead of "Invalid
  test value", and the error for `None` no longer suggests `remove_value`. The exception types are
  unchanged.

## [1.7.0] - 2026-10-14

### Added

- `Context.kind`, a keyword-only field saying what kind of entity a context represents, for
  example `Context(id="42", kind="device")`. Leaving it out, or passing `None`, means `user`. A
  kind has 1 to 64 characters, using only lowercase letters, digits, `-` and `_`, and is used
  exactly as given, without trimming or changing its case.
- Targeting rules and segments can match on a context's kind. Percentage rollouts give contexts of
  other kinds assignments of their own, while `user` contexts keep the ones they have today. A
  context without an `id` lands in the first bucket whatever its kind.
- A context with an invalid kind, including any kind that is not a `str`, never makes the SDK
  raise, and building one never fails. `get_value`, watchers and `get_all_configs` evaluate exactly
  as if no context had been supplied, with the same value and reason, and `ConfigEvaluation.context`
  is `None`. The SDK logs an error through the configured logger for each distinct invalid kind at
  most once per telemetry flush interval; past 20 distinct kinds in an interval it logs once that
  further kinds are not logged individually. Once telemetry stops, after a fatal response or
  `close()`, each of the first 20 distinct invalid kinds is logged once for the rest of the client's
  life, followed by that same single notice. A test client from `configdirector.testing` sends no
  telemetry, so it logs an error on every read given a context with an invalid kind.
- Telemetry reports how many evaluations were given a context with an invalid kind, with a sample
  of each kind cut to 128 characters (the `str()` of a kind that is not a `str`), at most 20
  samples per report, and never the context's identifier, name or traits. Captured contexts are
  reported per kind and identifier, so user `42` and device `42` are reported separately, and
  evaluation events carry the context's kind.

### Changed

- `Context` includes `kind` in its `repr` and in equality: `Context(id="42")` is not equal to
  `Context(id="42", kind="user")`, although both evaluate the same.
- `get_all_configs` still records no evaluations, but a call given a context with an invalid kind
  is counted once as an invalid context submission, and logs as described above.

## [1.6.1] - 2026-10-05

### Fixed

- A segment change now reaches watchers. When an update from the server carries a segment, the
  watchers of every config whose targeting rules use that segment are called with the newly
  evaluated value, and `ConfigsUpdatedEvent.keys` lists those configs beside the configs the
  update included. Before, editing a segment or one of its environment overrides changed the
  values served without calling any watcher, and `configs_updated` reported no keys.

## [1.6.0] - 2026-10-05

### Added

- Targeting rules can now use segments. The SDK reads the `segments` section of the server payload
  and evaluates segment conditions (`in` / `not in` a segment) locally, combined by AND with the
  rule's other conditions as every condition already is. Segments received in a full update
  replace the ones held, and a delta adds to them. ConfigDirector only sends rules with segment
  conditions to SDK versions that evaluate them, so upgrading is what makes rules that use segments
  apply to this application.

## [1.5.0] - 2026-10-01

### Added

- `configdirector.testing`, with `create_test_client` returning a `TestClient` whose `client` is a
  real `ConfigDirectorClient` connected to an in-memory server that the test controls:
  `set_value`, `remove_value`, `replace_values`, `hold_initialization`, `complete_initialization`,
  and `fail_initialization`. No network connection is opened, no telemetry is sent, and no thread
  is started.
- `ConfigsUpdatedEvent.removed_keys`: the keys a full update no longer carried, sorted, so a
  handler can tell a config that was removed from one that was updated. `keys` still lists only the
  keys the update carried. The field defaults to an empty list.

### Fixed

- A payload without a `configs` object is no longer applied as an empty config set. Before, such a
  document arriving as a full update wiped every config until the next full update, and before the
  first update it marked the client ready with no configs at all. The streaming transport now skips
  such a message with a debug log, as the Java and .NET SDKs do, and the polling transport reports
  it as a failed poll and keeps polling. An explicit `"configs": {}` is still an empty environment.
- A watch on a config that a full update no longer carries is now called with its default value.
  Before, the config silently stopped being served and the watch kept its last value.
- A full update keeps the previous definition of a config whose definition could not be read, as
  the warning it logs always said. Before, the config was dropped until the next readable update.

### Changed

- A `polling_interval` below the minimum of 60 seconds (including zero and negative values) is now
  raised to 60 seconds with a warning logged once at client creation, instead of rejected with a
  `ConfigDirectorValidationError`. The default remains 300 seconds (5 minutes). In streaming mode
  the interval is ignored without a warning, and `ConnectionOptions` keeps the configured value.
- Default a percentage rollout to bucket 0 when there is no context identifier provided, rather than
  randomly assign on each evaluation.

## [1.4.1] - 2026-09-26

### Fixed

- The telemetry report now includes the application name and version supplied in `Metadata`, the
  same way config requests already did, so evaluations can be shown per app in the dashboard's
  activity graphs.

## [1.4.0] - 2026-09-25

### Changed

- A boolean, integer, or float config requested as a string now evaluates to the default value
  with the `type-mismatch` reason, instead of the value's text with `found-match`. Reading a JSON
  config as a string still returns its raw document.

## [1.3.0] - 2026-09-23

### Fixed

- The rules evaluator now ANDs multiple conditions in a conditional rule, rather than evaluating them as an OR.

## [1.2.0] - 2026-09-21

### Added

- Packages built on this SDK, starting with `configdirector-openfeature-server-provider`, now identify themselves by their own name and version in the `User-Agent` header and in telemetry. Only packages the SDK knows about can do so; the public API is unchanged.

### Fixed

- HTTP 429 response codes from the SDK server are no longer treated as a fatal error. These need to be handled as transient errors so the client continues to retry and reconnects once the rate limit is cleared.

## [1.1.0] - 2026-09-05

### Added

- A streaming connection now sends a heartbeat to ConfigDirector every 90 seconds, and both
  connection modes identify themselves with a session ID, so the dashboard can tell which SDK
  sessions are live. The interval is fixed by the protocol and not configurable. A failed
  heartbeat is logged at debug level and does not disturb the stream.

### Changed

- `ConnectionOptions.polling_interval` now defaults to 5 minutes rather than 60 seconds, and
  `create_client` raises `ConfigDirectorValidationError` for anything shorter than 60 seconds.
  The attribute is `None` when omitted, with the default applied by the client.

### Removed

- The `"one-time"` connection mode. `ConnectionMode` is now `"streaming"` or `"polling"`; an
  application that wants a single fetch at startup can use `"polling"` and accept the refresh.
- The `matches regex` and `does NOT match regex` targeting operators, which the ConfigDirector API
  never allowed in a saved rule.

## [1.0.0] - 2026-08-24

### Added

- `create_client(...)`, returning a `ConfigDirectorClient` that is safe to share across threads
  and usable as a context manager. Building one makes no network calls; `initialize()` connects
  and waits for the first config state, bounded either by `ConnectionOptions.timeout` or by a
  timeout passed to it.
- `get_value`, taking its type from the default. It returns the default rather than raising,
  whether the client is not ready, the key is unknown, or the value will not parse as the
  default's type.
- `Context`, carrying `id`, `name`, `traits` and `anonymous` for targeting rules to evaluate
  against, and `Metadata` of `app_name` and `app_version`, which rules can also reference.
- Three connection modes, selected through `ConnectionOptions`: `"streaming"` over server-sent
  events, `"polling"` on an interval, and `"one-time"`. Streaming reconnects on its own and gives
  up on an unrecoverable status. A socket read timeout abandons a dead connection.
- `watch`, `unwatch` and `unwatch_all`, calling back with the newly evaluated value whenever an
  update carries the key. `watch` returns a `Subscription` that stops watching when closed or used
  as a context manager.
- `on` and `off` for the `client_ready`, `configs_updated` and `config_evaluated` events, and
  `ClientHooks` to attach handlers before the client can emit anything. `config_evaluated`
  publishes every evaluation, including those that returned the caller's default, with an
  `EvaluationReason` saying which it was.
- `get_all_configs`, evaluating every config the SDK holds, or a named subset, for handing to a
  client SDK to hydrate with. It records no telemetry, since the receiving SDK reports its own
  evaluations.
- Telemetry that aggregates evaluations and reports them from a background thread, so reading a
  config never waits on the network. `TelemetryOptions` tunes the queue limit and flush interval,
  and the payload names the SDK and its version.
- Logging through the standard library logger named `configdirector`, a `log_level` shortcut for
  applications that do not otherwise configure logging, or a `ConfigDirectorLogger` of your own.
- Typed throughout, on Python 3.10 through 3.14, with `urllib3` as the only dependency.
