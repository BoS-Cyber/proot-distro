#!/usr/bin/env python3
import shutil
import sys
from setuptools import setup, find_packages

if shutil.which("proot") is None:
    print(
        "Proot is not available on your system. Install it with: apt install proot",
        file=sys.stderr,
    )
    sys.exit(1)
