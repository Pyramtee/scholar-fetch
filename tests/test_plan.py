"""Offline tests for portable download plans."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch import __version__
from scholar_fetch.adapters import GCS_SPEC, HF_SPEC
from scholar_fetch.plan import apply_plan, load_plan, save_plan


def hf_inputs(tmp_path: Path):
    job = {
        "source": "hf",
        "repo": "org/repo",
        "repo_type": "model",
        "files": ["data.bin"],
        "revision": "main",
        "include": None,
        "exclude": None,
        "workers": 2,
        "connections": 4,
        "min_split_size": 1024,
        "range_retries": 2,
        "dry_run": True,
        "sha256": None,
        "max_files": None,
        "max_bytes": None,
        "atomic": True,
    }
    preview = {
        "commit": "a" * 40,
        "hub_version": "offline-test",
        "files": [
            {
                "path": "data.bin",
                "size": 3,
                "git_blob": "b" * 40,
            }
        ],
        "dest": str(tmp_path / "output"),
    }
    return job, preview


def gcs_inputs(tmp_path: Path):
    job = {
        "source": "gcs",
        "bucket": "example-bucket",
        "object": "data/file.bin",
        "recursive": False,
        "generation": None,
        "include": None,
        "exclude": None,
        "workers": 2,
        "dry_run": True,
        "sha256": None,
        "max_files": None,
        "max_bytes": None,
    }
    preview = {
        "generation": "123456789",
        "files": [
            {
                "object": "data/file.bin",
                "path": "file.bin",
                "size": 3,
                "generation": "123456789",
                "crc32c": "AAAAAA==",
            }
        ],
        "dest": str(tmp_path / "gcs-output"),
    }
    return job, preview


def write_raw(path: Path, data) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_hf_plan_roundtrip(tmp_path: Path):
    job, preview = hf_inputs(tmp_path)
    path = tmp_path / "plans" / "hf.json"

    returned = save_plan(HF_SPEC, job, preview, path)
    loaded = load_plan(path)

    assert returned == path
    assert loaded["schema_version"] == 1
    assert loaded["app_version"] == __version__
    assert loaded["adapter"] == "hf"
    assert loaded["job"] == job
    assert loaded["preview"] == preview
    assert loaded["dest"] == str(tmp_path / "output")
    assert loaded == json.loads(path.read_text(encoding="utf-8"))


def test_gcs_plan_roundtrip_and_relative_destination(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    job, preview = gcs_inputs(tmp_path)
    preview["dest"] = "relative-output"
    path = tmp_path / "gcs.json"

    save_plan(GCS_SPEC, job, preview, path)
    loaded = load_plan(path)

    assert loaded["adapter"] == "gcs"
    assert loaded["dest"] == str(tmp_path / "relative-output")
    assert loaded["preview"]["files"][0]["generation"] == "123456789"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda data: data.update(schema_version=True),
        lambda data: data.update(schema_version=2),
        lambda data: data.update(adapter="../hf"),
        lambda data: data.update(adapter="unknown"),
        lambda data: data.update(job=[]),
        lambda data: data["job"].update(source="gcs"),
        lambda data: data["job"].update(connections=17),
        lambda data: data["job"].update(min_split_size=0),
        lambda data: data["job"].update(range_retries=11),
        lambda data: data["job"].update(files=["../escape"]),
        lambda data: data["job"].update(include=["../../escape"]),
        lambda data: data.update(preview=[]),
        lambda data: data.update(preview={**data["preview"], "files": []}),
        lambda data: data["preview"].update(files=[{"path": "../escape", "size": 1}]),
        lambda data: data["preview"].update(files=[{"path": "/absolute", "size": 1}]),
        lambda data: data["preview"].update(files=[{"path": "a\\b", "size": 1}]),
        lambda data: data["preview"].update(
            files=[{"path": "same", "size": 1}, {"path": "same", "size": 1}]
        ),
        lambda data: data["preview"].update(
            files=[{"path": "a", "size": 1}, {"path": "a/b", "size": 1}]
        ),
        lambda data: data.update(dest="../escape"),
        lambda data: data.update(dest="relative"),
        lambda data: data["preview"].update(commit="not-a-commit"),
        lambda data: data.update(unexpected=True),
    ],
)
def test_rejects_invalid_plan(tmp_path: Path, mutate):
    job, preview = hf_inputs(tmp_path)
    path = tmp_path / "plan.json"
    save_plan(HF_SPEC, job, preview, path)
    data = json.loads(path.read_text(encoding="utf-8"))
    mutate(data)
    write_raw(path, data)

    with pytest.raises(ValueError):
        load_plan(path)


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        "[]",
        '{"schema_version": 1, "schema_version": 1}',
        '{"schema_version": NaN}',
    ],
)
def test_rejects_illegal_json(tmp_path: Path, payload: str):
    path = tmp_path / "plan.json"
    path.write_text(payload, encoding="utf-8")
    with pytest.raises(ValueError):
        load_plan(path)


def test_rejects_gcs_generation_mismatch(tmp_path: Path):
    job, preview = gcs_inputs(tmp_path)
    job["generation"] = "987654321"
    with pytest.raises(ValueError, match="generation"):
        save_plan(GCS_SPEC, job, preview, tmp_path / "gcs.json")


def test_apply_hf_pins_commit_and_calls_transfer(tmp_path: Path):
    job, preview = hf_inputs(tmp_path)
    plan = load_plan(save_plan(HF_SPEC, job, preview, tmp_path / "plan.json"))
    original = copy.deepcopy(plan)
    channel = object()
    factory = Mock(return_value=channel)
    config = {"campus_provider": "manual"}
    transferred = {"files": preview["files"], "commit": preview["commit"]}

    with patch(
        "scholar_fetch.plan.output.transfer", return_value=transferred
    ) as transfer:
        result = apply_plan(plan, factory, config)

    assert result == transferred
    factory.assert_called_once_with("hf", config)
    transfer.assert_called_once()
    called_channel, called_job, called_dest = transfer.call_args.args
    assert called_channel is channel
    assert called_job["revision"] == preview["commit"]
    assert called_job["dry_run"] is False
    assert called_job["atomic"] is True
    assert called_job["connections"] == 4
    assert called_job["min_split_size"] == 1024
    assert called_job["range_retries"] == 2
    assert called_dest == Path(plan["dest"])
    assert plan == original


def test_apply_gcs_pins_single_generation(tmp_path: Path):
    job, preview = gcs_inputs(tmp_path)
    plan = load_plan(save_plan(GCS_SPEC, job, preview, tmp_path / "plan.json"))
    factory = Mock(return_value=object())

    with patch(
        "scholar_fetch.plan.output.transfer", return_value={"files": []}
    ) as transfer:
        apply_plan(plan, factory, {})

    called_job = transfer.call_args.args[1]
    assert called_job["generation"] == "123456789"
    assert called_job["dry_run"] is False


@pytest.mark.parametrize("missing", ["size", "generation", "crc32c"])
def test_recursive_gcs_plan_requires_complete_version_pins(
    tmp_path: Path, missing: str
):
    job, preview = gcs_inputs(tmp_path)
    job.update(recursive=True, object="data/", generation=None)
    preview.pop("generation")
    del preview["files"][0][missing]

    with pytest.raises(ValueError, match=missing):
        save_plan(GCS_SPEC, job, preview, tmp_path / "gcs.json")


def test_apply_gcs_pins_every_recursive_object(tmp_path: Path):
    job, preview = gcs_inputs(tmp_path)
    job.update(recursive=True, object="data/", generation=None)
    preview.pop("generation")
    preview["files"].append(
        {
            "object": "data/sub/two.bin",
            "path": "sub/two.bin",
            "size": 4,
            "generation": "987654321",
            "crc32c": "AAAAAA==",
        }
    )
    plan = load_plan(save_plan(GCS_SPEC, job, preview, tmp_path / "gcs.json"))
    factory = Mock(return_value=object())

    with patch(
        "scholar_fetch.plan.output.transfer", return_value={"files": []}
    ) as transfer:
        apply_plan(plan, factory, {})

    called_job = transfer.call_args.args[1]
    assert called_job["dry_run"] is False
    assert called_job["generation"] is None
    assert called_job["expected_files"] == [
        {key: item[key] for key in ("path", "size", "generation", "crc32c")}
        for item in preview["files"]
    ]


@pytest.mark.parametrize("through_parent", [False, True])
def test_plan_destination_rejects_symlink_without_resolving(
    tmp_path: Path, through_parent: bool
):
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    job, preview = hf_inputs(tmp_path)
    unsafe_dest = alias / "output" if through_parent else alias
    with pytest.raises(ValueError, match="符号链接"):
        save_plan(
            HF_SPEC,
            job,
            {**preview, "dest": str(unsafe_dest)},
            tmp_path / "unsafe.json",
        )
    path = save_plan(HF_SPEC, job, preview, tmp_path / "plan.json")
    data = load_plan(path)
    data["dest"] = str(unsafe_dest)
    write_raw(path, data)

    with pytest.raises(ValueError, match="符号链接"):
        load_plan(path)

    assert alias.is_symlink()
    assert not (real / "output").exists()


def test_apply_accepts_one_argument_factory_and_validates_first(tmp_path: Path):
    job, preview = hf_inputs(tmp_path)
    plan = load_plan(save_plan(HF_SPEC, job, preview, tmp_path / "plan.json"))
    channel = object()

    def one_argument_factory(adapter):
        assert adapter == "hf"
        return channel

    with patch("scholar_fetch.plan.output.transfer", return_value={}) as transfer:
        apply_plan(plan, one_argument_factory, {})
    transfer.assert_called_once()

    invalid = copy.deepcopy(plan)
    invalid["preview"]["commit"] = "bad"
    factory = Mock()
    with pytest.raises(ValueError):
        apply_plan(invalid, factory, {})
    factory.assert_not_called()
