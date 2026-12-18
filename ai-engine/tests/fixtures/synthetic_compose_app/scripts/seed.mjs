import { getPgConfigFromEnv, pgQuery } from "../src/pg_client.mjs";

const cfg = getPgConfigFromEnv();
await pgQuery({
  ...cfg,
  sql: "INSERT INTO inventory (id, available) VALUES (1, 3);",
});
