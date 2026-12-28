# Files of another job arrive, and every checksum matches

**Symptom:** the sender repeats `push K failed: .../part-0000: remote size A != local B`, or
`pack K failed: No such file or directory: .../K.tmp/manifest.json`. The receiver verifies
the same unit again and again with two alternating sizes, and files of one job are replaced
by files of another. Nothing is reported for the replaced files.

**Cause:** two jobs had the same `sender.stage_dir` and equal unit keys (one per day). Units
are staged as `<stage_dir>/<key>`, so each sender also pushed what the other had packed,
under its own prefix. A checksum proves that a file arrived as it was packed, not whose it is.

**Fix:** stop both sides of both jobs, compare the sha256 of source and destination for
**both** jobs, and send again what differs, each job with its own `stage_dir` and `prefix`.

**Prevention:** since the version after 0.2.0 a `stage_dir` is locked by its job, units left by another job
are refused, and the receiver checks the job name in the manifest.
