#!/usr/bin/env python3
"""ASTROLABE 看板服务端入口：只保留参数解析、HTTP 传输层与声明式路由表。

业务逻辑已按职责拆到 astrolabe 包（paths/config/loaders/metrics/pages/static/mock/signals/feeds），
本文件不再承载聚合与容错代码，只做「请求 -> 路由 -> 响应」的搬运。

启动方式不变::

    python3 webui/server.py --port 8765 --host 127.0.0.1
"""
import argparse
import gzip
import hashlib
import json
import os
import sys
import threading
import urllib.parse

from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer

# 两种加载方式都要支持：
#   ① 脚本模式 python3 webui/server.py  —— 把 webui/ 加进 sys.path 后 import astrolabe
#   ② 包/宿主模式（sys.path.insert(0, webui); import server）—— 用相对导入，避免同一份代码被
#      加载成两个模块对象（缓存与 token 状态会分裂）。
if __package__ in (None, ""):
    _HERE = os.path.dirname(os.path.abspath(__file__))
    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)
    from astrolabe import config, feeds, loaders, metrics, mock, pages, paths, request, signals, static
else:
    from .astrolabe import config, feeds, loaders, metrics, mock, pages, paths, request, signals, static

# 对外仍可用的符号（测试 / 运维脚本按老方式 getattr(server, NAME)）：
# 路径常量走 paths 的覆盖感知解析，函数直接来自各子模块。
_EXPORTS = (paths, config, loaders, mock, signals, metrics, feeds, pages, static)


def __getattr__(name):
    """PEP 562：把拆出去的符号继续从 server 模块暴露（含 16 个产物路径与 build_status_payload）。"""
    for mod in _EXPORTS:
        try:
            return getattr(mod, name)
        except AttributeError:
            continue
    raise AttributeError("module %r has no attribute %r" % (__name__, name))


class Ctx:
    """单次 GET 的上下文：解析好的查询参数 + 统一的响应发送出口。"""

    __slots__ = ("h", "ep", "qs", "days", "live_cnt", "is_mock")

    def __init__(self, handler):
        parsed = urllib.parse.urlparse(handler.path)
        self.h = handler
        self.ep = parsed.path
        self.qs = urllib.parse.parse_qs(parsed.query)
        self.days = request.parse_days(self.qs)
        self.live_cnt = loaders.live_trades_count() if self.ep.startswith("/api/") else 0
        self.is_mock = request.resolve_mock(self.qs, self.live_cnt)

    def json(self, data, status=200):
        self.h.j(data, status)

    def csv(self, filename, content):
        self.h.send_csv(filename, content)

    def file(self, path, ct, cache="no-cache"):
        self.h.f(path, ct, cache)

    def html_page(self, path):
        self.h.serve_html_with_mode(path)

    def svg(self, body):
        h = self.h
        h.send_response(200)
        h.send_header("Content-Type", "image/svg+xml")
        h.send_header("Content-Length", str(len(body)))
        h.cors()
        h.end_headers()
        h.wfile.write(body)

    def empty_404(self):
        self.h.send_404()

    def forbidden(self):
        self.h.j({"error": "forbidden"}, 403)


class Handler(BaseHTTPRequestHandler):
    # HTTP/1.1 长连接：一次 TCP 复用多个请求（11 个接口只建 1 条连接）
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass  # 静默控制台高频请求

    def cors(self):
        if config.CORS_ORIGIN:
            self.send_header("Access-Control-Allow-Origin", config.CORS_ORIGIN)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _accepts_gzip(self):
        return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def _send_bytes(self, status, ct, raw_bytes, cache="no-cache", extra_headers=None, compressible=True):
        """统一响应发送：按需启用 gzip 压缩（降低隧道传输体积）并吞掉客户端提前断连异常。"""
        try:
            body = raw_bytes
            used_gzip = False
            if compressible and len(raw_bytes) > 1024 and self._accepts_gzip():
                body = gzip.compress(raw_bytes, compresslevel=5)
                used_gzip = True
            self.send_response(status)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(body)))
            if cache:
                self.send_header("Cache-Control", cache)
            if used_gzip:
                self.send_header("Content-Encoding", "gzip")
            if compressible:
                self.send_header("Vary", "Accept-Encoding")
            if extra_headers:
                for hk, hv in extra_headers:
                    self.send_header(hk, hv)
            self.cors()
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            self.close_connection = True

    # 安全响应头：看板只读、零外部依赖、公网入口是 auth_gate。这里挡住浏览器侧的
    # 点击劫持 / 内容嗅探 / 越权连接，不依赖网关配置。
    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "font-src 'self'; connect-src 'self'; frame-ancestors 'none'",
        )
        super().end_headers()

    def send_404(self):
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def j(self, data, s=200):
        body = json.dumps(data, default=str, ensure_ascii=False).encode("utf-8")
        self._send_bytes(s, "application/json; charset=utf-8", body, cache="no-cache", compressible=True)

    def send_csv(self, filename, content):
        body = content.encode("utf-8-sig")  # 带 BOM 兼容 Excel 打开中文
        self._send_bytes(
            200,
            "text/csv; charset=utf-8",
            body,
            cache="no-cache",
            extra_headers=[("Content-Disposition", f'attachment; filename="{filename}"')],
            compressible=True,
        )

    def f(self, path, ct, cache="no-cache"):
        try:
            st = os.stat(path)
            etag = '"%x-%x"' % (int(st.st_mtime), st.st_size)
            inm = self.headers.get("If-None-Match")
            if inm and inm.strip() in (etag, f"W/{etag}"):
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", cache)
                self.cors()
                self.end_headers()
                return
            with open(path, "rb") as fh:
                body = fh.read()
            compressible = any(t in ct for t in ("javascript", "text/", "json", "svg"))
            self._send_bytes(
                200,
                ct,
                body,
                cache=cache,
                extra_headers=[("ETag", etag)],
                compressible=compressible,
            )
        except OSError:
            try:
                self.send_404()
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                self.close_connection = True
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            self.close_connection = True

    def serve_html_with_mode(self, path):
        try:
            etag = static.index_etag(path)
            inm = self.headers.get("If-None-Match")
            if inm and inm.strip() in (etag, f"W/{etag}"):
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self.cors()
                self.end_headers()
                return
            body = static.render_index(path)
            self._send_bytes(
                200,
                "text/html; charset=utf-8",
                body,
                cache="no-cache",
                extra_headers=[("ETag", etag)],
                compressible=True,
            )
        except OSError:
            try:
                self.send_404()
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                self.close_connection = True
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            self.close_connection = True

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.cors()
        self.end_headers()

    def do_HEAD(self):
        # 兼容监控、反向代理与探针的 HEAD 请求
        p = urllib.parse.urlparse(self.path).path
        if p in ("/", "/index.html", "/api/healthz", "/favicon.ico"):
            self.send_response(200)
            ct = "image/svg+xml" if p == "/favicon.ico" else "application/json; charset=utf-8" if p.startswith("/api/") else "text/html; charset=utf-8"
            self.send_header("Content-Type", ct)
            self.send_header("Cache-Control", "no-cache")
            self.cors()
            self.end_headers()
        else:
            self.send_404()

    def do_GET(self):
        ctx = Ctx(self)
        view = ROUTES.get(ctx.ep)
        if view is None:
            for prefix, prefix_view in PREFIX_ROUTES:
                if ctx.ep.startswith(prefix):
                    view = prefix_view
                    break
        if view is None:
            self.send_404()
            return
        view(ctx)


# 声明式路由表：路径 -> 处理函数（函数收一个 Ctx，自己决定响应体）
ROUTES = {
    "/": static.serve_index,
    "/index.html": static.serve_index,
    "/favicon.ico": static.serve_favicon,
    "/api/status": pages.api_status,
    "/api/trades/summary": pages.api_trades_summary,
    "/api/trades/daily": pages.api_trades_daily,
    "/api/trades/equity": pages.api_trades_equity,
    "/api/trades/pairs": pages.api_trades_pairs,
    "/api/trades/history": pages.api_trades_history,
    "/api/trades/open": pages.api_trades_open,
    "/api/alerts": pages.api_alerts,
    "/api/agent": pages.api_agent,
    "/api/intel": pages.api_intel,
    "/api/decisions": pages.api_decisions,
    "/api/bundle": pages.api_bundle,
    "/api/signal": pages.api_signal,
    "/api/signal/history": pages.api_signal_history,
    "/api/export/trades.csv": pages.api_export_trades_csv,
    "/api/export/daily.csv": pages.api_export_daily_csv,
    "/api/healthz": pages.api_healthz,
    "/api/ft": pages.api_ft,
}

# 前缀路由：静态资源目录（含子目录，故不能塞进上面的精确匹配表）
PREFIX_ROUTES = (
    ("/vendor/", static.serve_vendor),
    ("/assets/", static.serve_asset),
)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=config.DEFAULT_PORT)
    # 默认只绑回环：手工起服务时不能把无认证看板暴露到所有网卡（生产 unit 已显式传 127.0.0.1）。
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print(f"[WARN] 监听 {args.host}：看板本身没有认证，公网暴露必须只经 auth_gate/隧道。", flush=True)
    print(f"==================================================", flush=True)
    print(f" ASTROLABE (星盘) 量化监控看板服务端启动成功", flush=True)
    print(f" 策略冻结: v4.6 (EmaBreakout) | 标的: OKX 25对现货 (100U)", flush=True)
    print(f" URL: http://{args.host}:{args.port}/", flush=True)
    print(f" Local Access: http://127.0.0.1:{args.port}/", flush=True)
    print(f"==================================================", flush=True)
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    threading.Thread(target=signals._warmup_caches, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
