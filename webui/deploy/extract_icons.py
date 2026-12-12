import re
import json
import pathlib

here = pathlib.Path(__file__).resolve().parent
src = (here.parent / "index.html").read_text(encoding="utf-8")
names = set()
# <span class="material-symbols-outlined" ...>name</span>
for m in re.finditer(r'material-symbols-outlined[^>]*>\s*([a-z0-9_]+)\s*<', src):
    names.add(m.group(1))
# JS 动态切换图标（Toast、隐私、全屏、自动刷新、复制、告警）
for m in re.finditer(r"showSnackbar\([^,]+,\s*'([a-z0-9_]+)'", src):
    names.add(m.group(1))
for m in re.finditer(r"(?:iconEl\.textContent|ic\.textContent|icon\.textContent)\s*=\s*([^\n;]+)", src):
    for w in re.findall(r"'([a-z0-9_]+)'", m.group(1)):
        names.add(w)
for m in re.finditer(r"const (?:icon|ic)\s*=\s*([^\n;]+)", src):
    for w in re.findall(r"'([a-z0-9_]+)'", m.group(1)):
        names.add(w)

sorted_names = sorted(names)
print("count:", len(sorted_names))
print(json.dumps(sorted_names))
(here / "icons.txt").write_text(",".join(sorted_names), encoding="utf-8")
