#!/usr/bin/env python3
"""
PRoot-Distro - manage Linux proot containers on Termux.

Originally created by Sylirre <sylirre@termux.dev> for Termux project.
Rewritten in Python with Claude Code (https://claude.ai/code).

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.
"""

import argparse
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

try:
    import yaml
except ImportError:
    print("Error: PyYAML is required. Install with: pip install pyyaml", file=sys.stderr)
    sys.exit(1)

PROGRAM_VERSION = "5.0.0"
PROGRAM_NAME = os.path.basename(os.path.realpath(sys.argv[0]))

os.umask(0o022)

# Keep LD_PRELOAD for restoring after proot invocations.
_SAVED_LD_PRELOAD = os.environ.get("LD_PRELOAD", "")

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

PREFIX = os.environ.get("PREFIX", "/data/data/com.termux/files/usr")
TERMUX_HOME = os.environ.get("HOME", "/data/data/com.termux/files/home")
TERMUX_APP_PACKAGE = os.environ.get("TERMUX_APP_PACKAGE", "com.termux")

DISTRO_CONFIGS_DIR = os.path.join(PREFIX, "etc", "proot-distro")
RUNTIME_DIR = os.path.join(PREFIX, "var", "lib", "proot-distro")
DOWNLOAD_CACHE_DIR = os.path.join(RUNTIME_DIR, "dlcache")
INSTALLED_ROOTFS_DIR = os.path.join(RUNTIME_DIR, "installed-rootfs")

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------

DEFAULT_PRIMARY_NS = "8.8.8.8"
DEFAULT_SECONDARY_NS = "8.8.4.4"
DEFAULT_PATH_ENV = (
    "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    ":/usr/local/games:/usr/games"
    f":{PREFIX}/bin:/system/bin:/system/xbin"
)
DEFAULT_FAKE_KERNEL_RELEASE = "6.17.0-PRoot-Distro"
DEFAULT_FAKE_KERNEL_VERSION = "#1 SMP PREEMPT_DYNAMIC Fri, 10 Oct 2025 00:00:00 +0000"

PROOT_DISTRO_X64_EMULATOR = os.environ.get("PROOT_DISTRO_X64_EMULATOR", "QEMU")

# ---------------------------------------------------------------------------
# Terminal colors
# ---------------------------------------------------------------------------

def _init_colors() -> dict:
    if sys.stderr.isatty() and not os.environ.get("PROOT_DISTRO_FORCE_NO_COLORS") \
            and shutil.which("tput"):
        try:
            def t(*args):
                return subprocess.check_output(
                    ["tput"] + [str(a) for a in args],
                    stderr=subprocess.DEVNULL,
                ).decode()
            rst = t("sgr0")
            colors = {
                "RST":     rst,
                "RED":     rst + t("setaf", 1),
                "BRED":    rst + t("bold") + t("setaf", 1),
                "GREEN":   rst + t("setaf", 2),
                "YELLOW":  rst + t("setaf", 3),
                "BYELLOW": rst + t("bold") + t("setaf", 3),
                "BLUE":    rst + t("setaf", 4),
                "CYAN":    rst + t("setaf", 6),
                "BCYAN":   rst + t("bold") + t("setaf", 6),
                "ICYAN":   rst + t("sitm") + t("setaf", 6),
            }
            return colors
        except Exception:
            pass
    return {k: "" for k in ("RST","RED","BRED","GREEN","YELLOW","BYELLOW","BLUE","CYAN","BCYAN","ICYAN")}

C = _init_colors()


def msg(*args):
    print(*args, file=sys.stderr)


def show_version():
    msg(f"{C['ICYAN']}Proot-Distro v{PROGRAM_VERSION} by Termux (@sylirre).{C['RST']}")


# ---------------------------------------------------------------------------
# Distribution config
# ---------------------------------------------------------------------------

@dataclass
class ArchEntry:
    arch: str
    url: str
    checksum: str = ""


@dataclass
class DistroConfig:
    alias: str
    config_path: str
    name: str
    version: str
    architectures: list  # list[ArchEntry]
    description: str = ""
    post_install_automation: str = ""
    tarball_strip: int = 0


def _parse_arch_entries(raw: list) -> list:
    entries = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError(f"Expected a mapping in architectures list, got {type(item).__name__}")
        checksum = str(item.get("checksum", ""))
        for key, value in item.items():
            if key == "checksum":
                continue
            entries.append(ArchEntry(arch=str(key), url=str(value), checksum=checksum))
            break
    return entries


def load_config(path: str, alias: str) -> DistroConfig:
    with open(path) as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError("Config file does not contain a YAML mapping")
    return DistroConfig(
        alias=alias,
        config_path=path,
        name=str(data.get("name", alias)),
        version=str(data.get("version", "")),
        architectures=_parse_arch_entries(data.get("architectures", [])),
        description=str(data.get("description", "")),
        post_install_automation=str(data.get("post_install_automation", "") or ""),
        tarball_strip=int(data.get("tarball_strip", 0)),
    )


def discover_configs() -> dict:
    """Return {alias: DistroConfig} for all YAML configs in DISTRO_CONFIGS_DIR.

    Files ending in '.override.yaml' take precedence over '.yaml' files with
    the same alias (they shadow the package-managed config).
    """
    if not os.path.isdir(DISTRO_CONFIGS_DIR):
        return {}

    # Collect all files; override files replace base files for the same alias.
    base: dict = {}
    override: dict = {}
    for fname in os.listdir(DISTRO_CONFIGS_DIR):
        full = os.path.join(DISTRO_CONFIGS_DIR, fname)
        if not os.path.isfile(full):
            continue
        if fname.endswith(".override.yaml"):
            alias = fname[: -len(".override.yaml")]
            override[alias] = full
        elif fname.endswith(".yaml"):
            alias = fname[: -len(".yaml")]
            base[alias] = full

    configs: dict = {}
    all_aliases = set(base) | set(override)
    for alias in sorted(all_aliases):
        path = override.get(alias, base.get(alias, ""))
        try:
            configs[alias] = load_config(path, alias)
        except Exception as exc:
            msg(f"{C['BRED']}Warning: failed to load config for '{alias}': {exc}{C['RST']}")
    return configs


def config_file_for_alias(alias: str) -> str:
    """Return the active config file path for *alias*, or empty string."""
    for ext in (".override.yaml", ".yaml"):
        p = os.path.join(DISTRO_CONFIGS_DIR, alias + ext)
        if os.path.isfile(p):
            return p
    return ""


# ---------------------------------------------------------------------------
# CPU architecture helpers
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# Fake /proc and /sys data
# ---------------------------------------------------------------------------

_FAKE_LOADAVG = "0.12 0.07 0.02 2/165 765\n"

_FAKE_STAT = """\
cpu  1957 0 2877 93280 262 342 254 87 0 0
cpu0 31 0 226 12027 82 10 4 9 0 0
cpu1 45 0 664 11144 21 263 233 12 0 0
cpu2 494 0 537 11283 27 10 3 8 0 0
cpu3 359 0 234 11723 24 26 5 7 0 0
cpu4 295 0 268 11772 10 12 2 12 0 0
cpu5 270 0 251 11833 15 3 1 10 0 0
cpu6 430 0 520 11386 30 8 1 12 0 0
cpu7 30 0 172 12108 50 8 1 13 0 0
intr 127541 38 290 0 0 0 0 4 0 1 0 0 25329 258 0 5777 277 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0
ctxt 140223
btime 1680020856
processes 772
procs_running 2
procs_blocked 0
softirq 75663 0 5903 6 25375 10774 0 243 11685 0 21677
"""

_FAKE_UPTIME = "124.08 932.80\n"

_FAKE_VMSTAT = """\
nr_free_pages 1743136
nr_zone_inactive_anon 179281
nr_zone_active_anon 7183
nr_zone_inactive_file 22858
nr_zone_active_file 51328
nr_zone_unevictable 642
nr_zone_write_pending 0
nr_mlock 0
nr_bounce 0
nr_zspages 0
nr_free_cma 0
numa_hit 1259626
numa_miss 0
numa_foreign 0
numa_interleave 720
numa_local 1259626
numa_other 0
nr_inactive_anon 179281
nr_active_anon 7183
nr_inactive_file 22858
nr_active_file 51328
nr_unevictable 642
nr_slab_reclaimable 8091
nr_slab_unreclaimable 7804
nr_isolated_anon 0
nr_isolated_file 0
workingset_nodes 0
workingset_refault_anon 0
workingset_refault_file 0
workingset_activate_anon 0
workingset_activate_file 0
workingset_restore_anon 0
workingset_restore_file 0
workingset_nodereclaim 0
nr_anon_pages 7723
nr_mapped 8905
nr_file_pages 253569
nr_dirty 0
nr_writeback 0
nr_writeback_temp 0
nr_shmem 178741
nr_shmem_hugepages 0
nr_shmem_pmdmapped 0
nr_file_hugepages 0
nr_file_pmdmapped 0
nr_anon_transparent_hugepages 1
nr_vmscan_write 0
nr_vmscan_immediate_reclaim 0
nr_dirtied 0
nr_written 0
nr_throttled_written 0
nr_kernel_misc_reclaimable 0
nr_foll_pin_acquired 0
nr_foll_pin_released 0
nr_kernel_stack 2780
nr_page_table_pages 344
nr_sec_page_table_pages 0
nr_swapcached 0
pgpromote_success 0
pgpromote_candidate 0
nr_dirty_threshold 356564
nr_dirty_background_threshold 178064
pgpgin 890508
pgpgout 0
pswpin 0
pswpout 0
pgalloc_dma 272
pgalloc_dma32 261
pgalloc_normal 1328079
pgalloc_movable 0
pgalloc_device 0
allocstall_dma 0
allocstall_dma32 0
allocstall_normal 0
allocstall_movable 0
allocstall_device 0
pgskip_dma 0
pgskip_dma32 0
pgskip_normal 0
pgskip_movable 0
pgskip_device 0
pgfree 3077011
pgactivate 0
pgdeactivate 0
pglazyfree 0
pgfault 176973
pgmajfault 488
pglazyfreed 0
pgrefill 0
pgreuse 19230
pgsteal_kswapd 0
pgsteal_direct 0
pgsteal_khugepaged 0
pgdemote_kswapd 0
pgdemote_direct 0
pgdemote_khugepaged 0
pgscan_kswapd 0
pgscan_direct 0
pgscan_khugepaged 0
pgscan_direct_throttle 0
pgscan_anon 0
pgscan_file 0
pgsteal_anon 0
pgsteal_file 0
zone_reclaim_failed 0
pginodesteal 0
slabs_scanned 0
kswapd_inodesteal 0
kswapd_low_wmark_hit_quickly 0
kswapd_high_wmark_hit_quickly 0
pageoutrun 0
pgrotated 0
drop_pagecache 0
drop_slab 0
oom_kill 0
numa_pte_updates 0
numa_huge_pte_updates 0
numa_hint_faults 0
numa_hint_faults_local 0
numa_pages_migrated 0
pgmigrate_success 0
pgmigrate_fail 0
thp_migration_success 0
thp_migration_fail 0
thp_migration_split 0
compact_migrate_scanned 0
compact_free_scanned 0
compact_isolated 0
compact_stall 0
compact_fail 0
compact_success 0
compact_daemon_wake 0
compact_daemon_migrate_scanned 0
compact_daemon_free_scanned 0
htlb_buddy_alloc_success 0
htlb_buddy_alloc_fail 0
cma_alloc_success 0
cma_alloc_fail 0
unevictable_pgs_culled 27002
unevictable_pgs_scanned 0
unevictable_pgs_rescued 744
unevictable_pgs_mlocked 744
unevictable_pgs_munlocked 744
unevictable_pgs_cleared 0
unevictable_pgs_stranded 0
thp_fault_alloc 13
thp_fault_fallback 0
thp_fault_fallback_charge 0
thp_collapse_alloc 4
thp_collapse_alloc_failed 0
thp_file_alloc 0
thp_file_fallback 0
thp_file_fallback_charge 0
thp_file_mapped 0
thp_split_page 0
thp_split_page_failed 0
thp_deferred_split_page 1
thp_split_pmd 1
thp_scan_exceed_none_pte 0
thp_scan_exceed_swap_pte 0
thp_scan_exceed_share_pte 0
thp_split_pud 0
thp_zero_page_alloc 0
thp_zero_page_alloc_failed 0
thp_swpout 0
thp_swpout_fallback 0
balloon_inflate 0
balloon_deflate 0
balloon_migrate 0
swap_ra 0
swap_ra_hit 0
ksm_swpin_copy 0
cow_ksm 0
zswpin 0
zswpout 0
direct_map_level2_splits 29
direct_map_level3_splits 0
nr_unstable 0
"""


def _write_if_missing(path: str, content: str) -> None:
    if not os.path.exists(path):
        with open(path, "w") as fh:
            fh.write(content)


def setup_fake_sysdata(distro_name: str) -> None:
    """Create fake /proc and /sys stubs required by proot on Android."""
    root = os.path.join(INSTALLED_ROOTFS_DIR, distro_name)
    for d in ("proc", "sys", "sys/.empty"):
        p = os.path.join(root, d)
        os.makedirs(p, exist_ok=True)
        os.chmod(p, 0o700)

    fake_version = (
        f"Linux version {DEFAULT_FAKE_KERNEL_RELEASE} (proot@termux) "
        f"(gcc (GCC) 13.3.0, GNU ld (GNU Binutils) 2.42) {DEFAULT_FAKE_KERNEL_VERSION}\n"
    )

    _write_if_missing(os.path.join(root, "proc/.loadavg"), _FAKE_LOADAVG)
    _write_if_missing(os.path.join(root, "proc/.stat"), _FAKE_STAT)
    _write_if_missing(os.path.join(root, "proc/.uptime"), _FAKE_UPTIME)
    _write_if_missing(os.path.join(root, "proc/.version"), fake_version)
    _write_if_missing(os.path.join(root, "proc/.vmstat"), _FAKE_VMSTAT)
    _write_if_missing(os.path.join(root, "proc/.sysctl_entry_cap_last_cap"), "40\n")
    _write_if_missing(os.path.join(root, "proc/.sysctl_inotify_max_user_watches"), "4096\n")


def fake_proc_bindings(distro_name: str) -> list:
    """Return --bind args for fake /proc entries that are unreadable on this device."""
    root = os.path.join(INSTALLED_ROOTFS_DIR, distro_name)
    bindings = []
    checks = [
        ("/proc/loadavg",                        "proc/.loadavg"),
        ("/proc/stat",                            "proc/.stat"),
        ("/proc/uptime",                          "proc/.uptime"),
        ("/proc/version",                         "proc/.version"),
        ("/proc/vmstat",                          "proc/.vmstat"),
        ("/proc/sys/kernel/cap_last_cap",         "proc/.sysctl_entry_cap_last_cap"),
        ("/proc/sys/fs/inotify/max_user_watches", "proc/.sysctl_inotify_max_user_watches"),
    ]
    for real, fake_rel in checks:
        try:
            with open(real, "rb") as fh:
                fh.read(1)
        except OSError:
            bindings.append(f"--bind={os.path.join(root, fake_rel)}:{real}")
    return bindings


# ---------------------------------------------------------------------------
# Download and checksum
# ---------------------------------------------------------------------------

def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download_file(url: str, dest: str, max_retries: int = 5, retry_delay: int = 5) -> None:
    """Download *url* to *dest* with redirect following and retry logic."""
    tmp = dest + ".tmp"
    for attempt in range(max_retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": f"proot-distro/{PROGRAM_VERSION}"})
            with urllib.request.urlopen(req) as resp, open(tmp, "wb") as fh:
                shutil.copyfileobj(resp, fh)
            os.replace(tmp, dest)
            return
        except (urllib.error.URLError, OSError) as exc:
            try:
                os.remove(tmp)
            except OSError:
                pass
            if attempt < max_retries - 1:
                time.sleep(retry_delay)
            else:
                msg()
                msg(f"{C['BLUE']}[{C['RED']}!{C['BLUE']}] {C['CYAN']}Download failure, please check your network connection.{C['RST']}")
                raise RuntimeError(f"Failed to download {url}: {exc}") from exc


# ---------------------------------------------------------------------------
# Install helpers
# ---------------------------------------------------------------------------

def _write_environment(rootfs: str) -> None:
    env_path = os.path.join(rootfs, "etc", "environment")
    try:
        os.chmod(env_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)
    except OSError:
        pass

    lines = []
    for var in ("ANDROID_ART_ROOT", "ANDROID_DATA", "ANDROID_I18N_ROOT",
                "ANDROID_ROOT", "ANDROID_RUNTIME_ROOT", "ANDROID_TZDATA_ROOT",
                "BOOTCLASSPATH", "COLORTERM", "DEX2OATBOOTCLASSPATH",
                "EXTERNAL_STORAGE"):
        val = os.environ.get(var, "")
        if val:
            lines.append(f"{var}={val}\n")

    lines += [
        "LANG=en_US.UTF-8\n",
        "MOZ_FAKE_NO_SANDBOX=1\n",
        f"PATH={DEFAULT_PATH_ENV}\n",
        "PULSE_SERVER=127.0.0.1\n",
        f"TERM={os.environ.get('TERM', 'xterm-256color')}\n",
        "TMPDIR=/tmp\n",
    ]

    os.makedirs(os.path.dirname(env_path), exist_ok=True)
    with open(env_path, "a") as fh:
        fh.writelines(lines)


def _fix_path_in_configs(rootfs: str) -> None:
    for rel in ("/etc/bash.bashrc", "/etc/profile", "/etc/login.defs"):
        path = rootfs + rel
        if not os.path.exists(path):
            continue
        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Updating PATH in '{path}'...{C['RST']}")
        try:
            with open(path) as fh:
                content = fh.read()
            new = re.sub(
                r'\b(PATH=)("?[^"\s]+("|\Z|\b))',
                f'\\1"{DEFAULT_PATH_ENV}"',
                content,
            )
            if new != content:
                with open(path, "w") as fh:
                    fh.write(new)
        except OSError:
            pass


def _write_resolv_conf(rootfs: str) -> None:
    path = os.path.join(rootfs, "etc", "resolv.conf")
    try:
        os.remove(path)
    except OSError:
        pass
    with open(path, "w") as fh:
        fh.write(f"nameserver {DEFAULT_PRIMARY_NS}\n")
        fh.write(f"nameserver {DEFAULT_SECONDARY_NS}\n")


def _write_hosts(rootfs: str) -> None:
    path = os.path.join(rootfs, "etc", "hosts")
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)
    except OSError:
        pass
    with open(path, "w") as fh:
        fh.write(
            "# IPv4.\n"
            "127.0.0.1   localhost.localdomain localhost\n\n"
            "# IPv6.\n"
            "::1         localhost.localdomain localhost ip6-localhost ip6-loopback\n"
            "fe00::0     ip6-localnet\n"
            "ff00::0     ip6-mcastprefix\n"
            "ff02::1     ip6-allnodes\n"
            "ff02::2     ip6-allrouters\n"
            "ff02::3     ip6-allhosts\n"
        )


def _register_android_ids(rootfs: str) -> None:
    """Add the Termux Android UID/GID entries to passwd/shadow/group/gshadow."""
    for p in ("etc/passwd", "etc/shadow", "etc/group", "etc/gshadow"):
        full = os.path.join(rootfs, p)
        if os.path.exists(full):
            try:
                os.chmod(full, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)
            except OSError:
                pass

    try:
        uid = os.getuid()
        gid = os.getgid()
        username_result = subprocess.check_output(["id", "-un"], text=True).strip()
    except Exception:
        return

    passwd_path = os.path.join(rootfs, "etc", "passwd")
    shadow_path = os.path.join(rootfs, "etc", "shadow")
    group_path  = os.path.join(rootfs, "etc", "group")
    gshadow_path = os.path.join(rootfs, "etc", "gshadow")

    try:
        with open(passwd_path, "a") as fh:
            fh.write(f"aid_{username_result}:x:{uid}:{gid}:Termux:/:/sbin/nologin\n")
        with open(shadow_path, "a") as fh:
            fh.write(f"aid_{username_result}:*:18446:0:99999:7:::\n")
    except OSError:
        pass

    try:
        groups_result = subprocess.check_output(["id", "-Gn"], text=True).strip().split()
        gids_result   = subprocess.check_output(["id", "-G"],  text=True).strip().split()
        for gname, gid_str in zip(groups_result, gids_result):
            entry = f"aid_{gname}:x:{gid_str}:root,aid_{username_result}\n"
            with open(group_path, "a") as fh:
                fh.write(entry)
            if os.path.exists(gshadow_path):
                with open(gshadow_path, "a") as fh:
                    fh.write(f"aid_{gname}:*::root,aid_{username_result}\n")
    except OSError:
        pass


def _run_post_install(distro_name: str, script: str, distro_arch: str) -> None:
    """Execute post_install_automation inside proot."""
    if not script.strip():
        return

    rootfs = os.path.join(INSTALLED_ROOTFS_DIR, distro_name)
    setup_fake_sysdata(distro_name)

    script_path_host = os.path.join(rootfs, "tmp", "_post_install.sh")
    os.makedirs(os.path.join(rootfs, "tmp"), exist_ok=True)
    with open(script_path_host, "w") as fh:
        fh.write("#!/bin/sh\nset -e\n")
        fh.write(script)
    os.chmod(script_path_host, 0o755)

    device_arch = get_device_cpu_arch()
    emu_args = get_emulator_args(distro_arch, device_arch)

    cmd = (
        ["proot"]
        + emu_args
        + [
            "-L",
            f"--kernel-release={DEFAULT_FAKE_KERNEL_RELEASE}",
            "--link2symlink",
            "--kill-on-exit",
            f"--rootfs={rootfs}",
            "--root-id",
            "--cwd=/root",
            "--bind=/dev",
            "--bind=/dev/urandom:/dev/random",
            "--bind=/proc",
            "--bind=/proc/self/fd:/dev/fd",
            "--bind=/proc/self/fd/0:/dev/stdin",
            "--bind=/proc/self/fd/1:/dev/stdout",
            "--bind=/proc/self/fd/2:/dev/stderr",
            "--bind=/sys",
        ]
        + [f"--bind={rootfs}/proc/.loadavg:/proc/loadavg",
           f"--bind={rootfs}/proc/.stat:/proc/stat",
           f"--bind={rootfs}/proc/.uptime:/proc/uptime",
           f"--bind={rootfs}/proc/.version:/proc/version",
           f"--bind={rootfs}/proc/.vmstat:/proc/vmstat",
           f"--bind={rootfs}/proc/.sysctl_entry_cap_last_cap:/proc/sys/kernel/cap_last_cap",
           f"--bind={rootfs}/proc/.sysctl_inotify_max_user_watches:/proc/sys/fs/inotify/max_user_watches",
           f"--bind={rootfs}/sys/.empty:/sys/fs/selinux"]
        + [
            "/usr/bin/env", "-i",
            "HOME=/root",
            "LANG=C.UTF-8",
            "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            f"TERM={os.environ.get('TERM', 'xterm-256color')}",
            "TMPDIR=/tmp",
            "/bin/sh", "/tmp/_post_install.sh",
        ]
    )

    env = os.environ.copy()
    env.pop("LD_PRELOAD", None)
    env["PROOT_L2S_DIR"] = os.path.join(rootfs, ".l2s")

    try:
        subprocess.run(cmd, env=env, check=True)
    finally:
        try:
            os.remove(script_path_host)
        except OSError:
            pass

    if _SAVED_LD_PRELOAD:
        os.environ["LD_PRELOAD"] = _SAVED_LD_PRELOAD


# ---------------------------------------------------------------------------
# command: install
# ---------------------------------------------------------------------------

_ALIAS_RE = re.compile(r'^[a-z0-9][a-z0-9_.+\-]*$')


def _validate_alias(alias: str) -> bool:
    return bool(_ALIAS_RE.match(alias)) and not alias.endswith(".yaml")


def command_install(args, configs: dict) -> None:
    distro_name = args.alias
    override_alias = getattr(args, "override_alias", None)

    if distro_name not in configs:
        msg()
        msg(f"{C['BRED']}Error: unknown distribution '{C['YELLOW']}{distro_name}{C['BRED']}' was requested to be installed.{C['RST']}")
        msg()
        msg(f"{C['CYAN']}View supported distributions by: {C['GREEN']}{PROGRAM_NAME} list{C['RST']}")
        msg()
        sys.exit(1)

    cfg = configs[distro_name]
    install_name = distro_name

    if override_alias:
        if not _validate_alias(override_alias):
            msg()
            msg(f"{C['BRED']}Error: invalid alias '{C['YELLOW']}{override_alias}{C['BRED']}'. "
                f"Must start with alphanumeric and contain only [a-z0-9_.+-].{C['RST']}")
            msg()
            sys.exit(1)
        if os.path.exists(os.path.join(DISTRO_CONFIGS_DIR, override_alias + ".yaml")) \
                or os.path.exists(os.path.join(DISTRO_CONFIGS_DIR, override_alias + ".override.yaml")):
            msg()
            msg(f"{C['BRED']}Error: distribution with alias '{C['YELLOW']}{override_alias}{C['BRED']}' already exists.{C['RST']}")
            msg()
            sys.exit(1)
        # Create override config with the new alias appended to name.
        override_path = os.path.join(DISTRO_CONFIGS_DIR, override_alias + ".override.yaml")
        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Creating override config '{override_path}'...{C['RST']}")
        with open(cfg.config_path) as fh:
            orig_data = yaml.safe_load(fh)
        orig_data["name"] = f"{cfg.name} - {override_alias}"
        _write_yaml(override_path, orig_data)
        install_name = override_alias
        cfg = load_config(override_path, override_alias)

    rootfs_dir = os.path.join(INSTALLED_ROOTFS_DIR, install_name)
    if os.path.isdir(rootfs_dir):
        msg()
        msg(f"{C['BRED']}Error: distribution '{C['YELLOW']}{install_name}{C['BRED']}' is already installed.{C['RST']}")
        msg()
        msg(f"{C['CYAN']}Log in:     {C['GREEN']}{PROGRAM_NAME} login {install_name}{C['RST']}")
        msg(f"{C['CYAN']}Reinstall:  {C['GREEN']}{PROGRAM_NAME} reset {install_name}{C['RST']}")
        msg(f"{C['CYAN']}Uninstall:  {C['GREEN']}{PROGRAM_NAME} remove {install_name}{C['RST']}")
        msg()
        sys.exit(1)

    # Determine architecture.
    device_arch = get_device_cpu_arch()
    distro_arch = get_distro_arch_override() or device_arch
    arch_entry = next((e for e in cfg.architectures if e.arch == distro_arch), None)
    if arch_entry is None:
        msg(f"{C['BLUE']}[{C['RED']}!{C['BLUE']}] {C['CYAN']}The distribution is not available for CPU architecture '{distro_arch}'.{C['RST']}")
        sys.exit(1)

    # Allow env override of URL/checksum.
    url = os.environ.get("PD_OVERRIDE_TARBALL_URL", "") or arch_entry.url
    checksum = os.environ.get("PD_OVERRIDE_TARBALL_SHA256", "") or arch_entry.checksum
    if os.environ.get("PD_OVERRIDE_TARBALL_URL"):
        checksum = os.environ.get("PD_OVERRIDE_TARBALL_SHA256", "")

    msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Installing {C['YELLOW']}{cfg.name}{C['CYAN']}...{C['RST']}")

    os.makedirs(rootfs_dir, exist_ok=True)
    l2s_dir = os.path.join(rootfs_dir, ".l2s")
    os.makedirs(l2s_dir, exist_ok=True)

    def _cleanup():
        try:
            shutil.rmtree(rootfs_dir)
        except OSError:
            pass
        if override_alias:
            override_path = os.path.join(DISTRO_CONFIGS_DIR, override_alias + ".override.yaml")
            try:
                os.remove(override_path)
            except OSError:
                pass

    try:
        os.makedirs(DOWNLOAD_CACHE_DIR, exist_ok=True)
        archive_name = os.path.basename(url.split("?")[0])
        archive_path = os.path.join(DOWNLOAD_CACHE_DIR, archive_name)

        if os.path.isfile(archive_path):
            msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Using cached rootfs archive...{C['RST']}")
        else:
            msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Downloading rootfs archive...{C['RST']}")
            msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}URL: {url}{C['RST']}")
            msg()
            download_file(url, archive_path)
            msg()

        if checksum:
            msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Checking integrity, please wait...{C['RST']}")
            actual = sha256_file(archive_path)
            if actual != checksum:
                msg(f"{C['BLUE']}[{C['RED']}!{C['BLUE']}] {C['CYAN']}Integrity checking failed. Try to redo installation again.{C['RST']}")
                os.remove(archive_path)
                _cleanup()
                sys.exit(1)
        else:
            msg(f"{C['BLUE']}[{C['RED']}!{C['BLUE']}] {C['CYAN']}Integrity checking of downloaded rootfs has been disabled.{C['RST']}")

        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Extracting rootfs, please wait...{C['RST']}")

        tar_cmd = [
            "proot", "--link2symlink",
            "tar", "-C", rootfs_dir,
            "--warning=no-unknown-keyword",
            "--delay-directory-restore",
            "--preserve-permissions",
        ]
        if cfg.tarball_strip:
            tar_cmd.append(f"--strip={cfg.tarball_strip}")
        tar_cmd += ["-xf", archive_path, "--exclude=dev"]

        env = os.environ.copy()
        env.pop("LD_PRELOAD", None)
        env["PROOT_L2S_DIR"] = l2s_dir

        proc = subprocess.run(tar_cmd, env=env, capture_output=True, text=True)
        # Suppress noisy linkerconfig warnings.
        for line in proc.stderr.splitlines():
            if "/linkerconfig/" not in line:
                msg(line)
        if _SAVED_LD_PRELOAD:
            os.environ["LD_PRELOAD"] = _SAVED_LD_PRELOAD

        if not os.path.isdir(os.path.join(rootfs_dir, "etc")):
            msg()
            msg(f"{C['BRED']}Error: the rootfs of distribution '{C['YELLOW']}{install_name}{C['BRED']}' has unexpected structure "
                f"(no /etc directory). Make sure that variable TARBALL_STRIP_OPT specified in distribution plug-in is correct.{C['RST']}")
            msg()
            _cleanup()
            sys.exit(1)

        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Writing file '{rootfs_dir}/etc/environment'...{C['RST']}")
        _write_environment(rootfs_dir)
        _fix_path_in_configs(rootfs_dir)

        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Creating file '{rootfs_dir}/etc/resolv.conf'...{C['RST']}")
        _write_resolv_conf(rootfs_dir)

        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Creating file '{rootfs_dir}/etc/hosts'...{C['RST']}")
        _write_hosts(rootfs_dir)

        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Registering Android-specific UIDs and GIDs...{C['RST']}")
        _register_android_ids(rootfs_dir)

        setup_fake_sysdata(install_name)

        if cfg.post_install_automation.strip():
            msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Running distribution-specific configuration steps...{C['RST']}")
            _run_post_install(install_name, cfg.post_install_automation, distro_arch)

    except Exception:
        _cleanup()
        raise

    msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Finished.{C['RST']}")
    msg()
    msg(f"{C['CYAN']}Log in with: {C['GREEN']}{PROGRAM_NAME} login {install_name}{C['CYAN']}{C['RST']}")
    msg()


def _write_yaml(path: str, data: dict) -> None:
    """Write *data* as YAML to *path* using manual formatting for clean output."""
    lines = []
    for key, value in data.items():
        if isinstance(value, str) and "\n" in value:
            lines.append(f"{key}: |")
            for line in value.splitlines():
                lines.append(f"  {line}")
        elif isinstance(value, list):
            lines.append(f"{key}:")
            for item in value:
                if isinstance(item, dict):
                    first = True
                    for k, v in item.items():
                        prefix = "  - " if first else "    "
                        lines.append(f'{prefix}{k}: "{v}"')
                        first = False
                else:
                    lines.append(f"  - {item}")
        else:
            lines.append(f'{key}: "{value}"')
    lines.append("")
    with open(path, "w") as fh:
        fh.write("\n".join(lines))


# ---------------------------------------------------------------------------
# command: remove
# ---------------------------------------------------------------------------

def command_remove(args, configs: dict) -> None:
    distro_name = args.alias
    reset_mode = getattr(args, "_reset_mode", False)

    if distro_name not in configs:
        msg()
        msg(f"{C['BRED']}Error: unknown distribution '{C['YELLOW']}{distro_name}{C['BRED']}' was requested to be removed.{C['RST']}")
        msg()
        msg(f"{C['CYAN']}View supported distributions by: {C['GREEN']}{PROGRAM_NAME} list{C['RST']}")
        msg()
        sys.exit(1)

    rootfs_dir = os.path.join(INSTALLED_ROOTFS_DIR, distro_name)
    if not os.path.isdir(rootfs_dir):
        msg()
        msg(f"{C['BRED']}Error: distribution '{C['YELLOW']}{distro_name}{C['BRED']}' is not installed.{C['RST']}")
        msg()
        sys.exit(1)

    if not reset_mode:
        override_cfg = os.path.join(DISTRO_CONFIGS_DIR, distro_name + ".override.yaml")
        if os.path.isfile(override_cfg):
            msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Deleting file '{override_cfg}'...{C['RST']}")
            os.remove(override_cfg)

    msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Wiping the rootfs of {C['YELLOW']}{configs[distro_name].name}{C['CYAN']}...{C['RST']}")
    # Restore permissions to ensure removal succeeds.
    try:
        for dirpath, dirnames, filenames in os.walk(rootfs_dir):
            os.chmod(dirpath, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    except OSError:
        pass

    try:
        shutil.rmtree(rootfs_dir)
        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Finished.{C['RST']}")
    except OSError as exc:
        msg(f"{C['BLUE']}[{C['RED']}!{C['BLUE']}] {C['CYAN']}Finished with errors. Some files probably were not deleted.{C['RST']}")
        sys.exit(1)


# ---------------------------------------------------------------------------
# command: rename
# ---------------------------------------------------------------------------

def command_rename(args, configs: dict) -> None:
    orig = args.orig_alias
    new  = args.new_alias

    if orig == new:
        msg()
        msg(f"{C['BRED']}Error: original and new aliases must differ.{C['RST']}")
        msg()
        sys.exit(1)

    if not _validate_alias(new):
        msg()
        msg(f"{C['BRED']}Error: invalid new alias '{C['YELLOW']}{new}{C['BRED']}'. "
            f"Must start with alphanumeric and contain only [a-z0-9_.+-].{C['RST']}")
        msg()
        sys.exit(1)

    if orig not in configs:
        msg()
        msg(f"{C['BRED']}Error: unknown distribution '{C['YELLOW']}{orig}{C['BRED']}' was requested to be renamed.{C['RST']}")
        msg()
        sys.exit(1)

    orig_rootfs = os.path.join(INSTALLED_ROOTFS_DIR, orig)
    new_rootfs  = os.path.join(INSTALLED_ROOTFS_DIR, new)

    if not os.path.isdir(orig_rootfs):
        msg()
        msg(f"{C['BRED']}Error: distribution '{C['YELLOW']}{orig}{C['BRED']}' is not installed.{C['RST']}")
        msg()
        sys.exit(1)

    if os.path.isdir(new_rootfs):
        msg()
        msg(f"{C['BRED']}Error: rootfs directory for '{C['YELLOW']}{new}{C['BRED']}' already exists.{C['RST']}")
        msg()
        sys.exit(1)

    if new in configs:
        msg()
        msg(f"{C['BRED']}Error: distribution with alias '{C['YELLOW']}{new}{C['BRED']}' already exists.{C['RST']}")
        msg()
        sys.exit(1)

    orig_cfg = configs[orig]
    new_override = os.path.join(DISTRO_CONFIGS_DIR, new + ".override.yaml")

    if orig_cfg.config_path.endswith(".override.yaml"):
        # Rename the override file directly.
        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Renaming '{orig_cfg.config_path}' to '{new_override}'...{C['RST']}")
        shutil.copy2(orig_cfg.config_path, new_override)
        # Update name field in the new file.
        with open(new_override) as fh:
            data = yaml.safe_load(fh)
        old_name = data.get("name", orig)
        data["name"] = re.sub(rf" - {re.escape(orig)}$", f" - {new}", old_name)
        _write_yaml(new_override, data)
        os.remove(orig_cfg.config_path)
    else:
        # Package-managed .yaml — create a new override copy.
        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Creating override config '{new_override}'...{C['RST']}")
        with open(orig_cfg.config_path) as fh:
            data = yaml.safe_load(fh)
        data["name"] = f"{orig_cfg.name} - {new}"
        _write_yaml(new_override, data)

    msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Renaming '{orig_rootfs}' to '{new_rootfs}'...{C['RST']}")
    os.rename(orig_rootfs, new_rootfs)

    # Update proot link2symlink (l2s) symlinks that point into the old rootfs path.
    msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Updating PRoot link2symlink extension files (may take long time)...{C['RST']}")
    for dirpath, _dirs, filenames in os.walk(new_rootfs):
        for fname in filenames:
            fpath = os.path.join(dirpath, fname)
            try:
                if os.path.islink(fpath):
                    target = os.readlink(fpath)
                    if target.startswith(orig_rootfs):
                        new_target = new_rootfs + target[len(orig_rootfs):]
                        os.unlink(fpath)
                        os.symlink(new_target, fpath)
            except OSError:
                pass

    msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Finished.{C['RST']}")


# ---------------------------------------------------------------------------
# command: reset
# ---------------------------------------------------------------------------

def command_reset(args, configs: dict) -> None:
    args._reset_mode = True
    command_remove(args, configs)
    args._reset_mode = False
    command_install(args, configs)


# ---------------------------------------------------------------------------
# command: login
# ---------------------------------------------------------------------------

def _read_passwd_field(rootfs: str, user: str, field_index: int) -> str:
    passwd = os.path.join(rootfs, "etc", "passwd")
    try:
        with open(passwd) as fh:
            for line in fh:
                parts = line.strip().split(":")
                if parts and parts[0] == user and len(parts) > field_index:
                    return parts[field_index]
    except OSError:
        pass
    return ""


def _update_android_env_in_environment(rootfs: str) -> None:
    env_path = os.path.join(rootfs, "etc", "environment")
    try:
        os.chmod(env_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)
    except OSError:
        pass

    android_vars = (
        "ANDROID_ART_ROOT", "ANDROID_DATA", "ANDROID_I18N_ROOT",
        "ANDROID_ROOT", "ANDROID_RUNTIME_ROOT", "ANDROID_TZDATA_ROOT",
        "BOOTCLASSPATH", "DEX2OATBOOTCLASSPATH",
    )

    try:
        with open(env_path) as fh:
            lines = fh.readlines()
    except OSError:
        return

    updated = {var: os.environ.get(var, "") for var in android_vars}
    new_lines = [l for l in lines if not any(l.startswith(f"{v}=") for v in android_vars)]
    for var, val in updated.items():
        if val:
            new_lines.append(f"{var}={val}\n")

    with open(env_path, "w") as fh:
        fh.writelines(new_lines)


def _read_environment_vars(rootfs: str) -> list:
    env_path = os.path.join(rootfs, "etc", "environment")
    result = []
    try:
        with open(env_path) as fh:
            for line in fh:
                line = line.strip()
                # Strip surrounding quotes, skip empty/non-assignment lines.
                if not line or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                val = val.strip("'\"")
                if key and val:
                    result.append(f"{key}={val}")
    except OSError:
        pass
    return result


def _storage_bindings() -> list:
    """Return --bind args for Android shared storage."""
    binds = []
    if os.access("/storage", os.R_OK):
        binds += ["--bind=/storage", "--bind=/storage/emulated/0:/sdcard"]
    else:
        for p in ("/storage/self/primary", "/storage/emulated/0", "/sdcard"):
            if os.access(p, os.R_OK):
                binds += [f"--bind={p}:/sdcard",
                          f"--bind={p}:/storage/emulated/0",
                          f"--bind={p}:/storage/self/primary"]
                break
    return binds


def _system_bindings(force: bool = False) -> list:
    """Return --bind args for Android system paths (apex, system, vendor, …)."""
    binds = []
    for path in (
        "/apex", "/odm", "/product", "/system", "/system_ext", "/vendor",
        "/linkerconfig/ld.config.txt",
        "/linkerconfig/com.android.art/ld.config.txt",
        "/plat_property_contexts", "/property_contexts",
    ):
        try:
            real = os.path.realpath(path)
        except OSError:
            continue
        if not os.path.exists(real):
            continue
        if os.path.isdir(real):
            mode = oct(os.stat(real).st_mode)[-1]
            if mode in ("1", "5", "7"):
                binds.append(f"--bind={real}")
        elif os.path.isfile(real):
            try:
                with open(real, "rb") as fh:
                    fh.read(1)
                binds.append(f"--bind={real}")
            except OSError:
                pass
    return binds


def command_login(args, configs: dict) -> None:
    distro_name = args.alias

    if distro_name not in configs:
        msg()
        msg(f"{C['BRED']}Error: unknown distribution '{C['YELLOW']}{distro_name}{C['BRED']}' was requested for logging in.{C['RST']}")
        msg()
        msg(f"{C['CYAN']}View supported distributions by: {C['GREEN']}{PROGRAM_NAME} list{C['RST']}")
        msg()
        sys.exit(1)

    rootfs = os.path.join(INSTALLED_ROOTFS_DIR, distro_name)
    if not os.path.isdir(rootfs):
        msg()
        msg(f"{C['BRED']}Error: distribution '{C['YELLOW']}{distro_name}{C['BRED']}' is not installed.{C['RST']}")
        msg()
        sys.exit(1)

    login_user = getattr(args, "user", "root") or "root"
    kernel_release = getattr(args, "kernel", DEFAULT_FAKE_KERNEL_RELEASE) or DEFAULT_FAKE_KERNEL_RELEASE
    hostname = getattr(args, "hostname", "localhost") or "localhost"
    login_wd = getattr(args, "work_dir", "") or ""
    fix_low_ports = getattr(args, "fix_low_ports", False)
    isolated = getattr(args, "isolated", False)
    use_termux_home = getattr(args, "termux_home", False)
    shared_tmp = getattr(args, "shared_tmp", False)
    no_link2symlink = getattr(args, "no_link2symlink", False)
    no_sysvipc = getattr(args, "no_sysvipc", False)
    no_kill_on_exit = getattr(args, "no_kill_on_exit", False)
    no_arch_warning = getattr(args, "no_arch_warning", False)
    custom_binds = getattr(args, "bind", []) or []
    extra_env = getattr(args, "env", []) or []
    login_cmd = getattr(args, "login_cmd", []) or []

    # Validate user and read passwd fields.
    passwd_path = os.path.join(rootfs, "etc", "passwd")
    if not os.path.isfile(passwd_path):
        msg(f"{C['BRED']}Error: the selected distribution doesn't have /etc/passwd.{C['RST']}")
        sys.exit(1)

    if not any(l.startswith(f"{login_user}:") for l in open(passwd_path)):
        msg(f"{C['BRED']}Error: no user '{C['YELLOW']}{login_user}{C['BRED']}' defined in /etc/passwd.{C['RST']}")
        sys.exit(1)

    login_uid = _read_passwd_field(rootfs, login_user, 2)
    login_gid = _read_passwd_field(rootfs, login_user, 3)
    login_home = _read_passwd_field(rootfs, login_user, 5)
    login_shell = _read_passwd_field(rootfs, login_user, 6)

    if not login_uid:
        msg(f"{C['BRED']}Error: failed to retrieve UID for user '{login_user}'.{C['RST']}")
        sys.exit(1)
    if not login_home:
        login_home = f"/home/{login_user}" if login_user != "root" else "/root"
    if not login_wd:
        login_wd = login_home
    if not login_shell:
        login_shell = "/bin/sh"

    # Architecture detection.
    target_arch = detect_installed_arch(distro_name)
    if target_arch == "unknown":
        target_arch = get_distro_arch_override() or get_device_cpu_arch()

    device_arch = get_device_cpu_arch()

    if target_arch != device_arch and not no_arch_warning and not supports_32bit():
        msg(f"{C['BRED']}Warning: CPU doesn't support 32-bit instructions, some software may not work.{C['RST']}")

    emu_args = get_emulator_args(target_arch, device_arch)
    need_emu = bool(emu_args)

    # Update /etc/environment with current Android vars.
    _update_android_env_in_environment(rootfs)

    # Build environment variables list.
    env_vars = [f"PATH={DEFAULT_PATH_ENV}"]
    env_vars += _read_environment_vars(rootfs)
    for var in ("ANDROID_ART_ROOT", "ANDROID_DATA", "ANDROID_I18N_ROOT",
                "ANDROID_ROOT", "ANDROID_RUNTIME_ROOT", "ANDROID_TZDATA_ROOT",
                "BOOTCLASSPATH", "DEX2OATBOOTCLASSPATH", "EXTERNAL_STORAGE"):
        val = os.environ.get(var, "")
        if val:
            env_vars.append(f"{var}={val}")
    env_vars += extra_env

    # Build the inner command (env + shell or user command).
    if login_cmd:
        import shlex
        inner_cmd = login_cmd
        shell_args = ["-c", shlex.join(inner_cmd)]
    else:
        shell_args = ["-l"]

    inner = (
        ["/usr/bin/env", "-i"]
        + env_vars
        + [f"COLORTERM={os.environ.get('COLORTERM', '')}",
           f"HOME={login_home}",
           f"USER={login_user}",
           f"TERM={os.environ.get('TERM', 'xterm-256color')}",
           login_shell]
        + shell_args
    )

    setup_fake_sysdata(distro_name)

    # Core proot flags.
    proot_args = ["proot"] + emu_args

    if not no_kill_on_exit:
        proot_args.append("--kill-on-exit")
    else:
        msg(f"{C['BRED']}Warning: option '{C['YELLOW']}--no-kill-on-exit{C['BRED']}' is enabled. "
            f"When exiting, your session will be blocked until all processes are terminated.{C['RST']}")

    if not no_link2symlink:
        proot_args.append("--link2symlink")

    if not no_sysvipc:
        proot_args.append("--sysvipc")

    uname_m = os.uname().machine
    proot_args.append(
        f"--kernel-release=\\Linux\\{hostname}\\{kernel_release}"
        f"\\{DEFAULT_FAKE_KERNEL_VERSION}\\{uname_m}\\localdomain\\-1\\"
    )

    proot_args.append("-L")  # Fix lstat for dpkg symlink warnings.
    proot_args.append(f"--change-id={login_uid}:{login_gid}")
    proot_args.append(f"--rootfs={rootfs}")
    proot_args.append(f"--cwd={login_wd}")

    # Core file system bindings.
    proot_args += [
        "--bind=/dev",
        "--bind=/dev/urandom:/dev/random",
        "--bind=/proc",
        "--bind=/proc/self/fd:/dev/fd",
    ]

    # Bind /proc/self/fd/{0,1,2} only if they resolve.
    for i, name in ((0, "stdin"), (1, "stdout"), (2, "stderr")):
        if os.path.exists(f"/proc/self/fd/{i}"):
            proot_args.append(f"--bind=/proc/self/fd/{i}:/dev/{name}")

    proot_args.append("--bind=/sys")
    proot_args.append(f"--bind={rootfs}/sys/.empty:/sys/fs/selinux")

    # Fake /proc entries.
    proot_args += fake_proc_bindings(distro_name)

    # /dev/shm via /tmp.
    tmp_dir = os.path.join(rootfs, "tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    try:
        os.chmod(tmp_dir, 0o1777)
    except OSError:
        pass
    proot_args.append(f"--bind={tmp_dir}:/dev/shm")

    # Non-isolated host bindings.
    if not isolated:
        for data_dir in (
            "/data/app", "/data/dalvik-cache",
            "/data/misc/apexdata/com.android.art/dalvik-cache",
        ):
            if not os.path.isdir(data_dir):
                continue
            mode = oct(os.stat(data_dir).st_mode)[-1]
            if mode in ("1", "5", "7"):
                proot_args.append(f"--bind={data_dir}")

        apps_dir = f"/data/data/{TERMUX_APP_PACKAGE}/files/apps"
        if os.path.isdir(apps_dir):
            proot_args.append(f"--bind={apps_dir}")

        proot_args.append(f"--bind=/data/data/{TERMUX_APP_PACKAGE}/cache")
        proot_args.append(f"--bind={TERMUX_HOME}")
        proot_args += _storage_bindings()

    # System / emulator bindings.
    if not isolated or need_emu:
        proot_args += _system_bindings()
        proot_args.append(f"--bind={PREFIX}")

    # --termux-home: mount Termux home into the distro.
    if use_termux_home:
        if login_user == "root":
            proot_args.append(f"--bind={TERMUX_HOME}:/root")
        else:
            proot_args.append(f"--bind={TERMUX_HOME}:{login_home}")

    # --shared-tmp.
    if shared_tmp:
        proot_args.append(f"--bind={PREFIX}/tmp:/tmp")

    # Custom bindings.
    for bnd in custom_binds:
        proot_args.append(f"--bind={bnd}")

    if fix_low_ports:
        proot_args.append("-p")

    proot_args += inner

    env = os.environ.copy()
    env.pop("LD_PRELOAD", None)
    if os.path.isdir(os.path.join(rootfs, ".l2s")):
        env["PROOT_L2S_DIR"] = os.path.join(rootfs, ".l2s")

    os.execvpe("proot", proot_args, env)


# ---------------------------------------------------------------------------
# command: list
# ---------------------------------------------------------------------------

def command_list(args, configs: dict) -> None:
    verbose = getattr(args, "verbose", False)
    msg()
    if not configs:
        msg(f"{C['YELLOW']}No distribution configs found.{C['RST']}")
        msg()
        msg(f"{C['YELLOW']}Please check the directory '{DISTRO_CONFIGS_DIR}' and add at least one distribution config.{C['RST']}")
    else:
        if verbose:
            msg(f"{C['CYAN']}Supported distributions:{C['RST']}")
        else:
            msg(f"{C['CYAN']}Supported distributions (format: name < alias >):{C['RST']}")
            msg()

        for alias in sorted(configs):
            cfg = configs[alias]
            installed = os.path.isdir(os.path.join(INSTALLED_ROOTFS_DIR, alias))
            if verbose:
                msg()
                msg(f"  {C['CYAN']}* {C['YELLOW']}{cfg.name}{C['RST']}")
                msg()
                msg(f"    {C['CYAN']}Alias:   {C['GREEN']}{alias}{C['RST']}")
                msg(f"    {C['CYAN']}Version: {C['GREEN']}{cfg.version}{C['RST']}")
                msg(f"    {C['CYAN']}Installed: {(C['GREEN'] + 'yes') if installed else (C['RED'] + 'no')}{C['RST']}")
                if cfg.description:
                    msg(f"    {C['CYAN']}Description: {cfg.description}{C['RST']}")
                archs = ", ".join(e.arch for e in cfg.architectures)
                msg(f"    {C['CYAN']}Architectures: {archs}{C['RST']}")
            else:
                msg(f"  {C['CYAN']}* {C['YELLOW']}{cfg.name} {C['GREEN']}< {alias} >{C['RST']}")

        msg()
        msg(f"{C['CYAN']}Install selected one with: {C['GREEN']}{PROGRAM_NAME} install <alias>{C['RST']}")
    msg()


# ---------------------------------------------------------------------------
# command: backup
# ---------------------------------------------------------------------------

def command_backup(args, configs: dict) -> None:
    distro_name = args.alias
    output_path = getattr(args, "output", None)

    if distro_name not in configs:
        msg()
        msg(f"{C['BRED']}Error: unknown distribution '{C['YELLOW']}{distro_name}{C['BRED']}' was requested for backup.{C['RST']}")
        msg()
        sys.exit(1)

    rootfs_dir = os.path.join(INSTALLED_ROOTFS_DIR, distro_name)
    if not os.path.isdir(rootfs_dir):
        msg()
        msg(f"{C['BRED']}Error: distribution '{C['YELLOW']}{distro_name}{C['BRED']}' is not installed.{C['RST']}")
        msg()
        sys.exit(1)

    cfg = configs[distro_name]
    config_file = cfg.config_path

    if output_path:
        if os.path.isdir(output_path):
            msg()
            msg(f"{C['BRED']}Error: '{C['YELLOW']}{output_path}{C['BRED']}' is a directory.{C['RST']}")
            sys.exit(1)
        if os.path.isfile(output_path):
            msg()
            msg(f"{C['BRED']}Error: file '{C['YELLOW']}{output_path}{C['BRED']}' already exists.{C['RST']}")
            sys.exit(1)
        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Tarball will be written to '{output_path}'.{C['RST']}")
    else:
        if sys.stdout.isatty():
            msg()
            msg(f"{C['BRED']}Error: tarball cannot be printed to console. Please use option "
                f"'{C['YELLOW']}--output{C['BRED']}' to specify a file or use pipe for sending the output to another program.{C['RST']}")
            msg()
            sys.exit(1)
        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Tarball will be written to stdout.{C['RST']}")

    msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Backing up {C['YELLOW']}{cfg.name}{C['CYAN']}...{C['RST']}")

    msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Fixing file permissions in rootfs...{C['RST']}")
    for dirpath, dirs, files in os.walk(rootfs_dir):
        try:
            os.chmod(dirpath, os.stat(dirpath).st_mode | stat.S_IRUSR | stat.S_IXUSR)
        except OSError:
            pass
        for fname in files:
            fpath = os.path.join(dirpath, fname)
            try:
                fstat = os.lstat(fpath)
                if stat.S_ISREG(fstat.st_mode):
                    mode = fstat.st_mode
                    if mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH):
                        os.chmod(fpath, mode | stat.S_IRUSR | stat.S_IXUSR)
                    else:
                        os.chmod(fpath, mode | stat.S_IRUSR)
            except OSError:
                pass

    msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Archiving the rootfs and plug-in...{C['RST']}")

    configs_parent = os.path.dirname(DISTRO_CONFIGS_DIR)   # $PREFIX/etc
    configs_base   = os.path.basename(DISTRO_CONFIGS_DIR)  # proot-distro
    rootfs_parent  = os.path.dirname(INSTALLED_ROOTFS_DIR)  # $PREFIX/var/lib/proot-distro
    rootfs_base    = os.path.basename(INSTALLED_ROOTFS_DIR) # installed-rootfs

    config_rel = os.path.join(configs_base, os.path.basename(config_file))
    rootfs_rel = os.path.join(rootfs_base, distro_name)

    if output_path:
        tar_cmd = ["tar", "-c", "--auto-compress", "--warning=no-file-ignored",
                   "-f", output_path,
                   "-C", configs_parent, config_rel,
                   "-C", rootfs_parent, rootfs_rel]
    else:
        tar_cmd = ["tar", "-c", "--warning=no-file-ignored",
                   "-C", configs_parent, config_rel,
                   "-C", rootfs_parent, rootfs_rel]

    try:
        subprocess.run(tar_cmd, check=True)
        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Finished.{C['RST']}")
    except subprocess.CalledProcessError:
        if output_path:
            try:
                os.remove(output_path)
            except OSError:
                pass
        sys.exit(1)


# ---------------------------------------------------------------------------
# command: restore
# ---------------------------------------------------------------------------

def command_restore(args, configs: dict) -> None:
    tarball = getattr(args, "tarball", None)

    if tarball:
        if not os.path.exists(tarball):
            msg()
            msg(f"{C['BRED']}Error: file '{C['YELLOW']}{tarball}{C['BRED']}' does not exist.{C['RST']}")
            msg()
            sys.exit(1)
        if os.path.isdir(tarball):
            msg()
            msg(f"{C['BRED']}Error: path '{C['YELLOW']}{tarball}{C['BRED']}' is a directory.{C['RST']}")
            msg()
            sys.exit(1)
    else:
        if sys.stdin.isatty():
            msg()
            msg(f"{C['BRED']}Error: tarball file path is not specified and it looks like nothing is being piped via stdin either.{C['RST']}")
            msg()
            sys.exit(1)

    configs_parent = os.path.dirname(DISTRO_CONFIGS_DIR)
    configs_base   = os.path.basename(DISTRO_CONFIGS_DIR)
    rootfs_parent  = os.path.dirname(INSTALLED_ROOTFS_DIR)
    rootfs_base    = os.path.basename(INSTALLED_ROOTFS_DIR)

    os.makedirs(INSTALLED_ROOTFS_DIR, exist_ok=True)

    msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Extracting distribution plug-in and rootfs from the tarball...{C['RST']}")

    if tarball:
        tar_cmd = ["tar", "-x", "--auto-compress", "--recursive-unlink",
                   "--preserve-permissions",
                   "-f", tarball,
                   "-C", configs_parent, f"{configs_base}/",
                   "-C", rootfs_parent, f"{rootfs_base}/"]
    else:
        tar_cmd = ["tar", "-x", "--recursive-unlink", "--preserve-permissions",
                   "-C", configs_parent, f"{configs_base}/",
                   "-C", rootfs_parent, f"{rootfs_base}/"]

    result = subprocess.run(tar_cmd)
    if result.returncode == 0:
        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Finished.{C['RST']}")
    else:
        msg(f"{C['BLUE']}[{C['RED']}!{C['BLUE']}] {C['CYAN']}Failure.{C['RST']}")
        msg()
        msg(f"{C['BRED']}Failed to restore distribution from the given tarball.{C['RST']}")
        msg()
        msg(f"{C['BRED']}Possibly that tarball was corrupted or not made by PRoot-Distro. "
            f"Note that tarball piped to stdin must be decompressed.{C['RST']}")
        msg()
        sys.exit(1)


# ---------------------------------------------------------------------------
# command: clear-cache
# ---------------------------------------------------------------------------

def command_clear_cache(args, configs: dict) -> None:
    if not os.path.isdir(DOWNLOAD_CACHE_DIR):
        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Download cache is empty.{C['RST']}")
        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Finished.{C['RST']}")
        return

    cached_files = [
        os.path.join(DOWNLOAD_CACHE_DIR, f)
        for f in os.listdir(DOWNLOAD_CACHE_DIR)
        if os.path.isfile(os.path.join(DOWNLOAD_CACHE_DIR, f))
    ]

    if not cached_files:
        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Download cache is empty.{C['RST']}")
        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Finished.{C['RST']}")
        return

    total = sum(os.path.getsize(f) for f in cached_files)
    total_str = f"{total // (1024*1024)} MiB" if total >= 1024*1024 else f"{total // 1024} KiB"

    msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Clearing cache files...{C['RST']}")
    for fpath in cached_files:
        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Deleting '{fpath}'{C['RST']}")
        os.remove(fpath)

    msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Reclaimed {total_str} of disk space.{C['RST']}")
    msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Finished.{C['RST']}")


# ---------------------------------------------------------------------------
# command: copy
# ---------------------------------------------------------------------------

def _resolve_copy_path(spec: str) -> str:
    """Resolve a 'dist:path' or plain path to a real host path."""
    if ":" in spec:
        dist, _, rel_path = spec.partition(":")
        rootfs = os.path.join(INSTALLED_ROOTFS_DIR, dist)
        if not os.path.isdir(rootfs):
            msg()
            msg(f"{C['BRED']}Error: distribution '{C['YELLOW']}{dist}{C['BRED']}' is not installed.{C['RST']}")
            msg()
            sys.exit(1)
        return os.path.normpath(os.path.join(rootfs, rel_path.lstrip("/")))
    return os.path.normpath(os.path.abspath(spec))


def command_copy(args, configs: dict) -> None:
    src  = args.source
    dest = args.destination
    verbose = getattr(args, "verbose", False)
    move_mode = getattr(args, "move", False)

    src_path  = _resolve_copy_path(src)
    dest_path = _resolve_copy_path(dest)

    if not os.path.exists(src_path):
        msg()
        msg(f"{C['BRED']}Error: can't copy '{C['YELLOW']}{src}{C['BRED']}' because file does not exist.{C['RST']}")
        msg()
        sys.exit(1)

    msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Source: '{src_path}'{C['RST']}")
    msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Destination: '{dest_path}'{C['RST']}")

    dest_dir = os.path.dirname(dest_path)
    if not os.path.isdir(dest_dir):
        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Creating directory '{dest_dir}'...{C['RST']}")
        try:
            os.makedirs(dest_dir, exist_ok=True)
        except OSError as exc:
            msg(f"{C['BLUE']}[{C['RED']}!{C['BLUE']}] {C['CYAN']}Failure.{C['RST']}")
            msg()
            msg(f"{C['BRED']}Error: unable to create directory at '{C['YELLOW']}{dest_dir}{C['BRED']}'.{C['RST']}")
            msg()
            sys.exit(1)

    try:
        if move_mode:
            msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Moving files...{C['RST']}")
            shutil.move(src_path, dest_path)
        else:
            msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Copying files, this may take a while...{C['RST']}")
            if verbose:
                msg()
            if os.path.isdir(src_path):
                shutil.copytree(src_path, dest_path, symlinks=True,
                                copy_function=shutil.copy2)
            else:
                shutil.copy2(src_path, dest_path)
            if verbose:
                msg()
    except OSError as exc:
        msg(f"{C['BLUE']}[{C['RED']}!{C['BLUE']}] {C['CYAN']}Failure.{C['RST']}")
        msg()
        if move_mode:
            msg(f"{C['BRED']}Error: unable to move file into '{C['YELLOW']}{dest_path}{C['BRED']}'.{C['RST']}")
        else:
            msg(f"{C['BRED']}Error: unable to copy file into '{C['YELLOW']}{dest_path}{C['BRED']}'.{C['RST']}")
        msg()
        sys.exit(1)

    msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Finished.{C['RST']}")


# ---------------------------------------------------------------------------
# Help / version
# ---------------------------------------------------------------------------

def command_help(args, configs: dict) -> None:
    msg()
    msg(f"{C['BYELLOW']}Usage: {C['BCYAN']}{PROGRAM_NAME}{C['CYAN']} [COMMAND] [ARGUMENTS]{C['RST']}")
    msg()
    msg(f"{C['CYAN']}PRoot-Distro is a utility for managing Linux proot containers{C['RST']}")
    msg(f"{C['CYAN']}on Termux. It provides a standardized interface to install,{C['RST']}")
    msg(f"{C['CYAN']}launch, and manage Linux distributions.{C['RST']}")
    msg()
    msg(f"{C['CYAN']}List of available commands:{C['RST']}")
    msg()
    msg(f"  {C['GREEN']}help         {C['CYAN']}- Show this help information.{C['RST']}")
    msg(f"  {C['GREEN']}backup       {C['CYAN']}- Backup a specified distribution.{C['RST']}")
    msg(f"  {C['GREEN']}install      {C['CYAN']}- Install a specified Linux distribution.{C['RST']}")
    msg(f"  {C['GREEN']}list         {C['CYAN']}- List supported distributions and their{C['RST']}")
    msg(f"                 {C['CYAN']}installation status.{C['RST']}")
    msg(f"  {C['GREEN']}login        {C['CYAN']}- Start login shell for the specified distribution.{C['RST']}")
    msg(f"  {C['GREEN']}remove       {C['CYAN']}- Delete a specified Linux distribution.{C['RST']}")
    msg(f"                 {C['RED']}WARNING: this command destroys data!{C['RST']}")
    msg(f"  {C['GREEN']}rename       {C['CYAN']}- Rename installed distribution.{C['RST']}")
    msg(f"  {C['GREEN']}reset        {C['CYAN']}- Reinstall from scratch a specified distribution.{C['RST']}")
    msg(f"                 {C['RED']}WARNING: this command destroys data!{C['RST']}")
    msg(f"  {C['GREEN']}restore      {C['CYAN']}- Restore a specified distribution.{C['RST']}")
    msg(f"                 {C['RED']}WARNING: this command destroys data!{C['RST']}")
    msg(f"  {C['GREEN']}clear-cache  {C['CYAN']}- Clear cache of downloaded files.{C['RST']}")
    msg(f"  {C['GREEN']}copy         {C['CYAN']}- Copy files from/to distribution.{C['RST']}")
    msg()
    msg(f"{C['CYAN']}Each command has its own help: {C['GREEN']}{PROGRAM_NAME} <command> --help{C['RST']}")
    msg()
    msg(f"{C['CYAN']}Runtime data directory:{C['RST']}")
    msg(f"{C['YELLOW']}  {RUNTIME_DIR}{C['RST']}")
    msg()
    msg(f"{C['CYAN']}If you have issues with proot, try setting {C['GREEN']}PROOT_NO_SECCOMP=1{C['RST']}")
    msg()
    show_version()
    msg()


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROGRAM_NAME,
        description="Manage Linux proot containers on Termux.",
        add_help=False,
    )
    parser.add_argument("-h", "--help", action="store_true")
    sub = parser.add_subparsers(dest="command")

    # help
    p_help = sub.add_parser("help", aliases=["hel", "he", "h"], add_help=False)

    # install
    p_install = sub.add_parser("install", aliases=["add", "i", "in", "ins"], add_help=False)
    p_install.add_argument("alias")
    p_install.add_argument("--override-alias", dest="override_alias", metavar="ALIAS")
    p_install.add_argument("-h", "--help", action="store_true")

    # remove
    p_remove = sub.add_parser("remove", aliases=["rm"], add_help=False)
    p_remove.add_argument("alias")
    p_remove.add_argument("-h", "--help", action="store_true")

    # rename
    p_rename = sub.add_parser("rename", aliases=["mv"], add_help=False)
    p_rename.add_argument("orig_alias")
    p_rename.add_argument("new_alias")
    p_rename.add_argument("-h", "--help", action="store_true")

    # reset
    p_reset = sub.add_parser("reset", add_help=False)
    p_reset.add_argument("alias")
    p_reset.add_argument("-h", "--help", action="store_true")

    # login
    p_login = sub.add_parser("login", aliases=["sh"], add_help=False)
    p_login.add_argument("alias")
    p_login.add_argument("--user", default="root")
    p_login.add_argument("--fix-low-ports", dest="fix_low_ports", action="store_true")
    p_login.add_argument("--isolated", action="store_true")
    p_login.add_argument("--termux-home", dest="termux_home", action="store_true")
    p_login.add_argument("--shared-tmp", dest="shared_tmp", action="store_true")
    p_login.add_argument("--bind", action="append", metavar="PATH[:PATH]")
    p_login.add_argument("--no-link2symlink", dest="no_link2symlink", action="store_true")
    p_login.add_argument("--no-sysvipc", dest="no_sysvipc", action="store_true")
    p_login.add_argument("--no-kill-on-exit", dest="no_kill_on_exit", action="store_true")
    p_login.add_argument("--no-arch-warning", dest="no_arch_warning", action="store_true")
    p_login.add_argument("--kernel", metavar="STRING")
    p_login.add_argument("--hostname", metavar="STRING")
    p_login.add_argument("--work-dir", dest="work_dir", metavar="PATH")
    p_login.add_argument("--env", action="append", metavar="VAR=VALUE")
    p_login.add_argument("login_cmd", nargs=argparse.REMAINDER)
    p_login.add_argument("-h", "--help", action="store_true")

    # list
    p_list = sub.add_parser("list", aliases=["li", "ls"], add_help=False)
    p_list.add_argument("-v", "--verbose", action="store_true")
    p_list.add_argument("-h", "--help", action="store_true")

    # backup
    p_backup = sub.add_parser("backup", aliases=["bak", "bkp"], add_help=False)
    p_backup.add_argument("alias")
    p_backup.add_argument("--output", metavar="FILE")
    p_backup.add_argument("-h", "--help", action="store_true")

    # restore
    p_restore = sub.add_parser("restore", add_help=False)
    p_restore.add_argument("tarball", nargs="?")
    p_restore.add_argument("-h", "--help", action="store_true")

    # clear-cache
    p_clear = sub.add_parser("clear-cache", aliases=["clear", "cl"], add_help=False)
    p_clear.add_argument("-h", "--help", action="store_true")

    # copy
    p_copy = sub.add_parser("copy", aliases=["cp"], add_help=False)
    p_copy.add_argument("source")
    p_copy.add_argument("destination")
    p_copy.add_argument("-v", "--verbose", action="store_true")
    p_copy.add_argument("-m", "--move", action="store_true")
    p_copy.add_argument("-h", "--help", action="store_true")

    return parser


_HELP_COMMANDS = {
    "install":  lambda: (
        msg(), msg(f"{C['BYELLOW']}Usage: {C['BCYAN']}{PROGRAM_NAME} {C['GREEN']}install {C['CYAN']}[OPTIONS] ALIAS{C['RST']}"),
        msg(), msg(f"{C['CYAN']}Command aliases: {C['GREEN']}add, i, in, ins{C['RST']}"),
        msg(), msg(f"{C['CYAN']}Install a specified Linux distribution.{C['RST']}"),
        msg(), msg(f"{C['CYAN']}Options:{C['RST']}"), msg(),
        msg(f"  {C['GREEN']}--help                        {C['CYAN']}- Show this help.{C['RST']}"),
        msg(f"  {C['GREEN']}--override-alias [alias]      {C['CYAN']}- Install under a custom alias.{C['RST']}"),
        msg(),
        msg(f"{C['CYAN']}Override tarball URL via env: {C['GREEN']}PD_OVERRIDE_TARBALL_URL{C['RST']}"),
        msg(f"{C['CYAN']}Override checksum via env:    {C['GREEN']}PD_OVERRIDE_TARBALL_SHA256{C['RST']}"),
        msg(), show_version(), msg(),
    ),
    "remove":   lambda: (
        msg(), msg(f"{C['BYELLOW']}Usage: {C['BCYAN']}{PROGRAM_NAME} {C['GREEN']}remove {C['CYAN']}ALIAS{C['RST']}"),
        msg(), msg(f"{C['CYAN']}Command aliases: {C['GREEN']}rm{C['RST']}"),
        msg(), msg(f"{C['CYAN']}Remove a specified Linux distribution. No confirmation prompt.{C['RST']}"),
        msg(), show_version(), msg(),
    ),
    "rename":   lambda: (
        msg(), msg(f"{C['BYELLOW']}Usage: {C['BCYAN']}{PROGRAM_NAME} {C['GREEN']}rename {C['CYAN']}ORIG-ALIAS NEW-ALIAS{C['RST']}"),
        msg(), msg(f"{C['CYAN']}Command aliases: {C['GREEN']}mv{C['RST']}"),
        msg(), msg(f"{C['CYAN']}Rename an installed distribution.{C['RST']}"),
        msg(), show_version(), msg(),
    ),
    "reset":    lambda: (
        msg(), msg(f"{C['BYELLOW']}Usage: {C['BCYAN']}{PROGRAM_NAME} {C['GREEN']}reset {C['CYAN']}ALIAS{C['RST']}"),
        msg(), msg(f"{C['CYAN']}Reinstall the specified Linux distribution from scratch.{C['RST']}"),
        msg(), show_version(), msg(),
    ),
    "login":    lambda: (
        msg(), msg(f"{C['BYELLOW']}Usage: {C['BCYAN']}{PROGRAM_NAME} {C['GREEN']}login {C['CYAN']}[OPTIONS] ALIAS [-- COMMAND]{C['RST']}"),
        msg(), msg(f"{C['CYAN']}Command aliases: {C['GREEN']}sh{C['RST']}"),
        msg(), msg(f"{C['CYAN']}Options:{C['RST']}"), msg(),
        msg(f"  {C['GREEN']}--user [user]        {C['CYAN']}- Login as specified user (default: root).{C['RST']}"),
        msg(f"  {C['GREEN']}--fix-low-ports      {C['CYAN']}- Remap protected ports to higher numbers.{C['RST']}"),
        msg(f"  {C['GREEN']}--isolated           {C['CYAN']}- No access to host filesystem.{C['RST']}"),
        msg(f"  {C['GREEN']}--termux-home        {C['CYAN']}- Mount Termux home into the distro.{C['RST']}"),
        msg(f"  {C['GREEN']}--shared-tmp         {C['CYAN']}- Mount Termux tmp to /tmp.{C['RST']}"),
        msg(f"  {C['GREEN']}--bind [path:path]   {C['CYAN']}- Custom bind mount (repeatable).{C['RST']}"),
        msg(f"  {C['GREEN']}--no-link2symlink    {C['CYAN']}- Disable hardlink emulation.{C['RST']}"),
        msg(f"  {C['GREEN']}--no-sysvipc         {C['CYAN']}- Disable System V IPC emulation.{C['RST']}"),
        msg(f"  {C['GREEN']}--no-kill-on-exit    {C['CYAN']}- Wait for all processes before exit.{C['RST']}"),
        msg(f"  {C['GREEN']}--no-arch-warning    {C['CYAN']}- Suppress 32-bit arch warnings.{C['RST']}"),
        msg(f"  {C['GREEN']}--kernel [string]    {C['CYAN']}- Fake kernel release string.{C['RST']}"),
        msg(f"  {C['GREEN']}--hostname [string]  {C['CYAN']}- Custom hostname.{C['RST']}"),
        msg(f"  {C['GREEN']}--work-dir [path]    {C['CYAN']}- Set working directory.{C['RST']}"),
        msg(f"  {C['GREEN']}--env VAR=val        {C['CYAN']}- Set environment variable (repeatable).{C['RST']}"),
        msg(), show_version(), msg(),
    ),
    "list":     lambda: (
        msg(), msg(f"{C['BYELLOW']}Usage: {C['BCYAN']}{PROGRAM_NAME} {C['GREEN']}list{C['RST']}"),
        msg(), msg(f"{C['CYAN']}Command aliases: {C['GREEN']}li, ls{C['RST']}"),
        msg(), msg(f"{C['CYAN']}Options:{C['RST']}"), msg(),
        msg(f"  {C['GREEN']}--verbose   {C['CYAN']}- Detailed output.{C['RST']}"),
        msg(), show_version(), msg(),
    ),
    "backup":   lambda: (
        msg(), msg(f"{C['BYELLOW']}Usage: {C['BCYAN']}{PROGRAM_NAME} {C['GREEN']}backup {C['CYAN']}[OPTIONS] ALIAS{C['RST']}"),
        msg(), msg(f"{C['CYAN']}Command aliases: {C['GREEN']}bak, bkp{C['RST']}"),
        msg(), msg(f"{C['CYAN']}Options:{C['RST']}"), msg(),
        msg(f"  {C['GREEN']}--output [file]  {C['CYAN']}- Write tarball to file (auto-compress by extension).{C['RST']}"),
        msg(), show_version(), msg(),
    ),
    "restore":  lambda: (
        msg(), msg(f"{C['BYELLOW']}Usage: {C['BCYAN']}{PROGRAM_NAME} {C['GREEN']}restore {C['CYAN']}[FILENAME.TAR]{C['RST']}"),
        msg(), msg(f"{C['CYAN']}Restore from a backup tarball, or pipe from stdin (uncompressed).{C['RST']}"),
        msg(), show_version(), msg(),
    ),
    "clear-cache": lambda: (
        msg(), msg(f"{C['BYELLOW']}Usage: {C['BCYAN']}{PROGRAM_NAME} {C['GREEN']}clear-cache{C['RST']}"),
        msg(), msg(f"{C['CYAN']}Command aliases: {C['GREEN']}clear, cl{C['RST']}"),
        msg(), msg(f"{C['CYAN']}Remove all cached rootfs archives.{C['RST']}"),
        msg(), show_version(), msg(),
    ),
    "copy":     lambda: (
        msg(), msg(f"{C['BYELLOW']}Usage: {C['BCYAN']}{PROGRAM_NAME} {C['GREEN']}copy {C['CYAN']}[OPTIONS] [DIST:]SRC [DIST:]DEST{C['RST']}"),
        msg(), msg(f"{C['CYAN']}Command aliases: {C['GREEN']}cp{C['RST']}"),
        msg(), msg(f"{C['CYAN']}Options:{C['RST']}"), msg(),
        msg(f"  {C['GREEN']}--move     {C['CYAN']}- Move instead of copying.{C['RST']}"),
        msg(f"  {C['GREEN']}--verbose  {C['CYAN']}- Show copied files.{C['RST']}"),
        msg(), show_version(), msg(),
    ),
}

_ALIAS_TO_CANONICAL = {
    "add": "install", "i": "install", "in": "install", "ins": "install",
    "rm": "remove",
    "mv": "rename",
    "sh": "login",
    "li": "list", "ls": "list",
    "bak": "backup", "bkp": "backup",
    "clear": "clear-cache", "cl": "clear-cache",
    "cp": "copy",
    "h": "help", "he": "help", "hel": "help",
}

_COMMAND_HANDLERS = {
    "install":     command_install,
    "remove":      command_remove,
    "rename":      command_rename,
    "reset":       command_reset,
    "login":       command_login,
    "list":        command_list,
    "backup":      command_backup,
    "restore":     command_restore,
    "clear-cache": command_clear_cache,
    "copy":        command_copy,
    "help":        command_help,
}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    # Warn if running as root.
    if os.getuid() == 0:
        msg()
        msg(f"{C['BRED']}Warning: {PROGRAM_NAME} should not be executed as root user. "
            f"Do not send bug reports about messed up Termux environment, lost data and bricked devices.{C['RST']}")
        msg()

    # Warn if running inside proot (nested proot).
    try:
        with open(f"/proc/{os.getpid()}/status") as fh:
            for line in fh:
                if line.startswith("TracerPid:"):
                    tracer_pid = int(line.split()[1])
                    if tracer_pid != 0:
                        with open(f"/proc/{tracer_pid}/status") as tfh:
                            for tline in tfh:
                                if tline.startswith("Name:") and "proot" in tline:
                                    msg()
                                    msg(f"{C['BRED']}Error: {PROGRAM_NAME} should not be executed under PRoot.{C['RST']}")
                                    msg()
                                    sys.exit(1)
                    break
    except OSError:
        pass

    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help", "help", "hel", "he", "h"):
        configs = discover_configs()
        command_help(None, configs)
        sys.exit(0)

    raw_args = sys.argv[1:]

    # Intercept subcommand-level --help/-h before argparse runs, so that
    # missing required positionals don't produce an error instead of help.
    if len(raw_args) >= 2 and raw_args[1] in ("-h", "--help"):
        cmd = _ALIAS_TO_CANONICAL.get(raw_args[0], raw_args[0])
        if cmd in _HELP_COMMANDS:
            _HELP_COMMANDS[cmd]()
            sys.exit(0)

    parser = build_parser()
    args, _ = parser.parse_known_args(raw_args)

    command = args.command
    if command is None:
        msg()
        msg(f"{C['BRED']}Error: unknown command '{C['YELLOW']}{raw_args[0]}{C['BRED']}'.{C['RST']}")
        msg()
        msg(f"{C['CYAN']}View supported commands by: {C['GREEN']}{PROGRAM_NAME} help{C['RST']}")
        msg()
        sys.exit(1)

    # Resolve aliases.
    canonical = _ALIAS_TO_CANONICAL.get(command, command)

    # Show per-command help.
    if getattr(args, "help", False):
        if canonical in _HELP_COMMANDS:
            _HELP_COMMANDS[canonical]()
        else:
            command_help(args, {})
        sys.exit(0)

    # For login, handle the -- separator to split login_cmd.
    if canonical == "login" and "--" in raw_args:
        sep_idx = raw_args.index("--")
        args.login_cmd = raw_args[sep_idx + 1:]
    elif canonical == "login":
        args.login_cmd = []

    configs = discover_configs()

    handler = _COMMAND_HANDLERS.get(canonical)
    if handler is None:
        msg()
        msg(f"{C['BRED']}Error: unknown command '{C['YELLOW']}{command}{C['BRED']}'.{C['RST']}")
        msg()
        sys.exit(1)

    handler(args, configs)


if __name__ == "__main__":
    main()
