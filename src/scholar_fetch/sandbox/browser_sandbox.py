"""Run an optional browser in an isolated user/network namespace.

The parent owns two process groups: the namespace supervisor (which execs the
browser command) and slirp4netns.  Credentials are written only to the
supervisor's stdin after the network firewall is installed.
"""

from __future__ import annotations

import ctypes
import ipaddress
import json
import math
import os
import select
import shutil
import signal
import subprocess as sp
import sys
import time
from pathlib import Path
from typing import IO, Mapping

_READY = b"namespace ready\n"
_GO = b"go\n"
_SETUP_FAILED = 125
_NAMESPACE_FAILED = 126


def _normalise_ips(values: list[str]) -> list[str]:
    if not values:
        raise ValueError("至少需要一个允许的 IPv4 地址")
    result: list[str] = []
    for value in values:
        try:
            address = str(ipaddress.IPv4Address(str(value)))
        except ipaddress.AddressValueError:
            raise ValueError("只允许有效的 IPv4 地址") from None
        if address not in result:
            result.append(address)
    return result


def _nft_script(portal_ips: list[str]) -> str:
    """Build a deny-by-default firewall for the allowed endpoints."""

    addresses = ", ".join(_normalise_ips(portal_ips))
    return (
        "table inet scholar_fetch {\n"
        " chain output {\n"
        "  type filter hook output priority filter; policy drop;\n"
        "  ct state established,related accept\n"
        f"  ip daddr {{ {addresses} }} tcp dport 443 accept\n"
        " }\n"
        " chain input {\n"
        "  type filter hook input priority filter; policy drop;\n"
        "  ct state established,related accept\n"
        " }\n"
        " chain forward {\n"
        "  type filter hook forward priority filter; policy drop;\n"
        " }\n"
        "}\n"
    )


def _install_firewall(nft: str | Path, portal_ips: list[str]) -> None:
    sp.run(
        [str(nft), "-f", "-"],
        input=_nft_script(portal_ips).encode("utf-8"),
        stdout=sp.DEVNULL,
        stderr=sp.DEVNULL,
        check=True,
    )


def _wait_for_go() -> bool:
    """Consume only the control bytes, leaving JSON stdin for the command."""

    data = bytearray()
    while len(data) < len(_GO):
        try:
            chunk = os.read(0, len(_GO) - len(data))
        except InterruptedError:
            continue
        if not chunk:
            return False
        data.extend(chunk)
    return data == _GO


def _namespace_changed() -> bool:
    outside = os.environ.get("OUTSIDE_NET_NS")
    return bool(outside) and os.readlink("/proc/self/ns/net") != outside


def _slirp_helper_main(argv: list[str]) -> int:
    """Keep a root-mapped user/net namespace alive for slirp only."""

    if len(argv) != 1:
        return 2
    try:
        ready_fd = int(argv[0])
        os.write(ready_fd, b"1")
        os.close(ready_fd)
    except (OSError, ValueError):
        return 1
    while True:
        time.sleep(3600)


def _start_slirp_helper() -> sp.Popen[bytes]:
    """Create the namespace slirp sandboxes itself in, never the browser."""

    unshare = os.environ.get("SCHOLAR_FETCH_UNSHARE", "/usr/bin/unshare")
    ready_r, ready_w = os.pipe()
    helper: sp.Popen[bytes] | None = None
    try:
        helper = sp.Popen(
            [
                unshare,
                "-U",
                "-n",
                "--map-user=0",
                "--map-group=0",
                "--keep-caps",
                sys.executable,
                "-I",
                str(Path(__file__).resolve()),
                "--slirp-helper",
                str(ready_w),
            ],
            pass_fds=(ready_w,),
            stdin=sp.DEVNULL,
            stdout=sp.DEVNULL,
            stderr=sp.DEVNULL,
        )
        os.close(ready_w)
        ready_w = -1
        if os.read(ready_r, 1) != b"1":
            raise OSError("slirp helper did not become ready")
        return helper
    except BaseException:
        if helper is not None:
            try:
                helper.kill()
                helper.wait(timeout=1)
            except (OSError, sp.SubprocessError):
                pass
        raise
    finally:
        if ready_w >= 0:
            try:
                os.close(ready_w)
            except OSError:
                pass
        try:
            os.close(ready_r)
        except OSError:
            pass


def _join_network_namespace(pid: int) -> None:
    """Join the helper-owned netns while retaining the non-root UID."""

    libc = ctypes.CDLL(None, use_errno=True)
    netns_fd = os.open(f"/proc/{pid}/ns/net", os.O_RDONLY)
    try:
        if libc.setns(netns_fd, 0x40000000) != 0:  # CLONE_NEWNET
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
    finally:
        os.close(netns_fd)


def _inside_main(argv: list[str]) -> int:
    if len(argv) < 4 or argv[0] != "--inside":
        return 2
    try:
        values = json.loads(argv[2])
        if not isinstance(values, list) or not all(
            isinstance(value, str) for value in values
        ):
            return 2
        portal_ips = _normalise_ips(values)
        command = argv[3:]
        if not command:
            return 2
    except (TypeError, ValueError):
        return 2

    helper: sp.Popen[bytes] | None = None
    try:
        helper = _start_slirp_helper()
        sys.stdout.buffer.write(_READY)
        sys.stdout.buffer.write(f"{helper.pid}\n".encode("ascii"))
        sys.stdout.buffer.flush()
        if not _wait_for_go():
            return 2
        _join_network_namespace(helper.pid)
        if not _namespace_changed():
            return _NAMESPACE_FAILED
        _install_firewall(argv[1], portal_ips)
        os.execvpe(command[0], command, os.environ)
    except (OSError, ValueError, sp.SubprocessError):
        # Never include command arguments or child output here: arguments are
        # credential-adjacent and stderr may be retained by a caller.
        try:
            sys.stderr.write("namespace setup failed\n")
            sys.stderr.flush()
        except (OSError, ValueError):
            pass
        return _SETUP_FAILED
    finally:
        # execvpe replaces this process on success, so this only runs on a
        # setup failure.  The parent also kills the whole process group.
        if helper is not None:
            try:
                helper.kill()
                helper.wait(timeout=1)
            except (OSError, sp.SubprocessError):
                pass
    return 0


def _find_executable(
    value: str | Path, label: str, env: Mapping[str, str]
) -> Path | None:
    path = Path(value).expanduser()
    if not path.is_absolute():
        found = shutil.which(str(path), path=env.get("PATH"))
        if found:
            path = Path(found)
    if path.is_file() and os.access(path, os.X_OK):
        return path
    return None


def _remaining(deadline: float, command: list[str], timeout: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise sp.TimeoutExpired(command, timeout)
    return remaining


def _wait_namespace_ready(
    stream: IO[bytes], deadline: float, command: list[str], timeout: float
) -> bool:
    data = bytearray()
    while len(data) < len(_READY):
        remaining = _remaining(deadline, command, timeout)
        try:
            readable, _, _ = select.select([stream], [], [], remaining)
        except InterruptedError:
            continue
        if not readable:
            raise sp.TimeoutExpired(command, timeout)
        try:
            chunk = os.read(stream.fileno(), len(_READY) - len(data))
        except InterruptedError:
            continue
        if not chunk:
            return False
        data.extend(chunk)
    return data == _READY


def _read_namespace_pid(
    stream: IO[bytes], deadline: float, command: list[str], timeout: float
) -> int:
    data = bytearray()
    while not data.endswith(b"\n"):
        if len(data) >= 32:
            raise ValueError("invalid namespace helper pid")
        remaining = _remaining(deadline, command, timeout)
        try:
            readable, _, _ = select.select([stream], [], [], remaining)
        except InterruptedError:
            continue
        if not readable:
            raise sp.TimeoutExpired(command, timeout)
        try:
            chunk = os.read(stream.fileno(), 1)
        except InterruptedError:
            continue
        if not chunk:
            raise ValueError("missing namespace helper pid")
        data.extend(chunk)
    pid = int(data)
    if pid <= 0:
        raise ValueError("invalid namespace helper pid")
    return pid


def _wait_slirp_ready(
    ready_fd: int, deadline: float, command: list[str], timeout: float
) -> bool:
    while True:
        remaining = _remaining(deadline, command, timeout)
        try:
            readable, _, _ = select.select([ready_fd], [], [], remaining)
        except InterruptedError:
            continue
        if not readable:
            raise sp.TimeoutExpired(command, timeout)
        try:
            # EOF means slirp closed the ready fd without reporting success.
            return os.read(ready_fd, 1) == b"1"
        except InterruptedError:
            continue


def _kill_process_group(proc: sp.Popen[bytes] | None) -> None:
    if proc is None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def _reap(proc: sp.Popen[bytes] | None) -> None:
    if proc is None:
        return
    try:
        proc.communicate(timeout=1)
    except Exception:
        try:
            proc.wait(timeout=1)
        except Exception:
            pass


def _close_streams(proc: sp.Popen[bytes] | None) -> None:
    if proc is None:
        return
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                pass


def _cleanup(main: sp.Popen[bytes] | None, nat: sp.Popen[bytes] | None) -> None:
    # Kill the namespace group first so no browser traffic can continue while
    # slirp is being reaped.  Killing an already-exited leader also cleans up
    # any children it left in the same process group.
    _kill_process_group(main)
    _kill_process_group(nat)
    _reap(main)
    _reap(nat)
    _close_streams(main)
    _close_streams(nat)


def _close_fd(fd: int | None) -> None:
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass


def run(
    command: list[str],
    options: dict,
    work: Path,
    portal_ips: list[str],
    timeout: float,
    env: dict[str, str],
    slirp4netns: str | Path,
    nft: str | Path = "/usr/sbin/nft",
    unshare: str | Path = "/usr/bin/unshare",
) -> tuple[bytes, bytes]:
    """Run ``command`` with only ``portal_ips`` TCP/443 egress.

    Dependency and namespace setup failures are reported as ``ConfigError``.
    A command timeout remains ``subprocess.TimeoutExpired`` so the provider can
    preserve its existing user-facing timeout handling.
    """

    from ..errors import ConfigError

    if not command or not all(isinstance(item, str) and item for item in command):
        raise ConfigError("浏览器认证命令无效")
    work = Path(work)
    if not work.is_dir():
        raise ConfigError("浏览器认证工作目录不存在")
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        raise ConfigError("浏览器认证超时必须是数字") from None
    if not math.isfinite(timeout) or timeout <= 0:
        raise ConfigError("浏览器认证超时必须大于零")
    try:
        portal_ips = _normalise_ips(portal_ips)
    except ValueError as exc:
        raise ConfigError(str(exc)) from None
    try:
        payload = json.dumps(options).encode("utf-8")
    except (TypeError, ValueError):
        raise ConfigError("浏览器认证选项无法序列化") from None

    child_env = dict(env)
    try:
        child_env["OUTSIDE_NET_NS"] = os.readlink("/proc/self/ns/net")
    except OSError as exc:
        raise ConfigError("无法读取宿主网络命名空间") from exc
    unshare_path = _find_executable(unshare, "unshare", child_env)
    nft_path = _find_executable(nft, "nft", child_env)
    slirp_path = _find_executable(slirp4netns, "slirp4netns", child_env)
    for label, path, value in (
        ("unshare", unshare_path, unshare),
        ("nft", nft_path, nft),
        ("slirp4netns", slirp_path, slirp4netns),
    ):
        if path is None:
            raise ConfigError(f"缺少可执行依赖 {label}: {value}")
    child_env["SCHOLAR_FETCH_UNSHARE"] = str(unshare_path)

    supervisor_command = [
        str(unshare_path),
        "-U",
        "-n",
        "--map-current-user",
        "--keep-caps",
        sys.executable,
        "-I",
        str(Path(__file__).resolve()),
        "--inside",
        str(nft_path),
        json.dumps(portal_ips),
        *command,
    ]
    deadline = time.monotonic() + timeout
    main: sp.Popen[bytes] | None = None
    nat: sp.Popen[bytes] | None = None
    ready_r: int | None = None
    ready_w: int | None = None
    exit_r: int | None = None
    exit_w: int | None = None
    try:
        try:
            main = sp.Popen(
                supervisor_command,
                cwd=work,
                env=child_env,
                stdin=sp.PIPE,
                stdout=sp.PIPE,
                stderr=sp.PIPE,
                start_new_session=True,
                bufsize=0,
            )
        except OSError as exc:
            raise ConfigError("无法启动 unshare 网络命名空间") from exc
        if main.stdout is None or main.stdin is None:
            raise ConfigError("无法建立命名空间控制通道")
        if not _wait_namespace_ready(
            main.stdout, deadline, supervisor_command, timeout
        ):
            raise ConfigError("无法启动隔离网络命名空间，请检查用户命名空间支持")
        try:
            slirp_target_pid = _read_namespace_pid(
                main.stdout, deadline, supervisor_command, timeout
            )
        except ValueError as exc:
            raise ConfigError("隔离网络命名空间未返回 slirp helper") from exc

        try:
            ready_r, ready_w = os.pipe()
            exit_r, exit_w = os.pipe()
        except OSError as exc:
            raise ConfigError("无法建立 slirp4netns 控制通道") from exc
        slirp_command = [
            str(slirp_path),
            "--configure",
            "--disable-host-loopback",
            "--enable-sandbox",
            "--enable-seccomp",
            "--ready-fd",
            str(ready_w),
            "--exit-fd",
            str(exit_r),
            str(slirp_target_pid),
            "tap0",
        ]
        try:
            nat = sp.Popen(
                slirp_command,
                cwd=work,
                env=child_env,
                pass_fds=(ready_w, exit_r),
                stdin=sp.DEVNULL,
                stdout=sp.DEVNULL,
                stderr=sp.DEVNULL,
                start_new_session=True,
                bufsize=0,
            )
        except OSError as exc:
            raise ConfigError("无法启动 slirp4netns") from exc
        _close_fd(ready_w)
        ready_w = None
        _close_fd(exit_r)
        exit_r = None
        # Keep exit_w open in the parent until cleanup.  slirp watches the
        # read end for EOF, so an unexpected parent exit also stops slirp.
        if not _wait_slirp_ready(ready_r, deadline, slirp_command, timeout):
            raise ConfigError("slirp4netns 未能连接隔离网络命名空间")

        try:
            main.stdin.write(_GO)
            main.stdin.flush()
        except (OSError, ValueError) as exc:
            raise ConfigError("无法放行隔离认证环境") from exc
        stdout, stderr = main.communicate(
            input=payload, timeout=_remaining(deadline, supervisor_command, timeout)
        )
        if main.returncode == _SETUP_FAILED:
            raise ConfigError("无法配置隔离认证网络防火墙")
        if main.returncode == _NAMESPACE_FAILED:
            raise ConfigError("浏览器认证网络命名空间隔离失败")
        if main.returncode == 127:
            raise ConfigError("无法启动浏览器认证命令")
        if main.returncode:
            raise sp.CalledProcessError(
                main.returncode,
                command,
                output=stdout,
                stderr=stderr,
            )
        return stdout, stderr
    finally:
        _cleanup(main, nat)
        _close_fd(ready_r)
        _close_fd(ready_w)
        _close_fd(exit_r)
        _close_fd(exit_w)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--slirp-helper"]:
        raise SystemExit(_slirp_helper_main(sys.argv[2:]))
    raise SystemExit(_inside_main(sys.argv[1:]))
