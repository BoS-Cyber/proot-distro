import os
import stat
import sys
import tarfile
from concurrent.futures import ThreadPoolExecutor, as_completed

from proot_distro.constants import INSTALLED_ROOTFS_DIR, DISTRO_CONFIGS_DIR, PROGRAM_NAME
from proot_distro.colors import C, msg
from proot_distro.commands.help import _HELP_COMMANDS


# Maps file-extension suffixes to tarfile compression identifiers.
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
    Falls back to uncompressed ('') for unknown extensions.
    """
    low = filename.lower()
    for ext, comp in _COMPRESS_EXTS:
        if low.endswith(ext):
            return comp
    for ext in _UNSUPPORTED_EXTS:
        if low.endswith(ext):
            raise ValueError(f"Compression format '{ext}' is not supported.")
    return ''


def _count_entries(root: str) -> int:
    """Count all archive entries that would be produced for *root*.

    Uses the same walk logic as _archive_tree so the number is accurate:
    symlinked subdirectories count as one entry and are not descended into.
    """
    count = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, topdown=True):
        count += 1  # the directory itself
        count += len(filenames)
        i = 0
        while i < len(dirnames):
            if os.path.islink(os.path.join(dirpath, dirnames[i])):
                count += 1
                dirnames.pop(i)
            else:
                i += 1
        dirnames.sort()
    return count


def _add_path(tf: tarfile.TarFile, src: str, arcname: str) -> None:
    """Add *src* to *tf* as *arcname*, stripping ownership info.

    Block/character devices, FIFOs, and sockets are silently skipped.
    Symlinks are stored as symlinks (not followed). Regular files and
    directories are stored with their permissions intact.
    """
    try:
        st = os.lstat(src)
    except OSError:
        return
    m = st.st_mode
    if stat.S_ISBLK(m) or stat.S_ISCHR(m) or stat.S_ISFIFO(m) or stat.S_ISSOCK(m):
        return
    try:
        info = tf.gettarinfo(src, arcname=arcname)
    except OSError:
        return
    info.uid = 0
    info.gid = 0
    info.uname = ''
    info.gname = ''
    if stat.S_ISREG(m):
        try:
            with open(src, 'rb') as fh:
                tf.addfile(info, fh)
        except OSError:
            pass
    else:
        tf.addfile(info)  # directories and symlinks carry no data stream


def _archive_tree(tf: tarfile.TarFile, root: str, arcroot: str,
                  on_entry=None) -> None:
    """Recursively add every entry under *root* into *tf*.

    Archive paths are rooted at *arcroot*.  Symlinks to subdirectories are
    stored as symlinks; os.walk is prevented from descending into them so
    their contents are not duplicated.  Entries within each directory are
    sorted for deterministic output.  *on_entry* is called (no arguments)
    after each entry is processed.
    """
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, topdown=True):
        rel = os.path.relpath(dirpath, root)
        arc_dir = arcroot if rel == '.' else os.path.join(arcroot, rel)

        _add_path(tf, dirpath, arc_dir)
        if on_entry:
            on_entry()

        # Symlinked subdirectories: archive as symlinks, don't recurse into them.
        i = 0
        while i < len(dirnames):
            d = dirnames[i]
            if os.path.islink(os.path.join(dirpath, d)):
                _add_path(tf, os.path.join(dirpath, d), os.path.join(arc_dir, d))
                if on_entry:
                    on_entry()
                dirnames.pop(i)
            else:
                i += 1

        dirnames.sort()

        for fname in sorted(filenames):
            _add_path(tf, os.path.join(dirpath, fname), os.path.join(arc_dir, fname))
            if on_entry:
                on_entry()


def command_backup(args, configs: dict) -> None:
    distro_name = args.alias
    output_path = getattr(args, "output", None)

    if distro_name not in configs:
        msg()
        msg(f"{C['BRED']}Error: unknown distribution '{C['YELLOW']}{distro_name}{C['BRED']}' was requested for backup.{C['RST']}")
        msg()
        msg(f"{C['CYAN']}View supported distributions by: {C['GREEN']}{PROGRAM_NAME} list{C['RST']}")
        msg()
        sys.exit(1)

    rootfs_dir = os.path.join(INSTALLED_ROOTFS_DIR, distro_name)
    if not os.path.isdir(rootfs_dir):
        msg()
        msg(f"{C['BRED']}Error: distribution '{C['YELLOW']}{distro_name}{C['BRED']}' is not installed.{C['RST']}")
        msg()
        msg(f"{C['CYAN']}You can install it by: {C['GREEN']}{PROGRAM_NAME} install {distro_name}{C['RST']}")
        msg()
        sys.exit(1)

    cfg = configs[distro_name]
    config_file = cfg.config_path

    if output_path:
        if os.path.isdir(output_path):
            msg()
            msg(f"{C['BRED']}Error: cannot write to '{C['YELLOW']}{output_path}{C['BRED']}' because this path is a directory.{C['RST']}")
            _HELP_COMMANDS["backup"]()
            sys.exit(1)
        if os.path.isfile(output_path):
            msg()
            msg(f"{C['BRED']}Error: file '{C['YELLOW']}{output_path}{C['BRED']}' already exists. Please specify a different name.{C['RST']}")
            _HELP_COMMANDS["backup"]()
            sys.exit(1)
        try:
            compression = _compression_mode(output_path)
        except ValueError as exc:
            msg()
            msg(f"{C['BRED']}Error: {exc}{C['RST']}")
            msg()
            sys.exit(1)
        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Tarball will be written to '{output_path}'.{C['RST']}")
    else:
        if sys.stdout.isatty():
            msg()
            msg(f"{C['BRED']}Error: tarball cannot be printed to console. Please use option '{C['YELLOW']}--output{C['BRED']}' to specify a file or pipe the output to another command.{C['RST']}")
            msg()
            sys.exit(1)
        compression = ''
        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Tarball will be written to stdout.{C['RST']}")

    msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Backing up {C['YELLOW']}{cfg.name}{C['CYAN']}...{C['RST']}")

    msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Fixing file permissions in rootfs...{C['RST']}")

    def _fix_dir(dirpath: str, files: list) -> None:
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

    with ThreadPoolExecutor() as pool:
        futures = [
            pool.submit(_fix_dir, dirpath, files)
            for dirpath, _dirs, files in os.walk(rootfs_dir)
        ]
        for fut in as_completed(futures):
            fut.result()

    if not os.path.isfile(config_file):
        msg()
        msg(f"{C['BRED']}Error: config file '{C['YELLOW']}{config_file}{C['BRED']}' does not exist.{C['RST']}")
        msg()
        sys.exit(1)

    configs_base = os.path.basename(DISTRO_CONFIGS_DIR)    # proot-distro
    rootfs_base  = os.path.basename(INSTALLED_ROOTFS_DIR)  # installed-rootfs

    config_rel = os.path.join(configs_base, os.path.basename(config_file))
    rootfs_rel = os.path.join(rootfs_base, distro_name)

    msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Archiving the rootfs and plug-in...{C['RST']}")

    use_tty = sys.stderr.isatty()
    total_entries = 1 + _count_entries(rootfs_dir)  # +1 for the config file
    done = 0

    def _on_entry() -> None:
        nonlocal done
        done += 1
        if not use_tty:
            return
        pfx = f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}"
        pct = done * 100 // total_entries
        bar = "#" * (pct // 5) + "-" * (20 - pct // 5)
        sys.stderr.write(f"\r{pfx}[{bar}] {pct:3d}%  {done} / {total_entries} files{C['RST']}")
        sys.stderr.flush()

    try:
        if output_path:
            tar_mode = f'w:{compression}' if compression else 'w:'
            with tarfile.open(output_path, mode=tar_mode) as tf:
                _add_path(tf, config_file, config_rel)
                _on_entry()
                _archive_tree(tf, rootfs_dir, rootfs_rel, on_entry=_on_entry)
        else:
            with tarfile.open(fileobj=sys.stdout.buffer, mode='w|') as tf:
                _add_path(tf, config_file, config_rel)
                _on_entry()
                _archive_tree(tf, rootfs_dir, rootfs_rel, on_entry=_on_entry)
        if use_tty:
            sys.stderr.write("\r\033[K")
            sys.stderr.flush()
        msg(f"{C['BLUE']}[{C['GREEN']}*{C['BLUE']}] {C['CYAN']}Finished backing up.{C['RST']}")
    except (OSError, tarfile.TarError) as exc:
        if use_tty:
            sys.stderr.write("\r\033[K")
            sys.stderr.flush()
        msg(f"{C['BLUE']}[{C['RED']}!{C['BLUE']}] {C['CYAN']}Failed to create archive: {exc}{C['RST']}")
        if output_path:
            try:
                os.remove(output_path)
            except OSError:
                pass
        sys.exit(1)
