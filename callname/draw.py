"""本轮抽签会话。

权重 = 优先级（Plackett–Luce 无放回抽样）：权重只决定谁更可能**先**被点到，
每人每轮仍然恰好被点到一次。不要改成频率加权，否则会破坏这个不变量。

「本轮已抽集合」只在内存里（`_drawn`），不持久化；`person.draw_count` 才是
跨重启保留的累计次数。两者是不同概念，UI 文案不要混。
"""

import random
import threading
from collections.abc import Callable, Iterable, Mapping

from loguru import logger

from callname.db import Database
from callname.models import Person
from callname.schemas import (
    ApiResponse,
    DrawBatchResult,
    DrawSlot,
    PersonItem,
    StatusResult,
    fail,
    ok,
)

DECOY_COUNT = 31
MAX_DRAW_BATCH = 9


def _id_names(people: Iterable[Person | PersonItem]) -> dict[int, str]:
    """只保留有 id 的行：id 为 None 只可能来自尚未落库的临时对象。"""
    return {person.id: person.name for person in people if person.id is not None}


class DrawSession:
    """一次程序运行内共享的抽签状态。"""

    def __init__(
        self,
        db: Database,
        rng: random.Random | None = None,
        on_drawn: Callable[[int], None] | None = None,
    ) -> None:
        self._db = db
        self._rng = rng or random.Random()
        # id -> 抽中时的姓名。名字用来识别 SQLite 复用了被删行的 rowid。
        self._drawn: dict[int, str] = {}
        self._lock = threading.RLock()
        self._on_drawn = on_drawn

    # -- 查询 -------------------------------------------------------------
    def status(self) -> StatusResult:
        with self._lock:
            people = self._db.list_people()
            active = [person for person in people if person.active]
            self._sync(_id_names(people))
            drawn = self._drawn_active(active)
            return StatusResult(
                total=len(people),
                active=len(active),
                remaining=len(active) - drawn,
                drawn=drawn,
                cycle=self._db.get_cycle(),
                roster_version=self._db.get_roster_version(),
                names=[person.name for person in active],
            )

    # -- 抽签 -------------------------------------------------------------
    def draw(self) -> ApiResponse[DrawBatchResult]:
        """抽一人；保留这个入口给单测和「只抽一个」的调用方。"""
        return self.draw_many(1)

    def draw_many(self, count: int) -> ApiResponse[DrawBatchResult]:
        """一次抽 count 人（多台滚轮），结果按台位顺序返回。

        不变量：同一批结果里不会出现同名两人；本批所有中奖者都不会作为
        任何一台的假名。不够抽时少抽，不会为了凑数跨轮。
        """
        count = max(1, min(int(count), MAX_DRAW_BATCH))
        with self._lock:
            people = self._db.active_people()
            if not people:
                logger.warning("draw rejected: empty roster")
                return fail("EMPTY_ROSTER", "名单为空，请先在名单管理里添加名字")

            candidates, cycle, auto_reset = self._prepare_round(people)
            picks = self._pick_many(candidates, count)

            # 先落库再播动画：动画播到一半被杀掉，这次抽签也算数。
            # 整批一个事务：失败就一个都不记，不会留下「记了次数但没展示」的人。
            self._db.record_draws(
                [(pick.id or 0, pick.name, pick.weight) for pick in picks],
                cycle,
            )
            for pick in picks:
                if pick.id is not None:
                    self._drawn[pick.id] = pick.name
                    if self._on_drawn is not None:
                        self._on_drawn(pick.id)

            slots = self._build_slots(people, picks)
            remaining_count = len(people) - self._drawn_active(people)
            logger.info(
                "draw names={} cycle={} remaining={} auto_reset={}",
                [pick.name for pick in picks],
                cycle,
                remaining_count,
                auto_reset,
            )
            return ok(
                DrawBatchResult(
                    slots=slots,
                    total=len(people),
                    remaining=remaining_count,
                    cycle=cycle,
                    auto_reset=auto_reset,
                    roster_version=self._db.get_roster_version(),
                )
            )

    def _prepare_round(self, people: list[Person]) -> tuple[list[Person], int, bool]:
        """同步已抽集合并确定本轮可用候选；抽完则自动进入下一轮。

        `people` 是启用名单（调用方已确认非空）。返回
        `(候选, 轮次, 是否自动进轮)`。
        """
        # 用全量名单（含停用）收敛已抽集合：停用后又启用的人仍算已抽，
        # 只有真正被删掉的行、或 id 被新行复用的，才会从集合里清出去。
        self._sync(_id_names(self._db.list_people()))
        remaining = [person for person in people if person.id not in self._drawn]
        if remaining:
            return remaining, self._db.get_cycle(), False
        # 本轮抽完：自动进入下一轮，HUD 会提示
        self._drawn.clear()
        cycle = self._db.bump_cycle()
        logger.info("cycle advanced to {}", cycle)
        return list(people), cycle, True

    def _build_slots(self, people: list[Person], picks: list[Person]) -> list[DrawSlot]:
        """给每个中奖者配一台滚轮的结果与假名池。

        假名池排除本批所有中奖者：否则另一台转动中会提前闪出本批结果。
        """
        banned = {pick.name for pick in picks}
        return [
            DrawSlot(
                id=pick.id or 0,
                name=pick.name,
                weight=pick.weight,
                decoys=self._decoys(people, pick.name, banned),
            )
            for pick in picks
        ]

    def reset(self) -> StatusResult:
        """只重置本轮名单；累计抽中次数与轮次都保留。"""
        with self._lock:
            self._drawn.clear()
            logger.info("session reset")
            return self.status()

    # -- 内部 -------------------------------------------------------------
    def _pick(self, candidates: list[Person]) -> Person:
        """加权无放回：权重即优先级。全 0 权重（手改库）时退回均匀抽样。"""
        weights = [max(person.weight, 0) for person in candidates]
        if sum(weights) <= 0:
            return self._rng.choice(candidates)
        return self._rng.choices(candidates, weights=weights, k=1)[0]

    def _pick_many(self, candidates: list[Person], count: int) -> list[Person]:
        """批量 PL 抽样：每步把中奖者从池里拿走，保持权重=优先级的语义。

        姓名在库里允许重复（管理窗口只警告不阻止），但同一批结果不能出现
        同名两人——否则画面上看起来像抽重了。同名候选直接丢弃后重试。
        """
        pool = list(candidates)
        picks: list[Person] = []
        used: set[str] = set()
        while pool and len(picks) < count:
            pick = self._pick(pool)
            pool.remove(pick)
            if pick.name in used:
                continue
            used.add(pick.name)
            picks.append(pick)
        return picks

    def _decoys(self, people: list[Person], winner: str, banned: set[str]) -> list[str]:
        """滚轮假名池：本轮还没抽到、且不是本批中奖者的人。

        假名不排除本批中奖者的话，另一台转动中会闪出本批的结果，等于提前剧透。
        池子太小时也**绝不把赢家名字放进去**：宁可重复同一个非赢家假名，
        也不能让本台转动中提前出现自己的结果。全部候选都被排除时（只剩
        本台赢家一人可选）返回空列表，前端会退化为只转这一格。
        """
        pool = [
            person.name
            for person in people
            if person.id not in self._drawn
            and person.name not in banned
            and person.name != winner
        ]
        if not pool:
            # 没有安全的假名：返回空池，前端用占位符转，不会泄露结果
            return []
        return [self._rng.choice(pool) for _ in range(DECOY_COUNT)]

    def _sync(self, current: Mapping[int, str]) -> None:
        """把「已抽集合」收敛到当前名单：删掉的人、被复用的 id 都要清出去。

        管理窗口可以在主窗口运行时改名单。删除后 SQLite 会复用 rowid，若不在
        这里比对姓名，「替换全部名单」后新学生可能顶着旧 id 被整轮跳过。
        """
        stale = [pid for pid, name in self._drawn.items() if current.get(pid) != name]
        for pid in stale:
            del self._drawn[pid]
        if stale:
            logger.debug("pruned {} stale drawn ids", len(stale))

    def _drawn_active(self, active: Iterable[Person | PersonItem]) -> int:
        """本轮已抽中、且此刻仍启用的人数。"""
        ids = {person.id for person in active if person.id is not None}
        return len(self._drawn.keys() & ids)
