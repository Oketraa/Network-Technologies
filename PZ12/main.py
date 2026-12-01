"""Start the RoboTaxi FastAPI server."""

import argparse
from contextlib import asynccontextmanager
from html import escape
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
import json
import logging
import mimetypes
from urllib.parse import parse_qs

from fastapi import FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
import uvicorn

from robotaxi import accounts, api, application, storage
from robotaxi.common import integer


STATIC = storage.ROOT / "static"
COOKIE = "robotaxi_session"
MAX_BODY_BYTES = 64_000
READ_METHODS = ["GET", "HEAD"]
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data: https://tile.openstreetmap.org; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'self'; object-src 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}
LOG = logging.getLogger("robotaxi")


@asynccontextmanager
async def lifespan(app):
    await run_in_threadpool(storage.initialize)
    yield


app = FastAPI(title="RoboTaxi API", openapi_url=None, redirect_slashes=False, lifespan=lifespan)
app.openapi = api.openapi


def read_fields(text):
    return {key: values[-1] for key, values in parse_qs(text, keep_blank_values=True, max_num_fields=24).items()}


def session_cookie(request):
    try:
        cookies = SimpleCookie(request.headers.get("Cookie", ""))
    except CookieError:
        return None
    value = cookies.get(COOKIE)
    return value.value if value else None


def set_session_cookie(response, value):
    if value is not None:
        age = accounts.SESSION_AGE if value else 0
        response.headers["Set-Cookie"] = f"{COOKIE}={value}; Path=/; HttpOnly; SameSite=Strict; Max-Age={age}"


def page_response(page):
    headers = {"Cache-Control": "no-store"}
    if page.location:
        headers["Location"] = page.location
    response = Response(page.html, status_code=page.status, media_type="text/html", headers=headers)
    set_session_cookie(response, page.cookie)
    return response


def json_response(status, data, *, cookie=None):
    response = Response(
        None if status == 204 else json.dumps(data, ensure_ascii=False, indent=2),
        status_code=status,
        media_type=None if status == 204 else "application/json; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )
    set_session_cookie(response, cookie)
    return response


def protocol_error(status, message=None):
    reason = HTTPStatus(status)
    body = (
        '<!DOCTYPE HTML>\n<html lang="en">\n'
        '    <head>\n        <meta charset="utf-8">\n        <title>Error response</title>\n    </head>\n'
        '    <body>\n        <h1>Error response</h1>\n'
        f'        <p>Error code: {status}</p>\n'
        f'        <p>Message: {escape(message or reason.phrase, quote=False)}.</p>\n'
        f'        <p>Error code explanation: {status} - {reason.description}.</p>\n'
        '    </body>\n</html>\n'
    )
    return Response(body, status_code=status, headers={"Content-Type": "text/html;charset=utf-8", "Connection": "close"})


class BodyTooLarge(Exception):
    pass


def content_length(request):
    length = int(request.headers.get("Content-Length", "0"))
    if not 0 <= length <= MAX_BODY_BYTES:
        raise BodyTooLarge
    return length


async def read_body(request):
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > MAX_BODY_BYTES:
            raise BodyTooLarge
        payload.extend(chunk)
    return payload


def content_type(request):
    return request.headers.get("Content-Type", "").partition(";")[0].strip().lower()


@app.middleware("http")
async def request_policy(request: Request, call_next):
    host = request.headers.get("Host", "").split(":", maxsplit=1)[0].lower()
    if host not in {"127.0.0.1", "localhost"}:
        return protocol_error(400)
    if request.method not in {"GET", "HEAD", "POST", "DELETE"}:
        return protocol_error(501, f"Unsupported method ({request.method!r})")

    # Keep the same path matching as the original server for percent-encoded paths.
    raw_path = request.scope.get("raw_path")
    if raw_path:
        request.scope["path"] = raw_path.decode("latin-1")
    is_api = request.scope["path"].startswith("/api/")
    try:
        response = await call_next(request)
    except BodyTooLarge:
        if is_api:
            response = json_response(413, {"error": "Сократите тело запроса."})
        else:
            response = page_response(application.error_page(413, "Слишком большой запрос", "Сократите введённый текст."))
    except ValueError:
        if is_api:
            response = json_response(400, {"error": "Некорректный запрос. Проверьте JSON или параметры."})
        else:
            response = page_response(application.error_page(400, "Некорректный запрос", "Проверьте введённые данные."))
    except ClientDisconnect:
        return Response(status_code=400)
    except Exception:
        LOG.exception("Request failed")
        if is_api:
            response = json_response(500, {"error": "Ошибка приложения. Повторите действие позже."})
        else:
            response = page_response(application.error_page(500, "Ошибка приложения", "Повторите действие позже."))
    if "Connection" not in response.headers:
        response.headers.update(SECURITY_HEADERS)
    return response


def query_fields(request):
    return read_fields(request.scope["query_string"].decode("latin-1"))


def api_reader(handler=None):
    def endpoint(request: Request):
        query = query_fields(request)
        resource_id = integer(request.path_params.get("id"))
        with storage.connect() as db:
            session = accounts.get_session(db, session_cookie(request))
            status, data = api.read_resource(db, session, handler, resource_id, query)
        return json_response(status, data)

    return endpoint


def write_api(token, operation, resource_id, data, confirmation):
    # A route calculation contacts external services before taking its write lock.
    with storage.connect(write=operation is None or operation.handler is not api.estimate_order) as db:
        session = accounts.get_session(db, token)
        return api.write_resource(db, session, operation, resource_id, data, confirmation)


def api_writer(operation=None):
    async def endpoint(request: Request):
        origin = request.headers.get("Origin")
        if origin is not None and origin != f"http://{request.headers.get('Host')}":
            return json_response(403, {"error": "Запрос пришёл с другого сайта."})
        length = content_length(request)
        if (length or "Transfer-Encoding" in request.headers) and content_type(request) != "application/json":
            return json_response(415, {"error": "Отправьте данные в формате application/json."})
        payload = await read_body(request)
        data = json.loads(payload.decode("utf-8")) if payload else {}
        if not isinstance(data, dict) or len(data) > 24:
            return json_response(400, {"error": "Тело запроса должно быть JSON-объектом."})

        raw_id = request.path_params.get("id")
        resource_id = integer(raw_id)
        matched = operation if raw_id in (None, "{id}") or resource_id is not None else None
        result = await run_in_threadpool(
            write_api, session_cookie(request), matched, resource_id, data,
            request.headers.get("X-Confirmation-Code", ""),
        )
        return json_response(result.status, result.body, cookie=result.cookie)

    return endpoint


for path, handler in api.READ_OPERATIONS.items():
    app.add_api_route(path, api_reader(handler), methods=READ_METHODS, include_in_schema=False)
for (method, path), operation in api.OPERATIONS.items():
    app.add_api_route(path, api_writer(operation), methods=[method], include_in_schema=False)

app.add_api_route("/api/orders/", api_reader(api.read_order), methods=READ_METHODS, include_in_schema=False)
app.add_api_route("/api/tickets/", api_reader(api.read_ticket), methods=READ_METHODS, include_in_schema=False)
app.add_api_route("/api/{path:path}", api_reader(), methods=READ_METHODS, include_in_schema=False)
app.add_api_route("/api/{path:path}", api_writer(), methods=["POST", "DELETE"], include_in_schema=False)


@app.api_route("/static/{resource:path}", methods=READ_METHODS, include_in_schema=False)
def static_file(resource: str):
    path = (STATIC / resource).resolve()
    if not path.is_relative_to(STATIC) or not path.is_file():
        return protocol_error(404)
    media_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
    return Response(path.read_bytes(), headers={"Content-Type": media_type})


@app.api_route("/docs", methods=READ_METHODS, include_in_schema=False)
def swagger():
    return static_file("docs.html")


@app.api_route("/openapi.json", methods=READ_METHODS, include_in_schema=False)
def openapi_document():
    return json_response(200, app.openapi())


@app.api_route("/{path:path}", methods=READ_METHODS, include_in_schema=False)
def get_page(request: Request, path: str):
    page = path.removesuffix(".html") if path else "index"
    query = query_fields(request)
    with storage.connect() as db:
        session = accounts.get_session(db, session_cookie(request))
        return page_response(application.get_page(db, page, query, session))


def handle_form(token, operation, fields):
    with storage.connect(write=operation != "quote") as db:
        session = accounts.get_session(db, token)
        return page_response(application.post_action(db, operation, fields, session))


@app.post("/{path:path}", include_in_schema=False)
async def post_form(request: Request, path: str):
    content_length(request)
    if content_type(request) != "application/x-www-form-urlencoded":
        return page_response(
            application.error_page(415, "Формат запроса не поддерживается", "Отправьте данные через форму.")
        )
    payload = await read_body(request)
    operation = path.removeprefix("action/") if path.startswith("action/") else ""
    return await run_in_threadpool(handle_form, session_cookie(request), operation, read_fields(payload.decode("utf-8")))


@app.delete("/{path:path}", include_in_schema=False)
def delete_page():
    return protocol_error(405)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="local port (default: 8000)")
    args = parser.parse_args()
    uvicorn.run(app, host=args.host, port=args.port, proxy_headers=False, server_header=False)


if __name__ == "__main__":
    main()
