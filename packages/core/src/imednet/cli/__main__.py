"""Allow running the iMednet CLI via ``python -m imednet.cli``."""

from __future__ import annotations

from . import app

if __name__ == "__main__":
    app()
