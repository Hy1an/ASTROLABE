@echo off
chcp 65001 >nul
echo =======================================================
echo  ASTROLABE (星盘) - OKX AI 自主投资系统 WebUI
echo  测方位不掌舵 ｜ 策略冻结: v4.4 (EmaBreakout)
echo =======================================================
echo.
echo 启动说明:
echo   - 演示模式: 无需配置，直接访问本地高保真量化看板
echo   - 实盘模式: 请先建立 SSH 端口转发
echo     ssh -L 8899:127.0.0.1:8899 user@your-server -N
echo.
cd /d "%~dp0"

REM 智能查找 Python 环境
where python >nul 2>nul
if %errorlevel% equ 0 (
    python server.py --port 8765
    goto done
)

where py >nul 2>nul
if %errorlevel% equ 0 (
    py -3 server.py --port 8765
    goto done
)

REM 查找 uv 管理的各类 cpython 环境
for /d %%D in ("%APPDATA%\uv\python\cpython-*") do (
    if exist "%%D\python.exe" (
        "%%D\python.exe" server.py --port 8765
        goto done
    )
)

echo [错误] 未找到 Python 运行环境，请安装 Python 3.10+ 或将其加入 PATH 环境变量。
pause

:done
