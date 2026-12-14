#!/usr/bin/env python3
"""Minimal GIT_ASKPASS helper reading GITHUB_CLONE_TOKEN from environment."""

from __future__ import annotations

import os
import sys


def main() -> int:
    prompt = sys.argv[1].lower() if len(sys.argv) > 1 else ""
    if "username" in prompt:
        sys.stdout.write("x-access-token\n")
        return 0
    if "password" in prompt:
        sys.stdout.write(os.environ.get("GITHUB_CLONE_TOKEN", "") + "\n")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
