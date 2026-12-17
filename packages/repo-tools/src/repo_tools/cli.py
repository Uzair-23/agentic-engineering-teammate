from __future__ import annotations

import argparse
import sys

from pydantic import BaseModel

from repo_tools.repo import (
    find_symbols,
    get_repository_metadata,
    list_repository_files,
    read_file,
    search_code,
)
from repo_tools.schemas import (
    FindSymbolsInput,
    GetRepositoryMetadataInput,
    ListRepositoryFilesInput,
    ReadFileInput,
    SearchCodeInput,
)
from repo_tools.security import ToolSecurityError, ToolTimeoutError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_tools.cli",
        description="Deterministic repository inspection CLI (no LLM calls, no code execution).",
    )
    parser.add_argument(
        "--path",
        required=True,
        help="Path to the checked-out local repository directory.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("metadata", help="Detect language, package manager, test framework, and layout.")

    list_p = sub.add_parser("list-files", help="List bounded non-ignored repository files.")
    list_p.add_argument("--max-files", type=int, default=500)
    list_p.add_argument("--max-file-bytes", type=int, default=262_144)

    search_p = sub.add_parser("search", help="Search code with ripgrep.")
    search_p.add_argument("query", help="Search pattern or literal string.")
    search_p.add_argument("--glob", default=None, help="Optional ripgrep include glob.")
    search_p.add_argument("--max-results", type=int, default=50, help="Max results (1-200).")
    search_p.add_argument("--regex", action="store_true", help="Treat query as regex.")

    read_p = sub.add_parser("read", help="Read a bounded line range of a repository file.")
    read_p.add_argument("file", help="Relative path inside the repository.")
    read_p.add_argument("--start-line", type=int, default=1)
    read_p.add_argument("--end-line", type=int, default=None)
    read_p.add_argument("--max-lines", type=int, default=200)
    read_p.add_argument("--max-bytes", type=int, default=32_768)

    sym_p = sub.add_parser("symbols", help="Inspect Python AST symbols.")
    sym_p.add_argument("--file", default=None, help="Optional relative file filter.")
    sym_p.add_argument("--query", default=None, help="Optional symbol name/module substring.")
    sym_p.add_argument("--max-symbols", type=int, default=200)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    out: BaseModel
    try:
        if args.command == "metadata":
            out = get_repository_metadata(GetRepositoryMetadataInput(repo_path=args.path))
        elif args.command == "list-files":
            out = list_repository_files(
                ListRepositoryFilesInput(
                    repo_path=args.path,
                    max_files=args.max_files,
                    max_file_bytes=args.max_file_bytes,
                )
            )
        elif args.command == "search":
            out = search_code(
                SearchCodeInput(
                    repo_path=args.path,
                    query=args.query,
                    glob=args.glob,
                    max_results=args.max_results,
                    fixed_strings=not args.regex,
                )
            )
        elif args.command == "read":
            out = read_file(
                ReadFileInput(
                    repo_path=args.path,
                    relative_path=args.file,
                    start_line=args.start_line,
                    end_line=args.end_line,
                    max_lines=args.max_lines,
                    max_bytes=args.max_bytes,
                )
            )
        elif args.command == "symbols":
            out = find_symbols(
                FindSymbolsInput(
                    repo_path=args.path,
                    relative_path=args.file,
                    query=args.query,
                    max_symbols=args.max_symbols,
                )
            )
        else:  # pragma: no cover - argparse enforces subcommand
            parser.error(f"Unknown command: {args.command}")
            return 2
    except (
        ToolSecurityError,
        ToolTimeoutError,
        FileNotFoundError,
        ValueError,
        RuntimeError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(out.model_dump_json(indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
