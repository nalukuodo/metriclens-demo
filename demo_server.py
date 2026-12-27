"""Local HTTP entry point for the offline MetricLens demo. Run with --port 8765."""

import argparse
import json
import logging
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import demo_engine


WEB_ROOT = Path(__file__).resolve().parent / "web_demo"
API = {
    "/api/profiles": lambda _: demo_engine.profiles(),
    "/api/quiz": demo_engine.quiz,
    "/api/three-pool": demo_engine.three_pool,
    "/api/stock-report": demo_engine.stock_report,
}
ASSET_TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
               ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml"}


def _query_payload(query):
    params = parse_qs(query, keep_blank_values=True, max_num_fields=64)
    payload = {}
    for key, values in params.items():
        if key in ("holdings", "watchlist"):
            payload[key] = [code.strip() for group in values for code in group.split(",") if code.strip()]
        elif len(values) != 1:
            raise ValueError(f"参数 {key} 重复")
        elif key == "diversify_discovery":
            value = values[0].lower()
            if value not in ("true", "false", "1", "0"):
                raise ValueError("diversify_discovery 须为布尔值")
            payload[key] = value in ("true", "1")
        elif key == "discover_top_k":
            payload[key] = int(values[0])
        else:
            payload[key] = values[0]
    return payload


class DemoHandler(BaseHTTPRequestHandler):
    def _send(self, status, content, content_type, **headers):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def _json(self, status, obj, **headers):
        content = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._send(status, content, "application/json; charset=utf-8", **headers)

    def _serve(self):
        url = urlsplit(self.path)
        path = url.path
        if path not in API:
            if self.command == "POST" or path.startswith("/api/"):
                self._json(404, {"error": "接口不存在"})
                return
            name = "index.html" if path == "/" else path.removeprefix("/")
            ext = Path(name).suffix
            if ext not in ASSET_TYPES or not re.fullmatch(r"[\w.-]+", name) or not (WEB_ROOT / name).is_file():
                self._json(404, {"error": "资源不存在"})
                return
            self._send(200, (WEB_ROOT / name).read_bytes(), ASSET_TYPES[ext])
            return
        if path == "/api/quiz" and self.command != "POST":
            self._json(405, {"error": "请使用 POST 提交测评"}, Allow="POST")
            return

        try:
            payload = _query_payload(url.query)
            if self.command == "POST":
                size = int(self.headers.get("Content-Length", 0))
                if not 0 <= size <= 65536:
                    self._json(413, {"error": "请求正文过长"})
                    return
                body = json.loads(self.rfile.read(size).decode("utf-8")) if size else {}
                if not isinstance(body, dict):
                    raise ValueError("请求正文须为 JSON 对象")
                payload.update(body)
            response = API[path](payload)
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        except Exception:
            logging.exception("Demo request failed: %s", path)
            self._json(500, {"error": "生成失败，请查看服务端日志"})
            return
        self._json(200, response)

    do_GET = _serve
    do_HEAD = _serve
    do_POST = _serve


def make_server(host="127.0.0.1", port=8765):
    return ThreadingHTTPServer((host, port), DemoHandler)


def main():
    parser = argparse.ArgumentParser(description="MetricLens v2 离线演示")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()
    with make_server(args.host, args.port) as server:
        print(f"MetricLens v2  http://{args.host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
