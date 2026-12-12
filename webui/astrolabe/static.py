"""静态资源与页面外壳：/assets 与 /vendor 的路径校验、MIME 判定、index.html 模式注入。"""
import hashlib
import json
import os

from . import config, paths

VENDOR_DIR = "vendor"
ASSETS_DIR = "assets"
INDEX_FILE = "index.html"

# 一年强缓存：静态资源内容不会变，浏览器不再重复下载 4.6MB 字体
CACHE_IMMUTABLE = "public, max-age=31536000, immutable"
CACHE_REVALIDATE = "no-cache"

VENDOR_MIME = {
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".woff2": "font/woff2",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".json": "application/json",
}
ASSET_MIME = {
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
}

# Google 风格 ASTROLABE 矢量雷达 Favicon
FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    '<rect width="32" height="32" rx="8" fill="#1e1f20"/>'
    '<circle cx="16" cy="16" r="10" fill="none" stroke="#8ab4f8" stroke-width="2.5"/>'
    '<circle cx="16" cy="16" r="3.5" fill="#81c995"/>'
    '<path d="M16 2 L16 8 M16 24 L16 30 M2 16 L8 16 M24 16 L30 16" stroke="#fdd663" stroke-width="2" stroke-linecap="round"/>'
    '</svg>'
)


def index_etag(path):
    """index.html 的 ETag：采用纳秒级 mtime，文件变了或默认模式变了立即失效。"""
    st = os.stat(path)
    raw_tag = f"{st.st_mtime_ns}-{st.st_size}-{config.DEFAULT_MODE}".encode("utf-8")
    return '"%s"' % hashlib.sha1(raw_tag).hexdigest()[:16]


def render_index(path):
    """读首页 HTML 并把默认模式注入到 </head> 前（无 </head> 时前置）。"""
    with open(path, "r", encoding="utf-8") as fh:
        html = fh.read()
    inject = f"<script>window.__ASTROLABE_DEFAULT_MODE__={json.dumps(config.DEFAULT_MODE)};</script>"
    if "</head>" in html:
        html = html.replace("</head>", inject + "\n</head>", 1)
    else:
        html = inject + html
    return html.encode("utf-8")


def serve_index(ctx):
    """GET / 与 /index.html：首页外壳（与静态资源同一版本节奏，no-cache + ETag）。"""
    ctx.html_page(os.path.join(paths.WEB_DIR, INDEX_FILE))


def serve_favicon(ctx):
    """GET /favicon.ico：内联矢量图标，省一次外部请求。"""
    ctx.svg(FAVICON_SVG.encode("utf-8"))


def _safe_static_path(subdir, req_rel):
    base = os.path.realpath(os.path.join(paths.WEB_DIR, subdir))
    norm_rel = os.path.normpath(req_rel)
    if not norm_rel or norm_rel in (".", "..") or norm_rel.startswith("..") or os.path.isabs(norm_rel):
        return None
    candidate = os.path.join(base, norm_rel)
    if os.path.islink(candidate):
        return None
    real_full = os.path.realpath(candidate)
    try:
        inside = os.path.commonpath([base, real_full]) == base and real_full != base
    except ValueError:
        inside = False
    return real_full if inside else None


def serve_vendor(ctx):
    """GET /vendor/*：本地静态资源（图表引擎 / 字体），越界/符号链接逃逸一律 403，缺文件 404。"""
    full = _safe_static_path(VENDOR_DIR, ctx.ep[len("/vendor/"):])
    if full is None:
        ctx.forbidden()
        return
    ct = VENDOR_MIME.get(os.path.splitext(full)[1].lower())
    if ct and os.path.isfile(full):
        ctx.file(full, ct, CACHE_IMMUTABLE)
    else:
        ctx.empty_404()


def serve_asset(ctx):
    """GET /assets/*：前端外部化脚本与样式（app.css + 6 个全局脚本）。"""
    full = _safe_static_path(ASSETS_DIR, ctx.ep[len("/assets/"):])
    if full is None:
        ctx.forbidden()
        return
    ct = ASSET_MIME.get(os.path.splitext(full)[1].lower())
    if ct and os.path.isfile(full):
        ctx.file(full, ct, CACHE_REVALIDATE)
    else:
        ctx.empty_404()
