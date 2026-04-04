import hashlib
import os
import shutil
import time
import urllib.error
import urllib.request

from proot_distro.constants import PROGRAM_VERSION
from proot_distro.colors import C, msg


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
