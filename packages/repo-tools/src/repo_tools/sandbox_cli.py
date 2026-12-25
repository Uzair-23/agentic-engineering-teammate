"""JSON-line stdin/stdout CLI executed inside the sandbox container by sandbox-manager."""

from __future__ import annotations

import json
import sys
from typing import Any

from pydantic import ValidationError

from repo_tools.editing import ApplyEditsInput, apply_edits
from repo_tools.exporting import (
    ExportBinaryFileError,
    ExportFilesInput,
    ExportLimitError,
    ExportScopeError,
    export_workspace_files,
)
from repo_tools.repo import list_repository_files, read_file, search_code
from repo_tools.schemas import ListRepositoryFilesInput, ReadFileInput, SearchCodeInput
from repo_tools.security import ToolSecurityError, ToolTimeoutError


def _error_payload(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error_code": code, "message": message}


def execute_sandbox_request(operation: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Dispatch a single sandboxed repository operation and return (exit_code, response_dict)."""
    try:
        if operation == "list-files":
            inp = ListRepositoryFilesInput.model_validate(payload)
            out = list_repository_files(inp)
            return 0, {"ok": True, "result": out.model_dump(mode="json")}
        if operation == "read-file":
            read_inp = ReadFileInput.model_validate(payload)
            read_out = read_file(read_inp)
            return 0, {"ok": True, "result": read_out.model_dump(mode="json")}
        if operation == "search":
            search_inp = SearchCodeInput.model_validate(payload)
            search_out = search_code(search_inp)
            return 0, {"ok": True, "result": search_out.model_dump(mode="json")}
        if operation == "apply-edits":
            edit_inp = ApplyEditsInput.model_validate(payload)
            edit_out = apply_edits(edit_inp)
            return (0 if edit_out.applied else 2), {
                "ok": edit_out.applied,
                "result": edit_out.model_dump(mode="json"),
            }
        if operation == "export-files":
            export_inp = ExportFilesInput.model_validate(payload)
            export_out = export_workspace_files(export_inp)
            return 0, {"ok": True, "result": export_out.model_dump(mode="json")}
        return 1, _error_payload("UNKNOWN_OPERATION", f"Unsupported operation: {operation!r}")
    except ValidationError as exc:
        return 1, _error_payload("VALIDATION_ERROR", str(exc))
    except ExportScopeError as exc:
        return 1, _error_payload("SCOPE_VIOLATION", str(exc))
    except ExportBinaryFileError as exc:
        return 1, _error_payload("BINARY_FILE_NOT_ALLOWED", str(exc))
    except ExportLimitError as exc:
        return 1, _error_payload("EXPORT_LIMIT_EXCEEDED", str(exc))
    except ToolSecurityError as exc:
        return 1, _error_payload("SECURITY_ERROR", str(exc))
    except ToolTimeoutError as exc:
        return 1, _error_payload("TIMEOUT_ERROR", str(exc))
    except FileNotFoundError as exc:
        return 1, _error_payload("NOT_FOUND", str(exc))
    except (ValueError, RuntimeError) as exc:
        return 1, _error_payload("TOOL_ERROR", str(exc))


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if len(args) != 1:
        sys.stdout.write(
            json.dumps(_error_payload("INVALID_ARGS", "Expected single operation argument")) + "\n"
        )
        return 1

    operation = args[0]
    raw_line = sys.stdin.buffer.readline()
    try:
        payload = json.loads(raw_line.decode("utf-8")) if raw_line.strip() else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        sys.stdout.write(
            json.dumps(_error_payload("INVALID_JSON", f"Malformed stdin JSON: {exc}")) + "\n"
        )
        return 1

    if not isinstance(payload, dict):
        sys.stdout.write(
            json.dumps(_error_payload("INVALID_JSON", "Payload must be a JSON object")) + "\n"
        )
        return 1

    rc, response = execute_sandbox_request(operation, payload)
    sys.stdout.write(json.dumps(response) + "\n")
    sys.stdout.flush()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
