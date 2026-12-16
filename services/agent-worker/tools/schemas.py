from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator


class GetRepositoryMetadataInput(BaseModel):
    """Input for deterministic repository metadata detection."""

    repo_path: str = Field(min_length=1)
    timeout_seconds: float = Field(default=10.0, gt=0.0, le=60.0)


class RepositoryMetadataOutput(BaseModel):
    """Detected static metadata for a checked-out repository."""

    language: str
    package_manager: str
    test_framework: str
    entry_points: list[str]
    layout: dict[str, object]
    marker_files: list[str]
    commit_sha: str
    cache_hit: bool = False


class ListRepositoryFilesInput(BaseModel):
    """Input for listing bounded non-ignored repository files."""

    repo_path: str = Field(min_length=1)
    max_files: int = Field(default=500, ge=1, le=1000)
    max_file_bytes: int = Field(default=262_144, ge=1, le=1_048_576)
    timeout_seconds: float = Field(default=15.0, gt=0.0, le=60.0)


class RepositoryFileEntry(BaseModel):
    """Metadata for a single indexed repository file."""

    path: str
    size_bytes: int = Field(ge=0)


class ListRepositoryFilesOutput(BaseModel):
    """Bounded file inventory for a checked-out repository."""

    files: list[RepositoryFileEntry]
    total_scanned: int = Field(ge=0)
    truncated: bool = False
    commit_sha: str
    cache_hit: bool = False


class ReadFileInput(BaseModel):
    """Input for reading a bounded line range of a repository file."""

    repo_path: str = Field(min_length=1)
    relative_path: str = Field(min_length=1)
    start_line: int = Field(default=1, ge=1)
    end_line: int | None = Field(default=None, ge=1)
    max_lines: int = Field(default=200, ge=1, le=1000)
    max_bytes: int = Field(default=32_768, ge=1, le=262_144)

    @model_validator(mode="after")
    def _validate_range(self) -> ReadFileInput:
        if self.end_line is not None and self.end_line < self.start_line:
            raise ValueError("end_line must be >= start_line")
        return self


class ReadFileOutput(BaseModel):
    """Bounded UTF-8 slice of a validated repository file."""

    path: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=0)
    total_lines: int = Field(ge=0)
    content: str
    bytes_read: int = Field(ge=0)
    truncated: bool = False


class SearchCodeInput(BaseModel):
    """Input for bounded ripgrep search over a repository checkout."""

    repo_path: str = Field(min_length=1)
    query: str = Field(min_length=1, max_length=256)
    fixed_strings: bool = True
    case_sensitive: bool = False
    glob: str | None = Field(default=None, max_length=128)
    max_results: int = Field(default=50, ge=1, le=200)
    max_filesize: str = Field(default="256K", min_length=1, max_length=16)
    timeout_seconds: float = Field(default=10.0, gt=0.0, le=60.0)


class CodeSearchMatch(BaseModel):
    """Single bounded ripgrep match."""

    path: str
    line_number: int = Field(ge=1)
    line_text: str


class SearchCodeOutput(BaseModel):
    """Bounded ripgrep search results."""

    query: str
    matches: list[CodeSearchMatch]
    total_matches: int = Field(ge=0)
    truncated: bool = False


SymbolKind = Literal["function", "async_function", "class", "method", "import", "import_from"]


class FindSymbolsInput(BaseModel):
    """Input for AST-based Python symbol indexing and lookup."""

    repo_path: str = Field(min_length=1)
    relative_path: str | None = None
    query: str | None = None
    kind: SymbolKind | None = None
    max_symbols: int = Field(default=200, ge=1, le=1000)
    timeout_seconds: float = Field(default=15.0, gt=0.0, le=60.0)


class SymbolEntry(BaseModel):
    """AST-extracted Python symbol mapped to file and line span."""

    path: str
    name: str
    kind: SymbolKind
    line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    parent: str | None = None
    module: str | None = None


class FindSymbolsOutput(BaseModel):
    """Bounded AST-derived Python symbol index results."""

    symbols: list[SymbolEntry]
    total_symbols: int = Field(ge=0)
    truncated: bool = False
    commit_sha: str
    cache_hit: bool = False


class FindTestsForFileInput(BaseModel):
    """Input for mapping a source file to candidate pytest test files."""

    repo_path: str = Field(min_length=1)
    relative_path: str = Field(min_length=1)
    max_results: int = Field(default=20, ge=1, le=100)


class TestCandidate(BaseModel):
    """Candidate test file linked via symbol imports or naming conventions."""

    path: str
    reasons: list[str]
    score: int = Field(ge=1)


class FindTestsForFileOutput(BaseModel):
    """Ranked candidate pytest test files for a target repository file."""

    target_file: str
    candidates: list[TestCandidate]
    commit_sha: str
