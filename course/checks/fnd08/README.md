# FND-08 checks

Run with `python run.py check FND-08` (about 30 seconds). They start `./run.sh http --port <n> --data-dir <dir> --workers <n> --queue <q>`, fill the store with `PUT /kv/...` (your FND-07 server), and send `POST /reports/{prefix}` requests over raw sockets. They watch the work through `GET /debug/reports` (`running`, `queued`, `keys_processed`) and your server's stdout/stderr (a line with the `X-Request-Id` and `cancelled` for each disconnect).

| Check | What it verifies |
|---|---|
| `test_failure_md` | `FAILURE.md` has a table of at least six endings and mentions 504, 503 and cancellation |
| `test_report_result_and_pace` | `/debug/reports` starts at zero; 40 keys give the right `keys`/`bytes`, take ≥ 190 ms and add 40 to `keys_processed`; deadlines of 10⁹ and 10¹⁰ ms are honoured; an empty prefix gives zeros |
| `test_deadline_during_work[100,300]` | 504 between the deadline − 5 ms and the deadline + slack; `running` is 0 within 100 ms + slack; few keys processed; nothing more 300 ms later |
| `test_deadline_while_queued` | a report behind a long one (1 worker) gets 504 at its 200 ms deadline and never starts later |
| `test_absurd_deadlines[…]` | `0`, `-5` → 400 or 504; `soon`, `1e3` → 400; `1` → 504; each within 50 ms + slack; nothing left running |
| `test_queue_full_is_503_with_retry_after` | workers=2, queue=2, four 500 ms reports in: three more get 503 with a valid `Retry-After` within 100 ms + slack; the four finish with 200 |
| `test_disconnect_cancels_running_work[close,reset]` | after a FIN or an RST mid-report, `running` is 0 within 100 ms + slack, at most (100 ms + slack)/5 ms more keys, nothing after; the log names the request id with `cancelled` |
| `test_disconnect_cancels_queued_work` | a queued report whose client goes away is logged within 1 s and never starts |
| `test_no_leaks_after_chaos` | 2,000 chaotic requests from 16 clients (half-sent requests, disconnects at random moments, deadlines 0, −1, 1 ms … 10⁹ ms); then within 1 s + slack: nothing running or queued, `keys_processed` stays still, threads ≤ baseline + 4, open file descriptors ≤ baseline + 6; a normal report still works |

**Timing tolerances:** every limit above adds `SLACK_MS`, 150 ms by default (`FND_TIMING_SLACK_MS` changes it). The curriculum says deadline + 50 ms and 10,000 chaotic requests; the checks use deadline + 150 ms and 2,000 so they finish in about 30 s and don't flake on slow CI runners. Thread counts come from `/proc` on Linux and `ps -M` on macOS; file descriptors from `/proc` or `lsof`. Where neither works, that part is skipped with a note.

**Cannot judge:** whether `FAILURE.md` covers every ending and is right about what is released; leaks that don't show as threads or file descriptors (an uncleared `setTimeout`, a forgotten asyncio task, a growing map); whether cancellation is checked in the right places rather than just often enough; the honesty of `/debug/reports`.
