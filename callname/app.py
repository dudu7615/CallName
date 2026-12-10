"""pywebview 窗口启动与命令行参数。"""

import argparse
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal

import webview
from loguru import logger
from pydantic import ValidationError

from callname import __version__
from callname.api import MainApi, ManageApi
from callname.db import Database
from callname.draw import DrawSession
from callname.paths import APP_DIR, DB_PATH, ICON, LOG_PATH, WEB_DIR
from callname.schemas import AutoState, Theme

# 与 style.css 的 --bg 一致：窗口创建时就用它，避免启动白闪。
# 两套主题各一个，由数据库里的设置决定；改 --bg 时必须同步这里。
BOARD_BG_DARK = "#070d18"
BOARD_BG_LIGHT = "#f3efe6"


def _board_bg(db: Database) -> str:
    """窗口底色跟着已保存的主题走，否则亮色主题启动时会先闪一下深色。"""
    return BOARD_BG_LIGHT if db.get_theme() is Theme.LIGHT else BOARD_BG_DARK


def _page_url(db: Database, page: str) -> str:
    """拼上 #theme= 让页面在首帧前就套好主题（见 web/theme-boot.js）。

    pywebview 的 _resolve_url 走 urljoin，fragment 会原样保留到最终 URL；
    静态服务器只用 split('#')[0] 算根目录，不受影响。
    """
    return f"{WEB_DIR / page}#theme={db.get_theme().value}"


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="callname", description="随机点名器")
    parser.add_argument("--manage", action="store_true", help="打开名单管理窗口")
    parser.add_argument("--db", type=Path, default=DB_PATH, help="数据库路径")
    parser.add_argument("--debug", action="store_true", help="开启 WebView 调试")
    parser.add_argument(
        "--auto", type=int, default=0, metavar="N", help="自测：自动连抽 N 次"
    )
    parser.add_argument("--version", action="version", version=__version__)
    return parser.parse_args(argv)


def _configure_logging(*, debug: bool) -> None:
    """入口处配置一次 loguru；保持默认格式，不传 format。

    冻结后 console=False 没有 stderr，必须同时落文件，否则出错时连线索都没有。
    日志文件跟着程序目录走，与 callname.db 一样属于「拷走整个目录就换电脑」。
    """
    logger.remove()
    logger.add(sys.stderr, level="DEBUG" if debug else "INFO")
    if getattr(sys, "frozen", False):
        logger.add(
            LOG_PATH,
            level="DEBUG" if debug else "INFO",
            rotation="1 MB",
            retention=3,
        )


GuiBackend = Literal["qt", "gtk", "cef", "mshtml", "edgechromium", "android", "cocoa"]


def _gui_backend() -> GuiBackend | None:
    """Linux 上钉死 Qt：否则装了 PyGObject 会悄悄换成 GTK/WebKit。"""
    return "qt" if sys.platform.startswith("linux") else None


def _require_window(window: webview.Window | None) -> webview.Window:
    """create_window 在正常路径下必然返回窗口；None 只可能来自内部失败。"""
    if window is None:
        raise RuntimeError("pywebview 创建窗口失败")
    return window


def _prepare_environment() -> None:
    """以 root 运行时 QtWebEngine 的 sandbox 会白屏，与 pywebview 的平台判断无关。"""
    if sys.platform.startswith("linux") and hasattr(os, "geteuid") and os.geteuid() == 0:
        os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--no-sandbox")


def _read_state(window: webview.Window) -> AutoState | None:
    """读一次 `__state()` 并校验成模型；页面没就绪或字段不全时返回 None。"""
    raw = window.evaluate_js("window.__state ? window.__state() : null")
    if not isinstance(raw, dict):
        return None
    try:
        return AutoState.model_validate(raw)
    except ValidationError as exc:
        logger.warning("auto state payload rejected: {}", exc)
        return None


def _wait_idle(window: webview.Window, *, timeout: float) -> bool:
    """轮询 __state()，直到抽签结束。返回 False 表示超时仍未停。

    自动模式是多台错开停下（3.0s + 每台 300~600ms），固定 sleep 会随台数变多
    而截断动画；手动模式则要看到用户真的停完。两种模式共用这一处等待。
    超时必须让调用方知道：继续当它「已结束」会静默少抽一次。
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = _read_state(window)
        if state is None or not state.running:
            return True
        time.sleep(AUTO_POLL_STEP)
    return False


# --auto 自测的时间参数。页面加载、抽签返回、逐台停、收尾刷新各留一段余量；
# 写成名字，改等待策略时不用在一堆循环里找魔数。
AUTO_BOOT_WAIT = 1.5       # 页面加载后等前端 pywebviewready
AUTO_SPIN_WAIT = 0.7       # 点开始后等手动停模式真的转起来
AUTO_POLL_STEP = 0.1       # 轮询 __state() 的间隔
AUTO_STARTING_POLLS = 40   # 等 draw() 返回：最多 4s
AUTO_STOP_POLLS = 12       # 逐台点停：最多 12 次 × 0.12s
AUTO_STOP_STEP = 0.12
AUTO_IDLE_TIMEOUT = 12.0   # 自动模式 9 台约 5s，留足余量
AUTO_SETTLE_WAIT = 0.4     # 等收尾的状态刷新与 HUD 落定


def _start_auto(window: webview.Window, count: int) -> None:
    """--auto N：等页面加载完后用 evaluate_js 触发按钮，避免模拟鼠标。

    两种模式共用一条路径：先「点开始」让转盘转起来，再反复「点停」。
    自动模式下 clickStop 是空操作，转盘按 SPIN_MS 自己依次停；
    手动模式下多台要逐台停，所以循环到 spinning 变 false 为止。
    """

    def run() -> None:
        time.sleep(AUTO_BOOT_WAIT)
        done = 0
        for index in range(count):
            logger.info("auto draw {}/{}", index + 1, count)
            window.evaluate_js("window.clickStart && window.clickStart()")
            time.sleep(AUTO_SPIN_WAIT)
            # 手动模式：等 spinning 真的起来再点停。只判断 spinning 不够——
            # draw() 还没返回时它是 false 而 starting 是 true，提前退出会让
            # 滚轮转起来后没人管，一直转到超时。
            for _ in range(AUTO_STARTING_POLLS):
                state = _read_state(window)
                if state is None or not state.starting:
                    break
                time.sleep(AUTO_POLL_STEP)
            for _ in range(AUTO_STOP_POLLS):
                state = _read_state(window)
                if state is None or not state.spinning:
                    break
                window.evaluate_js("window.clickStop && window.clickStop()")
                time.sleep(AUTO_STOP_STEP)
            # 自动模式 2.0s 起自停、每台再错开 240~480ms；9 台约 5s，留足余量
            if _wait_idle(window, timeout=AUTO_IDLE_TIMEOUT):
                done += 1
            else:
                logger.error("auto draw {}/{} timed out; stopping loop", index + 1, count)
                break
            time.sleep(AUTO_SETTLE_WAIT)
        state = _read_state(window)
        logger.info("auto done {}/{} final={}", done, count, state)

    thread = threading.Thread(target=run, name="auto-draw", daemon=True)
    thread.start()


def _run_window(
    db: Database,
    *,
    page: str,
    title: str,
    size: tuple[int, int],
    min_size: tuple[int, int],
    api: MainApi | ManageApi,
    debug: bool,
    on_loaded: Callable[[webview.Window], None] | None = None,
) -> int:
    """两个窗口的唯一启动路径：建窗、注入句柄、起事件循环。

    `api` 需要 acquire 自己的窗口才能调用的（如管理窗口的文件对话框），
    由各自的 attach 方法接收句柄；`MainApi` 没有这种调用，所以只登记。
    """
    window = webview.create_window(
        title,
        url=_page_url(db, page),
        js_api=api,
        width=size[0],
        height=size[1],
        min_size=min_size,
        background_color=_board_bg(db),
    )
    handle = _require_window(window)
    if isinstance(api, ManageApi):
        api.attach(handle)
    if on_loaded is not None:
        handle.events.loaded += lambda: on_loaded(handle)
    webview.start(gui=_gui_backend(), debug=debug, http_server=True, icon=str(ICON))
    return 0


def _open_main(db: Database, *, debug: bool, auto: int) -> int:
    api = MainApi(session=DrawSession(db), db=db)
    on_loaded = (lambda window: _start_auto(window, auto)) if auto > 0 else None
    return _run_window(
        db,
        page="index.html",
        title="点名",
        size=(1280, 760),
        min_size=(900, 600),
        api=api,
        debug=debug,
        on_loaded=on_loaded,
    )


def _open_manage(db: Database, *, debug: bool) -> int:
    return _run_window(
        db,
        page="manage.html",
        title="名单管理",
        size=(1100, 760),
        min_size=(860, 560),
        api=ManageApi(db=db),
        debug=debug,
    )


def manager_command(db_path: Path) -> list[str]:
    """管理窗口子进程命令；frozen 分支为将来打包预留。"""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--manage", "--db", str(db_path)]
    return [sys.executable, "-m", "callname", "--manage", "--db", str(db_path)]


def spawn_manager(db_path: Path) -> subprocess.Popen[bytes]:
    """独立进程启动管理窗口，主窗口关闭后仍可存活。"""
    command = manager_command(db_path)
    logger.info("spawn manager: {}", command)
    return subprocess.Popen(
        command,
        cwd=str(APP_DIR),
        start_new_session=os.name == "posix",
    )


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    _configure_logging(debug=bool(args.debug))
    _prepare_environment()

    db_path: Path = args.db
    logger.info("callname {} db={}", __version__, db_path)
    db = Database(db_path)
    db.migrate()

    if args.manage:
        return _open_manage(db, debug=bool(args.debug))
    return _open_main(db, debug=bool(args.debug), auto=int(args.auto))
