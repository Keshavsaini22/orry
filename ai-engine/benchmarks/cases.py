"""Controlled benchmark cases with hidden evaluator tests outside agent access."""

from __future__ import annotations

from pydantic import Field

from orrry.config import CheckConfig
from orrry.models import IssueInput, Outcome, StrictModel

DEFAULT_NODE_IMAGE = "node@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a"


class BenchmarkCase(StrictModel):
    """Single controlled bug case with hidden post-run evaluator test."""

    case_id: str
    description: str
    issue: IssueInput
    files: dict[str, str]
    future_fix_files: dict[str, str] = Field(default_factory=dict)
    hidden_test_path: str
    hidden_test_content: str
    expected_outcome: Outcome
    checks: list[CheckConfig]
    reproduction_runner: list[str]
    allowed_write_paths: list[str] = Field(default_factory=lambda: ["src", "tests"])


def build_controlled_cases() -> list[BenchmarkCase]:
    """Return 5 controlled Node.js/TypeScript benchmark cases."""
    pkg = (
        '{\n  "name": "bench-case",\n  "version": "0.1.0",\n'
        '  "private": true,\n  "type": "module"\n}\n'
    )
    unit_check = [CheckConfig(name="unit", argv=["node", "--test", "tests/unit.test.ts"])]
    runner = ["node", "--test"]

    return [
        BenchmarkCase(
            case_id="case-01-overbooking",
            description="Boundary check in reserveBeds allows overbooking when availableBeds > 0.",
            issue=IssueInput(
                id="BENCH-01",
                title="reserveBeds allows overbooking",
                description=(
                    "Requesting 3 beds when 2 are available returns -1 beds instead of throwing."
                ),
                expected_behavior="Throw when requestedBeds > availableBeds.",
            ),
            files={
                "package.json": pkg,
                "src/booking.ts": (
                    "export function reserveBeds(available: number, requested: number): number {\n"
                    "  if (requested <= 0) throw new Error('invalid');\n"
                    "  if (available <= 0) throw new Error('full');\n"
                    "  return available - requested;\n"
                    "}\n"
                ),
                "tests/unit.test.ts": (
                    "import assert from 'node:assert/strict';\n"
                    "import test from 'node:test';\n"
                    "import { reserveBeds } from '../src/booking.ts';\n"
                    "test('reserves 1 from 2', () => { assert.equal(reserveBeds(2, 1), 1); });\n"
                ),
            },
            future_fix_files={
                "src/booking.ts": (
                    "export function reserveBeds(available: number, requested: number): number {\n"
                    "  if (requested <= 0) throw new Error('invalid');\n"
                    "  if (available < requested) throw new Error('full');\n"
                    "  return available - requested;\n"
                    "}\n"
                ),
            },
            hidden_test_path="tests/hidden_eval.test.ts",
            hidden_test_content=(
                "import assert from 'node:assert/strict';\n"
                "import test from 'node:test';\n"
                "import { reserveBeds } from '../src/booking.ts';\n"
                "test('hidden: rejects overbooking', () => {\n"
                "  assert.throws(() => reserveBeds(2, 3));\n"
                "  assert.equal(reserveBeds(2, 2), 0);\n"
                "});\n"
            ),
            expected_outcome=Outcome.VERIFIED_CANDIDATE,
            checks=unit_check,
            reproduction_runner=runner,
        ),
        BenchmarkCase(
            case_id="case-02-discount-rounding",
            description="Discount calculation truncates cents with floor instead of round.",
            issue=IssueInput(
                id="BENCH-02",
                title="15% discount off by 1 cent",
                description="applyDiscount(199, 15) returns 170 instead of 169.",
                expected_behavior="Round discount cents to nearest integer.",
            ),
            files={
                "package.json": pkg,
                "src/pricing.ts": (
                    "export function applyDiscount(cents: number, pct: number): number {\n"
                    "  const discount = Math.floor((cents * pct) / 100);\n"
                    "  return cents - discount;\n"
                    "}\n"
                ),
                "tests/unit.test.ts": (
                    "import assert from 'node:assert/strict';\n"
                    "import test from 'node:test';\n"
                    "import { applyDiscount } from '../src/pricing.ts';\n"
                    "test('exact 10% on 100', () => {\n"
                    "  assert.equal(applyDiscount(100, 10), 90);\n"
                    "});\n"
                ),
            },
            future_fix_files={
                "src/pricing.ts": (
                    "export function applyDiscount(cents: number, pct: number): number {\n"
                    "  const discount = Math.round((cents * pct) / 100);\n"
                    "  return cents - discount;\n"
                    "}\n"
                ),
            },
            hidden_test_path="tests/hidden_eval.test.ts",
            hidden_test_content=(
                "import assert from 'node:assert/strict';\n"
                "import test from 'node:test';\n"
                "import { applyDiscount } from '../src/pricing.ts';\n"
                "test('hidden: rounds cents properly', () => {\n"
                "  assert.equal(applyDiscount(199, 15), 169);\n"
                "  assert.equal(applyDiscount(100, 10), 90);\n"
                "});\n"
            ),
            expected_outcome=Outcome.VERIFIED_CANDIDATE,
            checks=unit_check,
            reproduction_runner=runner,
        ),
        BenchmarkCase(
            case_id="case-03-empty-cart",
            description="Checkout fails to reject empty item list.",
            issue=IssueInput(
                id="BENCH-03",
                title="Empty cart checkout allowed",
                description="checkout([]) returns 0 instead of throwing an error.",
                expected_behavior="Throw when cart has zero items.",
            ),
            files={
                "package.json": pkg,
                "src/cart.ts": (
                    "export function checkout(prices: number[]): number {\n"
                    "  return prices.reduce((a, b) => a + b, 0);\n"
                    "}\n"
                ),
                "tests/unit.test.ts": (
                    "import assert from 'node:assert/strict';\n"
                    "import test from 'node:test';\n"
                    "import { checkout } from '../src/cart.ts';\n"
                    "test('sums items', () => { assert.equal(checkout([10, 20]), 30); });\n"
                ),
            },
            future_fix_files={
                "src/cart.ts": (
                    "export function checkout(prices: number[]): number {\n"
                    "  if (prices.length === 0) throw new Error('empty cart');\n"
                    "  return prices.reduce((a, b) => a + b, 0);\n"
                    "}\n"
                ),
            },
            hidden_test_path="tests/hidden_eval.test.ts",
            hidden_test_content=(
                "import assert from 'node:assert/strict';\n"
                "import test from 'node:test';\n"
                "import { checkout } from '../src/cart.ts';\n"
                "test('hidden: throws on empty cart', () => {\n"
                "  assert.throws(() => checkout([]));\n"
                "  assert.equal(checkout([5]), 5);\n"
                "});\n"
            ),
            expected_outcome=Outcome.VERIFIED_CANDIDATE,
            checks=unit_check,
            reproduction_runner=runner,
        ),
        BenchmarkCase(
            case_id="case-04-unreproducible-external",
            description="Bug depends on external vendor webhook state absent in repo.",
            issue=IssueInput(
                id="BENCH-04",
                title="Intermittent webhook timeout on vendor gateway",
                description=(
                    "Occasional 504 reported in prod vendor callback; no local failure observed."
                ),
                expected_behavior="Investigate and report findings without fabricating a fix.",
            ),
            files={
                "package.json": pkg,
                "src/webhook.ts": (
                    "export function parseEvent(raw: string): { id: string } {\n"
                    "  return JSON.parse(raw) as { id: string };\n"
                    "}\n"
                ),
                "tests/unit.test.ts": (
                    "import assert from 'node:assert/strict';\n"
                    "import test from 'node:test';\n"
                    "import { parseEvent } from '../src/webhook.ts';\n"
                    "test('parses valid event', () => {\n"
                    "  assert.equal(parseEvent('{\"id\":\"1\"}').id, '1');\n"
                    "});\n"
                ),
            },
            hidden_test_path="tests/hidden_eval.test.ts",
            hidden_test_content=(
                "import assert from 'node:assert/strict';\n"
                "import test from 'node:test';\n"
                "import { parseEvent } from '../src/webhook.ts';\n"
                "test('hidden: baseline parses', () => {\n"
                "  assert.equal(parseEvent('{\"id\":\"2\"}').id, '2');\n"
                "});\n"
            ),
            expected_outcome=Outcome.RESEARCH_COMPLETED,
            checks=unit_check,
            reproduction_runner=runner,
        ),
        BenchmarkCase(
            case_id="case-05-negative-quantity-guard",
            description="Validation rejects 0 but silently accepts negative quantities.",
            issue=IssueInput(
                id="BENCH-05",
                title="Negative item quantity accepted",
                description="setQuantity(-5) does not throw.",
                expected_behavior="Throw on qty <= 0.",
            ),
            files={
                "package.json": pkg,
                "src/qty.ts": (
                    "export function setQuantity(qty: number): number {\n"
                    "  if (qty === 0) throw new Error('qty must be positive');\n"
                    "  return qty;\n"
                    "}\n"
                ),
                "tests/unit.test.ts": (
                    "import assert from 'node:assert/strict';\n"
                    "import test from 'node:test';\n"
                    "import { setQuantity } from '../src/qty.ts';\n"
                    "test('accepts positive', () => { assert.equal(setQuantity(3), 3); });\n"
                    "test('rejects zero', () => { assert.throws(() => setQuantity(0)); });\n"
                ),
            },
            future_fix_files={
                "src/qty.ts": (
                    "export function setQuantity(qty: number): number {\n"
                    "  if (qty <= 0) throw new Error('qty must be positive');\n"
                    "  return qty;\n"
                    "}\n"
                ),
            },
            hidden_test_path="tests/hidden_eval.test.ts",
            hidden_test_content=(
                "import assert from 'node:assert/strict';\n"
                "import test from 'node:test';\n"
                "import { setQuantity } from '../src/qty.ts';\n"
                "test('hidden: rejects negative and zero', () => {\n"
                "  assert.throws(() => setQuantity(-5));\n"
                "  assert.throws(() => setQuantity(0));\n"
                "  assert.equal(setQuantity(2), 2);\n"
                "});\n"
            ),
            expected_outcome=Outcome.VERIFIED_CANDIDATE,
            checks=unit_check,
            reproduction_runner=runner,
        ),
    ]
