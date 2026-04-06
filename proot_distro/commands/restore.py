import os
import stat
import sys
import tarfile

from proot_distro.constants import DISTRO_CONFIGS_DIR, INSTALLED_ROOTFS_DIR
from proot_distro.colors import C, msg


# Maps file-extension suffixes to tarfile open-mode read identifiers.
_COMPRESS_EXTS = (
    ('.tar.gz',   'gz'),
    ('.tgz',      'gz'),
    ('.tar.bz2',  'bz2'),
    ('.tbz2',     'bz2'),
    ('.tar.xz',   'xz'),
    ('.txz',      'xz'),
    ('.tar',      ''),
)

# Extensions that look like compression requests but are not supported.
_UNSUPPORTED_EXTS = ('.tar.zst', '.tzst', '.tar.lz4', '.tar.lz', '.tar.lzma', '.tlzma')


def _compression_mode(filename: str) -> str:
    """Return the tarfile compression suffix for *filename*'s extension.

    Raises ValueError for recognised-but-unsupported formats.
    Falls back to transparent/auto detection ('*') for unknown extensions.
    """
    low = filename.lower()
    for ext, comp in _COMPRESS_EXTS:
        if low.endswith(ext):
            return comp
    for ext in _UNSUPPORTED_EXTS:
        if low.endswith(ext):
            raise ValueError(f"Compression format '{ext}' is not supported.")
    return '*'


def _extract_member(tf: tarfile.TarFile, member: tarfile.TarInfo,
                    configs_parent: str, configs_base: str,
                    rootfs_parent: str, rootfs_base: str) -> bool:
    """Extract a single tar member to the correct destination.

    Returns True if the entry was extracted, False if skipped.
    """
    name = member.name.lstrip('/')

    if name.startswith(configs_base + '/') or name == configs_base:
        dest_root = configs_parent
    elif name.startswith(rootfs_base + '/') or name == rootfs_base:
        dest_root = rootfs_parent
    else:
        return False

    dest = os.path.join(dest_root, name)

    # Remove any existing entry at the destination to avoid conflicts.
    try:
        if os.path.islink(dest) or os.path.isfile(dest):
            os.remove(dest)
        elif os.path.isdir(dest):
            # Only remove non-empty dirs if the tar entry is not a dir itself;
            # for directories we merge rather than replace.
            if not member.isdir():
                import shutil
                shutil.rmtree(dest)
    except OSError:
        pass

    if member.isdir():
        os.makedirs(dest, exist_ok=True)
        try:
            os.chmod(dest, stat.S_IMODE(member.mode))
        except OSError:
            pass
        return True

    parent = os.path.dirname(dest)
    if parent:
        os.makedirs(parent, exist_ok=True)

    if member.issym():
        os.symlink(member.linkname, dest)
        return True

    if member.islnk():
        # Hard link — resolve target within same dest_root.
        link_target = os.path.join(dest_root, member.linkname.lstrip('/'))
        try:
            os.link(link_target, dest)
        except OSError:
            pass
        return True

    if member.isreg():
        fobj = tf.extractfile(member)
        if fobj is None:
            return False
        try:
            with open(dest, 'wb') as out:
                while True:
                    chunk = fobj.read(1 << 17)   # 128 KiB
                    if not chunk:
                        break
                    out.write(chunk)
        finally:
            fobj.close()
        try:
            os.chmod(dest, stat.S_IMODE(member.mode))
        except OSError:
            pass
        return True

    # Skip device files, FIFOs, sockets, etc.
    return False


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
            from proot_distro.commands.help import _HELP_COMMANDS
            msg()
            msg(f"{C['BRED']}Error: tarball file path is not specified and it looks like nothing is being piped via stdin either.{C['RST']}")
            _HELP_COMMANDS["restore"]()
            sys.exit(1)

    configs_parent = os.path.dirname(DISTRO_CONFIGS_DIR)
    configs_base   = os.path.basename(DISTRO_CONFIGS_DIR)
    rootfs_parent  = os.path.dirname(INSTALLED_ROOTFS_DIR)
    rootfs_base    = os.path.basename(INSTALLED_ROOTFS_DIR)

    os.makedirs(DISTRO_CONFIGS_DIR, exist_ok=True)
    os.makedirs(INSTALLED_ROOTFS_DIR, exist_ok=True)

    msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Extracting distribution plug-in and rootfs from the tarball...{C['RST']}")

    use_tty = sys.stderr.isatty()
    done = 0

    def _on_entry(total: int) -> None:
        nonlocal done
        done += 1
        if not use_tty:
            return
        pfx = f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}"
        if total:
            pct = done * 100 // total
            bar = "#" * (pct // 5) + "-" * (20 - pct // 5)
            sys.stderr.write(f"\r{pfx}[{bar}] {pct:3d}%  {done} / {total} files{C['RST']}")
        else:
            # Streaming mode: no total known up front — show a spinner/counter.
            sys.stderr.write(f"\r{pfx}{done} files extracted...{C['RST']}")
        sys.stderr.flush()

    try:
        if tarball:
            comp = _compression_mode(tarball)
            tar_mode = f'r:{comp}' if comp != '*' else 'r:*'
            open_kwargs = dict(name=tarball, mode=tar_mode)
        else:
            # stdin — always streaming, uncompressed (caller must decompress).
            open_kwargs = dict(fileobj=sys.stdin.buffer, mode='r|')

        with tarfile.open(**open_kwargs) as tf:
            if tarball:
                # Seekable: pre-collect members for accurate progress bar.
                members = [m for m in tf.getmembers()
                           if not (m.isblk() or m.ischr() or m.isfifo())]
                total = len(members)
                for member in members:
                    _extract_member(tf, member,
                                    configs_parent, configs_base,
                                    rootfs_parent, rootfs_base)
                    _on_entry(total)
            else:
                # Streaming: iterate as entries arrive; total unknown.
                for member in tf:
                    if member.isblk() or member.ischr() or member.isfifo():
                        continue
                    _extract_member(tf, member,
                                    configs_parent, configs_base,
                                    rootfs_parent, rootfs_base)
                    _on_entry(0)

        if use_tty:
            sys.stderr.write("\r\033[K")
            sys.stderr.flush()
        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Finished.{C['RST']}")

    except (OSError, tarfile.TarError) as exc:
        if use_tty:
            sys.stderr.write("\r\033[K")
            sys.stderr.flush()
        msg(f"{C['BLUE']}[{C['RED']}!{C['BLUE']}] {C['CYAN']}Failed to restore distribution: {exc}{C['RST']}")
        msg()
        msg(f"{C['BRED']}The tarball may be corrupted or was not created by PRoot-Distro. "
            f"Note that a tarball piped to stdin must be uncompressed.{C['RST']}")
        msg()
        sys.exit(1)
    except ValueError as exc:
        msg()
        msg(f"{C['BRED']}Error: {exc}{C['RST']}")
        msg()
        sys.exit(1)
