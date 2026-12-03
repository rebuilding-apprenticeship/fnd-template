# FND-07 checks

Run with `python run.py check FND-07` (about 20 seconds). They start `./run.sh http --port <n> --data-dir <dir>` and speak HTTP/1.1 over plain sockets: every request is written byte by byte (`harness/http.py`), and every response is parsed strictly. A response with no `Content-Length`, no `Connection` header, a body longer or shorter than its `Content-Length`, or `Transfer-Encoding` fails whichever check it appears in.

The status codes for the limits and for chunked requests come from the ```` ```http-limits ```` block in `HTTP.md` (see `course/briefs/FND-07.md`).

| Check | What it verifies |
|---|---|
| `test_http_md` | `HTTP.md` exists; its `http-limits` block is valid; it names all twelve files in `course/malformed/` and has predictions and results |
| `test_routes` | PUT/GET/DELETE round trips, overwrite, binary and empty values, 404 for missing keys |
| `test_prefix_listing` | `GET /kv?prefix=` sorted, one key per line; no match is an empty 200; `GET /kv` lists all |
| `test_unknown_routes_and_methods` | 404 for unknown paths; 405 with `Allow`; an unknown method is 405 or 501 |
| `test_keep_alive` | 50 PUT+GET pairs on one connection, each answered with `Connection: keep-alive` |
| `test_connection_close_and_http10` | `Connection: close` is echoed and the server closes; HTTP/1.0 without keep-alive is one request per connection |
| `test_pipelining` | 4, then 30 requests in one write, answered in order |
| `test_requests_split_across_writes` | a request one byte per write; a body in two parts 300 ms apart |
| `test_request_line_limit` | 8192 bytes served; 8193 and an unterminated 100 KB line refused with your code, `Connection: close`, closed |
| `test_header_limit` | 32766 bytes of headers served; 32769 and an unterminated 200 KB header refused the same way |
| `test_body_limit` | a 1 MiB body stored and returned exactly; `Content-Length: 1048577` refused before any body is sent |
| `test_chunked_rejected` | `Transfer-Encoding: chunked` refused with your code and nothing stored (skipped if you declared `decode`) |
| `test_malformed[…]` | each file in `course/malformed/`: a response or a close within 2 s (5 s if the client half-closes), never a 5xx other than 501/505, never a 2xx for files 01, 02, 07–11; file 07's short body is not stored; the server still answers |
| `test_slow_clients_dont_block_others` | 8 clients at one byte per 50 ms and 7 stalled half-requests: other requests each finish in under 500 ms + slack; the slow ones get their 404s |
| `test_survives_garbage` | 60 connections of random bytes and abrupt closes; the server still works |
| `test_many_clients_at_once` | 40 keep-alive clients, 25 PUT+GET rounds each, on their own keys |
| `test_real_clients` | Python's `http.client` with keep-alive; `curl` PUT then GET on one connection, if curl is installed |

**Timing:** the only timing limit is the slow-client one, 500 ms plus `SLACK_MS` (150 ms by default; set `FND_TIMING_SLACK_MS` to change it).

**Cannot judge:** the reasoning behind your status codes; whether your `HTTP.md` predictions were written before you ran the files, or how many were right (the reviewer reads the commit history and the explain-back covers it); whether one connection's memory is bounded by design; the harder chunked variant. The malformed checks are deliberately loose: they catch crashes, hangs and dangerous acceptances, not choices. The curriculum's ~60-request conformance suite is covered by the checks above; `ab` isn't used.
