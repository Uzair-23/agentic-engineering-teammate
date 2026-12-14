from __future__ import annotations

import argparse
import asyncio
import json
import sys

from github_client import GitHubClient, GitHubClientConfig

from checkout.config import load_checkout_settings
from checkout.exceptions import CheckoutError
from checkout.service import checkout_repository


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m checkout",
        description="Safely shallow-clone a GitHub repository into an isolated workspace.",
    )
    parser.add_argument("--installation-id", type=int, required=True, help="GitHub installation ID")
    parser.add_argument("--owner", type=str, required=True, help="Repository owner")
    parser.add_argument("--name", type=str, required=True, help="Repository name")
    return parser.parse_args(argv)


async def _run_cli(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    settings = load_checkout_settings()

    client_config = GitHubClientConfig(
        app_id=settings.GITHUB_APP_ID,
        private_key_path=settings.GITHUB_APP_PRIVATE_KEY_PATH,
        api_base_url=settings.GITHUB_API_BASE_URL,
    )
    async with GitHubClient(client_config) as github_client:
        report = await checkout_repository(
            github_client,
            installation_id=args.installation_id,
            owner=args.owner,
            name=args.name,
            workspace_root=settings.CHECKOUT_WORKSPACE_ROOT,
            repo_max_size_mb=settings.REPO_MAX_SIZE_MB,
            repo_max_file_count=settings.REPO_MAX_FILE_COUNT,
            timeout_seconds=settings.CHECKOUT_TIMEOUT_SECONDS,
        )

    sys.stdout.write(report.model_dump_json(indent=2) + "\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `python -m checkout`."""
    try:
        return asyncio.run(_run_cli(argv))
    except CheckoutError as exc:
        sys.stderr.write(json.dumps({"error": type(exc).__name__, "message": str(exc)}) + "\n")
        return 1
    except Exception as exc:
        sys.stderr.write(
            json.dumps({"error": type(exc).__name__, "message": "Checkout failed unexpectedly"})
            + "\n"
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
