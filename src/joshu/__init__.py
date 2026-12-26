"""Joshu: a coding agent for the terminal. See joshu.sdk for the Python API."""

import os

# Prevent Intel Fortran's forrtl (pulled in by scipy/torch/chromadb on Windows)
# from aborting the process on Ctrl+C instead of raising Python KeyboardInterrupt.
if os.name == "nt":
    os.environ.setdefault("FOR_DISABLE_CONSOLE_CTRL_HANDLER", "1")

from joshu._version import __version__

__all__ = ["__version__", "Session", "Result", "run"]


def __getattr__(name):
    # Imported on first use: the agent pulls in tools and config
    if name in ("Session", "Result", "run"):
        from joshu import sdk

        return getattr(sdk, name)
    raise AttributeError(f"module 'joshu' has no attribute {name!r}")
