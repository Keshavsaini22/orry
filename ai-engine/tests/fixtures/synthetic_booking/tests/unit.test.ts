import assert from "node:assert/strict";
import test from "node:test";
import { reserveBeds } from "../src/booking.ts";

test("reserves one bed when beds are available", () => {
  const updated = reserveBeds({ id: "room-1", availableBeds: 2 }, 1);
  assert.equal(updated.availableBeds, 1);
});

test("rejects reservation when room has zero beds", () => {
  assert.throws(() => reserveBeds({ id: "room-1", availableBeds: 0 }, 1));
});
