"""Set up a separate, deny-by-default network, then enter Bubblewrap."""

import ctypes
import errno
import ipaddress
import json
import os
import platform
import resource
import select
import shutil
import signal
import socket
import subprocess as sp
import sys
import sysconfig
import tempfile
import time
from collections import deque
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
DIR = Path.cwd()
site_config = json.loads((DIR / "site.json").read_text())
PROG = Path(site_config["bwrap"]).expanduser()
PROBE = APP / "sandbox" / "probe.py"
BOOTSTRAP = APP / "sandbox" / "bootstrap.py"
PORTAL_PROBE = APP / "sandbox" / "portal_probe.py"
PROGRESS = APP / "sandbox" / "progress.py"
RANGE_DOWNLOAD = APP / "sandbox" / "range_download.py"
PROFILE = DIR / "profile.json"
DEFAULT_MAX_LOG_BYTES = 16 * 1024 * 1024
MAX_LOG_BYTES = site_config.get("max_log_bytes", DEFAULT_MAX_LOG_BYTES)
if (
    isinstance(MAX_LOG_BYTES, bool)
    or not isinstance(MAX_LOG_BYTES, int)
    or MAX_LOG_BYTES <= 0
):
    raise ValueError("max_log_bytes must be a positive integer")
BASE = {
    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
    "HOME": str(Path.home()),
}


def python_runtime():
    executable = Path(sys.executable).resolve()
    stdlib = Path(sysconfig.get_path("stdlib")).resolve()
    machine = platform.machine()
    multiarch = sysconfig.get_config_var("MULTIARCH") or f"{machine}-linux-gnu"
    return executable, stdlib, multiarch


def gcs_python_runtime():
    candidate = Path("/usr/bin/python3")
    if not candidate.is_file() or not os.access(candidate, os.X_OK):
        return None
    try:
        values = sp.check_output(
            [
                str(candidate),
                "-I",
                "-c",
                "import sys,sysconfig; print(sys.executable); "
                "print(sysconfig.get_path('stdlib')); "
                "print(f'{sys.version_info.major}.{sys.version_info.minor}')",
            ],
            text=True,
        ).splitlines()
        executable = Path(values[0])
        stdlib = Path(values[1])
        version = values[2]
        return executable.resolve(), stdlib.resolve(), version
    except (OSError, sp.SubprocessError, ValueError):
        return None


PYTHON, STDLIB, MULTIARCH = python_runtime()
GCS_RUNTIME = gcs_python_runtime()
LIBDIR = Path("/usr/lib") / MULTIARCH
HELPER_LIBDIR = DIR / "helper/usr/lib" / MULTIARCH
SYSTEM_PYTHON = "/opt/scholar-fetch/python/bin/" + PYTHON.name
SYSTEM_STDLIB = (
    "/opt/scholar-fetch/python/lib/python"
    + f"{sys.version_info.major}.{sys.version_info.minor}"
)
if GCS_RUNTIME:
    GCS_PYTHON = "/opt/scholar-fetch/gcs/python/bin/" + GCS_RUNTIME[0].name
    GCS_STDLIB = "/opt/scholar-fetch/gcs/python/lib/python" + GCS_RUNTIME[2]
else:
    GCS_PYTHON = None
    GCS_STDLIB = None
NFT = Path(shutil.which("nft", path=BASE["PATH"]) or "/usr/sbin/nft")


def adapter_path(service):
    if service not in ("gcs", "hf"):
        raise ValueError("bad adapter")
    return APP / (service + "_adapter.py")


def hf_prefix():
    return Path(site_config["hf_prefix"]).expanduser()


def hf_runtime_paths():
    prefix = hf_prefix()
    executable = prefix / "bin/python3"
    values = sp.check_output(
        [
            str(executable),
            "-I",
            "-c",
            "import site,sys,sysconfig; print(sys.executable); "
            "print(sysconfig.get_path('stdlib')); "
            "print(f'{sys.version_info.major}.{sys.version_info.minor}'); "
            "print(site.getsitepackages()[0]); "
            "print(sysconfig.get_config_var('MULTIARCH') or '')",
        ],
        text=True,
    ).splitlines()
    return (
        Path(values[0]).resolve(),
        Path(values[1]).resolve(),
        values[2],
        Path(values[3]).resolve(),
        values[4],
    )


LOG_TRUNCATED = b"\n[scholar-fetch: log truncated]\n"


class LogTail:
    def __init__(self, limit):
        if limit <= 0:
            raise ValueError("log limit must be positive")
        self.limit = limit
        self.chunks: deque[bytes] = deque()
        self.length = 0
        self.total = 0

    def write(self, chunk):
        if not chunk:
            return
        self.total += len(chunk)
        self.chunks.append(chunk)
        self.length += len(chunk)
        while self.length > self.limit:
            excess = self.length - self.limit
            first = self.chunks[0]
            if len(first) <= excess:
                self.chunks.popleft()
                self.length -= len(first)
            else:
                self.chunks.popleft()
                self.chunks.appendleft(first[excess:])
                self.length -= excess

    def value(self):
        tail = b"".join(self.chunks)
        if self.total <= self.limit:
            return tail
        if self.limit <= len(LOG_TRUNCATED):
            return LOG_TRUNCATED[: self.limit]
        keep = self.limit - len(LOG_TRUNCATED)
        return LOG_TRUNCATED + tail[-keep:]


def run_logged(cmd, log_path, timeout, pass_fds, limit=None):
    limit = MAX_LOG_BYTES if limit is None else limit
    log_path.write_bytes(b"")
    tail = LogTail(limit)
    proc = sp.Popen(
        cmd,
        pass_fds=pass_fds,
        stdin=sp.DEVNULL,
        stdout=sp.PIPE,
        stderr=sp.STDOUT,
        start_new_session=True,
    )
    stdout = proc.stdout
    if stdout is None:
        stop(proc)
        raise RuntimeError("无法捕获沙箱输出")
    deadline = None if timeout is None else time.monotonic() + timeout
    try:
        while True:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise sp.TimeoutExpired(cmd, timeout)
            ready, _, _ = select.select([stdout], [], [], remaining)
            if not ready:
                raise sp.TimeoutExpired(cmd, timeout)
            chunk = os.read(stdout.fileno(), 65536)
            if not chunk:
                break
            tail.write(chunk)
            try:
                sys.stderr.buffer.write(chunk)
                sys.stderr.buffer.flush()
            except (OSError, ValueError):
                pass
        remaining = None if deadline is None else max(0, deadline - time.monotonic())
        return proc.wait(timeout=remaining)
    except BaseException:
        stop(proc)
        raise
    finally:
        stdout.close()
        log_path.write_bytes(tail.value())


def stop(p):
    if p and p.poll() is None:
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            p.wait(2)
        except sp.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            p.wait()


def supervisor():
    r, w = os.pipe()
    close, keep = os.pipe()
    main = nat = None
    try:
        main = sp.Popen(
            [
                "/usr/bin/unshare",
                "-Urn",
                str(PYTHON),
                "-I",
                __file__,
                "inside",
                *sys.argv[1:],
            ],
            env={**BASE, "OUTSIDE_NET_NS": os.readlink("/proc/self/ns/net")},
            stdin=sp.PIPE,
            stdout=sp.PIPE,
            start_new_session=True,
        )
        main_stdout = main.stdout
        if main_stdout is None:
            raise RuntimeError("no netns")
        if (
            not select.select([main_stdout], [], [], 8)[0]
            or main_stdout.readline() != b"namespace ready\n"
        ):
            raise RuntimeError("no netns")
        nat = sp.Popen(
            [
                str(DIR / "helper/usr/bin/slirp4netns"),
                "-c",
                "--enable-sandbox",
                "--enable-seccomp",
                "--disable-host-loopback",
                "-r",
                str(w),
                "-e",
                str(close),
                str(main.pid),
                "tap0",
            ],
            env={
                **BASE,
                "LD_LIBRARY_PATH": str(HELPER_LIBDIR),
            },
            pass_fds=[w, close],
            stdin=sp.DEVNULL,
            stdout=sp.DEVNULL,
            stderr=sp.DEVNULL,
            start_new_session=True,
        )
        os.close(w)
        os.close(close)
        if not select.select([r], [], [], 8)[0] or os.read(r, 1) != b"1":
            raise RuntimeError("no NAT")
        os.close(r)
        data = main.communicate(
            input=b"go\n", timeout=None if sys.argv[1] == "fetch" else 75
        )[0]
        sys.stdout.buffer.write(data)
        sys.exit(main.returncode)
    finally:
        os.close(keep)
        stop(main)
        stop(nat)


def filt():
    lib = ctypes.CDLL("libseccomp.so.2")
    ptr = ctypes.c_void_p
    lib.seccomp_init.restype = ptr
    ctx = ptr(lib.seccomp_init(0x7FFF0000))
    if not ctx:
        raise RuntimeError("seccomp unavailable")
    for name in [
        "setns",
        "unshare",
        "mount",
        "umount2",
        "pivot_root",
        "chroot",
        "mount_setattr",
        "fsopen",
        "fsmount",
        "fsconfig",
        "open_tree",
        "move_mount",
        "ptrace",
        "process_vm_readv",
        "process_vm_writev",
        "bpf",
        "perf_event_open",
        "userfaultfd",
        "keyctl",
        "add_key",
        "request_key",
        "reboot",
        "init_module",
        "finit_module",
        "delete_module",
        "swapon",
        "swapoff",
        "kexec_load",
        "kexec_file_load",
        "io_uring_setup",
        "io_uring_enter",
        "io_uring_register",
        "open_by_handle_at",
        "name_to_handle_at",
        "clone3",
    ]:
        num = lib.seccomp_syscall_resolve_name(name.encode())
        err = errno.ENOSYS if name == "clone3" else errno.EPERM
        if num >= 0 and lib.seccomp_rule_add(ctx, 0x50000 | err, num, 0) != 0:
            raise RuntimeError(name)
    if hasattr(os, "memfd_create"):
        fd = os.memfd_create("rules")
    else:
        fd, rule_path = tempfile.mkstemp(prefix="scholar-seccomp-")
        os.unlink(rule_path)
    if lib.seccomp_export_bpf(ctx, fd):
        raise RuntimeError("seccomp")
    os.lseek(fd, 0, os.SEEK_SET)
    return fd


def nft_drop_packets() -> int:
    document = json.loads(
        sp.check_output(
            [str(NFT), "-j", "list", "chain", "inet", "limitnet", "output"],
            text=True,
        )
    )
    rules = []
    found_chain = False
    for item in document.get("nftables", []):
        chain = item.get("chain")
        if (
            chain
            and chain.get("family") == "inet"
            and chain.get("table") == "limitnet"
            and chain.get("name") == "output"
        ):
            found_chain = True
            rules.extend(chain.get("rule", []))
        rule = item.get("rule")
        if (
            rule
            and rule.get("family") == "inet"
            and rule.get("table") == "limitnet"
            and rule.get("chain") == "output"
        ):
            rules.append(rule)
    if found_chain:
        for rule in reversed(rules):
            expressions = rule.get("expr", [])
            if not any("drop" in expression for expression in expressions):
                continue
            for expression in expressions:
                counter = expression.get("counter")
                if counter is not None:
                    return int(counter["packets"])
    raise RuntimeError("nftables egress drop counter unavailable")


def check_egress() -> None:
    before = nft_drop_packets()
    try:
        with socket.create_connection(("192.0.2.1", 443), timeout=0.5):
            raise RuntimeError("unexpected egress")
    except ConnectionRefusedError as exc:
        raise RuntimeError("unexpected egress (connection refused)") from exc
    except OSError:
        pass
    if nft_drop_packets() <= before:
        raise RuntimeError("egress attempt did not increment nftables drop counter")


def inside():
    if os.readlink("/proc/self/ns/net") == os.environ["OUTSIDE_NET_NS"]:
        raise RuntimeError("Network namespace was not isolated")
    print("namespace ready", flush=True)
    if sys.stdin.readline() != "go\n":
        raise RuntimeError("NAT not ready")
    mode = sys.argv[2]
    ips = [ipaddress.IPv4Address(i) for i in sys.argv[3:]]
    if not (ips and all(x.is_global and not x.is_multicast for x in ips)):
        raise ValueError("public IPv4 only")
    addrs = ", ".join(map(str, ips))
    fw = """table inet limitnet {
    chain output {
        type filter hook output priority filter; policy drop;
        ip daddr { __ADDRESSES__ } tcp dport 443 counter accept
        counter drop
    }
    chain input {
        type filter hook input priority filter; policy drop;
        ip saddr { __ADDRESSES__ } tcp sport 443 ct state established counter accept
        counter drop
    }
    chain forward { type filter hook forward priority filter; policy drop; }
}
""".replace("__ADDRESSES__", addrs)
    sp.run(["nft", "-f", "-"], input=fw.encode(), check=True)
    if mode == "test":
        check_egress()
    sc = filt()
    # --share-net keeps this new firewalled namespace, never the host namespace.
    cmd = [
        str(PROG),
        "--unshare-all",
        "--unshare-user",
        "--share-net",
        "--disable-userns",
        "--new-session",
        "--die-with-parent",
        "--cap-drop",
        "ALL",
        "--uid",
        "0",
        "--gid",
        "0",
        "--hostname",
        "download-only",
        "--clearenv",
        "--setenv",
        "PATH",
        BASE["PATH"],
        "--setenv",
        "HOME",
        "/root",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--setenv",
        "NO_PROXY",
        "*",
        "--setenv",
        "no_proxy",
        "*",
        "--size",
        "67108864",
        "--tmpfs",
        "/",
        "--dev",
        "/dev",
        "--dir",
        "/home",
        "--dir",
        "/root",
        "--dir",
        "/tmp",
        "--dir",
        "/etc",
        "--dir",
        "/usr/local/share/ca-certificates",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/sbin",
        "/sbin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--chdir",
        "/tmp",
        "--seccomp",
        str(sc),
    ]
    cmd += [
        "--dir",
        "/opt/scholar-fetch/python/bin",
        "--dir",
        "/opt/scholar-fetch/python/lib",
    ]
    for p in [
        LIBDIR,
        Path("/usr/lib64"),
        Path("/usr/share/ca-certificates"),
        Path("/usr/sbin/update-ca-certificates"),
        Path("/proc/version"),
    ]:
        if p.exists():
            cmd += ["--ro-bind", str(p), str(p)]
    for f in [
        "basename",
        "cat",
        "chmod",
        "cp",
        "curl",
        "cut",
        "dash",
        "date",
        "dirname",
        "find",
        "grep",
        "ln",
        "ls",
        "mkdir",
        "mktemp",
        "mv",
        "openssl",
        "printf",
        "readlink",
        "realpath",
        "rm",
        "run-parts",
        "sed",
        "sort",
        "stat",
        "tail",
        "tr",
        "uname",
        "uniq",
        "wc",
        "xargs",
    ]:
        p = "/usr/bin/" + f
        cmd += ["--ro-bind", p, p]
    cmd += ["--ro-bind", str(PYTHON), SYSTEM_PYTHON]
    cmd += ["--ro-bind", str(STDLIB), SYSTEM_STDLIB]
    if GCS_RUNTIME and GCS_PYTHON and GCS_STDLIB:
        cmd += [
            "--dir",
            "/opt/scholar-fetch/gcs/python/bin",
            "--dir",
            "/opt/scholar-fetch/gcs/python/lib",
            "--ro-bind",
            str(GCS_RUNTIME[0]),
            GCS_PYTHON,
            "--ro-bind",
            str(GCS_RUNTIME[1]),
            GCS_STDLIB,
            "--setenv",
            "SCHOLAR_FETCH_GCS_PYTHON",
            GCS_PYTHON,
        ]
    cmd += ["--ro-bind", str(NFT), str(NFT)]
    cmd += ["--symlink", "dash", "/usr/bin/sh"]
    for p in [
        "/etc/ca-certificates.conf",
        "/etc/ssl/certs/ca-certificates.crt",
        "/usr/lib/os-release",
    ]:
        cmd += ["--ro-bind", p, "/seed/" + Path(p).name]
    cmd += ["--ro-bind", str(PROBE), "/probe.py"]
    cmd += ["--ro-bind", str(BOOTSTRAP), "/hf_bootstrap.py"]
    cmd += ["--ro-bind", str(PROFILE), "/profile.json"]
    if mode == "detect":
        cmd += [
            "--ro-bind",
            str(PORTAL_PROBE),
            "/portal_probe.py",
            "--bind",
            str(DIR / "portal.json"),
            "/portal.json",
        ]
    if mode in ("activate", "help", "version"):
        cmd += ["--ro-bind", str(DIR / "tool.bin"), "/scholartool"]
    elif mode == "fetch":
        cmd += ["--ro-bind", str(DIR / "selected.json"), "/request.json"]
        stage = Path((DIR / "output.path").read_text())
        service = json.loads((DIR / "selected.json").read_text())["service"]
        request_config = json.loads((DIR / "selected.json").read_text())
        adapter = Path(request_config.get("adapter_path") or adapter_path(service))
        if not adapter.is_file():
            raise ValueError(f"adapter not found: {adapter}")
        runtime = request_config.get(
            "adapter_runtime", "hf" if service == "hf" else "python"
        )
        cmd += [
            "--bind",
            str(stage),
            "/out",
            "--ro-bind",
            str(adapter),
            "/adapter.py",
            "--ro-bind",
            str(PROGRESS),
            "/progress.py",
            "--ro-bind",
            str(RANGE_DOWNLOAD),
            "/range_download.py",
        ]
        adapter_mount = request_config.get("adapter_mount_path")
        adapter_top_level = request_config.get("adapter_top_level")
        adapter_module = request_config.get("adapter_module")
        if adapter_mount and adapter_top_level and adapter_module:
            mount = Path(adapter_mount)
            if (
                not isinstance(adapter_top_level, str)
                or not adapter_top_level.isidentifier()
                or not isinstance(adapter_module, str)
                or not adapter_module
            ):
                raise ValueError("invalid adapter import metadata")
            destination = "/adapter-root/" + adapter_top_level
            if mount.is_dir():
                pass
            elif mount.is_file():
                destination += ".py"
            else:
                raise ValueError("adapter import root not found")
            cmd += ["--dir", "/adapter-root", "--ro-bind", str(mount), destination]
        if runtime == "hf":
            hf_python, hf_stdlib, _hf_version, hf_site, hf_multiarch = (
                hf_runtime_paths()
            )
            cmd += [
                "--ro-bind",
                str(hf_python),
                "/usr/bin/" + hf_python.name,
                "--ro-bind",
                str(hf_stdlib),
                "/usr/lib/python" + _hf_version,
            ]
            if hf_site.is_dir():
                cmd += ["--ro-bind", str(hf_site), "/runtime-site-packages"]
            if hf_multiarch:
                hf_libdir = Path("/usr/lib") / hf_multiarch
                if hf_libdir.is_dir() and str(hf_libdir) != str(LIBDIR):
                    cmd += ["--ro-bind", str(hf_libdir), str(hf_libdir)]
            py = hf_prefix()
            for name in ("libssl.so.3", "libcrypto.so.3", "libffi.so.8"):
                library = py / "lib" / name
                if library.is_file():
                    cmd += [
                        "--ro-bind",
                        str(library),
                        "/usr/lib/" + (hf_multiarch or MULTIARCH) + "/" + name,
                    ]
    elif mode not in ("test", "detect"):
        raise RuntimeError("bad mode")
    cmd += [SYSTEM_PYTHON, "-I", "-S", "/probe.py", mode, *map(str, ips)]
    for res, n in [
        (resource.RLIMIT_NPROC, 256),
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_NOFILE, 128),
        (resource.RLIMIT_CPU, 35),
        (resource.RLIMIT_AS, 1800 * 1024 * 1024),
        (resource.RLIMIT_FSIZE, 10 * 1024 * 1024),
    ]:
        if mode == "fetch" and res in (
            resource.RLIMIT_CPU,
            resource.RLIMIT_FSIZE,
            resource.RLIMIT_AS,
        ):
            continue
        resource.setrlimit(res, (n, n))
    log_limit = MAX_LOG_BYTES
    if mode != "fetch":
        log_limit = min(log_limit, 10 * 1024 * 1024)
    rc = run_logged(
        cmd,
        DIR / (mode + ".log"),
        None if mode == "fetch" else 60,
        [sc],
        log_limit,
    )
    sys.exit(rc)


if __name__ == "__main__":
    if sys.argv[1] == "inside":
        inside()
    else:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
        supervisor()
