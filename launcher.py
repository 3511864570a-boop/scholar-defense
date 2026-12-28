"""ScholarDefense Pipeline 独立可执行程序（EXE）统一启动入口。

功能特性：
1. 在单进程内使用双线程同时拉起：
   - Presenton FastMCP SSE 服务（127.0.0.1:8001）
   - FastAPI 中央编排 + Web 工作台（127.0.0.1:8000）
2. 启动前检查 8000 / 8001 端口占用，轮询双端口 /health 就绪后自动打开默认浏览器。
3. 完整支持 PyInstaller frozen 模式，所有读写文件均定位在 exe 同级目录，
   出错自动停顿防闪退，按 Ctrl+C 或关闭窗口可一次性释放全部服务。
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time
import webbrowser
from datetime import datetime
from pathlib import Path

import httpx
import uvicorn

# 强制开启 UTF-8 控制台输出，防止 Windows 中文乱码
os.environ.setdefault("PYTHONUTF8", "1")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def get_runtime_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def is_port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.4)
        return sock.connect_ex((host, port)) == 0


def probe_health(url: str, timeout: float = 2.0) -> bool:
    try:
        resp = httpx.get(url, timeout=timeout, trust_env=False)
        return resp.status_code == 200
    except Exception:
        return False


def _run_uvicorn_in_thread(
    asgi_app,
    host: str,
    port: int,
    label: str,
    err_holder: list[str],
) -> None:
    """在子线程运行指定 ASGI 应用（禁用 uvicorn 信号处理器，避免子线程报错）。"""
    try:
        config = uvicorn.Config(
            app=asgi_app,
            host=host,
            port=port,
            log_level="warning",
            access_log=False,
        )
        server = uvicorn.Server(config)
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        server.run()
    except Exception as exc:
        err_holder.append(f"{label} 启动异常: {type(exc).__name__}: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description="ScholarDefense Pipeline 独立启动器")
    parser.add_argument("--no-browser", action="store_true", help="启动就绪后不自动打开浏览器")
    parser.add_argument("--self-test", action="store_true", help="启动并自检双端口后立即退出（用于自动化验证）")
    args = parser.parse_args()

    root = get_runtime_root()
    os.chdir(root)

    print("============================================================")
    print("  ScholarDefense Pipeline · 科研答辩全自动工作站 (EXE 独立版)")
    print("============================================================")
    print(f"运行目录: {root}")

    # 确保关键目录存在
    (root / "assets_cache").mkdir(parents=True, exist_ok=True)
    (root / "logs").mkdir(parents=True, exist_ok=True)

    host = "127.0.0.1"
    orch_port = 8000
    mcp_port = 8001

    if is_port_in_use(host, orch_port) or is_port_in_use(host, mcp_port):
        print(f"\n[提示] 检测到端口 {orch_port} 或 {mcp_port} 已被占用。")
        print("请先关闭旧的 ScholarDefense 窗口或运行「一键停止.bat」释放端口后重试。")
        if not args.self_test:
            input("\n按回车键退出...")
        return 1

    errors: list[str] = []
    # 主线程预先顺序加载模块与 ASGI 应用，彻底规避多线程并发 import 死锁
    print("[1/3] 正在加载 Presenton FastMCP SSE 服务 (http://127.0.0.1:8001/sse) ...")
    from mcp_wrappers.presenton_mcp import mcp
    from orchestrator.main import create_app

    mcp_asgi_app = mcp.http_app(transport="sse")
    orch_asgi_app = create_app()

    t_mcp = threading.Thread(
        target=_run_uvicorn_in_thread,
        args=(mcp_asgi_app, host, mcp_port, "FastMCP (:8001)", errors),
        daemon=True,
        name="presenton-mcp-thread",
    )
    t_mcp.start()

    print("[2/3] 正在启动 ScholarDefense 中央编排主服务 (http://127.0.0.1:8000) ...")
    t_orch = threading.Thread(
        target=_run_uvicorn_in_thread,
        args=(orch_asgi_app, host, orch_port, "Orchestrator (:8000)", errors),
        daemon=True,
        name="orchestrator-thread",
    )
    t_orch.start()

    print("[3/3] 正在等待双服务健康检查就绪 (最长 30 秒) ...")
    deadline = time.time() + 30.0
    mcp_ok = False
    orch_ok = False

    while time.time() < deadline:
        if errors:
            break
        if not mcp_ok:
            mcp_ok = probe_health(f"http://{host}:{mcp_port}/health", timeout=2.0)
        if not orch_ok:
            orch_ok = probe_health(f"http://{host}:{orch_port}/health", timeout=2.5)
        if mcp_ok and orch_ok:
            break
        time.sleep(0.4)

    if errors or not (mcp_ok and orch_ok):
        print("\n[启动失败] 服务未能正常就绪：")
        for err in errors:
            print(f"  - {err}")
        print(f"  健康探针状态: mcp_8001={mcp_ok}, orch_8000={orch_ok}")
        if not args.self_test:
            input("\n按回车键退出...")
        return 1

    launch_url = f"http://{host}:{orch_port}/?t={datetime.now().strftime('%Y%m%d%H%M%S')}"
    print("\n============================================================")
    print("  服务已全部就绪并正常运行！")
    print(f"  - Web 工作台 : http://{host}:{orch_port}")
    print(f"  - 健康检查   : http://{host}:{orch_port}/health")
    print(f"  - FastMCP SSE: http://{host}:{mcp_port}/sse")
    print("============================================================")

    if args.self_test:
        print("[自检通过] 双端口健康检查均为 HTTP 200，自检模式正常退出。")
        return 0

    if not args.no_browser:
        print(f"\n正在自动打开默认浏览器: {launch_url}")
        try:
            webbrowser.open(launch_url)
        except Exception as exc:
            print(f"[提示] 自动打开浏览器失败 ({exc})，请手动访问 http://{host}:{orch_port}")

    print("\n[运行中] 请保持本窗口开启；按 Ctrl+C 或直接关闭本窗口即可停止全部服务。")
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        print("\n收到退出信号，正在关闭 ScholarDefense 服务...")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
