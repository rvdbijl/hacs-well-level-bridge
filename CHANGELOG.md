# Changelog

## v0.0.7

- Reconnect a TCP connection after no complete, parseable frame for the greater of 60 seconds or three configured publish intervals.
- Bound TCP connection and shutdown waits, discard oversized unframed input, and retry after ten seconds.
- Clear disconnected-stream reacquisition candidates and clear the last transport error on recovery.
- Include the previously deployed median and sustained-level reacquisition filter, without changing the integration settings or entity IDs.
- Add isolated TCP and filter regression tests.

## v0.0.5

- Reject outlier interval averages before they enter the moving-average filter window.
- Compare delta rejection against the last accepted interval average, not the already-smoothed value.

## v0.0.4

- Remove configurable token index parsing entirely.
- Parse only the numeric value immediately before the `Ft` unit.
- Add config-entry migration to remove legacy token-index options from existing entries.
- Average all parsed samples collected during each publish interval before updating the raw sensor and filter pipeline.

## v0.0.3

- Parse the numeric well-level value immediately before the `Ft` unit before falling back to token indexes.
- Keep token-index parsing as a compatibility fallback for alternate frame formats.

## v0.0.2

- Fix well frame parsing to match the previous Node-RED flow's literal-space token splitting.
- Prevent valid frames with repeated spaces from being rejected as `unparsable_frame`.

## v0.0.1

- Initial HACS-compatible release.
- Add a config-flow Home Assistant integration for a TCP serial-to-Ethernet well-level bridge.
- Add native raw and filtered distance sensors.
- Expose TCP, parser, moving-average, range, interval, sign inversion, and derivative rejection settings in the setup and options flows.
- Default to not connecting on start so the integration can be configured while Node-RED still owns the single-client TCP bridge.
