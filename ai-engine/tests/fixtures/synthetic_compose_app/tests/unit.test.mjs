import assert from "node:assert/strict";
import test from "node:test";
import { reserveSeats } from "../src/booking.mjs";
import { getPgConfigFromEnv, pgQuery } from "../src/pg_client.mjs";

test("reserveSeats succeeds when sufficient seats exist", async () => {
  const cfg = getPgConfigFromEnv();
  const remaining = await reserveSeats(cfg, 1, 2);
  assert.equal(remaining, 1);
  const check = await pgQuery({ ...cfg, sql: "SELECT available FROM inventory WHERE id = 1;" });
  assert.equal(Number(check.rows[0].available), 1);
});
