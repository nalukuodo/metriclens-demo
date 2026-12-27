"""Host the original MetricLens web demo behind a Streamlit URL."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import streamlit as st
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from demo_server import API, ASSET_TYPES, WEB_ROOT, _query_payload

ROOT = Path(__file__).resolve().parent
ASSETS = ("styles.css", "charts.js", "reader.js", "app.js")


def _json(status: int, payload: dict, **headers: str) -> Response:
    content = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return Response(
        content,
        status_code=status,
        media_type="application/json; charset=utf-8",
        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff", **headers},
    )


def _asset(name: str) -> Response:
    ext = Path(name).suffix
    path = WEB_ROOT / name
    if ext not in ASSET_TYPES or not re.fullmatch(r"[\w.-]+", name) or not path.is_file():
        return _json(404, {"error": "资源不存在"})
    return Response(
        path.read_bytes(),
        media_type=ASSET_TYPES[ext],
        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
    )


async def index(_request: Request) -> Response:
    return _asset("index.html")


async def asset(request: Request) -> Response:
    return _asset(request.url.path.lstrip("/"))


async def api(request: Request) -> Response:
    path = request.url.path
    if path not in API:
        return _json(404, {"error": "接口不存在"})
    if path == "/api/quiz" and request.method != "POST":
        return _json(405, {"error": "请使用 POST 提交测评"}, Allow="POST")
    try:
        payload = _query_payload(request.url.query)
        if request.method == "POST":
            body = await request.body()
            if len(body) > 65536:
                return _json(413, {"error": "请求正文过长"})
            parsed = json.loads(body.decode("utf-8")) if body else {}
            if not isinstance(parsed, dict):
                raise ValueError("请求正文须为 JSON 对象")
            payload.update(parsed)
        result = await run_in_threadpool(API[path], payload)
    except ValueError as exc:
        return _json(400, {"error": str(exc)})
    except Exception:
        logging.exception("Demo request failed: %s", path)
        return _json(500, {"error": "生成失败，请查看服务端日志"})
    return _json(200, result)


routes = [
    Route("/", index, methods=["GET", "HEAD"]),
    *[Route(f"/{name}", asset, methods=["GET", "HEAD"]) for name in ASSETS],
    Route("/api/profiles", api, methods=["GET", "POST", "HEAD"]),
    Route("/api/quiz", api, methods=["GET", "POST"]),
    Route("/api/three-pool", api, methods=["GET", "POST", "HEAD"]),
    Route("/api/stock-report", api, methods=["GET", "POST", "HEAD"]),
]

app = st.App(ROOT / "host_ui.py", routes=routes)
