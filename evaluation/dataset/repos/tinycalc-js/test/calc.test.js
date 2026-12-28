import assert from "node:assert/strict";
import test from "node:test";
import { clamp, sumIntegers } from "../src/calc.js";

test("sumIntegers adds numbers", () => {
  assert.equal(sumIntegers([1, 2, 3]), 6);
});

test("clamp preserves in-range values", () => {
  assert.equal(clamp(5, 0, 10), 5);
});
