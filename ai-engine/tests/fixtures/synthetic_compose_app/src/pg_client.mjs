import net from "node:net";

function encodeStartup({ user, database }) {
  const params = `user\0${user}\0database\0${database}\0\0`;
  const paramBuf = Buffer.from(params, "utf8");
  const buf = Buffer.alloc(8 + paramBuf.length);
  buf.writeInt32BE(buf.length, 0);
  buf.writeInt32BE(196608, 4);
  paramBuf.copy(buf, 8);
  return buf;
}

function encodeSimpleQuery(sql) {
  const sqlBuf = Buffer.from(`${sql}\0`, "utf8");
  const buf = Buffer.alloc(5 + sqlBuf.length);
  buf.writeUInt8(81, 0); // 'Q'
  buf.writeInt32BE(4 + sqlBuf.length, 1);
  sqlBuf.copy(buf, 5);
  return buf;
}

export function getPgConfigFromEnv() {
  return {
    host: process.env.PGHOST || "db",
    port: Number(process.env.PGPORT || 5432),
    user: process.env.PGUSER || "postgres",
    database: process.env.PGDATABASE || "app",
  };
}

export async function pgQuery({ host, port, user, database, sql }) {
  return await new Promise((resolve, reject) => {
    const socket = net.createConnection({ host, port });
    let buffer = Buffer.alloc(0);
    let readyCount = 0;
    let querySent = false;
    let fields = [];
    const rows = [];
    let settled = false;

    const fail = (err) => {
      if (!settled) {
        settled = true;
        socket.destroy();
        reject(err);
      }
    };

    socket.setTimeout(10000, () => fail(new Error("PostgreSQL query timeout")));
    socket.on("error", fail);
    socket.on("connect", () => {
      socket.write(encodeStartup({ user, database }));
    });

    socket.on("data", (chunk) => {
      buffer = Buffer.concat([buffer, chunk]);
      while (buffer.length >= 5) {
        const type = String.fromCharCode(buffer[0]);
        const msgLen = buffer.readInt32BE(1);
        const totalLen = 1 + msgLen;
        if (buffer.length < totalLen) break;
        const body = buffer.subarray(5, totalLen);
        buffer = buffer.subarray(totalLen);

        if (type === "E") {
          return fail(new Error(`PostgreSQL error: ${body.toString("utf8")}`));
        }
        if (type === "T") {
          fields = [];
          const count = body.readInt16BE(0);
          let off = 2;
          for (let i = 0; i < count; i++) {
            const end = body.indexOf(0, off);
            fields.push(body.subarray(off, end).toString("utf8"));
            off = end + 1 + 18;
          }
        } else if (type === "D") {
          const count = body.readInt16BE(0);
          let off = 2;
          const row = {};
          for (let i = 0; i < count; i++) {
            const len = body.readInt32BE(off);
            off += 4;
            if (len === -1) {
              row[fields[i] || `col${i}`] = null;
            } else {
              row[fields[i] || `col${i}`] = body.subarray(off, off + len).toString("utf8");
              off += len;
            }
          }
          rows.push(row);
        } else if (type === "Z") {
          readyCount += 1;
          if (!querySent && readyCount === 1) {
            querySent = true;
            socket.write(encodeSimpleQuery(sql));
          } else if (querySent) {
            settled = true;
            socket.end();
            return resolve({ rows });
          }
        }
      }
    });
  });
}
