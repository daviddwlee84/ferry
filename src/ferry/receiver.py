"""Receiver: pull READY units from the relay, verify, place, acknowledge, clean the relay.

A unit is READY when its ``manifest.json`` exists remotely. Each part is checked against
the manifest's size and sha256 before reassembly; the reassembled payload is checked
against the whole-stream sha256 and, for tars, the member count. Only then is the
relay copy deleted. Already-verified parts are kept across restarts.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tarfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .core import adapter_for, instance_lock, ledger, logger, preflight, require
from .hooks import Hooks
from .job import Job, dest_dir
from .proc import WindowClosed
from .protocol import Manifest, ack_path, is_safe_key, sender_done_path, unit_dir, utcnow

READ_BUF = 8 << 20
#: A unit that keeps failing is retried with growing delays and then left alone (it is
#: still listed in the result and ledger); without this a broken unit would be re-hashed
#: and re-scanned on every poll forever.
RETRY_BASE = 60
RETRY_MAX = 3600
MAX_ATTEMPTS = 8


@dataclass
class ReceiveResult:
    verified: int
    verified_bytes: int
    failed: list[str]
    hooks_owed: list[str] = field(default_factory=list)  # hooks that have not succeeded yet


class VerifyError(RuntimeError):
    pass


def receive(job: Job, *, once: bool = False, follow: bool = False, allow_proxy: bool = False,
            poll: float = 60, stop: threading.Event | None = None) -> ReceiveResult:
    if job.receiver is None:
        raise ValueError("job has no [receiver] section")
    stop = stop or threading.Event()
    log = logger(job, "receiver")
    adapter = adapter_for(job, "receiver")
    scratch = job.state_dir / "scratch"
    failed: list[str] = []
    with instance_lock(job, "receiver"):
        require(preflight(job, adapter, allow_proxy=allow_proxy), log)
        led = ledger(job, "receiver")
        led.append("start", once=once, follow=follow, allow_proxy=allow_proxy)
        hooks = Hooks(job, "receiver", led, log, stop)
        hooks.run_owed()
        attempts: dict[str, int] = {}
        retry_at: dict[str, float] = {}
        outages = 0
        seen_batch = ""
        try:
            while not stop.is_set():
                try:
                    entries = adapter.list(job.remote.prefix)
                except Exception as e:
                    # The relay is away, not the unit broken: wait for it instead of ending.
                    if once:
                        raise
                    delay = min(RETRY_BASE * 2 ** min(outages, 10), RETRY_MAX)
                    outages += 1
                    log.error("listing the relay failed: %s; retry in %.0fs", e, delay)
                    led.append("failed", stage="list", error=str(e)[:500])
                    stop.wait(delay)
                    continue
                outages = 0
                keys = sorted(e.rstrip("/") for e in entries
                              if e.endswith("/") and not e.startswith("_"))
                verified = led.keys("verified")
                progressed = False
                for key in keys:
                    if stop.is_set():
                        break
                    if not is_safe_key(key):
                        log.warning("ignoring relay entry with unsafe name %r", key)
                        continue
                    if (attempts.get(key, 0) >= MAX_ATTEMPTS
                            or time.monotonic() < retry_at.get(key, 0)):
                        continue
                    try:
                        text = adapter.get_text(f"{unit_dir(job.remote.prefix, key)}/manifest.json",
                                                scratch)
                        if text is None:
                            continue  # still uploading
                        manifest = Manifest.from_json(text)
                        _check_sender(job, manifest)
                        if verified.get(key, {}).get("sha256") == manifest.sha256:
                            # verified earlier; only the relay cleanup did not finish
                            subject, data = _as_hook_data(job, manifest)
                            hooks.owe("unit", subject, **data)
                            adapter.delete(unit_dir(job.remote.prefix, key))
                            continue
                        if not _has_room(job, manifest, log):
                            break
                        _receive_unit(job, adapter, manifest, led, log, hooks)
                        progressed = True
                        attempts.pop(key, None)
                        retry_at.pop(key, None)
                    except WindowClosed as e:
                        log.info("receive %s paused: %s", key, e)
                        led.append("paused", key, reason=str(e)[:200])
                    except Exception as e:
                        attempts[key] = attempts.get(key, 0) + 1
                        delay = min(RETRY_BASE * 2 ** (attempts[key] - 1), RETRY_MAX)
                        retry_at[key] = time.monotonic() + delay
                        given_up = attempts[key] >= MAX_ATTEMPTS
                        log.error("receive %s failed (attempt %d): %s; %s", key, attempts[key], e,
                                  "giving up until restart" if given_up
                                  else f"retry in {delay:.0f}s")
                        led.append("failed", key, error=str(e)[:500], attempt=attempts[key])
                        if key not in failed:
                            failed.append(key)
                        if given_up:
                            hooks.failed(key, key=key, error=str(e)[:500])
                hooks.run_owed()
                if once:
                    if hooks.wants("complete"):
                        _tell_complete(_all_received(job, adapter, log), led, hooks, log)
                    break
                if not progressed and (not follow or hooks.wants("complete")):
                    batch = _all_received(job, adapter, log)
                    if batch is not None and batch.get("finished_at") != seen_batch:
                        seen_batch = batch.get("finished_at")
                        _tell_complete(batch, led, hooks, log)
                    if batch is not None and not follow:
                        log.info("sender finished and relay is empty; receiver done")
                        break
                if not progressed:
                    stop.wait(poll)
        except Exception as e:
            hooks.failed("run", error=str(e)[:500])
            raise
        done = led.keys("verified")
        led.append("stop")
        return ReceiveResult(verified=len(done), failed=[k for k in failed if k not in done],
                             hooks_owed=hooks.owed(),
                             verified_bytes=sum(r["size"] for r in done.values()))


def _all_received(job: Job, adapter, log) -> dict | None:
    """What the sender wrote when it finished, if nothing is left on the relay; else None."""
    try:
        marker = sender_done_path(job.remote.prefix)
        if adapter.stat(marker) is None or any(e.endswith("/") and not e.startswith("_")
                                               for e in adapter.list(job.remote.prefix)):
            return None
        batch = json.loads(adapter.get_text(marker, job.state_dir / "scratch"))
        return batch if isinstance(batch, dict) else {}
    except Exception as e:
        log.error("asking the relay whether the sender is done failed: %s", e)
        return None


def _tell_complete(batch: dict | None, led, hooks: Hooks, log) -> None:
    """Run the `complete` hooks, once for each time the sender finished."""
    if batch is None:
        return
    if left := batch.get("settling"):
        log.warning("the sender left %d units behind that had not settled yet: %s%s", len(left),
                    ", ".join(left), "; `complete` hooks are not run"
                    if hooks.wants("complete") else "")
        return
    done = led.keys("verified")
    hooks.emit("complete", str(batch.get("finished_at")), finished_at=batch.get("finished_at"),
               units=len(done), bytes=sum(r["size"] for r in done.values()))


def _check_sender(job: Job, m: Manifest) -> None:
    """Refuse another job's unit: its checksums match, but they say nothing about whose it is."""
    assert job.receiver is not None
    expected = job.receiver.from_job or job.name
    if m.job != expected:
        raise VerifyError(f"{m.key}: sent by job {m.job!r}, expected {expected!r}; do two jobs "
                          "share a stage_dir or a prefix? (receiver.from_job accepts another name)")


def _has_room(job: Job, m: Manifest, log) -> bool:
    assert job.receiver is not None
    dest = dest_dir(job.receiver, m.key)
    probe = dest
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    free = shutil.disk_usage(probe).free
    need = job.receiver.min_free + 2 * m.size
    if free < need:
        log.warning("destination free %d bytes < %d needed for %s; waiting", free, need, m.key)
        return False
    return True


def _extract_filter(member: tarfile.TarInfo, dest: str) -> tarfile.TarInfo | None:
    """``tar_filter`` (no absolute paths, nothing outside ``dest``) plus no device files.

    Unlike ``data_filter`` it keeps symlink targets verbatim: units mirror the source,
    where links may legitimately point anywhere (even to missing targets).
    """
    if member.isdev():
        raise tarfile.SpecialFileError(member)
    return tarfile.tar_filter(member, dest)


def _extract_replacing(archive: Path, dest: Path, m: Manifest) -> None:
    """Extract so that each unit path mirrors the sender exactly (stale files removed).

    Paths are swapped one by one: extract into a scratch dir on the same filesystem, move
    the current copy aside, move the new one in, then drop the old copy.
    """
    scratch = dest / f".ferry-extract-{m.key}"
    old = dest / f".ferry-old-{m.key}"
    shutil.rmtree(scratch, ignore_errors=True)
    shutil.rmtree(old, ignore_errors=True)
    scratch.mkdir(parents=True)
    with tarfile.open(archive, "r:") as tar:
        tar.extractall(scratch, filter=_extract_filter)
    paths = m.paths or tuple(p.name for p in scratch.iterdir())
    for rel in paths:
        new, target = scratch / rel, dest / rel
        if not new.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() or target.is_symlink():
            (old / rel).parent.mkdir(parents=True, exist_ok=True)
            os.replace(target, old / rel)
        os.replace(new, target)
    shutil.rmtree(scratch, ignore_errors=True)
    shutil.rmtree(old, ignore_errors=True)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(READ_BUF):
            h.update(chunk)
    return h.hexdigest()


def _receive_unit(job: Job, adapter, m: Manifest, led, log, hooks: Hooks) -> None:
    assert job.receiver is not None
    dest = dest_dir(job.receiver, m.key)
    dest.mkdir(parents=True, exist_ok=True)
    final = dest / m.filename
    remote = unit_dir(job.remote.prefix, m.key)
    started = time.monotonic()
    if not (final.is_file() and final.stat().st_size == m.size and _sha256(final) == m.sha256):
        partial = dest / f".ferry-{m.key}.partial"
        partial.mkdir(exist_ok=True)
        for part in m.parts:
            local = partial / part.name
            if local.is_file() and local.stat().st_size == part.size and \
                    _sha256(local) == part.sha256:
                continue
            adapter.get(f"{remote}/{part.name}", local)
            if local.stat().st_size != part.size or _sha256(local) != part.sha256:
                local.unlink(missing_ok=True)
                raise VerifyError(f"{m.key}/{part.name}: size or sha256 mismatch")
        tmp = dest / f".{m.filename}.ferry-tmp"
        if len(m.parts) == 1:
            os.replace(partial / m.parts[0].name, tmp)
        else:
            h = hashlib.sha256()
            with tmp.open("wb") as out:
                for part in m.parts:
                    with (partial / part.name).open("rb") as f:
                        while chunk := f.read(READ_BUF):
                            out.write(chunk)
                            h.update(chunk)
            if h.hexdigest() != m.sha256:
                tmp.unlink()
                raise VerifyError(f"{m.key}: reassembled sha256 mismatch")
        if len(m.parts) == 1 and m.parts[0].sha256 != m.sha256:
            tmp.unlink()
            raise VerifyError(f"{m.key}: whole-payload sha256 mismatch")
        os.replace(tmp, final)
        shutil.rmtree(partial, ignore_errors=True)
    transfer_secs = round(time.monotonic() - started, 1)
    if m.format == "tar":
        with tarfile.open(final, "r:") as tar:
            members = sum(1 for t in tar if not t.isdir())
        if members != m.members:
            raise VerifyError(f"{m.key}: tar has {members} files, manifest says {m.members}")
        if job.receiver.extract:
            _extract_replacing(final, dest, m)
            final.unlink()
    led.append("verified", m.key, size=m.size, sha256=m.sha256, members=m.members,
               secs=transfer_secs, path=str(final), revision=m.revision,
               fingerprint=m.fingerprint)
    subject, data = _as_hook_data(job, m)
    # Before the relay copy goes: it is the last sign that this unit was still to be told.
    hooks.owe("unit", subject, **data)
    log.info("verified %s %d bytes in %.0fs (%.1f MB/s)", m.key, m.size, transfer_secs,
             m.size / 1e6 / max(transfer_secs, 1e-3))
    if m.ack_required:
        adapter.put_text(json.dumps({"key": m.key, "sha256": m.sha256, "at": utcnow()}),
                         ack_path(job.remote.prefix, m.key), job.state_dir / "scratch")
    adapter.delete(remote)
    led.append("remote_deleted", m.key)
    hooks.run_owed()


def _as_hook_data(job: Job, m: Manifest):
    """What a `unit` hook is told: which content of which unit, and where it is now."""
    assert job.receiver is not None
    dest, extracted = dest_dir(job.receiver, m.key), m.format == "tar" and job.receiver.extract
    return f"{m.key}@{m.sha256[:16]}", {
        "key": m.key, "revision": m.revision, "size": m.size, "sha256": m.sha256,
        "members": m.members, "path": str(dest if extracted else dest / m.filename),
        "paths": list(m.paths) if extracted else [m.filename]}
