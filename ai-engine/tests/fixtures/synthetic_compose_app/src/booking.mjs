import { pgQuery } from "./pg_client.mjs";

export async function reserveSeats(pgConfig, eventId, requested) {
  const res = await pgQuery({
    ...pgConfig,
    sql: `SELECT available FROM inventory WHERE id = ${Number(eventId)};`,
  });
  const available = Number(res.rows[0]?.available ?? 0);
  if (available <= 0) {
    throw new Error("sold out");
  }
  await pgQuery({
    ...pgConfig,
    sql: `UPDATE inventory SET available = available - ${Number(requested)} WHERE id = ${Number(eventId)};`,
  });
  return available - Number(requested);
}
