"""Two jobs must not mix their units, and one failed backend command must not end a side."""
import json
from dataclasses import replace

import pytest

import ferry.receiver as receiver_mod
import ferry.sender as sender_mod
from ferry.adapters.local import LocalAdapter
from ferry.core import AlreadyRunning, PreflightError, stage_lock
from ferry.job import JobError, job_from_dict
from ferry.protocol import Ledger
from ferry.receiver import receive
from ferry.sender import send

from .conftest import tree
from .test_hardening import FAST, _run_until


def other(job, tmp_path, **remote):
    """A second job over the same source and staging directory."""
    return replace(job, name="other", state_dir=tmp_path / "state-other",
                   remote=replace(job.remote, prefix="/ferry/other", **remote))


def fail_first(monkeypatch, method, times, match=""):
    """Make the first `times` matching calls of an adapter method fail."""
    real, calls = getattr(LocalAdapter, method), {"failed": 0}

    def flaky(self, remote, *a, **kw):
        if calls["failed"] < times and match in str(remote):
            calls["failed"] += 1
            raise RuntimeError(f"{method} of {remote} produced nothing")
        return real(self, remote, *a, **kw)

    monkeypatch.setattr(LocalAdapter, method, flaky)
    return calls


def test_stage_in_use_by_another_job_is_refused(make_job, tmp_path):
    job, _, _ = make_job()
    with stage_lock(job), pytest.raises(AlreadyRunning, match="in use by ferry job test"):
        send(other(job, tmp_path), **FAST)
    assert send(job, **FAST).pushed == 3  # released again


def test_units_left_by_another_job_are_not_pushed(make_job, tmp_path, monkeypatch):
    job, _, base = make_job()
    monkeypatch.setattr(sender_mod, "_push_unit", lambda *a: (a[5].set(), False)[1])
    send(job, **FAST)  # stops with units still staged
    assert (base / "stage" / "20200102" / "manifest.json").exists()
    monkeypatch.undo()
    monkeypatch.setenv("FERRY_HOST_CONFIG", str(tmp_path / "none.toml"))
    with pytest.raises(PreflightError, match="units of another job.*of job test"):
        send(other(job, tmp_path), **FAST)
    assert not (base / "relay" / "ferry" / "other").exists()
    assert send(job, **FAST).pushed == 3  # their own job still finishes them


def test_receiver_refuses_a_unit_of_another_job(make_job, tmp_path):
    job, _, base = make_job(days=("20200102",))
    send(job, **FAST)
    mine = replace(job, name="mine", state_dir=tmp_path / "state-mine")
    res = receive(mine, once=True, **FAST)
    assert res.verified == 0 and res.failed == ["20200102"]
    assert not (base / "dest").exists()
    assert (base / "relay" / "ferry" / "test" / "20200102" / "manifest.json").exists()
    named = replace(mine, receiver=replace(mine.receiver, from_job="test"))
    assert receive(named, once=True, **FAST).verified == 1


def test_from_job_is_read_from_the_job_file(tmp_path):
    data = {"name": "a", "units": {"root": str(tmp_path), "glob": "*"},
            "receiver": {"dest": str(tmp_path), "from_job": "b"},
            "remote": {"adapter": "local", "prefix": "/p", "options": {"root": str(tmp_path)}}}
    assert job_from_dict(data).receiver.from_job == "b"
    data["receiver"]["from_job"] = "not a name"
    with pytest.raises(JobError, match="from_job"):
        job_from_dict(data)


def test_receiver_outlives_a_failed_manifest_download(make_job, monkeypatch):
    job, _, base = make_job()
    send(job, **FAST)
    monkeypatch.setattr(receiver_mod, "RETRY_BASE", 0.0)
    calls = fail_first(monkeypatch, "get", 2, "20200103/manifest.json")
    res = receive(job, **FAST)
    assert calls["failed"] == 2
    assert res.verified == 3 and not res.failed


def test_receiver_waits_for_a_relay_that_cannot_be_listed(make_job, monkeypatch):
    job, _, _ = make_job()
    send(job, **FAST)
    monkeypatch.setattr(receiver_mod, "RETRY_BASE", 0.0)
    calls = fail_first(monkeypatch, "list", 3)
    assert receive(job, **FAST).verified == 3
    assert calls["failed"] == 3
    failed = [r for r in Ledger(job.state_dir / "receiver.jsonl").records()
              if r["event"] == "failed"]
    assert [r["stage"] for r in failed] == ["list"] * 3


def test_once_reports_a_relay_that_cannot_be_listed(make_job, monkeypatch):
    job, _, _ = make_job()
    send(job, **FAST)
    fail_first(monkeypatch, "list", 1)
    with pytest.raises(RuntimeError, match="produced nothing"):
        receive(job, once=True, **FAST)


def test_sender_outlives_failed_inventory_and_acks(make_job, monkeypatch):
    job, src, base = make_job(days=("20200102",), delete_source="after_receiver_ack")
    relay = base / "relay" / "ferry" / "test"
    relay.mkdir(parents=True)
    (relay / "_inventory.json").write_text(json.dumps({"created_at": "t", "keys": {}}))
    monkeypatch.setattr(sender_mod, "INITIAL_BACKOFF", 0.01)
    inventory = fail_first(monkeypatch, "get", 1, "_inventory.json")
    acks = fail_first(monkeypatch, "list", 2, "_acks")
    ledger = job.state_dir / "sender.jsonl"
    before = tree(src)
    res = _run_until(lambda stop: send(job, follow=True, stop=stop, **FAST),
                     lambda: ledger.exists() and '"event": "pushed"' in ledger.read_text())
    assert inventory["failed"] == 1 and acks["failed"] == 2
    assert res.pushed == 1 and tree(src) == before
