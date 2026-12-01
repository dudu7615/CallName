"""抽样语义测试：无放回、权重即优先级、轮次推进。"""

import json
import random
from collections import Counter

from callname.db import Database
from callname.draw import DrawSession
from callname.models import Person
from callname.schemas import ImportMode


def _draw_once(session: DrawSession) -> str:
    response = session.draw()
    assert response.ok, response.error
    assert response.data is not None
    assert len(response.data.slots) == 1
    return response.data.slots[0].name


def test_each_person_once_per_round(seeded: Database) -> None:
    session = DrawSession(seeded, rng=random.Random(42))
    names = [_draw_once(session) for _ in range(52)]
    assert len(set(names)) == 52
    status = session.status()
    assert status.remaining == 0
    assert status.drawn == 52


def test_auto_reset_starts_next_cycle(seeded: Database) -> None:
    session = DrawSession(seeded, rng=random.Random(7))
    for _ in range(52):
        _draw_once(session)
    response = session.draw()
    assert response.ok and response.data is not None
    assert response.data.auto_reset is True
    assert response.data.cycle == 2
    assert response.data.remaining == 51


def test_manual_reset_keeps_counts(seeded: Database) -> None:
    session = DrawSession(seeded, rng=random.Random(1))
    for _ in range(10):
        _draw_once(session)
    before = sum(item.draw_count for item in seeded.list_people())
    status = session.reset()
    assert status.remaining == 52
    assert status.drawn == 0
    assert sum(item.draw_count for item in seeded.list_people()) == before
    assert status.cycle == 1


def test_weight_is_priority_not_frequency(db: Database) -> None:
    """权重 [1,1,1,9]：首位概率约 0.75，但整轮每人恰好一次。"""
    weights = [1, 1, 1, 9]
    for index, weight in enumerate(weights):
        db.add_person(f"p{index}", weight)

    first_hits: Counter[str] = Counter()
    trials = 6000
    for trial in range(trials):
        session = DrawSession(db, rng=random.Random(trial))
        first_hits[_draw_once(session)] += 1

    heavy = first_hits["p3"] / trials
    assert 0.71 <= heavy <= 0.79, f"期望约 0.75，实际 {heavy:.3f}"

    # 整轮统计：每人的次数必须完全相等
    session = DrawSession(db, rng=random.Random(99))
    round_names = [_draw_once(session) for _ in range(4)]
    assert sorted(Counter(round_names).values()) == [1, 1, 1, 1]


def test_equal_weights_first_pick_uniform(seeded: Database) -> None:
    hits: Counter[str] = Counter()
    trials = 2000
    for trial in range(trials):
        session = DrawSession(seeded, rng=random.Random(trial))
        hits[_draw_once(session)] += 1
    top = max(hits.values()) / trials
    low = min(hits.values()) / trials
    assert 0.010 <= low <= top <= 0.035, f"52 人时应接近 1/52，实际 {low:.3f}~{top:.3f}"


def test_all_zero_weights_fall_back_to_uniform() -> None:
    """权重全 0 只可能来自手改库；抽取必须退回均匀而不是崩。"""

    class FakeDb:
        def active_people(self) -> list[Person]:
            return [
                Person(id=1, name="甲", weight=0),
                Person(id=2, name="乙", weight=0),
            ]

        def list_people(self) -> list[object]:
            return []

        def get_cycle(self) -> int:
            return 1

        def bump_cycle(self) -> int:
            return 2

        def get_roster_version(self) -> int:
            return 0

        def record_draws(
            self, picks: list[tuple[int, str, int]], cycle: int
        ) -> None:
            self.calls = getattr(self, "calls", 0) + len(picks)

        def record_draw(self, person_id: int, name: str, weight: int, cycle: int) -> None:
            self.calls = getattr(self, "calls", 0) + 1

    fake = FakeDb()
    session = DrawSession(fake, rng=random.Random(3))  # type: ignore[arg-type]
    response = session.draw()
    assert response.ok and response.data is not None
    assert response.data.slots[0].name in {"甲", "乙"}


def test_inactive_never_drawn(db: Database) -> None:
    active = db.add_person("启用", 1).person
    inactive = db.add_person("停用", 1).person
    assert active.id is not None and inactive.id is not None
    db.set_active(inactive.id, False)
    session = DrawSession(db, rng=random.Random(5))
    for _ in range(20):
        assert _draw_once(session) == "启用"


def test_single_person_always_wins(db: Database) -> None:
    db.add_person("唯一", 1)
    session = DrawSession(db, rng=random.Random(11))
    response = session.draw()
    assert response.data is not None
    slot = response.data.slots[0]
    assert slot.name == "唯一"
    # 没有别的名字可作假名时返回空池，前端用占位符转；
    # 绝不能把赢家名字放进假名里——那会在转动中直接亮出结果。
    assert slot.decoys == []


def test_empty_roster_returns_error(db: Database) -> None:
    session = DrawSession(db)
    response = session.draw()
    assert response.ok is False
    assert response.error is not None
    assert response.error.code == "EMPTY_ROSTER"


def test_all_inactive_returns_error(db: Database) -> None:
    person = db.add_person("停用", 1).person
    assert person.id is not None
    db.set_active(person.id, False)
    session = DrawSession(db)
    response = session.draw()
    assert response.ok is False
    assert response.error is not None
    assert response.error.code == "EMPTY_ROSTER"


def test_decoys_never_contain_any_batch_winner(db: Database) -> None:
    """小名单时假名池会耗尽，但绝不能退化成「把赢家放进假名」——
    那会让本台转动中就亮出结果。宁可返回空池，前端用占位符转。"""
    for name in "ABC":
        db.add_person(name, 1)
    session = DrawSession(db, rng=random.Random(29))
    # 本轮只剩最后一个人时，另外两个已抽走、本批赢家又只有一个可选，
    # 假名池必然是空的。
    for _ in range(2):
        assert session.draw().ok
    last = session.draw()
    assert last.ok and last.data is not None
    slot = last.data.slots[0]
    assert slot.decoys == []
    assert slot.name not in slot.decoys


def test_decoys_exclude_already_drawn(seeded: Database) -> None:
    session = DrawSession(seeded, rng=random.Random(13))
    drawn: set[str] = set()
    for _ in range(20):
        response = session.draw()
        assert response.data is not None
        slot = response.data.slots[0]
        drawn.add(slot.name)
        assert not (set(slot.decoys) & drawn - {slot.name})


def test_result_is_json_serialisable(seeded: Database) -> None:
    session = DrawSession(seeded, rng=random.Random(17))
    response = session.draw()
    payload = response.model_dump(mode="json")
    dumped = json.dumps(payload, ensure_ascii=False)
    assert '"ok": true' in dumped or '"ok":true' in dumped
    status = session.status().model_dump(mode="json")
    json.dumps(status, ensure_ascii=False)


def test_replace_roster_mid_round_recycles_reused_ids(db: Database) -> None:
    """管理窗口「替换全部名单」后，SQLite 复用 rowid 不能让新人被整轮跳过。"""
    for name in "ABCDE":
        db.add_person(name, 1)
    session = DrawSession(db, rng=random.Random(23))
    for _ in range(2):
        _draw_once(session)

    # 替换后新人的 id 恰好落在旧 id 1..5 上，正是会撞上 _drawn 的情形
    db.import_people(list("VWXYZ"), [1] * 5, ImportMode.REPLACE, 1, True)
    assert [item.name for item in db.list_people()][:5] == list("VWXYZ")

    names = [_draw_once(session) for _ in range(5)]
    assert sorted(names) == list("VWXYZ"), "替换名单后新一轮里每人都该被点到一次"


def test_deleting_drawn_person_keeps_remaining_consistent(db: Database) -> None:
    """删掉本轮已抽中的人后，remaining 不能算成负数或和 status() 打架。"""
    for name in "ABC":
        db.add_person(name, 1)
    session = DrawSession(db, rng=random.Random(31))
    first = session.draw()
    assert first.ok and first.data is not None
    assert db.delete_person(first.data.slots[0].id) is True

    for _ in range(2):
        response = session.draw()
        assert response.ok and response.data is not None
        status = session.status()
        assert response.data.remaining == status.remaining, "两处 remaining 必须一致"
        assert response.data.remaining >= 0, "删人后 remaining 不能为负"


def test_draw_many_returns_distinct_names(seeded: Database) -> None:
    session = DrawSession(seeded, rng=random.Random(41))
    response = session.draw_many(3)
    assert response.ok and response.data is not None
    names = [slot.name for slot in response.data.slots]
    assert len(names) == 3
    assert len(set(names)) == 3, "同一批不能出现重名"
    assert response.data.remaining == 49
    assert response.data.auto_reset is False
    status = session.status()
    assert status.drawn == 3


def test_draw_many_clamps_to_remaining_without_reset(db: Database) -> None:
    """余量不足台数时只抽剩下的人，不为了凑数自动开新一轮。"""
    for name in "ABCDE":
        db.add_person(name, 1)
    session = DrawSession(db, rng=random.Random(43))
    first = session.draw_many(3)
    assert first.ok and first.data is not None
    first_names = {slot.name for slot in first.data.slots}
    assert len(first_names) == 3
    response = session.draw_many(5)
    assert response.ok and response.data is not None
    left = {slot.name for slot in response.data.slots}
    assert left == set("ABCDE") - first_names, "余量不足时只抽剩下的人"
    assert response.data.auto_reset is False
    assert response.data.cycle == 1
    assert response.data.remaining == 0


def test_draw_many_auto_resets_only_when_round_exhausted(db: Database) -> None:
    for name in "ABCD":
        db.add_person(name, 1)
    session = DrawSession(db, rng=random.Random(47))
    assert len(session.draw_many(4).data.slots) == 4  # type: ignore[union-attr]
    exhausted = session.draw_many(2)
    assert exhausted.ok and exhausted.data is not None
    assert exhausted.data.auto_reset is True
    assert exhausted.data.cycle == 2
    assert len(exhausted.data.slots) == 2
    assert exhausted.data.remaining == 2


def test_draw_many_decoys_exclude_batch_winners(seeded: Database) -> None:
    session = DrawSession(seeded, rng=random.Random(53))
    for _ in range(5):
        response = session.draw_many(4)
        assert response.ok and response.data is not None
        winners = {slot.name for slot in response.data.slots}
        for slot in response.data.slots:
            assert not (set(slot.decoys) & winners), "本批中奖者不能出现在任何一台的假名里"


def test_duplicate_names_never_share_a_batch(db: Database) -> None:
    """库里有同名两人（管理窗口只警告不阻止），同一批也只能出一个。"""
    for _ in range(3):
        db.add_person("同名", 1)
    for name in "甲乙丙":
        db.add_person(name, 1)
    session = DrawSession(db, rng=random.Random(59))
    response = session.draw_many(5)
    assert response.ok and response.data is not None
    names = [slot.name for slot in response.data.slots]
    assert len(names) == 4, "三个同名 + 三个不同名，本批最多 4 个不同姓名"
    assert len(set(names)) == len(names)
    assert names.count("同名") == 1


def test_draw_many_result_is_json_serialisable(seeded: Database) -> None:
    session = DrawSession(seeded, rng=random.Random(61))
    response = session.draw_many(9)
    assert response.ok and response.data is not None
    dumped = json.dumps(response.model_dump(mode="json"), ensure_ascii=False)
    assert '"slots"' in dumped

