"""API 信封测试：不启动窗口，直接实例化两个 js_api 类。"""

import json
import random
from pathlib import Path

from callname.api import MainApi, ManageApi
from callname.db import Database
from callname.draw import DrawSession


def _assert_json(payload: object) -> dict[str, object]:
    dumped = json.dumps(payload, ensure_ascii=False)
    loaded = json.loads(dumped)
    assert isinstance(loaded, dict)
    return loaded


def test_main_flow_is_json_serialisable(db: Database) -> None:
    db.add_person("甲", 1)
    db.add_person("乙", 2)
    session = DrawSession(db, rng=random.Random(21))
    api = MainApi(session=session, db=db)

    status = _assert_json(api.status())
    assert status["ok"] is True
    assert status["data"]["active"] == 2  # type: ignore[index]

    drawn = _assert_json(api.draw())
    assert drawn["ok"] is True
    slots = drawn["data"]["slots"]  # type: ignore[index]
    assert isinstance(slots, list) and len(slots) == 1
    assert slots[0]["name"] in {"甲", "乙"}
    # 2 人名单里扣掉本批赢家还剩 1 个假名来源，必须真的填满 31 格；
    # 写成 `in {0, 31}` 会让「一个假名都没有」的回归蒙混过关。
    assert len(slots[0]["decoys"]) == 31
    assert slots[0]["name"] not in slots[0]["decoys"]

    reset = _assert_json(api.reset())
    assert reset["ok"] is True
    assert reset["data"]["remaining"] == 2  # type: ignore[index]


def test_draw_count_is_clamped(seeded: Database) -> None:
    api = MainApi(session=DrawSession(seeded, rng=random.Random(67)), db=seeded)
    payload = _assert_json(api.draw(99))
    assert payload["ok"] is True
    assert len(payload["data"]["slots"]) == 9  # type: ignore[index]

    api.reset()
    payload = _assert_json(api.draw(0))
    assert len(payload["data"]["slots"]) == 1  # type: ignore[index]


def test_draw_count_must_be_integer(seeded: Database) -> None:
    """桥上传小数不能静默截断：3.7 个台位是调用方的 bug，要报错而不是抽 3 个。"""
    api = MainApi(session=DrawSession(seeded, rng=random.Random(71)), db=seeded)

    fractional = _assert_json(api.draw(3.7))  # type: ignore[arg-type]
    assert fractional["ok"] is False
    assert fractional["error"]["code"] == "BAD_COUNT"  # type: ignore[index]

    # 整数值的 float 与数字字符串仍然接受（JS 的数字全是 float）
    assert _assert_json(api.draw(3.0))["ok"] is True  # type: ignore[arg-type]
    api.reset()
    assert _assert_json(api.draw("2"))["ok"] is True  # type: ignore[arg-type]


def test_draw_slots_must_be_integer(db: Database) -> None:
    api = MainApi(session=DrawSession(db), db=db)
    bad = _assert_json(api.set_draw_slots(2.5))  # type: ignore[arg-type]
    assert bad["ok"] is False
    assert bad["error"]["code"] == "BAD_SLOTS"  # type: ignore[index]
    assert _assert_json(api.get_settings())["data"]["draw_slots"] == 0  # type: ignore[index]


def test_main_empty_roster_envelope(db: Database) -> None:
    api = MainApi(session=DrawSession(db), db=db)
    payload = _assert_json(api.draw())
    assert payload["ok"] is False
    assert payload["error"]["code"] == "EMPTY_ROSTER"  # type: ignore[index]


def test_main_settings_roundtrip(db: Database) -> None:
    api = MainApi(session=DrawSession(db), db=db)
    assert _assert_json(api.get_settings())["data"] == {
        "draw_mode": "auto",
        "sound_enabled": True,
        "draw_slots": 0,
        "theme": "dark",
    }

    saved = _assert_json(api.set_draw_mode("manual"))
    assert saved["ok"] is True
    assert saved["data"] == {
        "draw_mode": "manual",
        "sound_enabled": True,
        "draw_slots": 0,
        "theme": "dark",
    }
    assert _assert_json(api.get_settings())["data"] == {
        "draw_mode": "manual",
        "sound_enabled": True,
        "draw_slots": 0,
        "theme": "dark",
    }

    bad = _assert_json(api.set_draw_mode("sometimes"))
    assert bad["ok"] is False
    assert bad["error"]["code"] == "BAD_MODE"  # type: ignore[index]
    assert _assert_json(api.get_settings())["data"] == {
        "draw_mode": "manual",
        "sound_enabled": True,
        "draw_slots": 0,
        "theme": "dark",
    }


def test_main_sound_toggle_roundtrip(db: Database) -> None:
    """静音开关与 draw_mode 一样走 meta 表，setter 要回完整设置快照。"""
    api = MainApi(session=DrawSession(db), db=db)
    assert _assert_json(api.get_settings())["data"] == {
        "draw_mode": "auto",
        "sound_enabled": True,
        "draw_slots": 0,
        "theme": "dark",
    }

    muted = _assert_json(api.set_sound_enabled(False))
    assert muted["ok"] is True
    assert muted["data"] == {
        "draw_mode": "auto",
        "sound_enabled": False,
        "draw_slots": 0,
        "theme": "dark",
    }
    assert _assert_json(api.get_settings())["data"] == {
        "draw_mode": "auto",
        "sound_enabled": False,
        "draw_slots": 0,
        "theme": "dark",
    }

    # 切模式不能把静音状态带回去
    _assert_json(api.set_draw_mode("manual"))
    assert _assert_json(api.get_settings())["data"] == {
        "draw_mode": "manual",
        "sound_enabled": False,
        "draw_slots": 0,
        "theme": "dark",
    }

    unmuted = _assert_json(api.set_sound_enabled(True))
    assert unmuted["data"] == {
        "draw_mode": "manual",
        "sound_enabled": True,
        "draw_slots": 0,
        "theme": "dark",
    }


def test_draw_slots_setting_roundtrip(db: Database) -> None:
    """台数上限：0 = 自动，1~9 固定；越界夹回，脏值不打断。"""
    api = MainApi(session=DrawSession(db), db=db)

    saved = _assert_json(api.set_draw_slots(4))
    assert saved["ok"] is True
    assert saved["data"]["draw_slots"] == 4  # type: ignore[index]
    assert _assert_json(api.get_settings())["data"]["draw_slots"] == 4  # type: ignore[index]

    # 越界夹回 0~9
    assert _assert_json(api.set_draw_slots(99))["data"]["draw_slots"] == 9  # type: ignore[index]
    assert _assert_json(api.set_draw_slots(-3))["data"]["draw_slots"] == 0  # type: ignore[index]

    # 桥上传来的非整数是用户可见的输入错误，不能落库
    _assert_json(api.set_draw_slots(3))
    bad = _assert_json(api.set_draw_slots("abc"))  # type: ignore[arg-type]
    assert bad["ok"] is False
    assert bad["error"]["code"] == "BAD_SLOTS"  # type: ignore[index]
    assert _assert_json(api.get_settings())["data"]["draw_slots"] == 3  # type: ignore[index]

    # 设台数不能动其它设置
    _assert_json(api.set_draw_mode("manual"))
    _assert_json(api.set_sound_enabled(False))
    snapshot = _assert_json(api.get_settings())["data"]
    assert snapshot == {
        "draw_mode": "manual",
        "sound_enabled": False,
        "draw_slots": 3,
        "theme": "dark",
    }

    # 手改库塞进脏值：回落到自动而不是崩在启动
    db.set_meta("draw_slots", "oops")
    assert _assert_json(api.get_settings())["data"]["draw_slots"] == 0  # type: ignore[index]


def test_theme_setting_roundtrip(db: Database) -> None:
    """亮暗主题与其它设置一样走 meta 表；非法值回 BAD_THEME 且不落库。"""
    api = MainApi(session=DrawSession(db), db=db)
    assert _assert_json(api.get_settings())["data"]["theme"] == "dark"  # type: ignore[index]

    saved = _assert_json(api.set_theme("light"))
    assert saved["ok"] is True
    assert saved["data"] == {
        "draw_mode": "auto",
        "sound_enabled": True,
        "draw_slots": 0,
        "theme": "light",
    }
    assert _assert_json(api.get_settings())["data"]["theme"] == "light"  # type: ignore[index]

    # 切主题不能把别的设置带回去
    _assert_json(api.set_sound_enabled(False))
    assert _assert_json(api.get_settings())["data"] == {
        "draw_mode": "auto",
        "sound_enabled": False,
        "draw_slots": 0,
        "theme": "light",
    }

    bad = _assert_json(api.set_theme("sepia"))
    assert bad["ok"] is False
    assert bad["error"]["code"] == "BAD_THEME"  # type: ignore[index]
    assert _assert_json(api.get_settings())["data"]["theme"] == "light"  # type: ignore[index]


def test_manage_crud_envelopes(manage_api: ManageApi) -> None:
    api = manage_api

    added = _assert_json(api.add_person("张三", 3))
    assert added["ok"] is True
    assert added["data"]["person"]["weight"] == 3  # type: ignore[index]
    pid = added["data"]["person"]["id"]  # type: ignore[index]

    listed = _assert_json(api.list_people())
    assert len(listed["data"]) == 1  # type: ignore[arg-type]

    updated = _assert_json(api.update_person(pid, {"weight": 7, "active": False}))
    assert updated["data"]["weight"] == 7  # type: ignore[index]
    assert updated["data"]["active"] is False  # type: ignore[index]

    active = _assert_json(api.set_active(pid, True))
    assert active["data"]["active"] is True  # type: ignore[index]

    deleted = _assert_json(api.delete_person(pid))
    assert deleted["data"]["deleted"] is True  # type: ignore[index]

    stats = _assert_json(api.stats())
    assert stats["data"]["total"] == 0  # type: ignore[index]


def test_manage_error_envelope(manage_api: ManageApi) -> None:
    api = manage_api
    payload = _assert_json(api.add_person("  ", 1))
    assert payload["ok"] is False
    assert payload["error"]["code"] == "BAD_NAME"  # type: ignore[index]

    weight = _assert_json(api.add_person("李四", 0))
    assert weight["error"]["code"] == "BAD_WEIGHT"  # type: ignore[index]

    missing = _assert_json(api.delete_person(9999))
    assert missing["ok"] is True
    assert missing["data"]["deleted"] is False  # type: ignore[index]


def test_bad_patch_payload_stays_in_envelope(manage_api: ManageApi, db: Database) -> None:
    """pydantic 校验失败也必须走统一信封，不能把 ValidationError 抛给桥。"""
    api = manage_api
    pid = db.add_person("张三", 1).person.id
    assert pid is not None

    bad_patches: list[dict[str, object]] = [
        {"weight": "abc"},
        {"name": 123},
        {"active": "maybe"},
    ]
    for patch in bad_patches:
        payload = _assert_json(api.update_person(pid, patch))
        assert payload["ok"] is False, patch
        assert payload["error"]["code"] == "BAD_PAYLOAD"  # type: ignore[index]
        assert payload["error"]["message"]  # type: ignore[index]


def test_manage_duplicate_warning(manage_api: ManageApi) -> None:
    api = manage_api
    api.add_person("张三", 1)
    payload = _assert_json(api.add_person("张三", 1))
    assert payload["data"]["warning"] == "DUPLICATE_NAME"  # type: ignore[index]


def test_manage_import_flow(manage_api: ManageApi, db: Database, tmp_path: Path) -> None:
    api = manage_api
    path = tmp_path / "roster.txt"
    path.write_text("张三\n李四\n", encoding="utf-8")

    preview = _assert_json(api.preview_import(str(path)))
    assert preview["ok"] is True
    assert preview["data"]["count"] == 2  # type: ignore[index]
    assert preview["data"]["db_dups"] == 0  # type: ignore[index]
    assert preview["data"]["unweighted"] == 2  # type: ignore[index]

    committed = _assert_json(api.commit_import(str(path), "merge", 3, True))
    assert committed["data"] == {"added": 2, "updated": 0, "skipped": 0}
    assert {person.weight for person in db.list_people()} == {3}, "txt 未写权重 → 默认权重"

    again = _assert_json(api.preview_import(str(path)))
    assert again["data"]["db_dups"] == 2  # type: ignore[index]


def test_import_keeps_explicit_weights_and_fills_default(manage_api: ManageApi, db: Database, tmp_path: Path) -> None:
    api = manage_api
    path = tmp_path / "mixed.yml"
    path.write_text("- name: 张三\n  weight: 5\n- name: 李四\n", encoding="utf-8")

    preview = _assert_json(api.preview_import(str(path)))
    assert preview["data"]["unweighted"] == 1  # type: ignore[index]

    _assert_json(api.commit_import(str(path), "merge", 2, True))
    weights = {person.name: person.weight for person in db.list_people()}
    assert weights == {"张三": 5, "李四": 2}


def test_pick_import_file_without_window(manage_api: ManageApi) -> None:
    api = manage_api
    payload = _assert_json(api.pick_import_file())
    assert payload["ok"] is False
    assert payload["error"]["code"] == "NO_WINDOW"  # type: ignore[index]
