"""数据库：engine、PRAGMA、迁移与 CRUD（全部走 SQLModel）。

线程模型：SQLAlchemy 的 Session 不是线程安全的，而 pywebview 的每个 js_api
调用都在独立线程里执行，所以每次调用都用 `with db.session() as s:` 新建。
engine 本身是线程安全的，连接池会把连接借给任意线程，因此必须设置
`check_same_thread=False`，PRAGMA 则挂在每条新连接的 connect 事件上。
"""

import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from loguru import logger
from sqlalchemy import delete, event, func, select, update
from sqlalchemy.engine import Connection, Engine, create_engine
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, SQLModel, col

from callname.models import DrawLog, Meta, Person, _utcnow
from callname.paths import DB_PATH
from callname.schemas import (
    WEIGHT_MAX,
    WEIGHT_MIN,
    AddPersonResult,
    ClearCountsResult,
    DeleteManyResult,
    DrawMode,
    ImportMode,
    ImportResult,
    PersonItem,
    PersonPatch,
    StatsResult,
    Theme,
)

META_ROSTER_VERSION = "roster_version"
META_CYCLE = "cycle"
META_ADMIN_PASSWORD = "admin_password"
META_DRAW_MODE = "draw_mode"
META_SOUND_ENABLED = "sound_enabled"
META_DRAW_SLOTS = "draw_slots"
META_THEME = "theme"

#: 台数上限与自动布局一致；0 表示「按窗口自动」。
MAX_DRAW_SLOTS = 9


class DbError(Exception):
    """可直接映射成 ApiError 的领域错误。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


def _set_pragmas(dbapi_conn: Any, _record: Any) -> None:
    """每条新连接都要设，否则池里换一条连接就丢 PRAGMA。"""
    cursor = dbapi_conn.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA synchronous=NORMAL")
    finally:
        cursor.close()


def _v1_create_all(conn: Connection) -> None:
    """v1：建表。create_all 本身幂等。"""
    SQLModel.metadata.create_all(conn)


MIGRATIONS: list[Callable[[Connection], None]] = [_v1_create_all]


def _to_item(person: Person) -> PersonItem:
    return PersonItem(
        id=person.id or 0,
        name=person.name,
        weight=person.weight,
        active=person.active,
        draw_count=person.draw_count,
        sort_order=person.sort_order,
        last_drawn_at=person.last_drawn_at,
    )


def _valid_name(name: str) -> str:
    cleaned = name.strip()
    if not cleaned:
        raise DbError("BAD_NAME", "姓名不能为空")
    return cleaned


def _valid_weight(weight: int) -> int:
    if not WEIGHT_MIN <= weight <= WEIGHT_MAX:
        raise DbError(
            "BAD_WEIGHT", f"权重必须在 {WEIGHT_MIN} 到 {WEIGHT_MAX} 之间"
        )
    return weight


class Database:
    """SQLite 数据库门面。所有写操作在本进程内由一把 RLock 串行化。"""

    def __init__(self, db_path: Path | str = DB_PATH) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.engine: Engine = create_engine(
            f"sqlite:///{self.path}",
            connect_args={"check_same_thread": False, "timeout": 5},
            pool_pre_ping=True,
        )
        event.listen(self.engine, "connect", _set_pragmas)
        self._lock = threading.RLock()

    # -- 生命周期 ---------------------------------------------------------
    def migrate(self) -> None:
        """按 PRAGMA user_version 递增迁移，幂等。"""
        with self.engine.begin() as conn:
            current = int(conn.exec_driver_sql("PRAGMA user_version").scalar() or 0)
            target = len(MIGRATIONS)
            if current >= target:
                logger.debug("db schema up to date: version={}", current)
                return
            for version in range(current, target):
                logger.info("migrating db to version {}", version + 1)
                MIGRATIONS[version](conn)
            conn.exec_driver_sql(f"PRAGMA user_version = {target}")

    def close(self) -> None:
        self.engine.dispose()

    @contextmanager
    def session(self) -> Iterator[Session]:
        with Session(self.engine) as session:
            yield session

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        """成功提交，异常回滚。"""
        with self._lock, Session(self.engine) as session:
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise

    # -- 读取 -------------------------------------------------------------
    def active_people(self) -> list[Person]:
        """启用的人，按 sort_order, id 排序；抽签逻辑用。"""
        with self.session() as session:
            statement = (
                select(Person)
                .where(col(Person.active) == True)  # noqa: E712 - SQL 表达式
                .order_by(col(Person.sort_order), col(Person.id))
            )
            return list(session.scalars(statement).all())

    def list_people(self, query: str = "") -> list[PersonItem]:
        """全部人员（含停用），按累计抽中次数降序。"""
        with self.session() as session:
            statement = select(Person)
            needle = query.strip()
            if needle:
                statement = statement.where(col(Person.name).contains(needle))
            statement = statement.order_by(
                col(Person.draw_count).desc(),
                col(Person.sort_order),
                col(Person.id),
            )
            return [_to_item(person) for person in session.scalars(statement).all()]

    def get_person(self, pid: int) -> PersonItem | None:
        with self.session() as session:
            person = session.get(Person, pid)
            return _to_item(person) if person is not None else None

    def duplicate_names(self, names: list[str]) -> set[str]:
        """返回 names 中已存在于数据库的名字（导入预览用）。"""
        if not names:
            return set()
        with self.session() as session:
            statement = select(col(Person.name)).where(col(Person.name).in_(names))
            return set(session.scalars(statement).all())

    def stats(self) -> StatsResult:
        with self.session() as session:
            people = list(session.scalars(select(Person)).all())
            last = session.scalar(
                select(col(DrawLog.drawn_at))
                .order_by(col(DrawLog.drawn_at).desc())
                .limit(1)
            )
        return StatsResult(
            total=len(people),
            active=sum(1 for person in people if person.active),
            sum_draws=sum(person.draw_count for person in people),
            last_draw_at=last,
        )

    # -- meta -------------------------------------------------------------
    def get_meta(self, key: str, default: str = "") -> str:
        with self.session() as session:
            row = session.get(Meta, key)
            return row.value if row is not None else default

    def set_meta(self, key: str, value: str) -> None:
        with self.transaction() as session:
            row = session.get(Meta, key)
            if row is None:
                session.add(Meta(key=key, value=value))
            else:
                row.value = value
                session.add(row)

    def get_draw_mode(self) -> DrawMode:
        """手工改库写进脏值时回落到默认模式，不抛异常打断启动。"""
        raw = self.get_meta(META_DRAW_MODE, DrawMode.AUTO.value)
        try:
            return DrawMode(raw)
        except ValueError:
            logger.warning("invalid draw_mode in meta: {!r}, fallback to auto", raw)
            return DrawMode.AUTO

    def set_draw_mode(self, mode: DrawMode) -> None:
        self.set_meta(META_DRAW_MODE, mode.value)

    def get_sound_enabled(self) -> bool:
        """与 draw_mode 一样容忍手改库：认不出的值回落到「开」。"""
        raw = self.get_meta(META_SOUND_ENABLED, "1")
        if raw == "1":
            return True
        if raw == "0":
            return False
        logger.warning("invalid sound_enabled in meta: {!r}, fallback to on", raw)
        return True

    def set_sound_enabled(self, enabled: bool) -> None:
        self.set_meta(META_SOUND_ENABLED, "1" if enabled else "0")

    def get_draw_slots(self) -> int:
        """台数上限：0 = 按窗口自动；脏值/越界一律夹回合法区间，不打断启动。"""
        raw = self.get_meta(META_DRAW_SLOTS, "0")
        try:
            value = int(raw)
        except ValueError:
            logger.warning("invalid draw_slots in meta: {!r}, fallback to auto", raw)
            return 0
        if value <= 0:
            return 0
        return min(value, MAX_DRAW_SLOTS)

    def set_draw_slots(self, slots: int) -> None:
        value = max(0, min(int(slots), MAX_DRAW_SLOTS))
        self.set_meta(META_DRAW_SLOTS, str(value))

    def get_theme(self) -> Theme:
        """亮暗主题；手改库写进认不出的值时回落到深色，不打断启动。"""
        raw = self.get_meta(META_THEME, Theme.DARK.value)
        try:
            return Theme(raw)
        except ValueError:
            logger.warning("invalid theme in meta: {!r}, fallback to dark", raw)
            return Theme.DARK

    def set_theme(self, theme: Theme) -> None:
        self.set_meta(META_THEME, theme.value)

    def get_cycle(self) -> int:
        return int(self.get_meta(META_CYCLE, "1"))

    def bump_cycle(self) -> int:
        with self.transaction() as session:
            row = session.get(Meta, META_CYCLE)
            value = int(row.value) + 1 if row is not None else 2
            if row is None:
                session.add(Meta(key=META_CYCLE, value=str(value)))
            else:
                row.value = str(value)
                session.add(row)
            return value

    def get_roster_version(self) -> int:
        return int(self.get_meta(META_ROSTER_VERSION, "0"))

    # -- 管理员密码 -------------------------------------------------------
    def get_admin_password_hash(self) -> str:
        """空串表示尚未设置密码（首次打开设置窗口时要求设置）。"""
        return self.get_meta(META_ADMIN_PASSWORD, "")

    def set_admin_password_hash(self, value: str) -> None:
        self.set_meta(META_ADMIN_PASSWORD, value)

    def replace_admin_password(self, expected: str, new: str) -> bool:
        """条件写：仅当当前哈希仍等于 `expected` 时才写入 `new`。

        设置窗口可能是多个进程（主窗口可以反复拉起管理窗口），两个进程同时
        改密码时，先读再写会让后写的静默覆盖先写的，而两边都报成功。
        把比较和写入放进同一条 SQL，竞争失败的一方拿到 False。

        `expected` 为空串时表示「应当尚未设置」：行不存在就插入；若另一个
        进程刚好抢先插入，插入会撞上主键，这里当作竞争失败返回 False。
        """
        try:
            with self.transaction() as session:
                result = session.execute(
                    update(Meta)
                    .where(col(Meta.key) == META_ADMIN_PASSWORD)
                    .where(col(Meta.value) == expected)
                    .values(value=new)
                )
                changed = int(getattr(result, "rowcount", 0) or 0)
                if changed == 0 and expected == "":
                    session.add(Meta(key=META_ADMIN_PASSWORD, value=new))
                    session.flush()
                    changed = 1
                return changed > 0
        except IntegrityError:
            # 另一个进程刚好抢先插入了密码行。
            return False

    def bump_roster_version(self) -> int:
        with self.transaction() as session:
            return self._bump_roster_version(session)

    @staticmethod
    def _next_sort_order(session: Session) -> int:
        current = session.scalar(select(func.max(col(Person.sort_order))))
        return int(current) + 1 if current is not None else 0

    def _bump_roster_version(self, session: Session) -> int:
        row = session.get(Meta, META_ROSTER_VERSION)
        value = int(row.value) + 1 if row is not None else 1
        if row is None:
            session.add(Meta(key=META_ROSTER_VERSION, value=str(value)))
        else:
            row.value = str(value)
            session.add(row)
        return value

    # -- 写 ---------------------------------------------------------------
    def add_person(self, name: str, weight: int = 1) -> AddPersonResult:
        cleaned = _valid_name(name)
        _valid_weight(weight)
        with self.transaction() as session:
            duplicate = session.scalar(
                select(Person).where(col(Person.name) == cleaned).limit(1)
            )
            sort_order = self._next_sort_order(session)
            person = Person(name=cleaned, weight=weight, sort_order=sort_order)
            session.add(person)
            session.flush()
            self._bump_roster_version(session)
            return AddPersonResult(
                person=_to_item(person),
                warning="DUPLICATE_NAME" if duplicate is not None else None,
            )

    def update_person(self, pid: int, patch: PersonPatch) -> PersonItem:
        with self.transaction() as session:
            person = session.get(Person, pid)
            if person is None:
                raise DbError("NOT_FOUND", "找不到这个人")
            if patch.name is not None:
                person.name = _valid_name(patch.name)
            if patch.weight is not None:
                person.weight = _valid_weight(patch.weight)
            if patch.active is not None:
                person.active = patch.active
            session.add(person)
            self._bump_roster_version(session)
            session.flush()
            return _to_item(person)

    def set_active(self, pid: int, active: bool) -> PersonItem:
        return self.update_person(pid, PersonPatch(active=active))

    def delete_person(self, pid: int) -> bool:
        with self.transaction() as session:
            person = session.get(Person, pid)
            if person is None:
                return False
            session.delete(person)
            self._bump_roster_version(session)
            return True

    def delete_many(self, ids: list[int]) -> DeleteManyResult:
        if not ids:
            return DeleteManyResult(deleted=0)
        with self.transaction() as session:
            result = session.execute(delete(Person).where(col(Person.id).in_(ids)))
            deleted = int(getattr(result, "rowcount", 0) or 0)
            if deleted:
                self._bump_roster_version(session)
            return DeleteManyResult(deleted=deleted)

    def record_draw(
        self, person_id: int, name: str, weight: int, cycle: int
    ) -> None:
        """一次抽签：原子自增 draw_count + 写审计日志。

        必须用 `draw_count = draw_count + 1` 的 UPDATE；ORM 读-改-写在并发
        下会静默丢更新（实测 8 线程 800 次只记到 133 次）。
        """
        self.record_draws([(person_id, name, weight)], cycle)

    def record_draws(
        self, picks: Sequence[tuple[int, str, int]], cycle: int
    ) -> None:
        """一批抽签在**同一个事务**里落库。

        多台同时抽时逐个提交：第 3 个写失败，前 2 个已经落库，而调用方拿到
        的是错误信封，本轮的 `_drawn` 也没更新——那两个人会既记了次数又能被
        再抽到。整批要么全记、要么全不记，才不会出现这种半截状态。
        """
        with self.transaction() as session:
            for person_id, name, weight in picks:
                session.execute(
                    update(Person)
                    .where(col(Person.id) == person_id)
                    .values(
                        draw_count=col(Person.draw_count) + 1,
                        last_drawn_at=_utcnow(),
                    )
                )
                session.add(
                    DrawLog(
                        person_id=person_id,
                        name_snapshot=name,
                        weight_snapshot=weight,
                        cycle=cycle,
                    )
                )

    def clear_draw_counts(self) -> ClearCountsResult:
        with self.transaction() as session:
            people = session.scalars(select(Person)).all()
            session.execute(update(Person).values(draw_count=0, last_drawn_at=None))
            session.execute(delete(DrawLog))
            self._bump_roster_version(session)
            return ClearCountsResult(people=len(people))

    def import_people(
        self,
        names: list[str],
        weights: list[int],
        mode: ImportMode,
        weight_default: int = 1,
        dedupe: bool = True,
    ) -> ImportResult:
        """导入名单；merge 追加，replace 先清空。"""
        if mode not in (ImportMode.MERGE, ImportMode.REPLACE):
            raise DbError("BAD_MODE", "导入模式只能是 merge 或 replace")
        cleaned = _clean_import_rows(names, weights, _valid_weight(weight_default))

        with self.transaction() as session:
            if mode is ImportMode.REPLACE:
                session.execute(delete(Person))
                existing: dict[str, Person] = {}
            else:
                existing = {
                    person.name: person
                    for person in session.scalars(select(Person)).all()
                }

            sort_order = self._next_sort_order(session)
            added = 0
            updated = 0
            skipped = 0
            for name, weight in cleaned:
                person = existing.get(name)
                if person is not None:
                    if dedupe:
                        skipped += 1
                        continue
                    person.weight = weight
                    session.add(person)
                    updated += 1
                    continue
                session.add(Person(name=name, weight=weight, sort_order=sort_order))
                sort_order += 1
                added += 1
            self._bump_roster_version(session)
            return ImportResult(added=added, updated=updated, skipped=skipped)


def _clean_import_rows(
    names: list[str], weights: list[int], fallback: int
) -> list[tuple[str, int]]:
    """去掉空名，把越界或缺失的权重换成 `fallback`；保持文件顺序。"""
    cleaned: list[tuple[str, int]] = []
    for index, raw in enumerate(names):
        name = raw.strip()
        if not name:
            continue
        raw_weight = weights[index] if index < len(weights) else fallback
        weight = raw_weight if WEIGHT_MIN <= raw_weight <= WEIGHT_MAX else fallback
        cleaned.append((name, weight))
    return cleaned


__all__ = ["Database", "DbError", "MIGRATIONS"]
