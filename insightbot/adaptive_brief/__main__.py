"""Allow running via `python -m insightbot.adaptive_brief`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
