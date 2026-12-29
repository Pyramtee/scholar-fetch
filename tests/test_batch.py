"""Offline tests for batch loading and serial execution."""

from __future__ import annotations

import copy
import json
import socket
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch import batch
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


def validation_job(tmp_path: Path, args, *, adapter: str = "hf", name: str = "job"):
    data = job(name)
    data["adapter"] = adapter
    data["args"] = args
    data["dest"] = str(tmp_path / "output")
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


@pytest.mark.parametrize(
    ("adapter", "args"),
    [
        ("hf", {"repo": "org/repo", "unknown": True}),
        ("gcs", {"uri": "gs://sample/object", "unknown": True}),
    ],
)
def test_validate_batch_rejects_unknown_adapter_args(tmp_path: Path, adapter, args):
    with pytest.raises(ValueError, match="未知参数"):
        validate_batch([validation_job(tmp_path, args, adapter=adapter)])


@pytest.mark.parametrize(
    ("args", "field"),
    [
        ({"repo": 1}, "repo"),
        ({"repo": True}, "repo"),
        ({"repo": ["org/repo"]}, "repo"),
        ({"repo": "org/repo", "revision": 1}, "revision"),
        ({"repo": "org/repo", "workers": []}, "workers"),
        ({"repo": "org/repo", "local_dir": 1}, "local_dir"),
        ({"repo": "org/repo", "sha256": int("1" * 64)}, "sha256"),
    ],
)
def test_validate_batch_rejects_wrong_scalar_types(tmp_path: Path, args, field):
    with pytest.raises(ValueError, match=field):
        validate_batch([validation_job(tmp_path, args)])


@pytest.mark.parametrize(
    ("args", "field"),
    [
        ({"repo": "org/repo", "files": "weights/"}, "files"),
        ({"repo": "org/repo", "files": [True]}, "files"),
        ({"repo": "org/repo", "include": "*.txt"}, "include"),
        ({"repo": "org/repo", "exclude": {}}, "exclude"),
    ],
)
def test_validate_batch_rejects_wrong_list_types(tmp_path: Path, args, field):
    with pytest.raises(ValueError, match=field):
        validate_batch([validation_job(tmp_path, args)])


@pytest.mark.parametrize(
    ("adapter", "args", "field"),
    [
        ("hf", {"repo": "org/repo", "atomic": 1}, "atomic"),
        ("hf", {"repo": "org/repo", "allow_login": "true"}, "allow_login"),
        ("hf", {"repo": "org/repo", "no_login": 0}, "no_login"),
        ("hf", {"repo": "org/repo", "dry_run": 1}, "dry_run"),
        (
            "gcs",
            {"uri": "gs://sample/object", "recursive": 1},
            "recursive",
        ),
    ],
)
def test_validate_batch_rejects_wrong_boolean_types(
    tmp_path: Path, adapter, args, field
):
    with pytest.raises(ValueError, match=field):
        validate_batch([validation_job(tmp_path, args, adapter=adapter)])


def test_validate_batch_rejects_invalid_choices(tmp_path: Path):
    args = {"repo": "org/repo", "repo_type": "invalid"}
    with pytest.raises(ValueError, match="invalid choice"):
        validate_batch([validation_job(tmp_path, args)])


@pytest.mark.parametrize(
    ("args", "field"),
    [
        ({"repo": "org/repo", "connections": 17}, "connections"),
        ({"repo": "org/repo", "min_split_size": 0}, "min-split-size"),
        ({"repo": "org/repo", "range_retries": 11}, "range-retries"),
    ],
)
def test_validate_batch_rejects_invalid_range_options(tmp_path: Path, args, field):
    with pytest.raises(ValueError, match=field):
        validate_batch([validation_job(tmp_path, args)])


@pytest.mark.parametrize(
    ("adapter", "field"),
    [("hf", "repo"), ("gcs", "uri")],
)
def test_validate_batch_requires_positionals(tmp_path: Path, adapter, field):
    with pytest.raises(ValueError, match=field):
        validate_batch([validation_job(tmp_path, {}, adapter=adapter)])


def test_validate_batch_accepts_cli_equivalent_scalar_and_list_values(tmp_path: Path):
    args = {
        "repo": "org/repo",
        "repo_type": "dataset",
        "files": ["weights/"],
        "workers": 2,
        "connections": 0,
        "min_split_size": 8388608,
        "range_retries": 0,
        "max_files": 10,
        "max_bytes": 1024,
        "timeout": 30,
        "sha256": "a" * 64,
        "atomic": True,
        "allow_login": True,
    }
    result = validate_batch([validation_job(tmp_path, args)])
    assert result["status"] == "success"
    assert result["jobs"][0]["status"] == "validated"


def test_validate_batch_reuses_parser_state_per_adapter(tmp_path: Path, monkeypatch):
    original = batch._parser_state
    adapters = []

    def tracked(adapter):
        adapters.append(adapter.name)
        return original(adapter)

    monkeypatch.setattr(batch, "_parser_state", tracked)
    jobs = [
        validation_job(tmp_path, {"repo": "org/first"}, name="first"),
        validation_job(tmp_path, {"repo": "org/second"}, name="second"),
        validation_job(
            tmp_path,
            {"uri": "gs://sample/object"},
            adapter="gcs",
            name="third",
        ),
    ]

    assert validate_batch(jobs)["status"] == "success"
    assert adapters == ["hf", "gcs"]


def write_jobs(tmp_path: Path, data) -> Path:
    path = tmp_path / "jobs.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_load_jobs_rejects_cycles(tmp_path: Path):
    data = {"jobs": [job("first", ["second"]), job("second", ["first"])]}
    with pytest.raises(ValueError, match="循环"):
        load_jobs(write_jobs(tmp_path, data))


def test_validate_batch_rejects_cycles_before_adapter_parsing(monkeypatch):
    jobs = [
        job("first", ["second"]),
        job("second", ["third"]),
        job("third", ["first"]),
    ]
    parser_state = Mock(side_effect=AssertionError("cycle reached adapter parsing"))
    monkeypatch.setattr(batch, "_parser_state", parser_state)

    with pytest.raises(ValueError, match="循环"):
        validate_batch(jobs)
    parser_state.assert_not_called()


def test_validate_batch_uses_stable_dependency_order(tmp_path: Path):
    jobs = [
        validation_job(tmp_path, {"repo": "org/early"}, name="early"),
        validation_job(tmp_path, {"repo": "org/middle"}, name="middle"),
        validation_job(tmp_path, {"repo": "org/base"}, name="base"),
        validation_job(tmp_path, {"repo": "org/late"}, name="late"),
    ]
    jobs[0]["depends_on"] = ["base"]
    jobs[3]["depends_on"] = ["middle"]

    result = validate_batch(jobs)

    assert [item["name"] for item in result["jobs"]] == [
        "middle",
        "base",
        "early",
        "late",
    ]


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


def test_run_batch_preserves_input_order_among_ready_jobs():
    jobs = [
        job("early", ["base"]),
        job("middle"),
        job("base"),
        job("late", ["middle"]),
    ]
    calls = []

    def runner(item, dry_run=False):
        calls.append(item["name"])
        return {"ok": True}

    result = run_batch(jobs, runner, dry_run=False)

    assert calls == ["middle", "base", "early", "late"]
    assert [item["name"] for item in result["jobs"]] == calls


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


@pytest.mark.parametrize("parent_alias", [False, True])
def test_validate_batch_rejects_symlink_destinations(
    tmp_path: Path, parent_alias: bool
):
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    destination = alias / "output" if parent_alias else alias
    item = validation_job(tmp_path, {"repo": "org/repo"})
    item["dest"] = str(destination)

    with pytest.raises(ValueError, match="符号链接"):
        validate_batch([item])
    assert not (real / "output").exists()


@pytest.mark.parametrize("existing_destination", [False, True])
def test_validate_batch_rejects_non_writable_destinations(
    tmp_path: Path, existing_destination: bool
):
    parent = tmp_path / "parent"
    parent.mkdir()
    destination = parent if existing_destination else parent / "output"
    item = validation_job(tmp_path, {"repo": "org/repo"})
    item["dest"] = str(destination)
    parent.chmod(0o500)
    try:
        with pytest.raises(ValueError, match="不可写"):
            validate_batch([item])
    finally:
        parent.chmod(0o700)

    if not existing_destination:
        assert not destination.exists()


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

    before = {item.relative_to(tmp_path) for item in tmp_path.rglob("*")}
    channel = Mock(side_effect=AssertionError("validation created a channel"))
    profile = Mock(side_effect=AssertionError("validation loaded a profile"))
    authorize = Mock(side_effect=AssertionError("validation attempted login"))
    config = Mock(side_effect=AssertionError("validation loaded configuration"))
    provider = Mock(side_effect=AssertionError("validation loaded a provider"))
    temporary = Mock(side_effect=AssertionError("validation created a temp directory"))
    network = Mock(side_effect=AssertionError("validation accessed the network"))
    credentials = Mock(side_effect=AssertionError("validation read credentials"))
    output = Mock(side_effect=AssertionError("validation touched output state"))
    monkeypatch.setattr(cli, "Channel", channel)
    monkeypatch.setattr(cli, "_profile", profile)
    monkeypatch.setattr(cli, "load_config", config)
    monkeypatch.setattr(cli, "get_provider", provider)
    monkeypatch.setattr(cli, "tempfile", "TemporaryDirectory", temporary)
    monkeypatch.setattr(cli.auth, "authorize", authorize)
    monkeypatch.setattr(cli.auth, "status", output)
    monkeypatch.setattr(cli.output, "transfer", output)
    monkeypatch.setattr(cli.output, "preflight_destination", output)
    monkeypatch.setattr(socket, "socket", network)
    monkeypatch.setattr(socket, "create_connection", network)
    for name in (
        "load_credentials",
        "credential_backend_status",
        "setup_backend",
        "store_credentials",
        "delete_credentials",
    ):
        monkeypatch.setattr(cli.auth.credentials, name, credentials)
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
    assert {item.relative_to(tmp_path) for item in tmp_path.rglob("*")} == before
    for blocked in (
        channel,
        profile,
        config,
        provider,
        temporary,
        network,
        credentials,
        output,
        authorize,
    ):
        blocked.assert_not_called()
