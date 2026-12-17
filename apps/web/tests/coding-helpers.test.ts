import assert from "node:assert/strict";
import test from "node:test";
import {
  describeCodingFailure,
  shouldFetchCodingArtifacts,
  splitUnifiedDiffByFile,
} from "../lib/coding-helpers.ts";
import { getPollIntervalMs } from "../lib/plan-helpers.ts";

test("splitUnifiedDiffByFile splits multi-file diffs and classifies plain lines", () => {
  const raw = [
    "diff --git a/app/calc.py b/app/calc.py",
    "--- a/app/calc.py",
    "+++ b/app/calc.py",
    "@@ -1,2 +1,2 @@",
    "-    return a + b",
    "+    return a - b",
    "diff --git a/tests/test_calc.py b/tests/test_calc.py",
    "--- a/tests/test_calc.py",
    "+++ b/tests/test_calc.py",
    "@@ -1,1 +1,2 @@",
    "+    assert subtract(5, 3) == 2",
  ].join("\n");

  const parsed = splitUnifiedDiffByFile(raw);
  assert.equal(parsed.length, 2);
  assert.equal(parsed[0].path, "app/calc.py");
  assert.equal(parsed[0].lines[4].kind, "remove");
  assert.equal(parsed[0].lines[5].kind, "add");
  assert.equal(parsed[1].path, "tests/test_calc.py");
});

test("describeCodingFailure highlights SECRET_DETECTED and SCOPE_VIOLATION prominently", () => {
  const secretAlert = describeCodingFailure("SECRET_DETECTED");
  assert.ok(secretAlert !== null);
  assert.equal(secretAlert.severity, "critical");

  const scopeAlert = describeCodingFailure("SCOPE_VIOLATION");
  assert.ok(scopeAlert !== null);
  assert.equal(scopeAlert.severity, "critical");

  assert.equal(describeCodingFailure(null), null);
});

test("getPollIntervalMs continues during CODING and stops at coding_complete", () => {
  assert.equal(
    getPollIntervalMs({ status: "CODING", current_stage: "apply_edits" }),
    3000,
  );
  assert.equal(
    getPollIntervalMs({ status: "CODING", current_stage: "coding_complete" }),
    null,
  );
  assert.equal(
    shouldFetchCodingArtifacts({
      status: "CODING",
      current_stage: "coding_complete",
      failure_reason: null,
      coding_summary: null,
    }),
    true,
  );
});
