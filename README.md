[![Build Status](https://github.com/adamtheturtle/requests-mock-flask/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/adamtheturtle/requests-mock-flask/actions) [![PyPI](https://badge.fury.io/py/requests-mock-flask.svg)](https://badge.fury.io/py/requests-mock-flask)

# requests-mock-flask

`requests-mock-flask` helps with testing [Flask](https://flask.palletsprojects.com/) applications with [httpretty](https://httpretty.readthedocs.io), [respx](https://lundberg.github.io/respx/) (for [httpx](https://www.python-httpx.org/) and [HTTPX2](https://httpx2.pydantic.dev/)), [responses](https://github.com/getsentry/responses) or [requests-mock](https://requests-mock.readthedocs.io/en/latest/).

- [Installation](#installation)
- [Usage examples](#usage-examples)
- [Use cases](#use-cases)
- [Full documentation](#full-documentation)

## Installation

Requires Python 3.12+.

```sh
pip install requests-mock-flask
```

## Usage examples

```python
"""Examples of using requests-mock-flask."""

from http import HTTPStatus

import flask
import httpretty
import httpx
import httpx2
import requests
import requests_mock
import responses
import respx

from requests_mock_flask import add_flask_app_to_mock

app = flask.Flask(import_name="example_app")


@app.route(rule="/")
def _() -> str:
    """Return a simple message."""
    return "Hello, World!"


# Using responses
with responses.RequestsMock(assert_all_requests_are_fired=False) as resp_m:
    add_flask_app_to_mock(
        mock_obj=resp_m,
        flask_app=app,
        base_url="http://www.example.com",
    )

    response = requests.get(url="http://www.example.com", timeout=30)

assert response.status_code == HTTPStatus.OK
assert response.text == "Hello, World!"


# Using requests-mock
req_m = requests_mock.Mocker()
with req_m:
    add_flask_app_to_mock(
        mock_obj=req_m,
        flask_app=app,
        base_url="http://www.example.com",
    )

    response = requests.get(url="http://www.example.com", timeout=30)

assert response.status_code == HTTPStatus.OK
assert response.text == "Hello, World!"


# Using a requests-mock adapter
session = requests.Session()
adapter = requests_mock.Adapter()
session.mount(prefix="mock", adapter=adapter)

add_flask_app_to_mock(
    mock_obj=adapter,
    flask_app=app,
    base_url="mock://www.example.com",
)

response = session.get(url="mock://www.example.com", timeout=30)

assert response.status_code == HTTPStatus.OK
assert response.text == "Hello, World!"


# Using httpretty
with httpretty.core.httprettized():
    add_flask_app_to_mock(
        mock_obj=httpretty,
        flask_app=app,
        base_url="http://www.example.com",
    )

    response = requests.get(url="http://www.example.com", timeout=30)

assert response.status_code == HTTPStatus.OK
assert response.text == "Hello, World!"


# Using respx
with respx.mock(assert_all_called=False) as respx_mock:
    add_flask_app_to_mock(
        mock_obj=respx_mock,
        flask_app=app,
        base_url="http://www.example.com",
    )

    httpx_response = httpx.get(url="http://www.example.com")

assert httpx_response.status_code == HTTPStatus.OK
assert httpx_response.text == "Hello, World!"


# Using respx with httpx2
#
# ``pytest-httpx2`` registers the ``httpcore2`` mocker with ``respx``.
# It is loaded automatically under pytest; import it elsewhere.
with respx.mock(assert_all_called=False, using="httpcore2") as respx_mock:
    add_flask_app_to_mock(
        mock_obj=respx_mock,
        flask_app=app,
        base_url="http://www.example.com",
    )

    httpx2_response = httpx2.get(url="http://www.example.com")

assert httpx2_response.status_code == HTTPStatus.OK
assert httpx2_response.text == "Hello, World!"
```

## Use cases

- Use `requests` or other Python APIs for testing Flask applications.
- Create a test suite which can test a Flask application as well as a live web application, to make a verified fake.
- Test a service which calls a Flask application that you have the source code for.

## Full documentation

See the [full documentation](https://adamtheturtle.github.io/requests-mock-flask/) for more information including how to contribute.
