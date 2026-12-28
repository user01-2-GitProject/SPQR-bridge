"""Standard-library-only worker bootstrap executed inside bubblewrap."""

import os

_KEYRING_FILTER = r"""
def deny_keyring_syscalls():
    seccomp = ctypes.CDLL("libseccomp.so.2")
    seccomp.seccomp_init.argtypes = (ctypes.c_uint32,)
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_syscall_resolve_name.argtypes = (ctypes.c_char_p,)
    seccomp.seccomp_rule_add.argtypes = (
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint,
    )
    seccomp.seccomp_load.argtypes = (ctypes.c_void_p,)
    seccomp.seccomp_release.argtypes = (ctypes.c_void_p,)
    seccomp.seccomp_release.restype = None
    context = seccomp.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
    if not context:
        raise RuntimeError("confinement unavailable: seccomp initialization failed")
    try:
        deny = 0x00050000 | errno.EPERM  # SCMP_ACT_ERRNO(EPERM)
        for name in (b"keyctl", b"add_key", b"request_key"):
            number = seccomp.seccomp_syscall_resolve_name(name)
            if number < 0 or seccomp.seccomp_rule_add(context, deny, number, 0) != 0:
                raise RuntimeError("confinement unavailable: seccomp keyring rule failed")
        if seccomp.seccomp_load(context) != 0:
            raise RuntimeError("confinement unavailable: seccomp load failed")
    finally:
        seccomp.seccomp_release(context)
"""


_BOOTSTRAP = r"""
import ctypes
import errno
import json
import os
import platform
import resource
import shutil
import stat
import sys
from pathlib import Path

for name in os.listdir("/proc/self/fd"):
    if int(name) > 2:
        try:
            os.close(int(name))
        except OSError:
            pass  # The descriptor used to list /proc/self/fd is already closed.

system = ctypes.CDLL(None, use_errno=True)
if platform.machine() not in ("x86_64", "aarch64"):
    raise SystemExit("confinement unavailable: unsupported Landlock syscall architecture")
if system.syscall(444, 0, 0, 1) < 9:
    raise SystemExit("confinement unavailable: Landlock ABI 9 required")

def checked(result):
    if result < 0:
        raise OSError(ctypes.get_errno(), "Landlock setup failed")
    return result

resolve_unix = 1 << 16
abstract_unix_and_signal = 3
ruleset = (ctypes.c_uint64 * 3)(resolve_unix, 0, abstract_unix_and_signal)
fd = checked(system.syscall(444, ctypes.byref(ruleset), ctypes.sizeof(ruleset), 0))
socket = Path("/run/spqr-job/socket")
if socket.exists():
    info = socket.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SystemExit("confinement unavailable: invalid job socket")
    class PathRule(ctypes.Structure):
        _pack_ = 1
        _layout_ = "ms"
        _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]
    directory = os.open(socket.parent, os.O_PATH | os.O_DIRECTORY)
    rule = PathRule(resolve_unix, directory)
    checked(system.syscall(445, fd, 1, ctypes.byref(rule), 0))
    os.close(directory)
checked(system.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
checked(system.syscall(446, fd, 0))
os.close(fd)

""" + _KEYRING_FILTER + r"""
deny_keyring_syscalls()

resource.setrlimit(resource.RLIMIT_CORE, (1, 1))
os.umask(0o077)
Path(os.environ["CODEX_HOME"]).mkdir(parents=True, exist_ok=True)
configuration = sys.argv[1]
if configuration == "omp":
    Path("/run/spqr-omp-config.json").write_text('{"mcp":{"enableProjectConfig":false,"shared":false}}')
    if socket.exists():
        agent_dir = Path(os.environ["PI_CODING_AGENT_DIR"])
        agent_dir.mkdir(parents=True, exist_ok=True)
        executable = sys.argv[2]
        loader = sys.argv[3]
        server = {"command": executable, "args": ["-I", "-c", loader, "--socket", str(socket)]}
        (agent_dir / "mcp.json").write_text(json.dumps({"mcpServers": {"spqr-bridge": server}}))
command_at = 4 if configuration == "omp" else 2
for seed in Path("/run/spqr-seed").iterdir():
    destination = Path(os.environ["HOME"]) / seed.name.replace("@", "/")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(seed, destination)
os.execv(sys.argv[command_at], sys.argv[command_at:])
"""

PRIVATE_NETWORKS = ("10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
                    "192.168.0.0/16")
DNS_ADDRESS = "169.254.1.1"
GATEWAY = "192.0.2.1"
NETWORK_SETUP = "\n".join((
    "set -e",
    *(f"/usr/bin/ip route add unreachable {network}" for network in PRIVATE_NETWORKS),
    f"/usr/bin/ip route add {DNS_ADDRESS} via {GATEWAY}",
    'exec "$@" 9<<EOF',
    f"nameserver {DNS_ADDRESS}",
    "EOF",
    "",
))


def internet_only(command: list[str]) -> list[str]:
    for program in (command[0], "/usr/bin/pasta", "/usr/bin/ip", "/usr/bin/setpriv"):
        if not os.access(program, os.X_OK):
            raise ValueError(f"{program} is required to confine jobs")
    return [
        "/usr/bin/setpriv", "--pdeathsig", "KILL",
        "/usr/bin/pasta", "--quiet", "-4", "--config-net", "-a", "192.0.2.2", "-n", "24", "-g", GATEWAY,
        "--no-map-gw", "--dns-forward", DNS_ADDRESS, "-t", "none", "-u", "none", "-T", "none", "-U", "none",
        "--", "/bin/sh", "-c", NETWORK_SETUP, "sh", *command,
    ]
