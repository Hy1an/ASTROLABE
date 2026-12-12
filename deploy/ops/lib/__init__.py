"""ops/lib —— ops 层共享层（2026-11-24 P1）。

只放「同一事实的唯一来源」：路径与告警投递（common）、原子 JSON 与时间戳（jsonio）、
单实例锁（lock）、freqtrade REST（ftapi）。业务判断留在各 ops 脚本里，
本目录不引入任何三方依赖，且导入时应无副作用。

部署：随 manifest 推到 /srv/ft-dryrun/ops/lib/<name>.py（0644 root:root）。
脚本以「脚本所在目录」为 sys.path[0]，所以 `from lib.common import APP` 在
/usr/bin/python3 /srv/ft-dryrun/ops/xxx.py 与容器挂载 /freqtrade/ftops 下都成立。
"""
