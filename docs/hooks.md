# Hooks

A hook is a command of yours that ferry runs when something has happened: start processing when
a batch is complete, load each new day, send a message when a unit was given up on. It replaces
the script that counts files in a loop and guesses when the transfer is over.

Hooks need ferry 0.5 on the host that runs them. Older versions ignore the tables without a word.

```toml
[[hooks]]
on = "complete"
side = "receiver"
run = ["/srv/bin/process.sh", "--all"]
detach = true

[[hooks]]
on = "unit"
side = "receiver"
run = "/srv/bin/load-day.sh \"$FERRY_KEY\" \"$FERRY_PATH\""
timeout = "10m"
```

| Setting | Meaning |
| --- | --- |
| `on` | `unit`, `complete` or `failed`; see below. |
| `side` | `sender` or `receiver`. Required, because the same job file is often used on both hosts. |
| `run` | A list is executed as it is. A string is given to `/bin/sh -c`. |
| `timeout` | End the command, and everything it started, after this time. Default: none. |
| `cwd` | Directory to run in. Default: that of ferry itself. |
| `detach` | Start the command and go on. Use it for work that takes long; see below. |

## Events

| `on` | Receiver | Sender |
| --- | --- | --- |
| `unit` | A unit was verified and is in its place. | A unit was uploaded. |
| `complete` | The sender has finished and all it sent is here. | Every unit was handed to the relay. |
| `failed` | A unit was given up on after repeated failures, or the run ended with an error. | A unit could not be packed, or the run ended with an error. |

- `complete` is about a **batch**: a sender without `--follow` that came to its end. A sender with
  `--follow` never finishes, so there is no `complete`; use `unit`.
- `complete` is not run when the sender left units behind that had not settled, or could not pack
  some. The next batch that is whole runs it.
- With `ferry receive --once` from cron, the pass that finds the batch complete runs the hook.
- A run that is refused before it starts (backend not reachable, proxied egress) runs no hook.

## What a hook is told

JSON on stdin, and the main fields in the environment.

| Field | Environment | Events |
| --- | --- | --- |
| `event`, `job`, `side` | `FERRY_EVENT`, `FERRY_JOB`, `FERRY_SIDE` | all |
| `job_file`, `state_dir`, `host` | `FERRY_JOB_FILE`, `FERRY_STATE_DIR` | all |
| `key` | `FERRY_KEY` | `unit`, `failed` |
| `path`: the file, or the directory a unit was extracted into | `FERRY_PATH` | `unit` |
| `paths`: what belongs to the unit, relative to `path` (its directory for a file) | | `unit` |
| `size`, `sha256`, `members`, `revision` | | `unit` |
| `units`, `bytes`: all that this side has handled so far; `finished_at` | | `complete` |
| `error` | `FERRY_ERROR` | `failed` |

Keys and paths come from the other host. Ferry never puts them into the command; quote the
variables when you use them in a shell. The environment is ferry's own, proxy variables included:
only backend commands run without them. Output goes to `<state_dir>/hooks-<side>.log`.

## At least once

What is due is written to the ledger before the hook starts, and again when it has succeeded.

- A hook that has succeeded is not run again for the same unit content or the same batch.
- One that failed (any exit status but 0) or was cut short, because ferry was stopped or the host
  went down, is repeated: while ferry runs, after one minute and then with growing delays, up to
  eight times; and at the start of the next run. **So a hook has to stand being run twice.**
- A unit that is sent again with new content is told again.
- Units that arrived before the hook was added are not told. A batch that is complete is, once.
  Changing `run` makes it another hook.
- `failed` hooks are told once per run and not repeated.
- Until every hook has succeeded, `ferry send` and `ferry receive` exit 1, and `ferry status`
  shows `hooks_owed`.

## Long work

Without `detach` ferry waits. A `unit` hook then holds up the next unit, and the job stays locked
until the last hook is done. That is right for short steps whose failure matters.

With `detach` the command gets a session of its own, and to ferry it has succeeded once it has
started. Its later exit status is not seen. Under systemd, stopping the ferry service ends
detached commands as well; hand long work to something that owns it:

```toml
[[hooks]]
on = "complete"
side = "receiver"
run = ["systemd-run", "--user", "--unit=process-batch", "/srv/bin/process.sh"]
# or: run = ["pueue", "add", "--group", "processing", "--", "/srv/bin/process.sh"]
```

## Try it

```bash
ferry hooks job.toml                          # what is configured
ferry hooks job.toml --test complete          # run the receiver's now; stdin has "test": true
ferry hooks job.toml --side sender --test unit
```

`--test` does not touch the ledger. The command does run, so let it look at `test` if a try must
not start the real work.
