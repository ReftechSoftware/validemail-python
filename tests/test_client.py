import json
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

import validemail_client._client as module
from validemail_client import ValidEmail, ValidEmailError

KEY = "secret-key-123"
ID = "0b7f9d47-3f8e-4a41-9be2-6c1e0f2d9a11"
GOOD = {"IsValid": True, "Score": 95, "Email": "a@example.com", "State": "Deliverable", "RetryAfterSeconds": None}
WAITING = {**GOOD, "IsValid": False, "State": "Unknown", "RetryAfterSeconds": 60}


class Api:
    """A local server that gives the queued answers in order and keeps what it was asked."""

    def __init__(self):
        self.answers, self.asked = [], []
        api = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                size = int(self.headers.get("Content-Length") or 0)
                parts = urlsplit(self.path)
                api.asked.append((self.command, parts.path, {k: v[0] for k, v in parse_qs(parts.query).items()}, self.rfile.read(size), self.headers))
                status, body, headers = api.answers.pop(0)
                if status == "slow":
                    time.sleep(0.6)
                    return
                if status == "drop":
                    self.connection.close()
                    return
                kind = "application/json"
                if isinstance(body, str):
                    kind, data = "text/plain; charset=utf-8", body.encode()
                else:
                    data = json.dumps(body).encode()
                self.send_response(status)
                for name, value in {"Content-Type": kind, "Content-Length": str(len(data)), **headers}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = answer

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def add(self, status, body=None, **headers):
        self.answers.append((status, body, {k.replace("_", "-"): v for k, v in headers.items()}))


@pytest.fixture
def api():
    server = Api()
    yield server
    server.server.shutdown()
    server.server.server_close()


@pytest.fixture
def slept(monkeypatch):
    waits = []
    real = time.sleep

    class Clock:
        sleep = staticmethod(waits.append)

    monkeypatch.setattr(module, "time", Clock)
    assert time.sleep is real
    return waits


@pytest.fixture
def client(api):
    return ValidEmail(f" {KEY} ", base_url=api.url)


def failed(call, *args, **kwargs):
    with pytest.raises(ValidEmailError) as caught:
        call(*args, **kwargs)
    shown = "".join(traceback.format_exception(caught.type, caught.value, caught.tb))
    assert KEY not in shown + repr(vars(caught.value))
    assert caught.value.__context__ is None
    return caught.value


def test_verify_sends_the_address_and_key_and_returns_the_answer(api, client):
    api.add(200, GOOD)
    assert client.verify(" a+b@example.com ") == GOOD
    method, path, query, _, headers = api.asked[0]
    assert (method, path, query) == ("GET", "/", {"email": "a+b@example.com", "token": KEY})
    assert headers["User-Agent"].startswith("validemail-python/")


def test_verify_waits_for_an_unfinished_answer(api, client, slept):
    api.add(200, WAITING)
    api.add(200, GOOD)
    assert client.verify("a@example.com") == GOOD
    assert slept == [60]


def test_the_wait_limit_is_a_total(api, client, slept):
    for _ in range(3):
        api.add(200, WAITING)
    assert client.verify("a@example.com")["State"] == "Unknown"
    assert slept == [60, 60]


def test_no_wait_when_it_is_off_or_there_is_no_retry_time(api, client, slept):
    api.add(200, WAITING)
    assert client.verify("a@example.com", max_wait=0) == WAITING
    api.add(200, {**WAITING, "RetryAfterSeconds": None})
    assert client.verify("a@example.com")["State"] == "Unknown"
    assert slept == []


def test_balance_can_be_zero(api, client):
    api.add(200, {"balance": 0})
    assert client.get_balance() == 0


def test_rate_limit_is_waited_out_or_reported(api, client, slept):
    api.add(429, {"error": "Rate limit exceeded"}, Retry_After="2")
    api.add(200, GOOD)
    assert client.verify("a@example.com") == GOOD
    assert slept == [2]
    api.add(429, {"error": "Rate limit exceeded"})
    assert failed(client.verify, "a@example.com", max_wait=0).code == "rate_limited"


def test_please_try_again_is_tried_at_most_twice_more(api, client, slept):
    for _ in range(3):
        api.add(400, "An error occurred. Please try again.")
    assert failed(client.verify, "a@example.com").code == "api_error"
    assert len(api.asked) == 3


@pytest.mark.parametrize(
    "status, body, code",
    [
        (401, "Invalid Api Token", "invalid_api_key"),
        (402, {"message": "No credits", "buyUrl": "https://validemail.net/buy"}, "no_credits"),
        (403, "Account is inactive", "account_inactive"),
        (403, "<html>blocked</html>", "api_error"),
        (404, {"message": "Bulk list not found.", "code": 404}, "list_not_found"),
        (502, "<html>bad gateway</html>", "api_error"),
        (200, "<html>hello</html>", "api_error"),
    ],
)
def test_each_error_has_its_own_code(api, client, status, body, code):
    api.add(status, body)
    error = failed(client.verify, "a@example.com")
    assert (error.code, error.status) == (code, status)
    assert "<" not in (error.details or "")
    if status == 402:
        assert error.buy_url == "https://validemail.net/buy"


def test_a_redirect_is_not_followed(api, client):
    api.add(302, "", Location=api.url + "/elsewhere")
    assert failed(client.verify, "a@example.com").status == 302
    assert len(api.asked) == 1


def test_timeout_and_unreachable_server_do_not_show_the_key(api):
    api.add("slow")
    assert failed(ValidEmail(KEY, base_url=api.url, timeout=0.2).verify, "a@example.com").code == "timeout"
    assert failed(ValidEmail(KEY, base_url="http://127.0.0.1:1").verify, "a@example.com").code == "network_error"


def test_a_list_from_start_to_results(api, client, slept):
    api.add(200, {"message": "Bulk request accepted", "bulkId": ID, "id": ID, "state": "queued"})
    bulk_id = client.submit_list([" a@example.com", "", "b@example.com"], "October")
    assert bulk_id == ID
    assert api.asked[0][:3] == ("POST", "/v1/bulk", {})
    assert json.loads(api.asked[0][3]) == {"key": KEY, "listName": "October", "emails": ["a@example.com", "b@example.com"]}

    api.add(200, {"message": "Working", "state": "processing", "processed": 1, "total": 2})
    api.add(200, {"message": "Ready", "state": "refining", "processed": 2, "total": 2})
    seen = []
    assert client.wait_for_list(bulk_id, on_progress=seen.append)["state"] == "refining"
    assert [s["processed"] for s in seen] == [1, 2] and slept == [30]
    assert api.asked[1][2] == {"id": ID, "key": KEY}

    api.add(200, "\ufeffEmail,Score,State\r\na@example.com,95,Deliverable\r\n", Content_Type="text/csv")
    assert client.get_list_results(bulk_id) == [{"Email": "a@example.com", "Score": "95", "State": "Deliverable"}]


@pytest.mark.parametrize("state", ["paused", "failed", "cancelled", "not_started"])
def test_waiting_stops_when_the_list_cannot_finish(api, client, slept, state):
    api.add(200, {"message": "Stopped", "state": state, "processed": 1, "total": 2})
    error = failed(client.wait_for_list, ID)
    assert (error.code, error.details, error.bulk_id) == ("list_stopped", state, ID)
    assert slept == []


def test_waiting_survives_a_short_outage_but_not_a_long_one(api, client, slept):
    api.add("drop")
    api.add(502, {"message": "The list could not be read. Please try again.", "code": 502})
    api.add(200, {"message": "Ready", "state": "completed", "processed": 2, "total": 2})
    assert client.wait_for_list(ID)["state"] == "completed"
    assert slept == [30, 30]
    for _ in range(6):
        api.add(502, "<html>bad gateway</html>")
    assert failed(client.wait_for_list, ID).status == 502
    api.add(401, "Invalid Api Token")
    assert failed(client.wait_for_list, ID).code == "invalid_api_key"


def test_waiting_has_a_limit(api, client, slept):
    for _ in range(3):
        api.add(200, {"message": "Working", "state": "processing", "processed": 1, "total": 2})
    assert failed(client.wait_for_list, ID, max_wait=60).code == "timeout"


def test_a_submitted_list_is_never_sent_twice(api, client, slept):
    api.add("drop")
    assert failed(client.submit_list, ["a@example.com"], "October").code == "network_error"
    api.add(400, "Error. Please try again.")
    assert failed(client.submit_list, ["a@example.com"], "October").code == "api_error"
    api.add(502, {"message": "Did not start", "bulkId": ID, "id": ID, "state": "not_started"})
    error = failed(client.submit_list, ["a@example.com"], "October")
    assert (error.code, error.bulk_id) == ("list_not_started", ID)
    assert len(api.asked) == 3


def test_list_errors(api, client):
    api.add(409, "The user already has too many active bulk jobs.")
    assert failed(client.submit_list, ["a@example.com"], "October").code == "too_many_lists"
    api.add(400, {"message": "The results are not ready. Your batch is being processed.", "error": "x", "code": 400})
    assert failed(client.download_list, ID).code == "results_not_ready"


def test_bad_input_is_refused_before_any_request(api, client):
    for call in (
        lambda: ValidEmail(""),
        lambda: ValidEmail(KEY, max_wait=-1),
        lambda: client.verify(" "),
        lambda: client.submit_list([], "x"),
        lambda: client.submit_list(["a@example.com"], " "),
        lambda: client.submit_list(["a@example.com"] * 40_001, "x"),
        lambda: client.wait_for_list(ID, poll_seconds=0),
    ):
        with pytest.raises(ValueError):
            call()
    with pytest.raises(TypeError):
        client.submit_list("a@example.com", "x")
    assert api.asked == []


def test_the_key_is_not_printed(client):
    assert KEY not in repr(client)
