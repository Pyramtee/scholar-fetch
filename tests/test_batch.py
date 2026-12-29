"""Offline tests for batch loading and serial execution."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch.batch import load_jobs, run_batch, validate_batch


def job(name: str, depends_on=None):
    data = {
        "name": name,
        "adapter": "hf",
        "args": {"repo": "org/repo", "revision": "main"},
        "dest": f"./data/{name}",
    }
    if depends_on is not None:
        data["depends_on"] = depends_on
    return data


def test_load_jobs_wrapper_and_optional_dependencies(tmp_path: Path):
    jobs = [job("first"), job("second", ["first"]), job("third")]
    path = tmp_path / "jobs.json"
    path.write_text(json.dumps({"jobs": jobs}), encoding="utf-8")

    assert load_jobs(path) == jobs
    validated = validate_batch(jobs)
    assert validated["validated"] is True
    assert validated["status"] == "success"
    assert [item["name"] for item in validated["jobs"]] == ["first", "second", "third"]


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        "[]",
        "{}",
        '{"jobs": [], "extra": true}',
        '{"jobs": [], "jobs": []}',
        '{"jobs": NaN}',
    ],
)
def test_load_jobs_rejects_invalid_json_or_shape(tmp_path: Path, payload: str):
    path = tmp_path / "jobs.json"
    path.write_text(payload, encoding="utf-8")
    with pytest.raises(ValueError):
        load_jobs(path)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda data: data["jobs"][0].pop("name"),
        lambda data: data["jobs"][0].update(adapter=""),
        lambda data: data["jobs"][0].update(args=[]),
        lambda data: data["jobs"][0].update(dest=""),
        lambda data: data["jobs"][0].update(depends_on="first"),
        lambda data: data["jobs"][0].update(depends_on=["missing"]),
        lambda data: data["jobs"][0].update(depends_on=["first"]),
        lambda data: data["jobs"][1].update(name="first"),
        lambda data: data["jobs"][0].update(extra=True),
    ],
)
def test_load_jobs_rejects_invalid_jobs(tmp_path: Path, mutate):
    data = {"jobs": [job("first"), job("second", ["first"])]}
    mutate(data)
    path = write_jobs(tmp_path, data)
    with pytest.raises(ValueError):
        load_jobs(path)


def write_jobs(tmp_path: Path, data) -> Path:
    path = tmp_path / "jobs.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_load_jobs_rejects_cycles(tmp_path: Path):
    data = {"jobs": [job("first", ["second"]), job("second", ["first"])]}
    with pytest.raises(ValueError, match="循环"):
        load_jobs(write_jobs(tmp_path, data))


def test_run_batch_uses_stable_dependency_order():
    jobs = [
        job("third", ["second"]),
        job("second", ["first"]),
        job("first"),
    ]
    calls = []

    def runner(item, dry_run=False):
        calls.append((item["name"], dry_run))
        return {"ok": True, "name": item["name"]}

    result = run_batch(jobs, runner, dry_run=False)

    assert calls == [("first", False), ("second", False), ("third", False)]
    assert result["status"] == "success"
    assert result["dry_run"] is False
    assert [item["name"] for item in result["jobs"]] == ["first", "second", "third"]
    assert all(item["status"] == "success" for item in result["jobs"])


def test_run_batch_stops_after_failure_and_marks_remaining_skipped():
    jobs = [job("first"), job("second"), job("third")]
    calls = []

    def runner(item, dry_run=False):
        calls.append(item["name"])
        if item["name"] == "second":
            raise RuntimeError("offline failure")
        return {"ok": True}

    result = run_batch(jobs, runner, dry_run=False)

    assert calls == ["first", "second"]
    assert result["status"] == "failed"
    assert [item["status"] for item in result["jobs"]] == [
        "success",
        "failed",
        "skipped",
    ]
    assert result["jobs"][1]["error"] == "offline failure"
    assert result["jobs"][1]["error_type"] == "RuntimeError"


def test_run_batch_treats_explicit_failure_result_as_failure():
    jobs = [job("first"), job("second")]
    runner = Mock(side_effect=[{"ok": True}, {"ok": False, "error": "denied"}])

    result = run_batch(jobs, runner, dry_run=False)

    assert result["status"] == "failed"
    assert runner.call_count == 2
    assert result["jobs"][1]["status"] == "failed"


def test_run_batch_dry_run_is_forwarded_to_runner():
    jobs = [job("first"), job("second", ["first"])]
    runner = Mock(return_value={"preview": True})

    result = run_batch(jobs, runner)

    assert result["dry_run"] is True
    assert result["status"] == "success"
    assert runner.call_count == 2
    assert all(call.kwargs["dry_run"] is True for call in runner.call_args_list)
    assert all(item["status"] == "success" for item in result["jobs"])


def test_run_batch_supports_one_argument_runner_and_empty_batch():
    jobs = [job("first")]
    calls = []

    def runner(item):
        calls.append(item["name"])
        return "done"

    result = run_batch(jobs, runner, dry_run=False)
    assert calls == ["first"]
    assert result["jobs"][0]["result"] == "done"
    assert run_batch([], runner)["jobs"] == []


def test_run_batch_does_not_mutate_input_and_rejects_cycles():
    jobs = [job("first"), job("second", ["first"])]
    original = copy.deepcopy(jobs)
    run_batch(jobs, lambda item, dry_run=False: {}, dry_run=False)
    assert jobs == original

    cyclic = [job("first", ["second"]), job("second", ["first"])]
    with pytest.raises(ValueError, match="循环"):
        run_batch(cyclic, Mock())


def test_batch_validate_cli_is_offline_and_reports_results(
    tmp_path: Path, monkeypatch, capsys
):
    from scholar_fetch import cli

    site = tmp_path / "site.json"
    site.write_text("{}", encoding="utf-8")
    path = tmp_path / "jobs.json"
    destination = tmp_path / "output"
    jobs = [job("first")]
    jobs[0]["dest"] = str(destination)
    path.write_text(json.dumps({"jobs": jobs}), encoding="utf-8")

    channel = Mock(side_effect=AssertionError("validation created a channel"))
    profile = Mock(side_effect=AssertionError("validation loaded a profile"))
    authorize = Mock(side_effect=AssertionError("validation attempted login"))
    monkeypatch.setattr(cli, "Channel", channel)
    monkeypatch.setattr(cli, "_profile", profile)
    monkeypatch.setattr(cli.auth, "authorize", authorize)
    monkeypatch.setattr(cli.os, "umask", Mock())
    monkeypatch.setattr(cli.resource, "setrlimit", Mock())
    monkeypatch.setattr(cli.signal, "signal", Mock())
    arguments = [
        "scholar-fetch",
        "--site",
        str(site),
        "batch",
        str(path),
        "--validate",
    ]

    monkeypatch.setattr(sys, "argv", [*arguments, "--json"])
    assert cli.main() == 0
    data = json.loads(capsys.readouterr().out)
    assert data["validated"] is True
    assert data["status"] == "success"
    assert data["jobs"][0]["status"] == "validated"
    assert data["jobs"][0]["dest"] == str(destination)
    assert not destination.exists()

    monkeypatch.setattr(sys, "argv", arguments)
    assert cli.main() == 0
    assert "Batch: validated (offline)" in capsys.readouterr().out

    jobs[0]["args"]["workers"] = 0
    path.write_text(json.dumps({"jobs": jobs}), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [*arguments, "--json"])
    assert cli.main() == 1
    error = json.loads(capsys.readouterr().out)
    assert error["code"] == "runtime_error"
    assert not destination.exists()
    channel.assert_not_called()
    profile.assert_not_called()
    authorize.assert_not_called()
