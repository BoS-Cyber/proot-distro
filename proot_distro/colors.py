import os
import shutil
import subprocess
import sys

from proot_distro.constants import PROGRAM_VERSION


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
