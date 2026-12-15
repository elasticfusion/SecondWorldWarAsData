"""API Gateway proxy events for the review-UI handler tests: a same-origin JSON POST, the only
kind the CSRF check lets through (Content-Type application/json + an Origin equal to the Host).
"""

import json

HOST = "abc123.execute-api.us-east-1.amazonaws.com"


def post_event(path, body=None, *, headers=None):
    """A same-origin JSON POST (body ``{}`` when none is given, as the pages send)."""
    hdrs = {
        "Host": HOST,
        "Origin": f"https://{HOST}",
        "Content-Type": "application/json",
    }
    hdrs.update(headers or {})
    return {
        "httpMethod": "POST",
        "path": path,
        "headers": hdrs,
        "body": json.dumps({} if body is None else body),
    }
