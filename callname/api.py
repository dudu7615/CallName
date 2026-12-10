"""pywebview 的 js_api 桥。

约束：所有方法都是普通 def（独立线程执行并 json.dumps 返回值），
返回前 model_dump(mode="json")。窗口句柄用下划线属性，避免被暴露给 JS。
"""

from collections.abc import Callable
from enum import StrEnum
from pathlib import Path
import subprocess

import webview
from loguru import logger
from pydantic import ValidationError

from callname import auth
from callname.db import Database, DbError
from callname.draw import DrawSession
from callname.schemas import (
    ApiResponse,
    AuthState,
    DeleteOneResult,
    DrawMode,
    FilePickResult,
    ImportMode,
    LaunchResult,
    PersonPatch,
    SettingsResult,
    Theme,
    fail,
    ok,
)


def _as_int(value: object) -> int | None:
    """把桥上传来的值转成整数；小数（3.7）与非数字一律视为非法。

    `int(3.7)` 会静默变成 3，调用方以为抽了 3.7 个人却只看到 3 个，
    设置也会「保存成功但存的值不一样」。宁可报输入错误。
    """
    if isinstance(value, bool):     # bool 是 int 的子类，True 不应被当成 1
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _parse_enum[E: StrEnum](
    enum_type: type[E], raw: str, code: str, message: str
) -> E:
    """把桥上传来的字符串转成枚举；非法值抛 DbError 走统一信封。"""
    try:
        return enum_type(raw)
    except ValueError as exc:
        raise DbError(code, message) from exc


def _dump[T](response: ApiResponse[T]) -> dict[str, object]:
    """桥接返回值必须是 JSON 可序列化结构。"""
    return response.model_dump(mode="json")


class MainApi:
    """主窗口（抽签）。"""

    def __init__(self, *, session: DrawSession, db: Database) -> None:
        self._session = session
        self._db = db
        self._window: webview.Window | None = None
        self._manager: subprocess.Popen[bytes] | None = None

    def attach(self, window: webview.Window) -> None:
        """由 app.py 注入窗口句柄；下划线属性不会被 pywebview 暴露。"""
        self._window = window

    def status(self) -> dict[str, object]:
        try:
            return _dump(ok(self._session.status()))
        except Exception as exc:  # pragma: no cover - 兜底，真正的 bug 才走到这里
            logger.exception("status failed")
            return _dump(fail("INTERNAL", f"读取状态失败：{exc}"))

    def draw(self, count: int = 1) -> dict[str, object]:
        """count = 本次要抽几人（台数）；非法值或越界一律夹回合法区间。"""
        try:
            wanted = _as_int(count)
            if wanted is None:
                return _dump(fail("BAD_COUNT", "抽签人数必须是整数"))
            return _dump(self._session.draw_many(wanted))
        except Exception as exc:  # pragma: no cover
            logger.exception("draw failed")
            return _dump(fail("INTERNAL", f"抽签失败：{exc}"))

    def reset(self) -> dict[str, object]:
        try:
            return _dump(ok(self._session.reset()))
        except Exception as exc:  # pragma: no cover
            logger.exception("reset failed")
            return _dump(fail("INTERNAL", f"重置失败：{exc}"))

    def get_settings(self) -> dict[str, object]:
        try:
            return _dump(ok(self._settings()))
        except Exception as exc:  # pragma: no cover
            logger.exception("get_settings failed")
            return _dump(fail("INTERNAL", f"读取设置失败：{exc}"))

    def set_draw_mode(self, mode: str) -> dict[str, object]:
        return self._save_setting(
            "set_draw_mode",
            lambda: self._db.set_draw_mode(
                _parse_enum(DrawMode, mode, "BAD_MODE", "抽签模式只能是 auto 或 manual")
            ),
        )

    def set_sound_enabled(self, enabled: bool) -> dict[str, object]:
        return self._save_setting(
            "set_sound_enabled", lambda: self._db.set_sound_enabled(enabled)
        )

    def set_draw_slots(self, slots: int) -> dict[str, object]:
        """slots = 台数上限，0 表示按窗口自动；越界在 db 层夹到 0~9。"""

        def action() -> None:
            wanted = _as_int(slots)
            if wanted is None:
                raise DbError("BAD_SLOTS", "台数必须是 0~9 的整数")
            self._db.set_draw_slots(wanted)

        return self._save_setting("set_draw_slots", action)

    def set_theme(self, theme: str) -> dict[str, object]:
        """theme = dark | light；非法值回 BAD_THEME 且不落库。"""
        return self._save_setting(
            "set_theme",
            lambda: self._db.set_theme(
                _parse_enum(Theme, theme, "BAD_THEME", "主题只能是 dark 或 light")
            ),
        )

    def _save_setting(self, name: str, action: Callable[[], object]) -> dict[str, object]:
        """四个 setter 的公共收尾：落库成功后回完整快照，前端不用猜另一个字段。

        domain 错误（如 BAD_MODE）原样回给前端；其它异常才是内部错误。
        """
        try:
            action()
        except DbError as exc:
            return _dump(fail(exc.code, exc.message))
        except Exception as exc:  # pragma: no cover - 兜底，真正的 bug 才走到这里
            logger.exception("{} failed", name)
            return _dump(fail("INTERNAL", f"保存设置失败：{exc}"))
        return _dump(ok(self._settings()))

    def _settings(self) -> SettingsResult:
        """四个 setter 都回完整快照，前端不用再猜另一个字段的值。"""
        return SettingsResult(
            draw_mode=self._db.get_draw_mode(),
            sound_enabled=self._db.get_sound_enabled(),
            draw_slots=self._db.get_draw_slots(),
            theme=self._db.get_theme(),
        )

    def open_manage(self) -> dict[str, object]:
        try:
            proc = self._manager
            if proc is not None and proc.poll() is None:
                return _dump(ok(LaunchResult(launched=True, already_running=True)))
            from callname.app import spawn_manager

            self._manager = spawn_manager(self._db.path)
            return _dump(ok(LaunchResult(launched=True, already_running=False)))
        except Exception as exc:  # pragma: no cover
            logger.exception("open_manage failed")
            return _dump(fail("MANAGER_FAILED", f"无法打开名单管理：{exc}"))


class ManageApi:
    """名单管理窗口。

    所有业务方法都要求先解锁；解锁态只活在本进程内存里
    （pywebview 默认 private_mode，localStorage 不保留，也不该持久化）。
    """

    def __init__(self, *, db: Database) -> None:
        self._db = db
        self._window: webview.Window | None = None
        self._unlocked = False

    def attach(self, window: webview.Window) -> None:
        self._window = window

    # -- 管理员密码 -------------------------------------------------------
    def auth_state(self) -> dict[str, object]:
        """无需解锁：前端据此决定锁屏显示「设置」还是「解锁」。"""
        try:
            return _dump(ok(self._state()))
        except Exception as exc:  # pragma: no cover
            logger.exception("auth_state failed")
            return _dump(fail("INTERNAL", f"读取密码状态失败：{exc}"))

    def setup_password(self, password: str, confirm: str) -> dict[str, object]:
        """首次设置；已配置时拒绝，避免被绕过验证直接改密码。"""

        def action() -> AuthState:
            stored = self._require_stored(allow_empty=True)
            if stored:
                raise DbError("ALREADY_CONFIGURED", "管理员密码已设置，请输入原密码解锁")
            if password != confirm:
                raise DbError("PASSWORD_MISMATCH", "两次输入的密码不一致")
            # 条件写：若另一个窗口刚好抢先设置了密码，这里失败而不是覆盖它。
            if not self._db.replace_admin_password(stored, auth.hash_password(password)):
                raise DbError("ALREADY_CONFIGURED", "管理员密码已设置，请输入原密码解锁")
            self._unlocked = True
            logger.info("admin password configured")
            # 已经确定写入成功，不再读库：读失败不该把一次成功的设置报成错误。
            return AuthState(configured=True, unlocked=True)

        return self._call("setup_password", action, guard=False)

    def unlock(self, password: str) -> dict[str, object]:
        def action() -> AuthState:
            stored = self._require_stored()
            if not auth.verify_password(password, stored):
                logger.warning("unlock rejected: wrong password")
                raise DbError("BAD_PASSWORD", "密码不正确")
            if auth.needs_rehash(stored):
                # 参数升级：只在哈希仍是我们刚验证的那个时重写，避免覆盖
                # 另一个窗口同时改掉的新密码。
                if self._db.replace_admin_password(stored, auth.hash_password(password)):
                    logger.info("admin password hash upgraded")
                else:
                    logger.warning("rehash skipped: password changed concurrently")
            self._unlocked = True
            return AuthState(configured=True, unlocked=True)

        return self._call("unlock", action, guard=False)

    def change_password(
        self, old: str, new: str, confirm: str
    ) -> dict[str, object]:
        """需已解锁：先验旧密码，再校验新密码并重写哈希。"""

        def action() -> AuthState:
            stored = self._require_stored()
            if not auth.verify_password(old, stored):
                raise DbError("BAD_PASSWORD", "原密码不正确")
            if new != confirm:
                raise DbError("PASSWORD_MISMATCH", "两次输入的新密码不一致")
            if not self._db.replace_admin_password(stored, auth.hash_password(new)):
                raise DbError(
                    "PASSWORD_CONFLICT", "密码刚被其他窗口修改，请重新打开设置窗口"
                )
            logger.info("admin password changed")
            return AuthState(configured=True, unlocked=True)

        return self._call("change_password", action, guard=True)

    def _require_stored(self, *, allow_empty: bool = False) -> str:
        """读当前密码哈希。

        `allow_empty=True` 给首次设置用（空串 = 尚未设置，是合法状态）；
        其余入口要求已配置，否则回 NOT_CONFIGURED。
        """
        stored = self._db.get_admin_password_hash()
        if not stored and not allow_empty:
            raise DbError("NOT_CONFIGURED", "还没有设置管理员密码")
        return stored

    def _state(self) -> AuthState:
        return AuthState(
            configured=bool(self._db.get_admin_password_hash()),
            unlocked=self._unlocked,
        )

    # -- 查询 -------------------------------------------------------------
    def list_people(self, query: str = "") -> dict[str, object]:
        return self._call("list_people", lambda: self._db.list_people(query))

    def stats(self) -> dict[str, object]:
        return self._call("stats", self._db.stats)

    # -- 增删改 -----------------------------------------------------------
    def add_person(self, name: str, weight: int = 1) -> dict[str, object]:
        return self._call("add_person", lambda: self._db.add_person(name, weight))

    def update_person(self, pid: int, patch: dict[str, object]) -> dict[str, object]:
        # 校验放进 lambda：否则 ValidationError 会绕过统一信封直接抛给桥。
        return self._call(
            "update_person",
            lambda: self._db.update_person(pid, PersonPatch.model_validate(patch)),
        )

    def set_active(self, pid: int, active: bool) -> dict[str, object]:
        return self._call("set_active", lambda: self._db.set_active(pid, active))

    def delete_person(self, pid: int) -> dict[str, object]:
        return self._call(
            "delete_person",
            lambda: DeleteOneResult(deleted=self._db.delete_person(pid)),
        )

    def delete_many(self, ids: list[int]) -> dict[str, object]:
        return self._call("delete_many", lambda: self._db.delete_many(ids))

    def clear_draw_counts(self) -> dict[str, object]:
        return self._call("clear_draw_counts", self._db.clear_draw_counts)

    # -- 导入 -------------------------------------------------------------
    def pick_import_file(self) -> dict[str, object]:
        def action() -> FilePickResult:
            window = self._window
            if window is None:
                raise DbError("NO_WINDOW", "窗口尚未就绪")
            try:
                picked = window.create_file_dialog(
                    webview.FileDialog.OPEN,
                    file_types=("名单文件 (*.yml;*.yaml;*.txt;*.csv;*.json;*.pkl)",),
                )
            except Exception as exc:
                logger.exception("pick_import_file dialog failed")
                raise DbError("DIALOG_FAILED", f"无法打开文件选择框：{exc}") from exc
            if not picked:
                return FilePickResult(path=None)
            return FilePickResult(path=str(picked[0]))

        return self._call("pick_import_file", action)

    def preview_import(self, path: str) -> dict[str, object]:
        from callname.import_service import preview_import

        return self._call(
            "preview_import", lambda: preview_import(self._db, Path(path))
        )

    def commit_import(
        self,
        path: str,
        mode: str,
        weight: int = 1,
        dedupe: bool = True,
    ) -> dict[str, object]:
        """mode 从 JS 过来是字符串，这里显式校验成枚举。"""
        from callname.import_service import commit_import

        return self._call(
            "commit_import",
            lambda: commit_import(
                self._db, Path(path), _parse_enum(
                    ImportMode, mode, "BAD_MODE", "导入模式只能是 merge 或 replace"
                ), weight, dedupe
            ),
        )

    # -- 内部 -------------------------------------------------------------
    def _call[T](
        self, name: str, action: Callable[[], T], *, guard: bool = True
    ) -> dict[str, object]:
        from callname.importers import RosterError

        if guard and not self._unlocked:
            logger.warning("{} rejected: locked", name)
            return _dump(fail("LOCKED", "请先解锁名单管理"))
        try:
            return _dump(ok(action()))
        except (DbError, RosterError, auth.AuthError) as exc:
            logger.warning("{} rejected: {} {}", name, exc.code, exc.message)
            return _dump(fail(exc.code, exc.message))
        except ValidationError as exc:
            # 桥上传来的参数类型不对：同样是用户可见的输入错误，不是内部 bug。
            logger.warning("{} bad payload: {}", name, exc)
            return _dump(fail("BAD_PAYLOAD", "提交的数据格式不正确，请刷新后重试"))
        except Exception as exc:  # pragma: no cover
            logger.exception("{} failed", name)
            return _dump(fail("INTERNAL", f"{name} 失败：{exc}"))
