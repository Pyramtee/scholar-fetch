"""Offline contracts for Channel subprocesses and sandbox result handling."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import ssl
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from scholar_fetch import channel as channel_module  # noqa: E402
from scholar_fetch.channel import Channel, ProgressView, sanitized, validate  # noqa: E402

CERT_PEM = """-----BEGIN CERTIFICATE-----
MIIBhDCCASmgAwIBAgIUDOcvHScHDymyAFWJt1tyU+ceVEIwCgYIKoZIzj0EAwIw
FzEVMBMGA1UEAwwMY2hhbm5lbC10ZXN0MB4XDTI2MTIyOTA1NDMwNloXDTM2MTIy
NjA1NDMwNlowFzEVMBMGA1UEAwwMY2hhbm5lbC10ZXN0MFkwEwYHKoZIzj0CAQYI
KoZIzj0DAQcDQgAEcELCb2dTwn4fZnd+Cu55y+VdaUmV9B5o8iugnre5DtNEj7sv
LFXp64iwonj9XIi6IHUF6xGkHOOzqMHz+c8eEqNTMFEwHQYDVR0OBBYEFJDtZXyr
1QmzAXrHXuLM2QTM5HFUMB8GA1UdIwQYMBaAFJDtZXyr1QmzAXrHXuLM2QTM5HFU
MA8GA1UdEwEB/wQFMAMBAf8wCgYIKoZIzj0EAwIDSQAwRgIhAKvgh1Pt2Ri8P3wY
h5zFDPZwmZSAEszvOIYSzu5kk4I0AiEAt9G6srRQczFZhtF9jyQ0wKm/Gp6Q3OHf
shBAVVRGF5E=
-----END CERTIFICATE-----
"""
CERT_DER = ssl.PEM_cert_to_DER_cert(CERT_PEM)
CERT_PIN = hashlib.sha256(CERT_DER).hexdigest()
TRUST = base64.b64encode(CERT_PEM.encode()).decode()


@pytest.fixture
def profile() -> dict[str, Any]:
    return {
        "version": "test",
        "packages": {},
        "doh_ips": ["1.1.1.1"],
        "domains": ["huggingface.co"],
        "gateway_networks": ["8.8.8.0/24"],
        "ca_der_sha256": [CERT_PIN],
    }


@pytest.fixture
def client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: dict[str, Any]
) -> Channel:
    monkeypatch.setattr(channel_module, "prepare", lambda *args, **kwargs: None)
    return Channel(
        tmp_path,
        profile,
        {
            "bwrap": "/mock/bwrap",
            "hf_prefix": str(tmp_path / "hf"),
            "http_timeout": 30,
            "max_log_bytes": 64,
        },
    )


class FakeProcess:
    def __init__(self, stderr: str | None = "", returncode: int = 0) -> None:
        self.stderr = io.StringIO(stderr) if stderr is not None else None
        self.exitcode = returncode
        self.returncode: int | None = None
        self.wait_calls = 0
        self.terminate_calls = 0
        self.terminate_error: ProcessLookupError | None = None

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls += 1
        if self.returncode is None:
            self.returncode = self.exitcode
        return self.returncode

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminate_calls += 1
        if self.terminate_error is not None:
            raise self.terminate_error
        self.returncode = -15


def install_process(
    client: Channel,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    *,
    stderr: str | None = "",
    log: str | None = None,
    returncode: int = 0,
) -> tuple[FakeProcess, Mock]:
    if log is not None:
        (client.work / f"{mode}.log").write_text(log, encoding="utf-8")
    process = FakeProcess(stderr, returncode)
    popen = Mock(return_value=process)
    monkeypatch.setattr(channel_module.sp, "Popen", popen)
    return process, popen


def activation(
    profile: dict[str, Any],
    *,
    targets: dict[str, str] | None = None,
    trust: str = TRUST,
) -> dict[str, Any]:
    if targets is None:
        targets = {host: "8.8.8.8" for host in profile["domains"]}
    return {"targets": targets, "trust": trust}


def test_check_auth_endpoint_uses_campus_sni_and_scholartool_trust(
    client: Channel,
    monkeypatch: pytest.MonkeyPatch,
    profile: dict[str, Any],
) -> None:
    client.selected = activation(profile)
    connection = object()
    tls = SimpleNamespace(version=lambda: "TLSv1.2")
    context = Mock()
    context.wrap_socket.return_value = nullcontext(tls)
    connect = Mock(return_value=nullcontext(connection))
    monkeypatch.setattr(channel_module.socket, "create_connection", connect)
    monkeypatch.setattr(
        channel_module.ssl, "create_default_context", Mock(return_value=context)
    )

    assert client.check_auth_endpoint("xsrz.fudan.edu.cn") is True

    connect.assert_called_once_with(("8.8.8.8", 443), timeout=10)
    context.wrap_socket.assert_called_once_with(
        connection, server_hostname="xsrz.fudan.edu.cn"
    )
    context.load_verify_locations.assert_called_once_with(cadata=CERT_PEM)
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2

    context.wrap_socket.side_effect = ssl.SSLCertVerificationError(1, "bad certificate")
    assert client.check_auth_endpoint("xsrz.fudan.edu.cn") is False


def test_progress_view_renders_units_caps_percent_and_closes_once(
    capsys: pytest.CaptureFixture[str],
) -> None:
    view = ProgressView(True)
    view.update({"done": 1_500_000, "total": 3_000_000, "speed": 2_000_000, "eta": 0.6})
    view.update({"done": 4_000_000, "total": 3_000_000, "speed": 0, "eta": None})
    view.close()
    view.close()

    output = capsys.readouterr().err
    assert " 50.0%" in output
    assert "1.5/3.0 MB" in output
    assert "2.0 MB/s" in output
    assert "ETA 1s" in output
    assert "100.0%" in output
    assert "4.0/3.0 MB" in output
    assert output.count("\n") == 1
    assert not view.active


def test_progress_view_handles_unknown_total_and_disabled_output(
    capsys: pytest.CaptureFixture[str],
) -> None:
    view = ProgressView(True)
    view.update({"done": 1_000_000, "total": 0})
    view.close()
    assert "1.0/0.0 MB" in capsys.readouterr().err

    disabled = ProgressView(False)
    disabled.update({"done": "not-a-number"})
    disabled.close()
    assert capsys.readouterr().err == ""
    assert not disabled.active


@pytest.mark.parametrize(
    "event",
    [
        "PROGRESS not-json\n",
        "PROGRESS []\n",
        "PROGRESS null\n",
        'PROGRESS {"done": "bad"}\n',
        'PROGRESS {"done": true}\n',
        'PROGRESS {"eta": "bad"}\n',
        'PROGRESS {"done": NaN}\n',
        'PROGRESS {"speed": Infinity}\n',
    ],
)
def test_run_ignores_malformed_progress_without_failing(
    client: Channel,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    event: str,
) -> None:
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    install_process(client, monkeypatch, "fetch", stderr=event, log="ok\n")

    assert client.run("fetch") == "ok\n"
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("quiet", [False, True])
@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("tty", [False, True])
def test_run_quiet_debug_and_tty_stderr_contract(
    client: Channel,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    quiet: bool,
    debug: bool,
    tty: bool,
) -> None:
    client.config["quiet"] = quiet
    client.debug = debug
    monkeypatch.setattr(sys.stderr, "isatty", lambda: tty)
    install_process(
        client,
        monkeypatch,
        "fetch",
        stderr=(
            'PROGRESS {"done": 500000, "total": 1000000, '
            '"speed": 1000000, "eta": 1}\n'
            "diagnostic https://example.com/private?token=secret\n"
        ),
        log="ok\n",
    )

    assert client.run("fetch") == "ok\n"
    output = capsys.readouterr().err
    assert (" 50.0%" in output) is (tty and not quiet)
    assert ("diagnostic" in output) is (debug and not quiet)
    assert "PROGRESS" not in output
    assert "secret" not in output


def test_run_builds_isolated_command_and_closes_subprocess_streams(
    client: Channel, monkeypatch: pytest.MonkeyPatch
) -> None:
    process, popen = install_process(
        client, monkeypatch, "fetch", stderr="diagnostic\n", log="ok\n"
    )

    assert client.run("fetch", ["8.8.8.8", "1.1.1.1", "8.8.8.8"]) == "ok\n"
    popen.assert_called_once()
    args, kwargs = popen.call_args
    assert args[0] == [
        sys.executable,
        "-I",
        str(channel_module.ROOT / "sandbox" / "net.py"),
        "fetch",
        "1.1.1.1",
        "8.8.8.8",
    ]
    assert kwargs["cwd"] == client.work
    assert kwargs["env"] == client.env
    assert kwargs["stdin"] == channel_module.sp.DEVNULL
    assert kwargs["stderr"] == channel_module.sp.PIPE
    assert kwargs["text"] is True
    assert kwargs["bufsize"] == 1
    assert kwargs["start_new_session"] is True
    assert process.wait_calls == 1
    assert process.terminate_calls == 0
    assert process.stderr is not None and process.stderr.closed


def test_run_uses_profile_ips_and_tolerates_missing_stderr(
    client: Channel, monkeypatch: pytest.MonkeyPatch
) -> None:
    process, popen = install_process(
        client, monkeypatch, "activate", stderr=None, log="ok\n"
    )

    assert client.run("activate") == "ok\n"
    assert popen.call_args.args[0][-1] == "1.1.1.1"
    assert process.wait_calls == 1


def test_run_cleans_up_when_stderr_iteration_fails(
    client: Channel, monkeypatch: pytest.MonkeyPatch
) -> None:
    process, _ = install_process(client, monkeypatch, "fetch", stderr=None, log="ok\n")

    class BrokenStderr:
        closed = False

        def __iter__(self) -> Any:
            raise OSError("stderr read failed")

        def close(self) -> None:
            self.closed = True

    broken = BrokenStderr()
    process.stderr = broken  # type: ignore[assignment]
    with pytest.raises(OSError, match="stderr read failed"):
        client.run("fetch")

    assert process.terminate_calls == 1
    assert process.wait_calls == 1
    assert broken.closed


def test_run_preserves_original_error_if_child_exits_during_termination(
    client: Channel, monkeypatch: pytest.MonkeyPatch
) -> None:
    process, _ = install_process(client, monkeypatch, "fetch", stderr=None, log="ok\n")

    class BrokenStderr:
        closed = False

        def __iter__(self) -> Any:
            raise OSError("stderr read failed")

        def close(self) -> None:
            self.closed = True

    broken = BrokenStderr()
    process.stderr = broken  # type: ignore[assignment]
    process.terminate_error = ProcessLookupError()
    with pytest.raises(OSError, match="stderr read failed"):
        client.run("fetch")

    assert process.wait_calls == 1
    assert broken.closed


def test_read_log_marks_only_truncated_tail(client: Channel) -> None:
    client.config["max_log_bytes"] = 4
    path = client.work / "fetch.log"
    path.write_bytes(b"abcd")
    assert client._read_log(path) == "abcd"

    path.write_bytes(b"abcde")
    assert client._read_log(path) == "[日志已截断]\nbcde"


@pytest.mark.parametrize("limit", [0, -1, True, False, 1.5, "4", None])
def test_read_log_rejects_invalid_limits(client: Channel, limit: Any) -> None:
    client.config["max_log_bytes"] = limit
    path = client.work / "fetch.log"
    path.write_text("content", encoding="utf-8")

    with pytest.raises(ValueError, match="max_log_bytes"):
        client._read_log(path)


def test_missing_log_reports_startup_failure(
    client: Channel, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_process(client, monkeypatch, "fetch", returncode=3)
    with pytest.raises(RuntimeError, match=r"fetch 沙箱启动失败 \(3\)") as raised:
        client.run("fetch")
    assert "doctor" in str(raised.value)


@pytest.mark.parametrize("debug", [False, True])
def test_nonzero_exit_redacts_before_bounding_error_tail(
    client: Channel, monkeypatch: pytest.MonkeyPatch, debug: bool
) -> None:
    client.debug = debug
    client.config["max_log_bytes"] = 10_000
    limit = 4000 if debug else 650
    log = (
        "x" * (limit - 10)
        + "https://example.com/private?token=TOPSECRET\n"
        + 'CONFIG {"trust": "CONFIGSECRET"}\n'
    )
    install_process(client, monkeypatch, "fetch", log=log, returncode=7)

    with pytest.raises(RuntimeError, match=r"fetch 失败 \(7\)") as raised:
        client.run("fetch")

    message = str(raised.value)
    assert "TOPSECRET" not in message
    assert "CONFIGSECRET" not in message
    assert "CONFIG " not in message
    assert len(message.split("\n", 1)[1]) <= limit


def test_sanitized_does_not_crash_on_malformed_url() -> None:
    output = sanitized("see https://[:::]/private?token=secret")
    assert "secret" not in output
    assert "private" not in output


def test_detect_portal_parses_last_json_object_and_writes_safe_request(
    client: Channel, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.selected = {
        "targets": {"huggingface.co": "8.8.8.8", "cdn.example": "8.8.4.4"},
        "trust": TRUST,
    }
    _, popen = install_process(
        client,
        monkeypatch,
        "detect",
        log=(
            "noise\n"
            'PORTAL {"status": 302}\n'
            'PORTAL {"status": 200, "hosts": ["huggingface.co"]}\n'
        ),
    )

    assert client.detect_portal() == {
        "status": 200,
        "hosts": ["huggingface.co"],
    }
    assert json.loads((client.work / "portal.json").read_text()) == {
        "host": "huggingface.co",
        "address": "8.8.8.8",
        "ca_file": "/etc/ssl/certs/ca-certificates.crt",
        "trust": TRUST,
    }
    assert popen.call_args.args[0][-2:] == ["8.8.4.4", "8.8.8.8"]


@pytest.mark.parametrize(
    "log",
    [
        "noise\n",
        "PORTAL not-json TOPSECRET\n",
        "PORTAL []\n",
        "PORTAL null\n",
        'PORTAL {"status": 200}\nPORTAL {bad TOPSECRET}\n',
    ],
)
def test_detect_portal_rejects_missing_malformed_or_non_object_results(
    client: Channel, monkeypatch: pytest.MonkeyPatch, log: str
) -> None:
    client.selected = {"targets": {"huggingface.co": "8.8.8.8"}, "trust": TRUST}
    install_process(client, monkeypatch, "detect", log=log)

    with pytest.raises(RuntimeError, match="校园门户探测") as raised:
        client.detect_portal()
    assert "TOPSECRET" not in str(raised.value)


def test_detect_portal_requires_activation(
    client: Channel, monkeypatch: pytest.MonkeyPatch
) -> None:
    popen = Mock()
    monkeypatch.setattr(channel_module.sp, "Popen", popen)
    with pytest.raises(RuntimeError, match="尚未激活"):
        client.detect_portal()
    popen.assert_not_called()


def test_download_writes_adapter_import_metadata_and_result(
    client: Channel, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter_file = tmp_path / "downloader.py"
    adapter_file.write_text("VALUE = 1\n", encoding="utf-8")
    mount = tmp_path / "vendor"
    mount.mkdir()
    client.adapter = SimpleNamespace(  # type: ignore[assignment]
        name="demo",
        runtime="python",
        module="vendor.downloader",
        module_file=lambda: adapter_file,
        module_mount=lambda: (mount, "vendor"),
    )
    client.service = "demo"
    client.selected = {
        "targets": {"huggingface.co": "8.8.8.8", "cdn.example": "8.8.4.4"},
        "trust": TRUST,
    }
    stage = tmp_path / "stage"
    _, popen = install_process(
        client, monkeypatch, "fetch", log='noise\nRESULT {"commit": "abc123"}\n'
    )
    job = {"source": "demo", "repo": "sample"}

    assert client.download(job, stage) == {"commit": "abc123"}
    assert json.loads((client.work / "selected.json").read_text()) == {
        "targets": {"huggingface.co": "8.8.8.8", "cdn.example": "8.8.4.4"},
        "trust": TRUST,
        "job": job,
        "timeout": 30,
        "max_log_bytes": 64,
        "adapter_path": str(adapter_file),
        "adapter_mount_path": str(mount),
        "adapter_top_level": "vendor",
        "adapter_module": "vendor.downloader",
        "adapter_root": "/adapter-root",
        "adapter_runtime": "python",
        "service": "demo",
    }
    assert (client.work / "output.path").read_text() == str(stage)
    assert popen.call_args.args[0][-2:] == ["8.8.4.4", "8.8.8.8"]


def test_download_hf_request_uses_resolved_runtime_executable_name(
    client: Channel, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    executable = tmp_path / "hf" / "bin" / "python3"
    executable.parent.mkdir(parents=True)
    executable.symlink_to("python3.12")
    client.selected = {"targets": {"huggingface.co": "8.8.8.8"}, "trust": TRUST}
    install_process(client, monkeypatch, "fetch", log='RESULT {"commit": "abc123"}\n')

    client.download({"source": "hf", "repo": "sample"}, tmp_path / "stage")

    request = json.loads((client.work / "selected.json").read_text())
    assert request["python"] == "python3.12"
    assert request["adapter_runtime"] == "hf"


def test_download_hf_request_requires_runtime_prefix(
    client: Channel, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client.config.pop("hf_prefix")
    client.selected = {"targets": {"huggingface.co": "8.8.8.8"}, "trust": TRUST}
    popen = Mock()
    monkeypatch.setattr(channel_module.sp, "Popen", popen)

    with pytest.raises(RuntimeError, match="HF 通道"):
        client.download({"source": "hf", "repo": "sample"}, tmp_path / "stage")
    popen.assert_not_called()


def test_validate_returns_only_profile_targets_and_canonical_trust(
    profile: dict[str, Any],
) -> None:
    conf = activation(
        profile,
        targets={
            "huggingface.co": "8.8.8.8",
            "unexpected.example": "10.0.0.1",
        },
    )

    selected = validate(conf, profile)

    assert selected["targets"] == {"huggingface.co": "8.8.8.8"}
    canonical = ssl.DER_cert_to_PEM_cert(CERT_DER).encode()
    assert base64.b64decode(selected["trust"]) == canonical


def test_validate_requires_every_profile_target(profile: dict[str, Any]) -> None:
    profile["domains"].append("cdn.example")
    conf = activation(profile, targets={"huggingface.co": "8.8.8.8"})

    with pytest.raises(ValueError, match="cdn.example"):
        validate(conf, profile)


def test_validate_requires_the_service_host(profile: dict[str, Any]) -> None:
    profile["domains"] = ["cdn.example"]
    conf = activation(profile)

    with pytest.raises(ValueError, match="huggingface.co"):
        validate(conf, profile)


@pytest.mark.parametrize(
    "address",
    ["10.0.0.1", "224.0.0.1", "9.9.9.9", "not-an-ip", "2001:4860:4860::8888"],
)
def test_validate_rejects_unsafe_or_unexpected_targets(
    profile: dict[str, Any], address: str
) -> None:
    conf = activation(profile, targets={"huggingface.co": address})
    with pytest.raises(ValueError):
        validate(conf, profile)


def test_validate_rejects_certificate_pin_changes(profile: dict[str, Any]) -> None:
    profile["ca_der_sha256"] = ["0" * 64]
    with pytest.raises(ValueError, match="证书指纹变化"):
        validate(activation(profile), profile)


@pytest.mark.parametrize(
    "trust", ["not base64!", base64.b64encode(b"no cert").decode()]
)
def test_validate_rejects_invalid_trust_material(
    profile: dict[str, Any], trust: str
) -> None:
    with pytest.raises(ValueError):
        validate(activation(profile, trust=trust), profile)
