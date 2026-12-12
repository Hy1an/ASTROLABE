#!/usr/bin/env python3
"""apply_manifest.py —— 按 deploy/manifest.json 把仓库文件铺到目标路径（默认 dry-run）。

  python deploy/tools/apply_manifest.py --node primary            # 只打印计划，不写盘
  python deploy/tools/apply_manifest.py --node primary --apply --root /tmp/stage --skip-chown

安全锁（fail-closed）：默认 dry-run；dest 必须命中 ALLOWED_PREFIXES（`--allow-prefix` 可扩展）；
`--apply` 无 `--root` 时禁 `--node all`；Windows 上无 `--root` 禁 `--apply`；全量预检不通过
则一个文件都不写（退出码 2）；拒绝覆盖符号链接；临时文件 + os.replace 原子落盘；目标已存在
且 SHA256 与源一致则计 unchanged 不重写（幂等）。
"""
import argparse
import hashlib
import json
import os
import posixpath
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_MANIFEST = os.path.join(ROOT, "deploy", "manifest.json")
# 合法部署目标前缀，覆盖 manifest 全部 210 条；将来新增顶层目录时必须同步此表。
# 末尾 4 个 /root/*.sh 没有目录前缀可依，只能逐条精确白名单。
ALLOWED_PREFIXES = (
    "/srv/ft-dryrun/", "/srv/ft-agent/", "/srv/okx-market/", "/srv/research/", "/srv/webui/",
    "/data/audit/", "/data/farm/", "/data/intel/", "/etc/systemd/system/", "/etc/logrotate.d/",
    "/home/audit-replica/", "/root/.hermes/", "/root/worker-run/",
    "/root/primary-watch.sh", "/root/primary-watch-backup.sh", "/root/ft-notify.sh", "/root/ft-notify-file.sh",
)
VALID_MODES = {"0600", "0640", "0644", "0660", "0664", "0700", "0750", "0755", "0770", "0775"}


def load_manifest(path):
    """加载清单 JSON 并断言 entries 是 list。"""
    with open(path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
    if not isinstance(manifest.get("entries"), list):
        raise ValueError("manifest 缺少 entries 列表：%s" % path)
    return manifest


def sha256_file(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def _inside(base, path):
    return os.path.commonpath([os.path.abspath(base), os.path.abspath(path)]) == os.path.abspath(base)


def validate_entry(entry, repo_root, allowed_prefixes=ALLOWED_PREFIXES):
    """校验单条清单项，返回 (src_abs, dest)。违规抛 ValueError（fail-closed，预检不通过则一文件不写）。"""
    if not isinstance(entry, dict):
        raise ValueError("清单项不是对象：%r" % (entry,))
    src, dest, mode = entry.get("src"), entry.get("dest"), entry.get("mode", "0644")
    for name, val in (("src", src), ("dest", dest)):
        if not isinstance(val, str) or not val or "\\" in val or "\x00" in val:
            raise ValueError("%s 为空/非字符串/含反斜杠或 NUL：%r" % (name, val))
    if posixpath.isabs(src) or any(p in ("", ".", "..") for p in src.split("/")):
        raise ValueError("src 须为无 .. / . 的相对路径：%r" % src)
    src_abs = os.path.normpath(os.path.join(repo_root, src.replace("/", os.sep)))
    if not _inside(repo_root, src_abs):
        raise ValueError("src 越出仓库根：%r" % src)
    if not os.path.isfile(src_abs):
        raise ValueError("src 不存在：%r" % src)
    if not dest.startswith("/") or posixpath.normpath(dest) != dest or dest == "/":
        raise ValueError("dest 须为规范化的 POSIX 绝对路径：%r" % dest)
    if allowed_prefixes and not any(dest == p or dest.startswith(p) for p in allowed_prefixes):
        raise ValueError("dest 未命中前缀白名单：%r" % dest)
    if mode not in VALID_MODES:
        raise ValueError("mode 非法（期望 %s）：%r" % (sorted(VALID_MODES), mode))
    return src_abs, dest


def _validate_prefix(p):
    """校验 --allow-prefix 扩展项：必须是规范化的绝对目录前缀。

    拒绝 `/` 本身：`dest.startswith("/")` 对任意绝对路径恒真，等于关闭白名单。
    拒绝含 `..`/`.`/反斜杠/NUL 或非规范化（`/a//b`、`/a/`）的写法，
    使扩展只能「新增一个受限目录」，不能「覆盖全根」。
    """
    if not isinstance(p, str) or not p.startswith("/"):
        return False, "必须以 / 开头：%r" % (p,)
    if "\\" in p or "\x00" in p:
        return False, "含反斜杠或 NUL：%r" % (p,)
    if p.startswith("//"):
        # POSIX 保留双斜杠语义（normpath("//etc/") == "//etc"），且部分系统会当成实现定义路径，
        # 一律拒绝以免绕过单斜杠前缀比较。
        return False, "不得以 // 开头：%r" % (p,)
    if posixpath.normpath(p) != p.rstrip("/") or posixpath.normpath(p) == "/":
        return False, "必须是规范化的非根目录前缀：%r" % (p,)
    if any(seg in (".", "..") for seg in p.split("/")):
        return False, "含 . 或 .. 段：%r" % (p,)
    return True, ""


def resolve_target(dest, root_override=None):
    """未指定 --root 时返回 dest 原值；指定时映射到 <root>/<dest 去前缀> 并二次防越界。

    词法越界检查只是第一道；真正的落点校验在 atomic_install 里逐组件做（见 _assert_no_reparse）。
    """
    if not root_override:
        return dest
    root_abs = os.path.abspath(root_override)
    target = os.path.normpath(os.path.join(root_abs, dest.lstrip("/").replace("/", os.sep)))
    if not _inside(root_abs, target):
        raise ValueError("目标越出 --root 沙箱：%r -> %r" % (dest, target))
    return target


def _is_reparse(st):
    """判断 stat 结果是否为符号链接 / junction / 其他重解析点。

    Windows junction 的 os.path.islink() 为 False，但真实的 reparse point 可从
    st_file_attributes 的 FILE_ATTRIBUTE_REPARSE_POINT(0x400) 位识别。
    """
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & 0x400)


def _assert_no_reparse(root_abs, target_abs):
    """沿 root -> target 逐组件检查，拒绝任何符号链接/junction/重解析点。

    词法前缀检查（os.path.commonpath）挡不住 path 重解析：jail/srv 若是指向外部的
    junction，jail/srv/x 的词法路径仍在 jail 内，但真实落点已经跑出沙箱。
    因此必须在写盘前把路径上每个已存在的组件 stat 一遍并拒绝重解析点。
    """
    root_real = os.path.realpath(root_abs)
    rel = os.path.relpath(os.path.abspath(target_abs), os.path.abspath(root_abs))
    if rel.startswith(".."):
        raise ValueError("目标越出 --root 沙箱：%r" % (target_abs,))
    cur = os.path.abspath(root_abs)
    for part in rel.split(os.sep):
        if part in ("", "."):
            continue
        cur = os.path.join(cur, part)
        try:
            st = os.lstat(cur)
        except OSError:
            break  # 尚不存在：后续 os.makedirs 会在父目录无重解析点的前提下创建
        if _is_reparse(st) or os.path.islink(cur):
            raise ValueError("拒绝穿过符号链接/junction：%s" % cur)
    # 兜底：真实路径必须仍在真实 root 内（防御未知的重解析机制）
    real_parent = os.path.realpath(os.path.dirname(os.path.abspath(target_abs)))
    if not _inside(root_real, real_parent):
        raise ValueError("目标真实落点越出 --root 沙箱：%r" % (target_abs,))


def atomic_install(src_abs, dst_abs, mode_str, owner=None, skip_chown=False, root_abs=None):
    """原子安装单个文件，返回 (status, chown_skipped)。status ∈ {unchanged, written}。

    审查 REV-1（第二轮）：守卫必须在 `os.makedirs` **之前**。否则目标父目录若穿过
    junction/symlink，makedirs 会先在沙箱**外**把目录建出来（写盘被拦，但已产生副作用）。
    做法：先校验目标路径上**已存在**的组件，再建目录，建完再校验一次（堵 TOCTOU 窗口）。
    """
    if os.path.islink(dst_abs):
        raise ValueError("拒绝覆盖符号链接：%s" % dst_abs)
    if os.path.isfile(dst_abs) and sha256_file(src_abs) == sha256_file(dst_abs):
        return "unchanged", False
    dst_dir = os.path.dirname(dst_abs)
    if root_abs is not None:      # ① 建目录**之前**：已存在的组件不得含重解析点
        _assert_no_reparse(root_abs, dst_abs)
    os.makedirs(dst_dir, exist_ok=True)
    if root_abs is not None:      # ② 建目录**之后**：再核一次，堵 makedirs 期间的 TOCTOU
        _assert_no_reparse(root_abs, dst_abs)
    fd, tmp = tempfile.mkstemp(prefix=".apply-", suffix=".tmp", dir=dst_dir)
    try:
        with os.fdopen(fd, "wb") as out, open(src_abs, "rb") as src:
            shutil.copyfileobj(src, out)
        if os.name == "posix":
            os.chmod(tmp, int(mode_str, 8))
        os.replace(tmp, dst_abs)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    # 属主只在 posix + root + 未显式跳过时尽力设置；失败一律降级 chown_skipped，不影响落盘
    if owner and not skip_chown and os.name == "posix" and getattr(os, "geteuid", lambda: -1)() == 0:
        try:
            user, _, group = str(owner).partition(":")
            shutil.chown(dst_abs, user=user or None, group=group or None)
            return "written", False
        except (OSError, LookupError, KeyError):
            pass
    return "written", True


def run_apply(manifest_path=DEFAULT_MANIFEST, nodes=("all",), apply=False, root_override=None,
              skip_chown=False, allowed_prefixes=ALLOWED_PREFIXES, repo_root=ROOT):
    """编排过滤 → 全量预检 → dry-run 计划或原子安装，返回统计字典。"""
    stats = {"total": 0, "planned": 0, "written": 0, "unchanged": 0, "chown_skipped": 0,
             "errors": [], "preflight_failed": False, "apply": bool(apply)}
    wanted = set(nodes)
    selected = [e for e in load_manifest(manifest_path)["entries"]
                if "all" in wanted or e.get("node") in wanted]
    stats["total"] = len(selected)
    plan = []
    for entry in selected:
        try:
            plan.append((validate_entry(entry, repo_root, allowed_prefixes)[0],
                         resolve_target(entry["dest"], root_override), entry))
        except ValueError as exc:
            stats["errors"].append("%s -> %s: %s" % (entry.get("src"), entry.get("dest"), exc))
    if stats["errors"]:          # 全量预检不通过 → 一个文件都不写
        stats["preflight_failed"] = True
        return stats
    stats["planned"] = len(plan)
    if not apply:
        return stats
    # 沙箱真实根（已 abspath），逐文件落盘前再用它做重解析点校验
    root_abs = os.path.abspath(root_override) if root_override else None
    for src_abs, dst_abs, entry in plan:
        try:
            status, skipped = atomic_install(src_abs, dst_abs, entry.get("mode", "0644"),
                                             entry.get("owner"), skip_chown, root_abs)
            stats[status] += 1
            stats["chown_skipped"] += 1 if skipped else 0
        except (OSError, ValueError) as exc:
            stats["errors"].append("%s: %s" % (dst_abs, exc))
    return stats


def main(argv=None):
    ap = argparse.ArgumentParser(description="按 deploy/manifest.json 铺文件（默认 dry-run）")
    ap.add_argument("--manifest", default=DEFAULT_MANIFEST)
    ap.add_argument("--node", default="all", choices=("primary", "backup", "worker", "all"))
    ap.add_argument("--apply", action="store_true", help="真正写盘（默认只打印计划）")
    ap.add_argument("--root", default=None, help="沙箱根目录；/dest 映射到 <root>/dest")
    ap.add_argument("--skip-chown", action="store_true", help="跳过属主设置")
    ap.add_argument("--allow-prefix", action="append", default=[], metavar="PREFIX",
                    help="追加允许的目标前缀（可重复，须为规范化的绝对目录，如 /opt/app/）")
    ap.add_argument("--json", action="store_true", help="输出 JSON 统计")
    args = ap.parse_args(argv)
    for p in args.allow_prefix:
        ok, why = _validate_prefix(p)
        if not ok:
            print("--allow-prefix 非法：%s" % why, file=sys.stderr)
            return 2
    if args.apply and not args.root:  # 安全硬锁
        if args.node == "all":
            print("拒绝：--apply 无 --root 时禁止 --node all（三台主机的文件不能混铺到同一台）",
                  file=sys.stderr)
            return 2
        if os.name != "posix":
            print("拒绝：Windows 上 --apply 必须配 --root（否则 /srv/... 会落到盘符根目录）",
                  file=sys.stderr)
            return 2
    try:
        stats = run_apply(args.manifest, (args.node,), args.apply, args.root,
                          args.skip_chown, ALLOWED_PREFIXES + tuple(args.allow_prefix))
    except (OSError, ValueError) as exc:
        print("清单加载失败：%s" % exc, file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
    else:
        print("[%s] node=%s target=%s total=%d planned=%d written=%d unchanged=%d chown_skipped=%d"
              % ("apply" if args.apply else "dry-run", args.node, args.root or "<system root>",
                 stats["total"], stats["planned"], stats["written"],
                 stats["unchanged"], stats["chown_skipped"]))
    for err in stats["errors"]:
        print("  ERROR %s" % err, file=sys.stderr)
    if stats["preflight_failed"]:
        print("预检未通过：一个文件都未写（退出码 2）", file=sys.stderr)
        return 2
    # 沙箱逃逸/符号链接拒绝属预检类错误（fail-closed），与写盘 I/O 失败区分开
    if any("越出" in e or "穿过符号链接" in e or "拒绝覆盖符号链接" in e
           for e in stats["errors"]):
        return 2
    return 1 if stats["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
