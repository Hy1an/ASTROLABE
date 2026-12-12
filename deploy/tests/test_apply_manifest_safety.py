#!/usr/bin/env python3
"""apply_manifest.py 安全锁回归测试（审查 REV-1 / REV-2 的永久守卫）。

只测纯函数与前缀校验逻辑，不真正写系统路径：全部用例在临时沙箱里跑。
Windows 无符号链接权限时 junction 用例自动跳过（记为 SKIP，不算失败）。
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
TOOL = os.path.join(REPO, "deploy", "tools", "apply_manifest.py")


def _load():
    spec = importlib.util.spec_from_file_location("apply_manifest", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


am = _load()


class TestPrefixValidation(unittest.TestCase):
    """--allow-prefix 不得被扩展成 `/`（否则 dest.startswith("/") 恒真，白名单自废）。"""

    def test_rejects_root_and_noncanonical(self):
        for bad in ("/", "/..", "/a/../", "//etc/", "/a//b", "/a\\b", "srv", "", "//"):
            ok, _why = am._validate_prefix(bad)
            self.assertFalse(ok, "应拒绝：%r" % (bad,))

    def test_accepts_canonical_dir(self):
        # 尾斜杠与 ALLOWED_PREFIXES 风格一致，应接受
        for good in ("/opt/app", "/srv/extra", "/data/new/dir", "/srv/", "/opt/app/"):
            ok, why = am._validate_prefix(good)
            self.assertTrue(ok, "应接受 %r，但被拒：%s" % (good, why))


class TestResolveTarget(unittest.TestCase):
    def test_no_root_returns_dest(self):
        self.assertEqual(am.resolve_target("/srv/ft-dryrun/a"), "/srv/ft-dryrun/a")

    def test_root_maps_inside(self):
        with tempfile.TemporaryDirectory() as root:
            got = am.resolve_target("/srv/ft-dryrun/a", root)
            self.assertTrue(am._inside(root, got))

    def test_root_escape_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(ValueError):
                am.resolve_target("/../../etc/shadow", root)


class TestReparseGuard(unittest.TestCase):
    """REV-2：junction/symlink 可使词法路径在沙箱内、真实落点在外。"""

    def _make_junction(self, link, target):
        if os.name != "nt":
            return False
        r = subprocess.run(["cmd", "/c", "mklink", "/J", link, target],
                           capture_output=True)
        return r.returncode == 0 and os.path.exists(link)

    @unittest.skipUnless(os.name == "nt", "junction 仅 Windows")
    def test_junction_component_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            jail = os.path.join(tmp, "jail")
            outside = os.path.join(tmp, "outside")
            os.makedirs(jail)
            os.makedirs(outside)
            link = os.path.join(jail, "srv")
            if not self._make_junction(link, outside):
                self.skipTest("无法创建 junction（权限不足）")
            self.assertTrue(os.path.isjunction(link))
            self.assertFalse(os.path.islink(link))  # 正是 os.path.islink 漏掉的那种
            with self.assertRaises(ValueError):
                am._assert_no_reparse(jail, os.path.join(link, "ft-dryrun", "x.txt"))

    def test_plain_path_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "srv", "ft-dryrun"))
            am._assert_no_reparse(tmp, os.path.join(tmp, "srv", "ft-dryrun", "x.txt"))

    @unittest.skipUnless(os.name == "posix", "symlink 用例在 POSIX 上验证")
    def test_symlink_component_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            jail = os.path.join(tmp, "jail")
            outside = os.path.join(tmp, "outside")
            os.makedirs(jail)
            os.makedirs(outside)
            os.symlink(outside, os.path.join(jail, "srv"))
            with self.assertRaises(ValueError):
                am._assert_no_reparse(jail, os.path.join(jail, "srv", "x.txt"))


class TestValidateEntry(unittest.TestCase):
    def test_rejects_bad_dest_shape(self):
        base = {"src": "README.md", "node": "primary", "mode": "0644", "owner": "root:root"}
        for dest in ("/srv/ft-dryrun/../../etc/shadow", "/etc/shadow",
                     "/srv/ft-dryrun\\win", "/srv/ft-dryrun/", "/"):
            ent = dict(base, dest=dest)
            with self.assertRaises(ValueError, msg=dest):
                am.validate_entry(ent, REPO)

    def test_rejects_bad_mode(self):
        ent = {"src": "README.md", "node": "primary", "dest": "/srv/ft-dryrun/ok",
               "mode": "9999", "owner": "root:root"}
        with self.assertRaises(ValueError):
            am.validate_entry(ent, REPO)


class TestCliExitCodes(unittest.TestCase):
    """CLI 层 fail-closed：这些必须 exit 2，不能被当成成功。"""

    def _run(self, entries, extra):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            os.makedirs(root)
            mf = os.path.join(tmp, "m.json")
            with open(mf, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "nodes": {"primary": {"transport": "ssh", "host": "primary"}},
                           "entries": entries}, fh)
            return subprocess.run(
                [sys.executable, TOOL, "--manifest", mf, "--node", "primary",
                 "--apply", "--root", root, "--skip-chown"] + extra,
                capture_output=True, text=True), root

    def test_allow_prefix_root_is_rejected(self):
        ent = {"src": "README.md", "node": "primary", "dest": "/etc/shadow",
               "mode": "0644", "owner": "root:root"}
        r, root = self._run([ent], ["--allow-prefix", "/"])
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(os.path.join(root, "etc", "shadow")))

    def test_dry_run_writes_nothing(self):
        ent = {"src": "README.md", "node": "primary", "dest": "/srv/ft-dryrun/x.txt",
               "mode": "0644", "owner": "root:root"}
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            os.makedirs(root)
            mf = os.path.join(tmp, "m.json")
            with open(mf, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "nodes": {"primary": {"transport": "ssh", "host": "primary"}},
                           "entries": [ent]}, fh)
            r = subprocess.run([sys.executable, TOOL, "--manifest", mf, "--node", "primary",
                                "--root", root], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0)
            self.assertIn("written=0", r.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
