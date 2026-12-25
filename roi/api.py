"""WSGI app. `python -m roi serve` runs it locally; in production point any WSGI server at `roi.api:from_env`."""
import base64
import hashlib
import hmac
import logging
import os
import re
import sys
from pathlib import Path
from urllib.parse import parse_qsl

from .engine import Packs, TransactionError, dumps, loads
from .store import GROUPS, Store

MAX_BODY = 5 * 1024 * 1024
STATUS = {200: "200 OK", 400: "400 Bad Request", 401: "401 Unauthorized", 404: "404 Not Found",
          403: "403 Forbidden", 405: "405 Method Not Allowed", 413: "413 Content Too Large", 415: "415 Unsupported Media Type",
          422: "422 Unprocessable Content", 500: "500 Internal Server Error"}
HEADERS = [("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"), ("Referrer-Policy", "no-referrer"),
           ("Cache-Control", "no-store")]
ROOT = Path(__file__).resolve().parent
log = logging.getLogger("roi")


class HttpError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def dashboard():
    """The page plus a policy that lets only its own script and style run."""
    page = (ROOT / "dashboard.html").read_bytes().replace(b"\r\n", b"\n")

    def digest(tag):
        inner = re.search(rf"<{tag}>(.*?)</{tag}>".encode(), page, re.S).group(1)
        return f"'sha256-{base64.b64encode(hashlib.sha256(inner).digest()).decode()}'"
    return page, (f"default-src 'none'; script-src {digest('script')}; style-src {digest('style')}; connect-src 'self'; "
                  "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def whole(query, name, default, high):
    text = query.pop(name, str(default))
    if not (text.isascii() and text.isdigit() and len(text) < 12 and int(text) <= high):
        raise HttpError(400, f"{name} must be a whole number from 0 to {high}")
    return int(text)


def body(environ):
    # Browsers cannot send this type across sites without asking first, so other web pages cannot post here.
    if environ.get("CONTENT_TYPE", "").split(";")[0].strip().lower() != "application/json":
        raise HttpError(415, "send Content-Type: application/json")
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        raise HttpError(400, "bad Content-Length") from None
    if not 0 <= length <= MAX_BODY:
        raise HttpError(413, f"body is limited to {MAX_BODY} bytes")
    try:
        return loads(environ["wsgi.input"].read(length).decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise HttpError(400, f"invalid JSON: {exc}") from None


def make_app(db_path, packs, token=None, read_only=False):
    """read_only is for public demos of non-sensitive data: anyone may read, nobody may write."""
    page, page_policy = dashboard()

    def route(method, path, query, environ):
        reads = {"/v1/packs", "/v1/report", "/v1/transactions", "/v1/unallocated", "/v1/simulate", "/v1/receipt"}
        writes = {"/v1/transactions", "/v1/pools", "/v1/quote"}
        if path not in reads | writes:
            raise HttpError(404, "not found")
        if method not in ({"GET"} if path in reads else set()) | ({"POST"} if path in writes else set()):
            raise HttpError(405, "method not allowed")
        if token:
            sent = environ.get("HTTP_AUTHORIZATION", "").encode("latin-1", "replace")
            if not hmac.compare_digest(sent, b"Bearer " + token.encode()):
                raise HttpError(401, "missing or wrong bearer token")
        elif not read_only and not re.fullmatch(r"(localhost|127\.0\.0\.1|\[::1\])(:\d+)?", environ.get("HTTP_HOST", "")):
            raise HttpError(403, "without ROI_API_TOKEN only local addresses are served")  # stops DNS rebinding
        if read_only and method == "POST" and path != "/v1/quote":
            raise HttpError(403, "this demo is read-only; run it locally to load your own data")
        if path == "/v1/packs":
            return 200, {"packs": [p for packs_ in packs.by_industry.values() for p in packs_],
                         "group_by": sorted(GROUPS), "read_only": read_only}
        with Store(db_path, packs) as store:
            if method == "POST":
                data = body(environ)
                if path == "/v1/quote":
                    return 200, store.quote(data)
                if path == "/v1/pools":
                    store.add_pool(data)
                    return 200, {"accepted": 1}
                if isinstance(data, dict):
                    data = [data]
                if not isinstance(data, list):
                    raise HttpError(400, "send one transaction object or a list of them")
                result = store.ingest(data)
                return (422 if data and not result["accepted"] else 200), result
            if path == "/v1/transactions":
                limit, offset = whole(query, "limit", 100, 1000), whole(query, "offset", 0, 10**9)
                worst = query.pop("sort", "") == "worst"
                return 200, {"transactions": store.transactions(query, limit, offset, worst)}
            if path == "/v1/receipt":
                return 200, store.receipt(query.get("industry"), query.get("id"))
            if path == "/v1/unallocated":
                return 200, {"unallocated": store.unallocated(query.get("industry"))}
            by = [b for b in query.pop("by", "").split(",") if b]
            if path == "/v1/simulate":
                return 200, store.simulate(query.pop("industry", None), query.pop("version", None), by, query)
            return 200, {"rows": store.report(by, query)}

    def app(environ, start_response):
        method, path = environ["REQUEST_METHOD"], environ.get("PATH_INFO", "/")
        kind, policy = "application/json; charset=utf-8", "default-src 'none'"
        try:
            if path == "/" and method == "GET":  # holds no data, so it needs no token
                status, payload, kind, policy = 200, page, "text/html; charset=utf-8", page_policy
            elif path == "/healthz" and method == "GET":
                status, payload = 200, b'{"ok": true}'
            else:
                status, data = route(method, path, dict(parse_qsl(environ.get("QUERY_STRING", ""))), environ)
                payload = dumps(data).encode()
        except HttpError as exc:
            status, payload = exc.status, dumps({"error": str(exc)}).encode()
        except (TransactionError, UnicodeEncodeError) as exc:
            status, payload = 400, dumps({"error": str(exc)}).encode()
        except Exception:
            log.exception("%s %s failed", method, path)
            status, payload = 500, b'{"error": "internal error"}'
        start_response(STATUS[status], [("Content-Type", kind), ("Content-Length", str(len(payload))),
                                        ("Content-Security-Policy", policy), *HEADERS])
        return [payload]
    return app


def from_env():
    """Production factory, e.g. `waitress-serve --call roi.api:from_env`. A token is mandatory here."""
    token = os.environ.get("ROI_API_TOKEN")
    if not token:
        sys.exit("ROI_API_TOKEN must be set")
    return make_app(os.environ.get("ROI_DB", "roi.db"),
                    Packs(os.environ.get("ROI_PACKS", ROOT.parent / "packs")), token)
