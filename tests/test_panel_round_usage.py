import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import main
from pc_plugin import panel_api


def test_response_reports_one_round_not_one_cost_per_tool():
    plugin = SimpleNamespace(_pc_audit=AsyncMock(), _uid=lambda e: "tester")
    star = SimpleNamespace(_pc_plugin=plugin)
    response = SimpleNamespace(tools_call_name=["pc_key", "pc_click"], usage=SimpleNamespace(input=50, output=7))
    asyncio.run(main.PcCompanionStar.on_llm_response(star, object(), response))
    row = panel_api._audit_item(plugin._pc_audit.await_args.kwargs)
    assert row["round_usage"] == {"input": 50, "output": 7}
    assert "pc_key" in row["summary"] and "pc_click" in row["summary"]
    response.usage = None
    asyncio.run(main.PcCompanionStar.on_llm_response(star, object(), response))
    assert plugin._pc_audit.await_count == 1
    assert panel_api._audit_item({"action":"click"}).get("round_usage") is None


def test_host_round_counts_once_and_does_not_expose_arguments(tmp_path):
    import sqlite3
    from pc_plugin.round_usage import recent_rounds
    root = tmp_path / "plugin_data" / "astrbot_plugin_pc_companion"
    db = tmp_path / "data_v4.db"
    assert recent_rounds(root, 10) is None and not db.exists()
    with sqlite3.connect(db) as conn:
        conn.execute("create table conversation_events(created_at text, type text, payload text)")
        for usage in ({}, {"input_tokens": 0, "output_tokens": 5}):
            payload = {"message": {"tool_calls": [{"function": {"name": n, "arguments": "private"}}
                       for n in ("pc_key", "pc_click")]}, "usage": usage}
            conn.execute("insert into conversation_events values('t','message.appended',?)", (json.dumps(payload),))
    assert recent_rounds(root, 10) == [
        {"time":"t","calls":2,"input":0,"output":5},
        {"time":"t","calls":2,"input":None,"output":None}]


def test_recent_audit_beyond_first_5000(tmp_path):
    p = tmp_path / "audit.jsonl"
    p.write_text("".join(json.dumps({"ts": i, "action": str(i)}) + "\n" for i in range(5100)))
    assert panel_api.read_audit_rows(p, 1)["rows"][0]["action"] == "5099"
