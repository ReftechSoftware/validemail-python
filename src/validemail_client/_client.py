from __future__ import annotations

import csv
import io
import json
import re
import time
from typing import Any, Callable, Dict, Iterable, List, Optional

import requests

__version__ = "0.1.0"

_BASE_URL = "https://api.validemail.net"
_READY = ("completed", "refining")
_STOPPED = ("paused", "failed", "cancelled", "not_started")


class ValidEmailError(Exception):
    """A failed request. ``code`` says what went wrong; the message never holds the API key."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        status: Optional[int] = None,
        details: Optional[str] = None,
        buy_url: Optional[str] = None,
        bulk_id: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.details = details
        self.buy_url = buy_url
        self.bulk_id = bulk_id


class ValidEmail:
    """Client for the ValidEmail API. Use it on a server only.

    :param api_key: your API key, from the dashboard at https://validemail.net
    :param max_wait: longest total wait per call in seconds, for slow mail servers and rate limits; 0 never waits
    :param timeout: time limit for one request, in seconds
    """

    def __init__(self, api_key: str, *, max_wait: float = 150, timeout: float = 60, base_url: str = _BASE_URL) -> None:
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError("An API key is required")
        self._key = api_key.strip()
        self._max_wait = _check_wait(max_wait)
        self._timeout = timeout
        self._base_url = base_url.rstrip("/")
        self._headers = {"Accept": "application/json", "User-Agent": f"validemail-python/{__version__}"}

    def __repr__(self) -> str:
        return "ValidEmail(api_key='***')"

    # One address

    def verify(self, email: str, *, max_wait: Optional[float] = None) -> Dict[str, Any]:
        """Checks one address. Costs 1 credit; asking again about an unfinished address is free."""
        if not isinstance(email, str) or not email.strip():
            raise ValueError("An email address is required")
        wait = _Wait(self._max_wait if max_wait is None else _check_wait(max_wait))
        while True:
            params = {"email": email.strip(), "token": self._key}
            result = self._json("GET", "/", wait, lambda body: "State" in body, params=params)
            seconds = result.get("RetryAfterSeconds") or 0
            if result["State"] != "Unknown" or seconds <= 0 or not wait(seconds):
                return result

    def get_balance(self) -> int:
        """Returns the number of credits left. Free."""
        params = {"token": self._key}
        return self._json("GET", "/balance", _Wait(self._max_wait), lambda body: "balance" in body, params=params)["balance"]

    # Lists

    def submit_list(self, emails: Iterable[str], name: str) -> str:
        """Submits up to 40,000 addresses and returns the list's id. Costs 1 credit for each address checked.

        It is never sent again by itself after a lost connection, because the list may have arrived.
        """
        if isinstance(emails, (str, bytes)):
            raise TypeError("emails must be a list of addresses, not one string")
        addresses = [address.strip() for address in emails if address and address.strip()]
        if not addresses:
            raise ValueError("At least one email address is required")
        if len(addresses) > 40_000:
            raise ValueError("A list can hold 40,000 addresses at most")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("A list name is required")
        payload = {"key": self._key, "listName": name.strip(), "emails": addresses}
        return self._json("POST", "/v1/bulk", _Wait(self._max_wait), lambda body: "bulkId" in body, json=payload)["bulkId"]

    def get_list_status(self, bulk_id: str) -> Dict[str, Any]:
        """Returns ``state``, ``message``, ``processed`` and ``total``. Free."""
        params = {"id": str(bulk_id), "key": self._key}
        return self._json("GET", "/v1/bulk/status", _Wait(self._max_wait), lambda body: "state" in body, params=params)

    def wait_for_list(
        self,
        bulk_id: str,
        *,
        poll_seconds: float = 30,
        max_wait: Optional[float] = None,
        on_progress: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> Dict[str, Any]:
        """Waits until the results are ready and returns the last status.

        Raises ``list_stopped`` if the list cannot finish by itself, for example when the credits run out,
        and ``timeout`` after ``max_wait`` seconds. By default it waits as long as it takes. A short outage
        is waited out: it gives up after six failed requests in a row.
        """
        if poll_seconds < 1:
            raise ValueError("poll_seconds must be 1 or more")
        wait = _Wait(float("inf") if max_wait is None else _check_wait(max_wait))
        failures = 0
        while True:
            try:
                status = self.get_list_status(bulk_id)
                failures = 0
            except ValidEmailError as error:
                # A short outage must not end a wait of hours.
                passing = error.code in ("network_error", "timeout") or (error.status or 0) >= 500
                failures += 1
                if not passing or failures > 5 or not wait(poll_seconds):
                    raise
                continue
            if on_progress:
                on_progress(status)
            if status["state"] in _READY:
                return status
            if status["state"] in _STOPPED:
                message = status.get("message") or f"The list is {status['state']}"
                raise ValidEmailError(message, code="list_stopped", details=status["state"], bulk_id=str(bulk_id))
            if not wait(poll_seconds):
                raise ValidEmailError("The list is not finished yet", code="timeout", bulk_id=str(bulk_id))

    def download_list(self, bulk_id: str) -> str:
        """Returns the results as CSV text. Free."""
        params = {"id": str(bulk_id), "key": self._key}
        response = self._request("GET", "/v1/bulk/downloadcsv", _Wait(self._max_wait), params=params)
        if response.status_code == 200 and "csv" in response.headers.get("Content-Type", ""):
            return response.content.decode("utf-8-sig")
        raise _to_error(response)

    def get_list_results(self, bulk_id: str) -> List[Dict[str, str]]:
        """Returns the results as one dictionary per address, with the CSV's column names. Every value is text."""
        return list(csv.DictReader(io.StringIO(self.download_list(bulk_id), newline="")))

    # Requests

    def _json(self, method: str, path: str, wait: "_Wait", expected: Callable[[Dict[str, Any]], bool], **kwargs: Any) -> Dict[str, Any]:
        response = self._request(method, path, wait, **kwargs)
        body = _parse(response)
        if response.status_code == 200 and expected(body):
            return body
        raise _to_error(response)

    def _request(self, method: str, path: str, wait: "_Wait", **kwargs: Any) -> requests.Response:
        failures = 0
        while True:
            response = self._send(method, path, **kwargs)
            if response.status_code == 429 and wait(_retry_after(response)):
                continue
            # The API's answer to a passing internal error. Asking again does not use another credit.
            if method == "GET" and response.status_code == 400 and failures < 2 and re.search("please try again", response.text, re.I) and wait(1):
                failures += 1
                continue
            return response

    def _send(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        # requests puts the address, which holds the API key, in its own errors. So this raises a new
        # error outside the except block, which keeps the original out of the traceback.
        try:
            # A redirect is not followed, so the key stays with ValidEmail.
            return requests.request(method, self._base_url + path, headers=self._headers, timeout=self._timeout, allow_redirects=False, **kwargs)
        except requests.Timeout:
            error = ValidEmailError(f"ValidEmail did not answer within {self._timeout} seconds", code="timeout")
        except requests.RequestException as problem:
            error = ValidEmailError("Could not reach ValidEmail", code="network_error", details=type(problem).__name__)
        raise error


class _Wait:
    """Sleeps, or returns False when the wait would go over the total allowed."""

    def __init__(self, longest: float) -> None:
        self._left = longest

    def __call__(self, seconds: float) -> bool:
        if seconds > self._left:
            return False
        self._left -= seconds
        time.sleep(seconds)
        return True


def _check_wait(seconds: float) -> float:
    if not isinstance(seconds, (int, float)) or not seconds >= 0:
        raise ValueError("max_wait must be 0 or more")
    return seconds


def _retry_after(response: requests.Response) -> float:
    try:
        return max(float(response.headers.get("Retry-After", 1)), 1)
    except ValueError:
        return 1


def _parse(response: requests.Response) -> Dict[str, Any]:
    try:
        body = json.loads(response.content.decode("utf-8-sig"))
    except ValueError:
        return {}
    if isinstance(body, str):  # some of the API's plain messages arrive as a JSON string
        return {"message": body}
    return body if isinstance(body, dict) else {}


def _to_error(response: requests.Response) -> ValidEmailError:
    status = response.status_code
    body = _parse(response)
    answer = str(body.get("message") or body.get("error") or ("" if body else response.text)).strip()
    # An HTML error page from a proxy is of no use to the caller.
    details = answer[:300] if answer and not answer.startswith("<") else None
    known = details or ""

    code, message = "api_error", f"ValidEmail could not answer (HTTP {status})"
    if status == 401:
        code, message = "invalid_api_key", "The ValidEmail API key is not valid"
    elif status == 402:
        code, message = "no_credits", "Your ValidEmail account does not have enough credits"
    elif status == 403 and re.search("inactive", known, re.I):  # a firewall also answers 403
        code, message = "account_inactive", "Your ValidEmail account is not active"
    elif status == 429:
        code, message = "rate_limited", "ValidEmail rate limit reached"
    elif status == 404 and "bulk list" in known.lower():
        code, message = "list_not_found", "This account has no such list"
    elif status == 400 and "results are not ready" in known.lower():
        code, message = "results_not_ready", "The results are not ready yet"
    elif status == 409:
        code, message = "too_many_lists", "Too many lists are being processed. Wait for one to finish"
    elif body.get("state") == "not_started":
        code, message = "list_not_started", "The list was stored but did not start. Start it from the dashboard; do not submit it again"
    return ValidEmailError(message, code=code, status=status, details=details, buy_url=body.get("buyUrl"), bulk_id=body.get("bulkId"))
