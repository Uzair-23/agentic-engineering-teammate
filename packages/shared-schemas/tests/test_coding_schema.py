from __future__ import annotations

import pytest
from pydantic import ValidationError

from shared_schemas import (
    FileEdit,
    GeneratedEditsBatch,
    TextReplacement,
    compute_canonical_hash,
)


def test_file_edit_strict_validation_and_hash() -> None:
    modify_edit = FileEdit(
        path="src/app.py",
        operation="modify",
        replacements=[TextReplacement(old_text="return a - b", new_text="return a + b")],
    )
    create_edit = FileEdit(
        path="tests/test_app.py",
        operation="create",
        content="def test_ok() -> None:\n    assert True\n",
    )
    batch = GeneratedEditsBatch(edits=[modify_edit, create_edit], summary="Fix add and add test")
    assert compute_canonical_hash(batch) == compute_canonical_hash(batch.model_dump(mode="json"))

    with pytest.raises(ValidationError):
        FileEdit.model_validate(
            {
                "path": "src/app.py",
                "operation": "modify",
                "replacements": [{"old_text": "a", "new_text": "b"}],
                "extra_field": 123,
            }
        )

    with pytest.raises(ValidationError):
        FileEdit(path="src/app.py", operation="modify", content="should fail")

    with pytest.raises(ValidationError):
        FileEdit(
            path="src/app.py",
            operation="create",
            replacements=[TextReplacement(old_text="a", new_text="b")],
        )
