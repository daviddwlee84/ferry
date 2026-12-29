"""Hooks: commands of the user's that ferry runs when something has happened.

Three events. ``unit``: one unit was verified and placed (receiver) or uploaded (sender).
``complete``: the sender has finished and everything it sent has arrived (receiver), or
everything was handed to the relay (sender). ``failed``: a unit was given up on, or the
side ended with an error after it had started.

What happened is written to the ledger *before* the hook starts and again when it has
succeeded, so a hook that failed, or whose ferry was killed, is run again later: **at least
once** for ``unit`` and ``complete``. ``failed`` is told once and not repeated.

Names and paths come from the other host. They are handed over as JSON on stdin and in the
environment, never put into the command.
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .proc import HookStopped, run_hook

EVENTS = ("unit", "complete", "failed")
SIDES = ("sender", "receiver")
#: A failing hook is repeated while ferry runs, with growing delays, and then left for the next run.
RETRY_BASE = 60
RETRY_MAX = 3600
MAX_ATTEMPTS = 8


@dataclass(frozen=True)
class Hook:
    on: str
    side: str
    run: tuple[str, ...] | str  # a list is executed as it is, a string by /bin/sh -c
    timeout: float | None = None
    cwd: Path | None = None
    detach: bool = False  # start it and go on; whether it succeeds is its own business

    @property
    def argv(self) -> list[str]:
        return ["/bin/sh", "-c", self.run] if isinstance(self.run, str) else list(self.run)

    @property
    def shown(self) -> str:
        return self.run if isinstance(self.run, str) else " ".join(self.run)

    @property
    def ident(self) -> str:
        """The same hook in a later run. Another command is another hook, which has not run yet."""
        return hashlib.sha256(json.dumps([self.on, self.side, self.argv]).encode()).hexdigest()[:12]


def describe(job, side: str, event: str, data: dict) -> dict:
    return {"event": event, "job": job.name, "side": side, "host": socket.gethostname(),
            "job_file": str(job.path.resolve()) if job.path else None,
            "state_dir": str(job.state_dir), **data}


def _env(payload: dict) -> dict[str, str]:
    """ferry's own environment, proxies included: this is the user's command, not a backend's."""
    env = dict(os.environ)
    for k in ("event", "job", "side", "job_file", "state_dir", "key", "path", "error"):
        if payload.get(k) is not None:
            env[f"FERRY_{k.upper()}"] = str(payload[k]).replace("\0", "")
    return env


class Hooks:
    """The hooks of one side of a job, and what is still owed to them."""

    def __init__(self, job, side: str, led, log, stop: threading.Event | None = None):
        self.job, self.side, self.led, self.log = job, side, led, log
        self.stop = stop or threading.Event()
        self.hooks = [h for h in job.hooks if h.side == side]
        # (hook, subject): read once, a job may have tens of thousands of units
        self._due: dict[tuple[str, str], dict] = {}
        self._done: set[tuple[str, str]] = set()
        for r in led.records() if self.hooks else ():
            if r["event"] == "hook_due":
                self._due[r["hook"], r["subject"]] = r
            elif r["event"] == "hook_done":
                self._due.pop((r["hook"], r["subject"]), None)
                self._done.add((r["hook"], r["subject"]))
        self._attempts: dict[tuple[str, str], int] = {}
        self._retry_at: dict[tuple[str, str], float] = {}
        self._told: set[tuple[str, str]] = set()

    def wants(self, event: str) -> bool:
        return any(h.on == event for h in self.hooks)

    def owe(self, event: str, subject: str, **data) -> None:
        """Write down that these hooks have to run for `subject`: once, however often it is said."""
        for h in (h for h in self.hooks if h.on == event):
            which = (h.ident, subject)
            if which not in self._due and which not in self._done:
                self.led.append("hook_due", hook=h.ident, on=event, subject=subject, data=data)
                self._due[which] = {"on": event, "data": data}

    def run_owed(self) -> None:
        """Run what is due, and repeat what failed or was cut short, in this run or before."""
        by_ident = {h.ident: h for h in self.hooks if h.on != "failed"}
        for which, record in list(self._due.items()):
            if self.stop.is_set():
                return
            if (which[0] in by_ident and self._attempts.get(which, 0) < MAX_ATTEMPTS
                    and time.monotonic() >= self._retry_at.get(which, 0)):
                self._run(by_ident[which[0]], which[1], record["data"])

    def emit(self, event: str, subject: str, **data) -> None:
        self.owe(event, subject, **data)
        self.run_owed()

    def failed(self, subject: str, **data) -> None:
        """Told once in this run, and not repeated if the hook itself fails."""
        for h in (h for h in self.hooks if h.on == "failed"):
            if (h.ident, subject) not in self._told:
                self._told.add((h.ident, subject))
                self._run(h, subject, data)

    def owed(self) -> list[str]:
        """The hooks that have not succeeded yet, for the summary and the exit status."""
        current = {h.ident for h in self.hooks}
        return [f"{r['on']} {subject}" for (ident, subject), r in self._due.items()
                if ident in current]

    def _run(self, h: Hook, subject: str, data: dict) -> None:
        which = (h.ident, subject)
        self.log.info("hook %s (%s): %s", h.on, subject, h.shown)
        started = time.monotonic()
        try:
            payload = describe(self.job, self.side, h.on, data)
            run_hook(h.argv, payload=json.dumps(payload), env=_env(payload), cwd=h.cwd,
                     timeout=h.timeout, detach=h.detach, stop=self.stop,
                     log=self.job.state_dir / f"hooks-{self.side}.log")
        except HookStopped as e:
            self.log.warning("hook %s (%s) was cut short: %s; it is run again next time",
                             h.on, subject, e)
            return
        except Exception as e:
            n = self._attempts[which] = self._attempts.get(which, 0) + 1
            delay = min(RETRY_BASE * 2 ** (n - 1), RETRY_MAX)
            self._retry_at[which] = time.monotonic() + delay
            self.log.error("hook %s (%s) failed: %s", h.on, subject, e)
            self.led.append("hook_failed", hook=h.ident, on=h.on, subject=subject,
                            error=str(e)[:500], attempt=n)
            return
        if h.on != "failed":
            self.led.append("hook_done", hook=h.ident, on=h.on, subject=subject,
                            detached=h.detach, secs=round(time.monotonic() - started, 1))
            self._due.pop(which, None)
            self._done.add(which)
