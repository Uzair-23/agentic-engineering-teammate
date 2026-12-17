"""Re-export of `repo_tools.cli`."""

from repo_tools.cli import build_parser, main

__all__ = ["build_parser", "main"]

if __name__ == "__main__":
    raise SystemExit(main())
