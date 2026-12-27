# validemail-client

The official Python client for the [ValidEmail](https://validemail.net) email verification API. It checks whether an email address can receive mail, without sending an email to it.

- Check one address, or a list of up to 40,000
- Waits for slow mail servers and rate limits for you
- Type hints included

## Install

```bash
pip install validemail-client
```

Needs Python 3.9 or newer.

## Check one address

Create an account at [validemail.net](https://validemail.net) and copy your API key. New accounts get 10 free credits.

```python
import os
from validemail_client import ValidEmail

client = ValidEmail(os.environ["VALIDEMAIL_API_KEY"])

result = client.verify("someone@example.com")

if result["State"] == "Not Deliverable":
    print("The address cannot receive mail. Ask for another one.")
elif result["IsValid"] and result["Score"] >= 80:
    print("Safe to send.")
else:
    # No final answer yet, or a lower score, for example because the
    # domain accepts every address. Do not treat it as a bad address.
    print("Not certain.")
```

Use it on your server only. In an app you give to others, anyone could read your API key.

`verify` returns the API's answer as a dictionary. Every field is explained in the [API reference](https://validemail.net/Docs/response-guide).

## Check a list

```python
bulk_id = client.submit_list(["a@example.com", "b@example.com"], "October signups")

client.wait_for_list(bulk_id, on_progress=lambda s: print(s["processed"], "of", s["total"]))

for row in client.get_list_results(bulk_id):
    print(row["Email"], row["State"], row["Score"])
```

Each address checked costs 1 credit. Keep the `bulk_id`: you can come back for the results later. Every value in a row is text. `client.download_list(bulk_id)` returns the same results as CSV text.

If the connection is lost while a list is being submitted, the client does not send it again, because it may have arrived. Look in your dashboard before you retry.

## Waiting

Some mail servers do not answer at once. `verify` then waits and asks again, for up to 150 seconds in total. Asking again does not use another credit.

On a sign-up form, you may not want to wait. Set the wait to 0, and accept an `Unknown` address:

```python
result = client.verify(email, max_wait=0)
```

A single request can still take about 10 seconds.

## Credits

One check costs 1 credit. Reading your balance is free:

```python
credits = client.get_balance()
```

## Errors

Failed requests raise a `ValidEmailError` with a `code`:

| Code | Meaning |
|---|---|
| `invalid_api_key` | The API key is not valid |
| `no_credits` | Not enough credits. `error.buy_url` may hold the checkout link |
| `account_inactive` | The account is not active |
| `rate_limited` | Too many requests, and the allowed wait is over |
| `timeout` | No answer in time |
| `network_error` | ValidEmail could not be reached |
| `list_stopped` | The list cannot finish by itself. `error.details` says why, such as `paused` when the credits ran out |
| `list_not_started` | The list was stored but did not start. Start it from the dashboard; do not submit it again |
| `list_not_found` | This account has no such list |
| `results_not_ready` | The list is still being checked |
| `too_many_lists` | Wait for another list to finish first |
| `api_error` | Any other answer. See `error.status` and `error.details` |

```python
from validemail_client import ValidEmailError

try:
    client.verify(email)
except ValidEmailError as error:
    if error.code != "no_credits":
        raise
    print("Buy credits:", error.buy_url)
```

Error messages never contain your API key.

## Options

```python
client = ValidEmail(
    api_key,
    max_wait=150,  # longest total wait per call, in seconds; 0 never waits
    timeout=60,    # time limit for one request, in seconds
)
```

## Support

info@validemail.net

## License

MIT
