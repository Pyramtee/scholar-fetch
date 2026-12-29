"""Run in the private namespace. The downloader never sees the activation program."""

import base64
import hashlib
import json
import os
import shutil
import socket
import subprocess as sp
import sys
from pathlib import Path

# Fail before touching /etc if this private helper is invoked outside its sandbox.
if (
    os.getuid() != 0
    or socket.gethostname() != "download-only"
    or not Path("/seed/ca-certificates.crt").is_file()
    or Path("/proc/self/status").exists()
    or any(Path("/etc").iterdir())
    or not sys.flags.isolated
    or not __debug__
):
    sys.exit("Only the isolated Bubblewrap launcher may start this helper.")
os.umask(0o077)
mode = sys.argv[1]
ips = sys.argv[2:]
for d in [
    "/etc/profile.d",
    "/etc/ssl/certs",
    "/etc/ca-certificates/update.d",
    "/etc/fish/conf.d",
]:
    Path(d).mkdir(parents=True, exist_ok=True)
for name, dst in [
    ("ca-certificates.conf", "/etc/ca-certificates.conf"),
    ("ca-certificates.crt", "/etc/ssl/certs/ca-certificates.crt"),
    ("os-release", "/etc/os-release"),
]:
    shutil.copyfile("/seed/" + name, dst)
Path("/etc/nsswitch.conf").write_text("hosts: files\n")
Path("/etc/resolv.conf").write_text(
    "nameserver 127.0.0.1\noptions attempts:1 timeout:1\n"
)
Path("/etc/hosts").write_text(
    "127.0.0.1 localhost\n" + "".join(ip + " doh.scholar.work\n" for ip in ips)
)
assert os.getuid() == 0 and not os.listdir("/home") and not os.listdir("/root")
assert not any(
    k in os.environ
    for k in ["HF_TOKEN", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "SSH_AUTH_SOCK"]
)


if mode == "test":
    try:
        socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_TCP)
        raise RuntimeError("raw socket available")
    except PermissionError:
        pass
    print("sandbox ready", os.getuid(), os.listdir("/home"), flush=True)
    sp.run(
        [
            "curl",
            "-q",
            "--noproxy",
            "*",
            "--proxy",
            "",
            "--proto",
            "=https",
            "--connect-timeout",
            "7",
            "--max-time",
            "10",
            "--silent",
            "--show-error",
            "-o",
            "/dev/null",
            "-w",
            "TLS=%{ssl_verify_result} status=%{http_code} peer=%{remote_ip}\\n",
            "https://doh.scholar.work/dns-query",
        ],
        check=True,
    )
elif mode in ("activate", "help", "version"):
    profile = json.loads(Path("/profile.json").read_text())
    if (
        hashlib.sha256(Path("/scholartool").read_bytes()).hexdigest()
        != profile["packages"]["scholartool"]["sha256"]
    ):
        sys.exit("binary digest mismatch")
    if mode in ("help", "version"):
        sys.exit(
            sp.run(
                ["/scholartool", "--" + mode], check=False, stdin=sp.DEVNULL, timeout=10
            ).returncode
        )
    result = sp.run(
        ["/scholartool", *profile["activation"]], input=b"y\n", timeout=45, check=False
    )
    targets = {}
    for line in Path("/etc/hosts").read_text().splitlines():
        parts = line.split()
        if len(parts) > 1 and parts[1] in profile["domains"]:
            targets[parts[1]] = parts[0]
    if result.returncode == 0:
        ca = Path(profile["ca_file"]).read_bytes()
        if b"PRIVATE KEY" in ca or len(ca) > 65536:
            sys.exit("unexpected CA bundle")
        print(
            "CONFIG",
            json.dumps({"targets": targets, "trust": base64.b64encode(ca).decode()}),
        )
    sys.exit(result.returncode)
elif mode == "detect":
    portal = json.loads(Path("/portal.json").read_text())
    Path("/etc/hosts").write_text(
        "127.0.0.1 localhost\n"
        + str(portal["address"])
        + " "
        + str(portal["host"])
        + "\n"
    )
    combined_ca = (
        Path("/seed/ca-certificates.crt").read_bytes()
        + b"\n"
        + base64.b64decode(portal["trust"])
    )
    Path("/tmp/portal-ca.pem").write_bytes(combined_ca)
    portal["ca_file"] = "/tmp/portal-ca.pem"
    Path("/portal.json").write_text(json.dumps(portal))
    py = os.environ.get("SCHOLAR_FETCH_GCS_PYTHON", "/usr/bin/python3")
    os.execve(py, [py, "-I", "-B", "/portal_probe.py"], dict(os.environ))
elif mode == "fetch":
    cfg = json.loads(Path("/request.json").read_text())
    targets = cfg["targets"]
    Path("/etc/hosts").write_text(
        "127.0.0.1 localhost\n"
        + "".join(addr + " " + name + "\n" for name, addr in targets.items())
    )
    ca = base64.b64decode(cfg["trust"])
    Path("/tmp/limited.crt").write_bytes(
        Path("/seed/ca-certificates.crt").read_bytes() + b"\n" + ca
    )
    runtime = cfg.get("adapter_runtime", "hf" if cfg["service"] == "hf" else "python")
    adapter_env = dict(
        os.environ,
        SSL_CERT_FILE="/tmp/limited.crt",
        REQUESTS_CA_BUNDLE="/tmp/limited.crt",
        CURL_CA_BUNDLE="/tmp/limited.crt",
        SCHOLAR_FETCH_ADAPTER_ROOT=cfg.get("adapter_root", "/adapter-root"),
        SCHOLAR_FETCH_ADAPTER_MODULE=cfg.get("adapter_module", ""),
    )
    if runtime != "hf":
        py = os.environ.get("SCHOLAR_FETCH_GCS_PYTHON", sys.executable)
        os.execve(py, [py, "-I", "-B", "-S", "/hf_bootstrap.py"], adapter_env)
    env = dict(
        adapter_env,
        HF_HUB_DISABLE_XET="1",
        HF_HOME="/tmp/hf-home",
        HF_HUB_DISABLE_IMPLICIT_TOKEN="1",
        HF_HUB_DISABLE_UPDATE_CHECK="1",
        HF_HUB_DISABLE_TELEMETRY="1",
        SSL_CERT_FILE="/tmp/limited.crt",
        REQUESTS_CA_BUNDLE="/tmp/limited.crt",
        HF_HUB_DOWNLOAD_TIMEOUT=str(cfg["timeout"]),
        HF_HUB_ETAG_TIMEOUT="20",
        HF_HUB_DISABLE_PROGRESS_BARS="1",
    )
    python = "/usr/bin/" + cfg["python"]
    env["SCHOLAR_FETCH_SITE_PACKAGES"] = "/runtime-site-packages"
    os.execve(
        python,
        [python, "-I", "-B", "-S", "/hf_bootstrap.py"],
        env,
    )
