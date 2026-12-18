import { getPgConfigFromEnv, pgQuery } from "../src/pg_client.mjs";

const cfg = getPgConfigFromEnv();
await pgQuery({
  ...cfg,
  sql: "CREATE TABLE IF NOT EXISTS inventory (id INT PRIMARY KEY, available INT NOT NULL);",
});
