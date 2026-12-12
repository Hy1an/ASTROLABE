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

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 两种加载方式都要支持：
#   ① 脚本模式 python3 webui/server.py  —— 把 webui/ 加进 sys.path 后 import astrolabe
#   ② 包/宿主模式（sys.path.insert(0, webui); import server）—— 用相对导入，避免同一份代码被
#      加载成两个模块对象（缓存与 token 状态会分裂）。
if __package__ in (None, ""):
    _HERE = os.path.dirname(os.path.abspath(__file__))
    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)
    from astrolabe import auth, config, feeds, loaders, metrics, mock, pages, paths, request, signals, static
else:
    from .astrolabe import auth, config, feeds, loaders, metrics, mock, pages, paths, request, signals, static

# 对外仍可用的符号（测试 / 运维脚本按老方式 getattr(server, NAME)）：
# 路径常量走 paths 的覆盖感知解析，函数直接来自各子模块。
_EXPORTS = (auth, paths, config, loaders, mock, signals, metrics, feeds, pages, static)

_CONCURRENCY_SEM = threading.BoundedSemaphore(64)
_GZIP_LOCK = threading.Lock()
_GZIP_CACHE = {}
_GZIP_CACHE_MAX = 32
_GZIP_CACHE_MAX_RAW = 512 * 1024


def __getattr__(name):
    """PEP 562：把拆出去的符号继续从 server 模块暴露（含 16 个产物路径与 build_status_payload）。"""
    for mod in _EXPORTS:
        try:
            return getattr(mod, name)
        except AttributeError:
            continue
    raise AttributeError("module %r has no attribute %r" % (__name__, name))


def _gzip_cached(raw_bytes):
    if len(raw_bytes) > _GZIP_CACHE_MAX_RAW:
        return gzip.compress(raw_bytes, compresslevel=5)
    key = hashlib.sha1(raw_bytes).hexdigest()
    with _GZIP_LOCK:
        hit = _GZIP_CACHE.get(key)
        if hit is not None:
            return hit
    comp = gzip.compress(raw_bytes, compresslevel=5)
    with _GZIP_LOCK:
        if len(_GZIP_CACHE) >= _GZIP_CACHE_MAX:
            _GZIP_CACHE.pop(next(iter(_GZIP_CACHE)), None)
        _GZIP_CACHE[key] = comp
    return comp


class Ctx:
    """单次请求的上下文：按需惰性求值 live_cnt/is_mock，避免探针无谓触库。"""

    __slots__ = ("h", "ep", "qs", "days", "_live_cnt", "_is_mock")

    def __init__(self, handler):
        parsed = urllib.parse.urlparse(handler.path)
        self.h = handler
        self.ep = parsed.path
        self.qs = urllib.parse.parse_qs(parsed.query)
        self.days = request.parse_days(self.qs)
        self._live_cnt = None
        self._is_mock = None

    @property
    def live_cnt(self):
        if self._live_cnt is None:
            self._live_cnt = (
                loaders.live_trades_count()
                if self.ep.startswith("/api/") and self.ep != "/api/healthz"
                else 0
            )
        return self._live_cnt

    @property
    def is_mock(self):
        if self._is_mock is None:
            mock_arg = self.qs.get("mock", [None])[0]
            if mock_arg is None and config.DEFAULT_MODE != "auto":
                self._is_mock = config.DEFAULT_MODE == "mock"
            elif mock_arg is not None:
                self._is_mock = mock_arg.lower() in ("1", "true", "yes")
            else:
                self._is_mock = request.resolve_mock(self.qs, self.live_cnt)
        return self._is_mock

    def json(self, data, status=200):
        self.h.j(data, status)

    def csv(self, filename, content):
        self.h.send_csv(filename, content)

    def file(self, path, ct, cache="no-cache"):
        self.h.f(path, ct, cache)

    def html_page(self, path):
        self.h.serve_html_with_mode(path)

    def svg(self, body):
        self.h._send_bytes(200, "image/svg+xml", body, cache="no-cache", compressible=True)

    def empty_404(self):
        self.h.send_404()

    def forbidden(self):
        self.h.j({"error": "forbidden"}, 403)


class Handler(BaseHTTPRequestHandler):
    # HTTP/1.1 长连接：一次 TCP 复用多个请求（11 个接口只建 1 条连接）；设置超时防 Slowloris
    protocol_version = "HTTP/1.1"
    timeout = 15

    def log_message(self, fmt, *args):
        pass  # 静默控制台高频请求

    def cors(self):
        if config.CORS_ORIGIN:
            self.send_header("Access-Control-Allow-Origin", config.CORS_ORIGIN)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _accepts_gzip(self):
        raw = (self.headers.get("Accept-Encoding") or "").lower()
        if "gzip" not in raw:
            return False
        for part in raw.split(","):
            tok, *params = [x.strip() for x in part.split(";")]
            if tok in ("gzip", "x-gzip"):
                for p in params:
                    if p.startswith("q="):
                        try:
                            return float(p[2:]) > 0.0
                        except ValueError:
                            return True
                return True
        return False

    def _send_bytes(self, status, ct, raw_bytes, cache="no-cache", extra_headers=None, compressible=True):
        """统一响应发送：按需启用缓存 gzip 压缩，HEAD 请求只发响应头不写体，吞掉断连异常。"""
        try:
            body = raw_bytes
            used_gzip = False
            if compressible and len(raw_bytes) > 1024 and self._accepts_gzip():
                body = _gzip_cached(raw_bytes)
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
                    if hk.lower() == "etag" and used_gzip and hv.startswith('"') and hv.endswith('"'):
                        self.send_header(hk, hv[:-1] + '-gz"')
                    else:
                        self.send_header(hk, hv)
            self.cors()
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError, OSError):
            self.close_connection = True

    # 安全响应头：看板只读、零外部依赖，浏览器侧挡住点击劫持 / 内容嗅探 / 越权连接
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
        try:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError, OSError):
            self.close_connection = True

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
            compressible = any(t in ct for t in ("javascript", "text/", "json", "svg"))
            base_etag = '"%x-%x"' % (st.st_mtime_ns, st.st_size)
            gz_etag = '"%x-%x-gz"' % (st.st_mtime_ns, st.st_size)
            inm = self.headers.get("If-None-Match")
            if inm and inm.strip() in (base_etag, f"W/{base_etag}", gz_etag, f"W/{gz_etag}"):
                self.send_response(304)
                self.send_header("ETag", gz_etag if self._accepts_gzip() and compressible and st.st_size > 1024 else base_etag)
                self.send_header("Cache-Control", cache)
                if compressible:
                    self.send_header("Vary", "Accept-Encoding")
                self.cors()
                self.end_headers()
                return
            with open(path, "rb") as fh:
                body = fh.read()
            self._send_bytes(
                200,
                ct,
                body,
                cache=cache,
                extra_headers=[("ETag", base_etag)],
                compressible=compressible,
            )
        except OSError:
            self.send_404()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError):
            self.close_connection = True

    def serve_html_with_mode(self, path):
        try:
            etag = static.index_etag(path)
            gz_etag = etag[:-1] + '-gz"'
            inm = self.headers.get("If-None-Match")
            if inm and inm.strip() in (etag, f"W/{etag}", gz_etag, f"W/{gz_etag}"):
                self.send_response(304)
                self.send_header("ETag", gz_etag if self._accepts_gzip() else etag)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Vary", "Accept-Encoding")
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
            self.send_404()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError):
            self.close_connection = True

    def do_OPTIONS(self):
        try:
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.cors()
            self.end_headers()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError, OSError):
            self.close_connection = True

    def _send_auth_error(self, status, body, extra_headers=None):
        self.close_connection = True
        try:
            self.send_response(status)
            for hk, hv in (extra_headers or ()):
                self.send_header(hk, hv)
            self.send_header("Connection", "close")
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError, OSError):
            pass

    def _check_auth(self, ep):
        if ep == "/api/healthz" or not auth.enabled():
            return True
        ckey = auth.client_key(self.client_address[0], self.headers)
        blocked, retry = auth.LIMITER.is_blocked(ckey)
        if blocked:
            self._send_auth_error(429, b"429 Too Many Requests\n", [("Retry-After", str(retry))])
            return False
        if not auth.authorized(self.headers.get("Authorization")):
            blocked, retry = auth.LIMITER.record_failure(ckey)
            if blocked:
                self._send_auth_error(429, b"429 Too Many Requests\n", [("Retry-After", str(retry))])
            else:
                self._send_auth_error(
                    401,
                    b"401 Unauthorized\n",
                    [("WWW-Authenticate", 'Basic realm="%s", charset="UTF-8"' % auth.AUTH_REALM)],
                )
            return False
        auth.LIMITER.record_success(ckey)
        return True

    def _dispatch(self):
        if not _CONCURRENCY_SEM.acquire(blocking=False):
            self.close_connection = True
            self.j({"error": "service_busy"}, 503)
            return
        try:
            ctx = Ctx(self)
            if not self._check_auth(ctx.ep):
                return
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
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write("webui request error (%s): %s\n" % (self.path, exc))
            self.close_connection = True
            self.j({"error": "internal_server_error"}, 500)
        finally:
            _CONCURRENCY_SEM.release()

    def do_HEAD(self):
        self._dispatch()

    def do_GET(self):
        self._dispatch()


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


def _banner_freeze_summary():
    fz = loaders.read_json(paths.FREEZE_PATH)
    if isinstance(fz, dict) and fz.get("version"):
        ver = fz.get("version")
        strat = fz.get("active_strategy") or "unknown"
        pairs = fz.get("pairs")
        pairs_cnt = len(pairs) if isinstance(pairs, list) else 0
        wallet = fz.get("dry_run_wallet")
        wallet_s = "unknown" if wallet is None else str(wallet)
        return "%s (%s) | 标的: OKX %d对现货 (%sU)" % (ver, strat, pairs_cnt, wallet_s)
    return "unknown (freeze.json missing)"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=config.DEFAULT_PORT)
    # 默认只绑回环：手工起服务时不能把无认证看板暴露到所有网卡（生产 unit 已显式传 127.0.0.1）。
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    if args.host not in ("127.0.0.1", "localhost", "::1") and not auth.enabled():
        print(f"[WARN] 监听 {args.host} 且未启用 AUTH_USER/AUTH_PASS：公网暴露必须走 Cloudflare Access / Tailscale 或配置 Basic Auth。", flush=True)
    print("==================================================", flush=True)
    print(" ASTROLABE (星盘) 量化监控看板服务端启动成功", flush=True)
    print(" 策略冻结: %s" % _banner_freeze_summary(), flush=True)
    print(f" URL: http://{args.host}:{args.port}/", flush=True)
    print(f" Local Access: http://127.0.0.1:{args.port}/", flush=True)
    print("==================================================", flush=True)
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
