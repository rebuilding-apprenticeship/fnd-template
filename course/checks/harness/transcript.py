"""Run `kv-example` transcripts from the junior's PROTOCOL.md against a live server.

The junior designs their own protocol, so the checks can't know it. Instead the junior writes
examples in PROTOCOL.md and the checks replay them, exactly, against the running server: alone,
then on 50 connections at once.

Format of a fenced block (the info string starts with `kv-example`; optional tags follow):

    ```kv-example
    > SET {k1} 5          send this line, followed by a newline ("\\n", or "\\r\\n" with the crlf tag)
    > hello
    < OK                  expect exactly this line back
    > GET {k1}
    <~ VALUE \\d+         expect a line matching this regular expression
    >> PART               send without a line ending
    !close                close the connection; later lines use a new one
    # a comment
    ```

Escapes in sent and expected text: \\n \\r \\t \\\\ \\xNN.
Placeholders: {k1} … {k9} become unique keys per run (so 50 connections don't collide);
{len:k1} is the length in bytes of whatever {k1} became.
Tags: `malformed` marks an example of malformed input; `crlf` uses "\\r\\n" line endings.

Template examples (from FND-03). Tagged `set`, `get` or `get-missing`, they are not run as written.
They teach the checks how to do one SET or GET of any key and value, so the checks can drive load
and crash tests. In them, {k1} is the key, {v} is the value (ASCII letters and digits, 1 to 4096
bytes) and {len:v} its length in bytes:

    ```kv-example set          ```kv-example get           ```kv-example get-missing
    > SET {k1} {len:v}         > GET {k1}                  > GET {k1}
    > {v}                      < VALUE {len:v}             < NOT_FOUND
    < OK                       < {v}                       ```
    ```                        ```

`get` and `get-missing` must send the same thing; the checks tell them apart by the reply.
`parse()` leaves template examples out; `load_templates()` reads them. `KvClient` uses them.
"""

from __future__ import annotations

import os
import re
import socket
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path

FENCE_RE = re.compile(r"^(```|~~~)\s*kv-example\b(.*)$")
PLACEHOLDER_RE = re.compile(r"\{(len:)?(k[1-9])\}")
TEMPLATE_TAGS = {"set", "get", "get-missing"}
ESCAPE_RE = re.compile(r"\\(x[0-9a-fA-F]{2}|n|r|t|\\)")

# How long to wait for each reply line. Generous enough for a loaded laptop or CI runner,
# short enough to flag a server that has hung. Override with FND_READ_TIMEOUT (seconds).
READ_TIMEOUT = float(os.environ.get("FND_READ_TIMEOUT", "5"))
EXTRA_OUTPUT_WAIT = 0.05


@dataclass
class Step:
    kind: str  # send, send_raw, expect, expect_re, close
    text: str = ""
    line_no: int = 0


@dataclass
class Example:
    index: int
    line_no: int
    tags: set[str]
    steps: list[Step] = field(default_factory=list)

    @property
    def malformed(self) -> bool:
        return "malformed" in self.tags

    @property
    def template(self) -> str | None:
        """`set`, `get` or `get-missing` for a template example, else None."""
        found = self.tags & TEMPLATE_TAGS
        return next(iter(found)) if found else None

    @property
    def eol(self) -> bytes:
        return b"\r\n" if "crlf" in self.tags else b"\n"

    def label(self) -> str:
        first = next((s.text for s in self.steps if s.kind in ("send", "send_raw")), "")
        tag = " (malformed)" if self.malformed else ""
        return f"example {self.index} at PROTOCOL.md line {self.line_no}{tag}: `{first[:40]}`"

    def commands(self) -> set[str]:
        """Upper-cased first word of every sent line, e.g. {"SET", "GET"}."""
        words = set()
        for s in self.steps:
            if s.kind in ("send", "send_raw") and s.text.strip():
                words.add(s.text.split()[0].upper())
        return words


class ExampleFailed(AssertionError):
    pass


def unescape(text: str) -> bytes:
    out = bytearray()
    pos = 0
    for m in ESCAPE_RE.finditer(text):
        out += text[pos : m.start()].encode("utf-8")
        tok = m.group(1)
        out += {"n": b"\n", "r": b"\r", "t": b"\t", "\\": b"\\"}.get(tok) or bytes([int(tok[1:], 16)])
        pos = m.end()
    out += text[pos:].encode("utf-8")
    return bytes(out)


def parse(path: Path, templates: bool = False) -> list[Example]:
    """The runnable examples in PROTOCOL.md. With templates=True, only the template examples."""
    return [e for e in parse_all(path) if (e.template is not None) == templates]


def parse_all(path: Path) -> list[Example]:
    examples: list[Example] = []
    current: Example | None = None
    fence = ""
    for no, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if current is None:
            m = FENCE_RE.match(raw.strip())
            if m:
                fence = m.group(1)
                current = Example(index=len(examples) + 1, line_no=no, tags=set(m.group(2).split()))
            continue
        line = raw.rstrip("\n")
        if line.strip() == fence:
            examples.append(current)
            current = None
            continue
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.startswith(">> "):
            current.steps.append(Step("send_raw", line[3:], no))
        elif line.startswith("> ") or line == ">":
            current.steps.append(Step("send", line[2:], no))
        elif line.startswith("<~ "):
            current.steps.append(Step("expect_re", line[3:], no))
        elif line.startswith("< ") or line == "<":
            current.steps.append(Step("expect", line[2:], no))
        elif line.strip() == "!close":
            current.steps.append(Step("close", "", no))
        else:
            raise ExampleFailed(
                f"PROTOCOL.md line {no}: can't read `{line}` inside a kv-example block.\n"
                "Each line must start with `> `, `>> `, `< `, `<~ `, `!close` or `#`. "
                "See course/briefs/FND-01.md, 'Writing examples the checks can run'."
            )
    if current is not None:
        raise ExampleFailed(f"PROTOCOL.md line {current.line_no}: a kv-example block is never closed.")
    return examples


class Conn:
    def __init__(self, port: int, timeout: float = READ_TIMEOUT):
        self.timeout = timeout
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self.buf = b""

    def send(self, data: bytes) -> None:
        self.sock.sendall(data)

    def read_line(self) -> bytes | None:
        deadline = time.monotonic() + self.timeout
        while b"\n" not in self.buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            self.sock.settimeout(remaining)
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                return None
            if not chunk:
                return None if not self.buf else self._take(len(self.buf))
            self.buf += chunk
        line, _, self.buf = self.buf.partition(b"\n")
        return line[:-1] if line.endswith(b"\r") else line

    def _take(self, n: int) -> bytes:
        data, self.buf = self.buf[:n], self.buf[n:]
        return data

    def extra_output(self) -> bytes:
        if self.buf:
            return self.buf
        self.sock.settimeout(EXTRA_OUTPUT_WAIT)
        try:
            return self.sock.recv(4096)
        except (socket.timeout, OSError):
            return b""

    def close(self) -> None:
        try:
            # Reset instead of a graceful close, so thousands of short connections don't
            # leave thousands of sockets in TIME_WAIT and exhaust the laptop's local ports.
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            self.sock.close()
        except OSError:
            pass


def _keys(run_id: str) -> dict[str, bytes]:
    # Same length for every key, and none is a prefix of another: KEYS on one never matches its siblings.
    return {f"k{i}": f"t{run_id}k{i}x".encode() for i in range(1, 10)}


def _fill(text: str, keys: dict[str, bytes]) -> bytes:
    def repl(m: re.Match) -> str:
        key = keys[m.group(2)].decode()
        return str(len(key.encode())) if m.group(1) else key

    return unescape(PLACEHOLDER_RE.sub(repl, text))


def _show(b: bytes | None) -> str:
    if b is None:
        return f"(nothing: timed out after {READ_TIMEOUT:g} s, or the connection closed)"
    return repr(b)[2:-1] or "(an empty line)"


def run_example(ex: Example, port: int, run_id: str = "0", check_extra: bool = True, conn: "Conn | None" = None) -> "Conn | None":
    """Run one example. With `conn`, reuse that connection and return the one to keep using
    (it changes after `!close`); without it, open a fresh connection and close it afterwards."""
    keys = _keys(run_id)
    keep = conn is not None
    conn = conn or Conn(port)
    try:
        for step in ex.steps:
            where = f"{ex.label()}, line {step.line_no}"
            if step.kind == "send":
                conn.send(_fill(step.text, keys) + ex.eol)
            elif step.kind == "send_raw":
                conn.send(_fill(step.text, keys))
            elif step.kind == "close":
                conn.close()
                conn = Conn(port)
            else:
                got = conn.read_line()
                want = _fill(step.text, keys)
                if step.kind == "expect":
                    ok = got == want
                    shown_want = _show(want)
                else:
                    ok = got is not None and re.fullmatch(want.decode("utf-8", "replace"), got.decode("utf-8", "replace")) is not None
                    shown_want = f"a line matching /{want.decode('utf-8', 'replace')}/"
                if not ok:
                    raise ExampleFailed(f"{where}\n  expected: {shown_want}\n  got:      {_show(got)}")
        if keep:
            return conn
        if check_extra:
            extra = conn.extra_output()
            if extra:
                raise ExampleFailed(
                    f"{ex.label()}\n  the server sent more than the example shows: {_show(extra)}\n"
                    "  Either the example is missing `<` lines, or the server replies with more than you documented."
                )
        return None
    except BaseException:
        conn.close()
        raise
    finally:
        if not keep:
            conn.close()


# ---------------------------------------------------------------- template examples (FND-03 on)

TEMPLATE_HELP = "See course/briefs/FND-03.md, 'Teaching the checks to SET and GET'."
VALUE_RE = re.compile(r"\{(?:len:)?v\}")
ANY_PLACEHOLDER_RE = re.compile(r"\{(len:)?(k1|v)\}")


class ConnectionLost(Exception):
    """The server closed the connection, reset it, or didn't reply in time."""


class TemplateError(ExampleFailed):
    """PROTOCOL.md's template examples are missing or can't be used."""


@dataclass
class Templates:
    set: Example
    get: Example
    get_missing: Example


def load_templates(path: Path) -> Templates:
    """Read and validate the `set`, `get` and `get-missing` examples. Raises TemplateError."""
    found: dict[str, Example] = {}
    for ex in parse(path, templates=True):
        if ex.template in found:
            raise TemplateError(f"PROTOCOL.md has more than one ```kv-example {ex.template} block (lines {found[ex.template].line_no} and {ex.line_no}). Keep one.")
        found[ex.template] = ex
    missing = [t for t in ("set", "get", "get-missing") if t not in found]
    if missing:
        raise TemplateError(
            "From FND-03 the checks write and read keys of their own, so PROTOCOL.md needs one template "
            f"example each for SET, GET of a key that exists, and GET of a missing key.\nMissing: "
            + ", ".join(f"```kv-example {t}" for t in missing) + f"\n{TEMPLATE_HELP}"
        )
    t = Templates(found["set"], found["get"], found["get-missing"])
    for ex in (t.set, t.get, t.get_missing):
        texts = [s.text for s in ex.steps]
        if not any("{k1}" in x for x in texts):
            raise TemplateError(f"{ex.label()}: a template example must use {{k1}} for the key. {TEMPLATE_HELP}")
        for s in ex.steps:
            if re.search(r"\{(len:)?k[2-9]\}", s.text):
                raise TemplateError(f"{ex.label()}, line {s.line_no}: template examples use only {{k1}} (the key), {{v}} and {{len:v}}.")
    if not any(VALUE_RE.search(s.text) for s in t.set.steps if s.kind in ("send", "send_raw")):
        raise TemplateError(f"{t.set.label()}: the set template must send the value, written {{v}}. {TEMPLATE_HELP}")
    for ex in (t.get, t.get_missing):
        first_expect = next((i for i, s in enumerate(ex.steps) if s.kind in ("expect", "expect_re")), None)
        if first_expect is None:
            raise TemplateError(f"{ex.label()}: a get template must show the reply with `<` lines.")
        if any(s.kind not in ("expect", "expect_re") for s in ex.steps[first_expect:]):
            raise TemplateError(f"{ex.label()}: in get templates, everything after the first `<` line must be a `<` or `<~` line.")
    if not any(s.kind == "expect" and "{v}" in s.text for s in t.get.steps):
        raise TemplateError(f"{t.get.label()}: the get template must show where the value comes back, with a `< ` line containing {{v}}.")
    if any(VALUE_RE.search(s.text) for s in t.get_missing.steps):
        raise TemplateError(f"{t.get_missing.label()}: the get-missing template has no value, so it can't use {{v}}.")
    sends = lambda ex: [(s.kind, s.text) for s in ex.steps if s.kind in ("send", "send_raw", "close")]
    if sends(t.get) != sends(t.get_missing):
        raise TemplateError(
            f"{t.get.label()} and {t.get_missing.label()} must send exactly the same thing: "
            "the checks can't know in advance whether a key exists, so they tell the cases apart by the reply."
        )
    return t


def _fill_template(text: str, key: bytes, value: bytes = b"") -> bytes:
    def repl(m: re.Match) -> str:
        v = key if m.group(2) == "k1" else value
        return str(len(v)) if m.group(1) else v.decode()

    return unescape(ANY_PLACEHOLDER_RE.sub(repl, text))


def _get_pattern(step: Step, key: bytes) -> re.Pattern:
    """A bytes regex for one expected line of the get template. {v} and {len:v} become groups."""
    if step.kind == "expect_re":
        return re.compile(_fill_template(step.text, key))
    out, pos, seen_v = b"", 0, False
    for m in ANY_PLACEHOLDER_RE.finditer(step.text):
        out += re.escape(unescape(step.text[pos : m.start()]))
        if m.group(2) == "k1":
            out += re.escape(str(len(key)).encode() if m.group(1) else key)
        elif m.group(1):
            out += rb"(?P<len>\d+)"
        else:
            out += rb"(?P=v)" if seen_v else rb"(?P<v>.*)"
            seen_v = True
        pos = m.end()
    out += re.escape(unescape(step.text[pos:]))
    return re.compile(out, re.DOTALL)


class KvClient:
    """SET and GET any key over one connection, using the junior's template examples.

    set() returns only once the server has acknowledged the write, exactly as the set template shows.
    Both methods raise ConnectionLost if the connection drops or goes quiet, and ExampleFailed if the
    server replies something the templates don't show.
    """

    def __init__(self, port: int, templates: Templates, timeout: float = 5.0):
        self.port, self.t, self.timeout = port, templates, timeout
        self.conn: Conn | None = None
        self._connect()

    def _connect(self) -> None:
        try:
            self.conn = Conn(self.port, self.timeout)
        except OSError as e:
            raise ConnectionLost(f"couldn't connect to 127.0.0.1:{self.port}: {e}") from None

    def _send(self, data: bytes) -> None:
        try:
            self.conn.send(data)
        except OSError as e:
            raise ConnectionLost(f"sending failed: {e}") from None

    def _line(self) -> bytes:
        try:
            got = self.conn.read_line()
        except OSError as e:
            raise ConnectionLost(f"reading failed: {e}") from None
        if got is None:
            raise ConnectionLost(f"no reply within {self.timeout:.0f} s, or the server closed the connection")
        return got

    def _run_sends(self, ex: Example, key: bytes, value: bytes) -> None:
        if self.conn is None:
            self._connect()
        for step in ex.steps:
            if step.kind in ("expect", "expect_re"):
                return
            if step.kind == "send":
                self._send(_fill_template(step.text, key, value) + ex.eol)
            elif step.kind == "send_raw":
                self._send(_fill_template(step.text, key, value))
            else:
                self.conn.close()
                self._connect()

    def set(self, key: bytes, value: bytes) -> None:
        ex = self.t.set
        if self.conn is None:
            self._connect()
        for step in ex.steps:
            if step.kind == "send":
                self._send(_fill_template(step.text, key, value) + ex.eol)
            elif step.kind == "send_raw":
                self._send(_fill_template(step.text, key, value))
            elif step.kind == "close":
                self.conn.close()
                self._connect()
            else:
                got = self._line()
                want = _fill_template(step.text, key, value)
                ok = got == want if step.kind == "expect" else re.fullmatch(want, got) is not None
                if not ok:
                    raise ExampleFailed(
                        f"SET of key {key.decode()} ({len(value)}-byte value), following {ex.label()}, line {step.line_no}\n"
                        f"  expected: {_show(want) if step.kind == 'expect' else '/' + want.decode() + '/'}\n  got:      {_show(got)}"
                    )

    def get(self, key: bytes) -> bytes | None:
        """The value, or None if the server says the key doesn't exist."""
        self._run_sends(self.t.get, key, b"")
        cands = {
            "get": [_get_pattern(s, key) for s in self.t.get.steps if s.kind in ("expect", "expect_re")],
            "get-missing": [_get_pattern(s, key) for s in self.t.get_missing.steps if s.kind in ("expect", "expect_re")],
        }
        seen: list[bytes] = []
        value: bytes | None = None
        length: int | None = None
        while True:
            got = self._line()
            seen.append(got)
            i = len(seen) - 1
            alive = {}
            for name, pats in cands.items():
                m = pats[i].fullmatch(got) if i < len(pats) else None
                if m:
                    alive[name] = pats
                    if name == "get":
                        gd = m.groupdict()
                        if gd.get("v") is not None:
                            value = gd["v"]
                        if gd.get("len") is not None:
                            length = int(gd["len"])
            cands = alive
            if not cands:
                raise ExampleFailed(
                    f"GET of key {key.decode()}: the reply matches neither {self.t.get.label()} nor {self.t.get_missing.label()}.\n"
                    f"  got: " + " / ".join(_show(s) for s in seen)
                )
            done = [n for n, pats in cands.items() if len(pats) == len(seen)]
            if done:
                if done[0] == "get-missing" or "get-missing" in done:
                    return None
                if length is not None and value is not None and length != len(value):
                    raise ExampleFailed(f"GET of key {key.decode()}: the reply says the value is {length} bytes but it is {len(value)}: {_show(value)}")
                return value

    def close(self) -> None:
        if self.conn:
            self.conn.close()
            self.conn = None
