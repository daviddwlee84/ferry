"""Hooks run once for what happened, again if they failed, and never before a batch is whole."""
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import replace

import pytest

import ferry.hooks as hooks_mod
import ferry.receiver as receiver_mod
from ferry.cli import main
from ferry.job import JobError, parse_hooks
from ferry.protocol import sender_done_path
from ferry.receiver import receive
from ferry.sender import send

from .test_hardening import FAST, _run_until

KEEP = [sys.executable, "-c",
        "import json,os,sys; d=json.load(sys.stdin); d['env']=os.environ.get('FERRY_KEY');"
        "open(sys.argv[1],'a').write(json.dumps(d)+'\\n')"]


@pytest.fixture
def told(tmp_path):
    """A hook command that keeps what it was told, and a reader for it."""
    out = tmp_path / "told.jsonl"

    def read():
        return [json.loads(x) for x in out.read_text().splitlines()] if out.exists() else []

    read.run = [*KEEP, str(out)]
    return read


def with_hooks(job, *tables):
    return replace(job, hooks=parse_hooks(list(tables)))


def hook(on, run, side="receiver", **more):
    return {"on": on, "side": side, "run": run, **more}


def test_receiver_tells_each_unit_and_then_the_whole(make_job, told):
    job, _, _ = make_job()
    job = with_hooks(job, hook("unit", told.run), hook("complete", told.run))
    send(job, **FAST)
    assert told() == []  # the receiver's hooks are not the sender's
    res = receive(job, **FAST)
    got = told()
    assert [d["event"] for d in got] == ["unit"] * 3 + ["complete"] and not res.hooks_owed
    assert [d["env"] for d in got[:3]] == ["20200102", "20200103", "20200106"]
    assert os.path.exists(got[0]["path"]) and got[0]["paths"] == ["20200102.tar"]
    assert got[3]["units"] == 3 and got[3]["bytes"] == res.verified_bytes
    assert got[3]["job"] == "test"


def test_extracted_units_say_where_their_files_are(make_job, told, tmp_path):
    job, _, _ = make_job(receiver={"dest": str(tmp_path / "out"), "extract": True})
    job = with_hooks(job, hook("unit", told.run))
    send(job, **FAST)
    receive(job, **FAST)
    d = told()[0]
    assert d["paths"] and all(os.path.exists(os.path.join(d["path"], p)) for p in d["paths"])


def test_nothing_is_told_twice(make_job, told):
    job, _, _ = make_job()
    job = with_hooks(job, hook("unit", told.run), hook("complete", told.run))
    send(job, **FAST)
    receive(job, **FAST)
    receive(job, **FAST)
    assert len(told()) == 4


def test_a_second_batch_is_told_again(make_job, told):
    job, _, _ = make_job()
    job = with_hooks(job, hook("complete", told.run))
    send(job, **FAST)
    receive(job, **FAST)
    make_job(days=("20200102", "20200103", "20200106", "20200107"))
    time.sleep(1.1)  # finished_at has whole seconds
    send(job, **FAST)
    receive(job, **FAST)
    assert [d["units"] for d in told()] == [3, 4]


def test_a_sender_that_starts_again_takes_back_that_it_had_finished(make_job, monkeypatch):
    job, _, base = make_job()
    send(job, **FAST)
    marker = base / "relay" / sender_done_path("/ferry/test").lstrip("/")
    assert marker.exists()
    make_job(days=("20200102", "20200103", "20200106", "20200107"))
    seen = []
    import ferry.sender as sender_mod
    real = sender_mod._push_unit
    monkeypatch.setattr(sender_mod, "_push_unit",
                        lambda *a: (seen.append(marker.exists()), real(*a))[1])
    send(job, **FAST)
    assert seen == [False] and marker.exists()


def test_not_complete_while_units_were_left_behind(make_job, told):
    job, src, _ = make_job()
    job = with_hooks(job, hook("complete", told.run), hook("complete", told.run, side="sender"))
    job = replace(job, units=replace(job.units, settle_seconds=3600))
    for p in src.rglob("*"):
        if "20200106" not in str(p):
            os.utime(p, (1, 1))
    assert send(job, **FAST).settling == ["20200106"]
    receive(job, **FAST)
    assert told() == []


def test_a_failing_hook_fails_the_run_and_is_repeated_by_the_next(make_job, tmp_path):
    job, _, _ = make_job(days=("20200102",))
    flag, count = tmp_path / "flag", tmp_path / "count"
    job = with_hooks(job, hook("complete", f"echo x >> {count}; test -e {flag}"))
    send(job, **FAST)
    res = receive(job, **FAST)
    assert res.verified == 1 and not res.failed and len(res.hooks_owed) == 1
    assert res.hooks_owed[0].startswith("complete ")
    flag.touch()
    assert receive(job, **FAST).hooks_owed == []
    receive(job, **FAST)
    assert count.read_text() == "x\nx\n"


def test_a_failing_hook_is_repeated_while_following(make_job, tmp_path, monkeypatch):
    monkeypatch.setattr(hooks_mod, "RETRY_BASE", 0.01)
    job, _, _ = make_job(days=("20200102",))
    count = tmp_path / "count"
    job = with_hooks(job, hook("unit", f"echo x >> {count}; test $(wc -l < {count}) -ge 3"))
    send(job, **FAST)
    res = _run_until(lambda stop: receive(job, follow=True, stop=stop, **FAST),
                     lambda: count.exists() and count.read_text().count("x") >= 3, settle=0.3)
    assert res.hooks_owed == [] and count.read_text().count("x") == 3


def test_a_unit_whose_receiver_died_before_the_hook_is_still_told(make_job, told, monkeypatch):
    job, _, _ = make_job(days=("20200102",))
    job = with_hooks(job, hook("unit", told.run))
    send(job, **FAST)

    class Died(BaseException):
        pass

    def die(self):
        raise Died

    monkeypatch.setattr(hooks_mod.Hooks, "run_owed", lambda self: self.led.records()
                        and self._due and die(self))
    with pytest.raises(Died):
        receive(job, **FAST)
    monkeypatch.undo()
    assert told() == []
    receive(job, **FAST)
    assert [d["key"] for d in told()] == ["20200102"]


def test_units_from_before_the_hook_are_not_told(make_job, told):
    job, _, _ = make_job()
    send(job, **FAST)
    receive(job, **FAST)
    job = with_hooks(job, hook("unit", told.run), hook("complete", told.run))
    receive(job, **FAST)
    assert [d["event"] for d in told()] == ["complete"]


def test_a_single_pass_tells_when_it_completed_the_batch(make_job, told):
    job, _, _ = make_job()
    job = with_hooks(job, hook("complete", told.run))
    receive(job, once=True, **FAST)
    assert told() == []
    send(job, **FAST)
    receive(job, once=True, **FAST)
    receive(job, once=True, **FAST)
    assert len(told()) == 1


def test_a_following_receiver_tells_of_each_finished_sender(make_job, told):
    job, _, _ = make_job()
    job = with_hooks(job, hook("complete", told.run))
    send(job, **FAST)
    _run_until(lambda stop: receive(job, follow=True, stop=stop, **FAST), told, settle=0.5)
    assert len(told()) == 1


def test_a_unit_that_is_given_up_on(make_job, told, monkeypatch):
    monkeypatch.setattr(receiver_mod, "RETRY_BASE", 0)
    monkeypatch.setattr(receiver_mod, "MAX_ATTEMPTS", 2)
    job, _, base = make_job(days=("20200102",))
    job = with_hooks(job, hook("failed", told.run), hook("complete", told.run))
    send(job, **FAST)
    part = base / "relay" / "ferry" / "test" / "20200102" / "part-0001"
    part.write_bytes(b"\0" * part.stat().st_size)
    _run_until(lambda stop: receive(job, stop=stop, **FAST), lambda: told(), settle=0.3)
    assert [(d["event"], d["key"]) for d in told()] == [("failed", "20200102")]
    assert "mismatch" in told()[0]["error"]


def test_a_run_that_ends_with_an_error(make_job, told, monkeypatch):
    from ferry.adapters.local import LocalAdapter
    job, _, _ = make_job()
    job = with_hooks(job, hook("failed", told.run))

    def broken(self, remote):
        raise RuntimeError("relay is away")

    monkeypatch.setattr(LocalAdapter, "list", broken)
    with pytest.raises(RuntimeError, match="away"):
        receive(job, once=True, **FAST)
    assert told()[0]["error"] == "relay is away"


def test_sender_hooks(make_job, told):
    job, _, _ = make_job()
    job = with_hooks(job, hook("unit", told.run, side="sender"),
                     hook("complete", told.run, side="sender"))
    send(job, **FAST)
    got = told()
    assert [d["event"] for d in got] == ["unit"] * 3 + ["complete"]
    assert got[0]["side"] == "sender" and got[0]["key"] == "20200102"


def test_timeout_ends_the_whole_group(make_job, tmp_path):
    job, _, _ = make_job(days=("20200102",))
    pid = tmp_path / "pid"
    job = with_hooks(job, hook("complete", f"sleep 60 & echo $! > {pid}; wait", timeout="1s"))
    send(job, **FAST)
    started = time.monotonic()
    assert receive(job, **FAST).hooks_owed and time.monotonic() - started < 15
    time.sleep(0.2)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)


def test_a_stopping_ferry_cuts_the_hook_short_and_owes_it(make_job, tmp_path, told):
    job, _, _ = make_job(days=("20200102",))
    begun = tmp_path / "begun"
    slow = with_hooks(job, hook("complete", f"touch {begun}; sleep 60"))
    send(job, **FAST)
    res = _run_until(lambda stop: receive(slow, stop=stop, **FAST), begun.exists)
    assert len(res.hooks_owed) == 1
    events = [json.loads(x)["event"] for x in (job.state_dir / "receiver.jsonl").open()]
    assert "hook_due" in events and "hook_done" not in events and "hook_failed" not in events


def test_detached_hooks_outlive_ferry(make_job, tmp_path):
    job, _, _ = make_job(days=("20200102",))
    late = tmp_path / "late"
    job = with_hooks(job, hook("complete", f"sleep 1; echo done > {late}", detach=True))
    send(job, **FAST)
    started = time.monotonic()
    assert receive(job, **FAST).hooks_owed == [] and not late.exists()
    assert time.monotonic() - started < 1
    time.sleep(1.4)
    assert late.read_text() == "done\n"


def test_a_command_that_does_not_exist(make_job):
    job, _, _ = make_job(days=("20200102",))
    job = with_hooks(job, hook("complete", ["/no/such/program"]))
    send(job, **FAST)
    assert receive(job, **FAST).hooks_owed


def test_hooks_keep_the_proxy_and_the_output(make_job, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:1")
    job, _, _ = make_job(days=("20200102",))
    job = with_hooks(job, hook("complete", 'echo "via $HTTPS_PROXY for $FERRY_JOB"'))
    send(job, **FAST)
    receive(job, **FAST)
    log = (job.state_dir / "hooks-receiver.log").read_text()
    assert "via http://proxy.example:1 for test" in log


@pytest.mark.parametrize("table, why", [
    ({"on": "done", "side": "receiver", "run": "x"}, "on must be"),
    ({"on": "unit", "run": "x"}, "side must be"),
    ({"on": "unit", "side": "receiver"}, "run must be"),
    ({"on": "unit", "side": "receiver", "run": []}, "run must be"),
    ({"on": "unit", "side": "receiver", "run": "x", "timout": 3}, "unknown setting timout"),
    ({"on": "unit", "side": "receiver", "run": "x", "timeout": "5s", "detach": True}, "no meaning"),
])
def test_mistakes_are_refused(table, why):
    with pytest.raises(JobError, match=why):
        parse_hooks([table])


def job_file(tmp_path, *tables):
    src = tmp_path / "in"
    src.mkdir()
    (src / "a").write_text("1")
    (tmp_path / "relay").mkdir()
    text = [f'name = "cli"\nstate_dir = "{tmp_path}/state"', f'[units]\nroot = "{src}"\nglob = "*"',
            f'[receiver]\ndest = "{tmp_path}/out"', '[remote]\nadapter = "local"\nprefix = "/r"',
            f'[remote.options]\nroot = "{tmp_path}/relay"']
    for t in tables:
        text.append("[[hooks]]\n" + "\n".join(f"{k} = {json.dumps(v)}" for k, v in t.items()))
    path = tmp_path / "job.toml"
    path.write_text("\n\n".join(text))
    return str(path)


def test_command_line(tmp_path, capsys):
    path = job_file(tmp_path, hook("complete", "test -n \"$FERRY_JOB_FILE\""),
                    hook("complete", "exit 3"), hook("unit", "true", side="sender"))
    assert main(["hooks", path]) == 0
    assert capsys.readouterr().out.count("complete") == 2
    assert main(["hooks", path, "--test", "complete"]) == 1
    out = capsys.readouterr().out
    assert "ok: test -n" in out and "FAILED: exit 3" in out
    assert not (tmp_path / "state" / "receiver.jsonl").exists()
    assert main(["send", path, "--poll", "0.05"]) == 0
    assert main(["receive", path, "--poll", "0.05"]) == 1
    assert "did not succeed: complete" in capsys.readouterr().err
    assert main(["status", path, "--side", "receiver"]) == 0
    assert "hooks_owed: 1" in capsys.readouterr().out


def test_ctrl_c_ends_the_hook(tmp_path):
    pid = tmp_path / "pid"
    path = job_file(tmp_path, hook("complete", f"echo $$ > {pid}; exec sleep 60"))
    assert main(["send", path, "--poll", "0.05"]) == 0
    p = subprocess.Popen([sys.executable, "-m", "ferry.cli", "receive", path, "--poll", "0.05"],
                         stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    deadline = time.monotonic() + 15
    while not (pid.exists() and pid.read_text().strip()) and time.monotonic() < deadline:
        time.sleep(0.05)
    p.send_signal(signal.SIGINT)
    assert p.wait(timeout=15) == 130
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)


def test_a_job_without_hooks_is_as_before(make_job):
    job, _, _ = make_job()
    assert job.hooks == ()
    send(job, **FAST)
    assert receive(job, **FAST).hooks_owed == []
    assert '"event": "hook' not in (job.state_dir / "receiver.jsonl").read_text()
