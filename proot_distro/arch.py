import os
import subprocess
import sys

from proot_distro.constants import PREFIX, PROOT_DISTRO_X64_EMULATOR, INSTALLED_ROOTFS_DIR
from proot_distro.colors import C, msg


def get_device_cpu_arch() -> str:
    machine = os.uname().machine
    if machine in ("armv7l", "armv8l"):
        return "arm"
    return machine


def get_distro_arch_override() -> str:
    return os.environ.get("DISTRO_ARCH", "")


def supports_32bit() -> bool:
    try:
        result = subprocess.run(["lscpu"], capture_output=True, text=True)
        if "CPU op-mode" in result.stdout:
            return "32-bit" in result.stdout
    except Exception:
        pass
    return True


def detect_installed_arch(distro_name: str) -> str:
    """Detect CPU architecture of an installed distro by reading ELF headers."""
    root = os.path.join(INSTALLED_ROOTFS_DIR, distro_name)
    candidates = [
        "/usr/bin/bash", "/usr/bin/sh", "/usr/bin/su", "/usr/bin/busybox",
        f"/data/data/com.termux/files/usr/bin/bash",
        "/bin/bash", "/bin/sh", "/bin/su", "/bin/busybox",
    ]
    for rel in candidates:
        path = root + rel
        try:
            with open(path, "rb") as fh:
                header = fh.read(5)
            if header[:4] != b"\x7fELF":
                continue
            out = subprocess.check_output(["file", "-L", path],
                                          stderr=subprocess.DEVNULL).decode()
            if "ARM aarch64" in out:
                return "aarch64"
            if "ARM" in out and "aarch64" not in out:
                return "arm"
            if "UCB RISC-V" in out:
                return "riscv64"
            if "Intel 80386" in out:
                return "i686"
            if "x86-64" in out:
                return "x86_64"
        except OSError:
            continue
    return "unknown"


# ---------------------------------------------------------------------------
# QEMU / CPU emulator helpers
# ---------------------------------------------------------------------------

_QEMU_BINS = {
    "aarch64": f"{PREFIX}/bin/qemu-aarch64",
    "arm":     f"{PREFIX}/bin/qemu-arm",
    "i686":    f"{PREFIX}/bin/qemu-i386",
    "riscv64": f"{PREFIX}/bin/qemu-riscv64",
    "x86_64":  f"{PREFIX}/bin/qemu-x86_64",
}
_BLINK_BIN = f"{PREFIX}/bin/blink"

_QEMU_PKGS = {
    "aarch64": "qemu-user-aarch64",
    "arm":     "qemu-user-arm",
    "i686":    "qemu-user-i386",
    "riscv64": "qemu-user-riscv64",
    "x86_64":  "qemu-user-x86-64",
}


def get_emulator_args(distro_arch: str, device_arch: str) -> list:
    """Return proot -q <emulator> args, or [] if no emulation needed."""
    if distro_arch == device_arch:
        return []

    need_emu = True
    # 64-bit host can run 32-bit guest natively.
    if distro_arch == "arm" and device_arch == "aarch64" and supports_32bit():
        need_emu = False
    if distro_arch == "i686" and device_arch == "x86_64":
        need_emu = False

    if not need_emu:
        return []

    if distro_arch == "x86_64":
        if PROOT_DISTRO_X64_EMULATOR == "BLINK":
            emu_path = _BLINK_BIN
        else:
            emu_path = _QEMU_BINS.get("x86_64", "")
    else:
        emu_path = _QEMU_BINS.get(distro_arch, "")

    if not emu_path:
        msg()
        msg(f"{C['BRED']}Error: DISTRO_ARCH has unknown value '{C['YELLOW']}{distro_arch}{C['BRED']}'. "
            f"Valid values are: aarch64, arm, i686, riscv64, x86_64.{C['RST']}")
        msg()
        sys.exit(1)

    if not os.path.isfile(emu_path) or not os.access(emu_path, os.X_OK):
        if distro_arch == "x86_64" and PROOT_DISTRO_X64_EMULATOR == "BLINK":
            pkg = "blink"
        else:
            pkg = _QEMU_PKGS.get(distro_arch, f"qemu-user-{distro_arch}")
        msg()
        msg(f"{C['BRED']}Error: package '{C['YELLOW']}{pkg}{C['BRED']}' is not installed.{C['RST']}")
        msg()
        sys.exit(1)

    args = ["-q", emu_path]
    # Extra bindings needed for QEMU to locate Android system libraries.
    for path in ("/apex", "/linkerconfig/ld.config.txt",
                 f"{PREFIX}", "/system", "/vendor",
                 "/plat_property_contexts", "/property_contexts"):
        if os.path.exists(path):
            args += [f"--bind={path}"]
    return args
