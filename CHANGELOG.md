# Changelog

All notable changes to ferry. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versions follow [Semantic Versioning](https://semver.org/) (0.x: config, ledger and manifest
formats may still change between minor versions).

## Unreleased

## [0.6.0] - 2026-12-30

### Added
- `min_key` in `[units]` leaves out units whose key sorts before it, such as the days before a
  date in a folder that holds one directory per day.

## [0.5.0] - 2026-12-30

### Added
- Hooks: `[[hooks]]` tables in a job run a command when a unit has arrived or was uploaded
  (`unit`), when a whole batch is there (`complete`), or when a unit was given up on or a run
  ended with an error (`failed`). `unit` and `complete` hooks run at least once: what is due is
  written to the ledger first, and a hook that failed or was cut short is repeated.
- `ferry hooks job.toml`: list a job's hooks; `--test EVENT` runs them with made-up data.
- `ferry status` counts the hooks that have not succeeded yet.

### Changed
- A sender that starts again removes the finished mark of its last run. Before, a receiver that
  looked at the relay between two units of a second batch could end too early.
- `ferry send` and `ferry receive` also exit 1 when a hook did not succeed.

## [0.4.0] - 2026-12-29

### Added
- `ferry send --wait-settled`: without `--follow`, do not finish while units are held back by
  `settle`.

### Changed
- `ferry send` warns about the units it leaves behind because they had not settled, names
  them in its summary, and tells the receiver, which warns as well. Before, both sides
  ended as if everything had been sent.

## [0.3.0] - 2026-12-28

### Added
- `[receiver] from_job`: the name of the sending job, for a receiver whose job has another
  name.

### Changed
- **The receiver only accepts units of its own job name** (or of `from_job`). A unit of
  another job is a recorded failure and stays on the relay. Jobs named alike on both
  hosts are unaffected.
- One sender per `stage_dir`: a second job fails at once, and a job refuses to start on a
  `stage_dir` that still holds units of another job. Before, two jobs with equal unit keys
  packed over each other and delivered each other's files with matching checksums.

### Fixed
- `ferry receive` no longer ends when a manifest cannot be downloaded or the relay cannot
  be listed; both are retried with the usual delays. `--once` still reports them.
- `ferry send` no longer ends when the acks, or with `--follow` the receiver inventory,
  cannot be read.

## [0.2.0] - 2026-11-04

### Added
- `[remote] stall_timeout` kills a backend transfer that prints nothing for that long and
  retries the part; rclone gets `--stats` and rsync `--info=progress2` when it is set.
- Ledger event `paused` (sender and receiver): a transfer stopped by a closing window.
- Ledger event `failed` with `stage = "delete_source"`: a source delete that was refused.
- GitHub Actions workflow running ruff and pytest on pull requests and `main`.

### Changed
- Fingerprints use `lstat`: a symlink contributes its own path and size, never its
  target's. **Units that contain symlinks get a new fingerprint**; with
  `resend_changed = true` and `delete_source = "never"` the sender re-sends them once
  after upgrading. Units without symlinks are unaffected. Upgrade both sides together
  when `ferry inventory` is used.
- The receiver retries a failing unit with exponential backoff (1 min to 1 h) and gives
  up after 8 attempts until restart, instead of re-hashing it on every poll.
- A closing transfer window no longer records a failure or triggers the retry backoff.
- `ferry send` / `ferry receive` print a text summary; `--json` selects JSON.
- Python 3.11.4 or newer is required (tarfile extraction filters).

### Fixed
- A dangling symlink in the source crashed the sender (and crash-looped under systemd).
- A symlink to a directory inside a unit made the receiver fail verification forever
  (member count mismatch); extraction now keeps link targets verbatim.
- The receiver trusted `key`, `filename` and member paths from the relay; they are now
  validated and cannot escape the destination.
- An acknowledgement is honoured only when it names the sha256 that was pushed, so a
  stale ack can no longer delete a source.
- A source delete refused by the path guard re-pushed the unit and duplicated ledger
  records; it is now recorded once and skipped.
- The ledger was re-parsed from disk on every query (quadratic over a long job); it is
  now indexed in memory.

## [0.1.0] - 2026-10-31

Initial release: resumable unit transfer through Baidu Pan, rclone remotes, GitHub draft
releases, rsync or a shared directory; sha256 verification of every part and payload;
source deletion policies; direct-egress guard; per-side bandwidth caps; host-wide
budget, transfer windows and daily quotas; configuration wizard; systemd/cron service
generation; documentation site.

[0.6.0]: https://github.com/daviddwlee84/ferry/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/daviddwlee84/ferry/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/daviddwlee84/ferry/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/daviddwlee84/ferry/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/daviddwlee84/ferry/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/daviddwlee84/ferry/releases/tag/v0.1.0
