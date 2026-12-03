# FND-07 · HTTP from a raw socket

**AI policy: OFF** · ~10 hours · Competencies: C1 mental models, C6 communication

## Why no tools here

Frameworks hide the wire, and so do agents. Most production surprises, though (truncated bodies, hanging connections, request smuggling, headers that are too large) are wire problems. Parsing HTTP/1.1 by hand once makes the framework transparent for the rest of your career.

This will feel slow and artificial, like arithmetic by hand for someone who owns a calculator. That's the point: you're building the reference model you'll use for years to judge code that agents write. Nobody checks whether you used AI. If you do, the only person who loses is you.

## Brief

Put an HTTP/1.1 interface in front of your `kvd` store without using an HTTP library: read bytes from a TCP socket and parse them yourself. Reuse your store (its map and its log) in the same process; the HTTP server replaces the line protocol as the way in.

- `GET /kv/{key}`, `PUT /kv/{key}` (the body is the value), `DELETE /kv/{key}`, `GET /kv?prefix=`.
- Support `Content-Length` bodies and keep-alive. Reject `Transfer-Encoding: chunked` with `411` or `501` (state which and why), unless you choose the harder variant and decode it.
- Enforce limits: request line ≤ 8 KiB, headers ≤ 32 KiB total, body ≤ 1 MiB. Choose and document the status codes.
- Every response has a correct `Content-Length` and `Connection` header.

Write `HTTP.md`, describing what your server does for each of the 12 malformed requests in `course/malformed/`, *before* you run them. Then run them (`python run.py rawsend`) and add what actually happened.

Use only sockets:

- *Python:* `socket` + `selectors`, or asyncio's low-level streams (`asyncio.start_server`, `reader.read()`). Not `http.server`, not `aiohttp`, not `h11`.
- *TypeScript:* the `net` module only. Not `http`, not `undici`.

Nobody checks this either.

## The run.sh contract

Edit `run.sh` so that this starts your server:

```
./run.sh http --port <n> --data-dir <dir>
```

It listens on 127.0.0.1:`<n>` and keeps its store in `<dir>`. The checks wait up to 10 s for the port to accept connections. (FND-08 adds `--workers` and `--queue`; FND-07's checks never pass them, so give them defaults when you get there.)

### Routes

| Request | Response |
|---|---|
| `GET /kv/{key}` | `200` with the value, byte for byte, as the body; `404` if the key doesn't exist |
| `PUT /kv/{key}` | stores the body as the value; `200`, `201` or `204` |
| `DELETE /kv/{key}` | `200` or `204`; `404` if the key didn't exist |
| `GET /kv?prefix=p` | `200`; the keys starting with `p`, sorted, one per line, each followed by `\n`. No keys: an empty body. `GET /kv` with no query lists every key. |
| a path with no route | `404` |
| a route with a method it doesn't support (e.g. `POST /kv/x`) | `405`, with an `Allow` header |

Values are any bytes, including CR, LF and NUL, and may be empty. The checks only use keys made of letters, digits, `.`, `-` and `_`, so percent-decoding is your call; say what you chose in `HTTP.md`.

### Connections

- HTTP/1.1 keeps the connection open unless the request says `Connection: close`. A response that keeps it open says `Connection: keep-alive`; one that closes says `Connection: close`, and then the server closes.
- HTTP/1.0 is one request per connection unless the client sends `Connection: keep-alive`. HTTP/1.0 doesn't require `Host`; HTTP/1.1 does.
- Several requests can arrive in one read (pipelining), and one request can arrive over many reads. Answer them in order.
- After refusing a request for its size or its framing, the rest of the stream can't be trusted: answer with `Connection: close` and close.

### Limits

- **Request line:** at most 8192 bytes, not counting its CRLF.
- **Headers:** at most 32768 bytes in all, counting each header line and its CRLF. (Whether you also count the blank line that ends them is up to you; the checks stay 2 bytes clear of that question.)
- **Body:** at most 1048576 bytes. Decide from `Content-Length`, before reading the body.

Refuse as soon as you know: a 100 KB request line with no line ending yet is already too long. That's what bounds the memory one connection can use.

### Declaring your status codes

Put this block in `HTTP.md`, with your choices. The checks read it, and then expect exactly these codes.

````
```http-limits
request-line-too-long = 414     # 400 or 414
headers-too-large = 431         # 400 or 431
body-too-large = 413            # 400 or 413
chunked = 501                   # 411 or 501, or `decode` if you chose the harder variant
```
````

The values above are examples, not the answer. `HTTP.md` gives your reason for each, and for the chunked choice in particular.

## Tools

- `course/malformed/`: twelve raw requests, byte for byte (open them in an editor that shows line endings, or `od -c`).
- `python run.py rawsend course/malformed/04-missing-host.http --port 8080` sends a file to your running server exactly as it is and prints every byte that comes back, with timing. If nothing comes back within 2 s, it closes its sending side and waits again. `ARGS="--slow 0.1"` sends one byte every 0.1 s.
- `curl -v` and `nc` are fine for poking at it too.

## Deliverables

- the server, wired into `run.sh` as `http`
- `HTTP.md`: the routes and choices above, the `http-limits` block, and for each of the twelve files in `course/malformed/` (named, e.g. `01-content-length-and-chunked`) your **prediction**, written before you ran it, and the **actual** result. Commit the predictions before you run the files; your reviewer reads the commit history.
- your own tests (run by `./run.sh test`, as in FND-02)

## What the checks verify

Run `python run.py check FND-07`. It takes about 20 seconds. The checks write every request byte by hand and parse every response strictly: a status line, headers, exactly one `Content-Length`, a `Connection` header, then exactly that many body bytes. Any response that breaks those rules fails, wherever it appears. They verify:

- `HTTP.md` exists, has a valid `http-limits` block, and mentions all twelve malformed files with predictions and results;
- the four routes, including binary and empty values, missing keys, prefix listing, `404` for unknown paths and `405` with `Allow`;
- 50 requests on one keep-alive connection; `Connection: close`; HTTP/1.0;
- pipelining: four, then thirty requests in one write, answered in order;
- a request sent one byte per write, and a body that arrives in two parts 300 ms apart;
- each limit at its boundary (8192 bytes of request line served, 8193 refused; headers just under 32 KiB served, just over refused; a 1 MiB body stored, 1 MiB + 1 refused from its `Content-Length` alone), and a request line or header that never ends, each answered with your declared code, `Connection: close`, and a close;
- a chunked request refused with your declared code (skipped if you declared `decode`; your reviewer checks that instead);
- every file in `course/malformed/`: answered (or closed) without a crash, a hang or a 5xx other than 501 and 505, and with no `2xx` for the ones that would let a smuggled or truncated request through; a short body is never stored; the server still answers afterwards;
- 8 clients trickling requests at one byte per 50 ms and 7 that stop half-way don't slow anyone else's request past 650 ms;
- 60 connections of random garbage and abrupt disconnects don't kill the server;
- 40 keep-alive clients at once, 25 rounds each, get their own values back;
- Python's `http.client` and, if it is installed, `curl` can use the server.

**What they can't judge:** the reasoning behind your status codes, whether your predictions were made before you ran the files and how many were right, and whether one connection's memory is bounded by design or by luck. The malformed checks are deliberately loose: they catch crashes, hangs and the dangerous acceptances, not your choices. Your reviewer covers these in a 25-minute explain-back.

## Submitting

`python run.py submit FND-07`, then open the pull request it prints and mark FND-07 submitted on the website.
