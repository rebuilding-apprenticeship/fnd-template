// kvd: your key-value server (FND-01). This starter only parses arguments and opens the socket.
//
// Run with: node --experimental-strip-types src/kvd.ts --port 7070 --data-dir ./data   (Node 22.6+)

import net from "node:net";
import { parseArgs } from "node:util";

const { values } = parseArgs({
  options: { port: { type: "string" }, "data-dir": { type: "string" } },
});
const port = Number(values.port);

const server = net.createServer((socket) => {
  // Your protocol starts here. Data arrives in chunks: a chunk is not a line.
  socket.end();
});

server.listen(port, "127.0.0.1", () => {
  console.log(`kvd listening on 127.0.0.1:${port}`);
});
