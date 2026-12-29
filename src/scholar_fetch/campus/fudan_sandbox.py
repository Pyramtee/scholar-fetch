"""Compatibility wrapper for the generic browser authentication sandbox."""

from ..sandbox.browser_sandbox import *  # noqa: F403
from ..sandbox.browser_sandbox import (  # noqa: F401
    _GO as _GO,
    _NAMESPACE_FAILED as _NAMESPACE_FAILED,
    _READY as _READY,
    _SETUP_FAILED as _SETUP_FAILED,
    _cleanup as _cleanup,
    _close_fd as _close_fd,
    _close_streams as _close_streams,
    _find_executable as _find_executable,
    _inside_main as _inside_main,
    _install_firewall as _install_firewall,
    _join_network_namespace as _join_network_namespace,
    _kill_process_group as _kill_process_group,
    _namespace_changed as _namespace_changed,
    _nft_script as _nft_script,
    _normalise_ips as _normalise_ips,
    _read_namespace_pid as _read_namespace_pid,
    _reap as _reap,
    _remaining as _remaining,
    _slirp_helper_main as _slirp_helper_main,
    _start_slirp_helper as _start_slirp_helper,
    _wait_for_go as _wait_for_go,
    _wait_namespace_ready as _wait_namespace_ready,
    _wait_slirp_ready as _wait_slirp_ready,
    os as os,
    run as run,
    sp as sp,
    sys as sys,
)

if __name__ == "__main__":
    if sys.argv[1:2] == ["--slirp-helper"]:
        raise SystemExit(_slirp_helper_main(sys.argv[2:]))
    raise SystemExit(_inside_main(sys.argv[1:]))
