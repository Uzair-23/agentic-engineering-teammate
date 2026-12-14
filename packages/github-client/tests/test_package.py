from __future__ import annotations

from pathlib import Path

from github_client import GitHubClient, GitHubClientConfig, GitHubClientError


def test_package_exports_skeleton_types(tmp_path: Path) -> None:
    pem_path = tmp_path / "dummy.pem"
    pem_path.write_text("placeholder", encoding="utf-8")

    config = GitHubClientConfig(app_id=12345, private_key_path=pem_path)
    client = GitHubClient(config)

    assert client.config.app_id == 12345
    assert str(client.config.api_base_url).rstrip("/") == "https://api.github.com"
    assert issubclass(GitHubClientError, Exception)
