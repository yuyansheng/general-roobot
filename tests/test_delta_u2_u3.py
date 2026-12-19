"""增量验收：U2 关系表幂等迁移、U3 白名单默认全开放。"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

from modules.bot_core.memory.schema import migrate
from modules.bot_core.whitelist.manager import WhitelistManager


def test_u2_relations_migrate_preserves_direction_and_roles(tmp_path: Path) -> None:
    db = tmp_path / "old_memory.db"
    con = sqlite3.connect(str(db))
    con.execute(
        "CREATE TABLE relations(relation_id INTEGER PRIMARY KEY AUTOINCREMENT, persona_id TEXT NOT NULL, "
        "from_subject TEXT NOT NULL, to_subject TEXT NOT NULL, kind TEXT NOT NULL, weight REAL NOT NULL, "
        "source TEXT NOT NULL, ts REAL NOT NULL)"
    )
    con.execute(
        "INSERT INTO relations(persona_id, from_subject, to_subject, kind, weight, source, ts) "
        "VALUES ('p','qq:845269087','qq:2239330468','男女朋友',1.0,'seed',1.0)"
    )
    con.commit()
    migrate(con)
    cols = {row[1] for row in con.execute("PRAGMA table_info(relations)")}
    assert {"from_role", "to_role", "roles_json", "event_time"} <= cols
    row = con.execute(
        "SELECT from_subject, to_subject, kind, from_role, to_role FROM relations"
    ).fetchone()
    assert row[0] == "qq:845269087" and row[1] == "qq:2239330468"
    assert row[2] == "男女朋友"
    assert row[3] == "男女朋友" and row[4] == "男女朋友"
    # 幂等：再次迁移不报错、不丢数据
    migrate(con)
    assert con.execute("SELECT count(*) FROM relations").fetchone()[0] == 1
    con.close()


def test_u3_whitelist_defaults_open_without_rows(tmp_path: Path) -> None:
    manager = WhitelistManager(tmp_path / "whitelist.db")
    assert asyncio.run(manager.is_allowed("persona_x", "web_search", "qq:123")) is True
    manager.set("persona_x", "web_search", ["qq:999"], [])
    assert asyncio.run(manager.is_allowed("persona_x", "web_search", "qq:123")) is False
    assert asyncio.run(manager.is_allowed("persona_x", "web_search", "qq:999")) is True
