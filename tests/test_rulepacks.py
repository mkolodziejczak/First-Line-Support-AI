"""The rule-based classifier on real-shaped traces from each language: assembled into one
event, language recognised, exception and app frame read, code/infra decided — or handed
to the judge as ambiguous."""

import pytest

from firstline.config import ProjectConfig
from firstline.ingest import Assembler
from firstline.triage.fingerprint import LogEvent, parse_level
from firstline.triage.rules import Ambiguous, Decision, Rules, packs

PY = """2026-10-26 12:00:01,123 ERROR [shop.checkout] checkout failed for order 4812
Traceback (most recent call last):
  File "/usr/lib/python3.12/site-packages/flask/app.py", line 880, in full_dispatch_request
    rv = self.dispatch_request()
  File "/app/shop/checkout.py", line 14, in checkout
    avg = pricing.average_item_price_cents(order)
          ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~^^^^^^^
  File "/app/shop/pricing.py", line 16, in average_item_price_cents
    return total_cents(order) // units
ZeroDivisionError: integer division or modulo by zero"""

PY_CHAINED = """2026-10-26 12:00:01,123 ERROR [api] request failed
Traceback (most recent call last):
  File "/app/api/client.py", line 30, in fetch
    return session.get(url, timeout=5)
requests.exceptions.ReadTimeout: HTTPSConnectionPool(host='pay.example.net', port=443): Read timed out.

During handling of the above exception, another exception occurred:

Traceback (most recent call last):
  File "/app/api/orders.py", line 12, in sync
    data = client.fetch("/orders")
  File "/app/api/client.py", line 33, in fetch
    raise UpstreamUnavailable("payments") from None
api.errors.UpstreamUnavailable: payments"""

JAVA = """2026-10-26 12:00:01.123 ERROR 1 --- [nio-8080-exec-3] c.e.orders.OrderController : Request failed
org.springframework.web.util.NestedServletException: Request processing failed; nested exception is java.lang.IllegalStateException: order has no lines
\tat org.springframework.web.servlet.FrameworkServlet.processRequest(FrameworkServlet.java:1014)
\tat javax.servlet.http.HttpServlet.service(HttpServlet.java:665)
Caused by: java.lang.NullPointerException: Cannot invoke "com.example.orders.Line.price()" because "line" is null
\tat com.example.orders.PricingService.total(PricingService.java:42)
\tat com.example.orders.OrderController.checkout(OrderController.java:27)
\tat java.base/jdk.internal.reflect.NativeMethodAccessorImpl.invoke0(Native Method)
\t... 48 more"""

JAVA_INFRA = """2026-10-26 12:00:01.123 ERROR 1 --- [main] c.e.billing.Client : call failed
org.springframework.web.client.ResourceAccessException: I/O error on GET request for "https://pay.example.net/charge": Read timed out
\tat org.springframework.web.client.RestTemplate.doExecute(RestTemplate.java:791)
\tat com.example.billing.Client.charge(Client.java:55)
Caused by: java.net.SocketTimeoutException: Read timed out
\tat java.base/sun.nio.ch.NioSocketImpl.timedRead(NioSocketImpl.java:288)
\tat com.example.billing.Client.charge(Client.java:55)
\t... 3 more"""

GO = """panic: runtime error: invalid memory address or nil pointer dereference
[signal SIGSEGV: segmentation violation code=0x1 addr=0x0 pc=0x47d8c2]

goroutine 1 [running]:
main.(*Server).handle(0x0, {0x5a1f20, 0xc000012345})
\t/app/server.go:42 +0x22
main.main()
\t/app/main.go:12 +0x1d
exit status 2"""

GO_INFRA = """panic: dial tcp 10.0.0.5:5432: connect: connection refused

goroutine 1 [running]:
main.mustConnect(...)
\t/app/db.go:19
main.main()
\t/app/main.go:9 +0x65"""

RUST_NEW = """thread 'main' panicked at src/orders.rs:27:18:
called `Option::unwrap()` on a `None` value
note: run with `RUST_BACKTRACE=1` environment variable to display a backtrace"""

RUST_BT = """thread 'tokio-runtime-worker' panicked at 'called `Result::unwrap()` on an `Err` value: Os { code: 111, kind: ConnectionRefused, message: "Connection refused" }', src/db.rs:14:42
stack backtrace:
   0: rust_begin_unwind
             at /rustc/90c541806f23a127002de5b4038be731ba1458ca/library/std/src/panicking.rs:597:5
   1: core::result::unwrap_failed
             at /rustc/90c541806f23a127002de5b4038be731ba1458ca/library/core/src/result.rs:1652:5
   2: app::db::connect
             at ./src/db.rs:14:42
note: Some details are omitted, run with `RUST_BACKTRACE=full` for a verbose backtrace."""

NODE = """2026-10-26T12:00:01.123Z ERROR unhandled error in request handler
TypeError: Cannot read properties of undefined (reading 'id')
    at getUser (/app/dist/users/service.js:12:20)
    at async Promise.all (index 0)
    at async handler (/app/dist/routes/users.js:30:5)
    at process.processTicksAndRejections (node:internal/process/task_queues:95:5)"""

NODE_INFRA = """Error: connect ECONNREFUSED 127.0.0.1:6379
    at TCPConnectWrap.afterConnect [as oncomplete] (node:net:1555:16)"""

TS_CUSTOM = """[2026-10-26 12:00:01] ERROR checkout failed
PaymentDeclinedError: card declined for order 812
    at Checkout.charge (/app/src/checkout.ts:88:11)
    at Checkout.run (/app/src/checkout.ts:40:7)"""


def assemble(text: str, then: str = "2026-10-26 12:00:02,000 INFO [x] next request") -> list[str]:
    asm = Assembler("p", "s")
    out = []
    for line in (text + "\n" + then).split("\n"):
        out += asm.feed(line, 0.0)
    out += asm.flush()
    return [e.text for e in out]


def decide(text: str):
    return Rules(ProjectConfig(id="p", repo=".")).decide(LogEvent("p", "s", 0, text, parse_level(text)))


@pytest.mark.parametrize("trace", [PY, PY_CHAINED, JAVA, JAVA_INFRA, GO, GO_INFRA, RUST_NEW, RUST_BT, NODE, NODE_INFRA, TS_CUSTOM])
def test_each_trace_is_one_event(trace):
    events = assemble(trace)
    assert events[0] == trace, f"split into {len(events)} events:\n" + "\n----\n".join(events)
    assert len(events) == 2


@pytest.mark.parametrize("text, lang, typ, where, kind", [
    (PY, "python", "ZeroDivisionError", "average_item_price_cents (shop/pricing.py:16)", "code"),
    (JAVA, "java", "java.lang.NullPointerException", "PricingService.total (PricingService.java:42)", "code"),
    (JAVA_INFRA, "java", "java.net.SocketTimeoutException", "Client.charge (Client.java:55)", "infra"),
    (GO, "go", "runtime error", "(*Server).handle (app/server.go:42)", "code"),
    (GO_INFRA, "go", "panic", "main.mustConnect (app/db.go:19)", "infra"),
    (RUST_NEW, "rust", "panic", "(src/orders.rs:27)", "code"),
    (RUST_BT, "rust", "panic", "(src/db.rs:14)", "infra"),
    (NODE, "node", "TypeError", "getUser (users/service.js:12)", "code"),
    (NODE_INFRA, "node", "Error", None, "infra"),
])
def test_trace_reading(text, lang, typ, where, kind):
    t = packs().analyze(text)
    assert t is not None
    assert (t.language, t.type, t.kind) == (lang, typ, kind), t
    if where:
        assert t.where() == where


def test_known_code_trace_is_settled_with_a_useful_title():
    d = decide(PY)
    assert isinstance(d, Decision) and d.verdict == "error" and d.kind == "code" and d.tier == "rule"
    assert d.title == "ZeroDivisionError in average_item_price_cents (shop/pricing.py:16): integer division or modulo by zero"


def test_unknown_exception_type_goes_to_the_judge_with_a_hint():
    d = decide(TS_CUSTOM)
    assert isinstance(d, Ambiguous)
    assert "exception=PaymentDeclinedError" in d.hint and "checkout.ts:88" in d.hint
    assert d.suggested.verdict == "error"
    d2 = decide(PY_CHAINED)  # custom UpstreamUnavailable is caught by the *Unavailable infra pattern
    assert isinstance(d2, Decision) and d2.kind == "infra"


def test_trace_logged_as_warning_is_ambiguous():
    d = decide(PY.replace(" ERROR ", " WARNING "))
    assert isinstance(d, Ambiguous) and d.suggested.verdict == "warning"


@pytest.mark.parametrize("line, verdict, kind", [
    ("2026-10-26 12:00:01 ERROR db: connection refused to 10.0.0.5:5432", "error", "infra"),
    ("2026-10-26 12:00:01 WARNING db: connection refused, retrying", None, None),  # not settled: judge/model
    ("2026-10-26 12:00:01 ERROR worker: java.lang.OutOfMemoryError: Java heap space", "error", "infra"),
    ("2026-10-26 12:00:01 WARN [DEP0005] DeprecationWarning: Buffer() is deprecated", "warning", None),
    ("2026-10-26 12:00:01 WARNING slow query took 2300ms (threshold 1000ms)", "warning", None),
    ("2026-10-26 12:00:01 INFO GET /health 200 3ms", "ok", None),
])
def test_common_patterns(line, verdict, kind):
    d = decide(line)
    if verdict is None:
        assert d is None
    else:
        assert isinstance(d, Decision) and d.verdict == verdict and d.kind == kind


def test_segfault_is_error_but_kind_is_for_the_judge():
    d = decide("2026-10-26 12:00:01 ERROR worker exited: Segmentation fault (core dumped)")
    assert isinstance(d, Ambiguous) and d.suggested.verdict == "error"


def test_unrelated_info_line_does_not_swallow_a_go_panic():
    events = assemble("2026-10-26 12:00:00 INFO server listening on :8080\n" + GO)
    assert events[0] == "2026-10-26 12:00:00 INFO server listening on :8080"
    assert events[1] == GO
