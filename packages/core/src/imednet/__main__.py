"""Allow running the iMednet CLI via ``python -m imednet``."""

from __future__ import annotations

from imednet.cli import app

if __name__ == "__main__":
    app()
