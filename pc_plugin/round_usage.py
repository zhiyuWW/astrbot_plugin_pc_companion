"""Read bounded request-level measurements; never select prompts or tool arguments."""
from contextlib import closing
from pathlib import Path
import sqlite3


def recent_rounds(plugin_root: Path, limit: int):
    # A custom plugin data root must never silently fall back to another host's DB.
    root = plugin_root.absolute()
    if root.name != "astrbot_plugin_pc_companion" or root.parent.name != "plugin_data":
        return None
    db = root.parent.parent / "data_v4.db"
    try:
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=.05)) as conn:
            rows = conn.execute("""
                SELECT created_at, json_array_length(payload,'$.message.tool_calls'),
                       CASE WHEN json_type(payload,'$.usage.input_tokens')='integer'
                            THEN json_extract(payload,'$.usage.input_tokens') END,
                       CASE WHEN json_type(payload,'$.usage.output_tokens')='integer'
                            THEN json_extract(payload,'$.usage.output_tokens') END
                FROM conversation_events WHERE rowid IN (
                    SELECT rowid FROM conversation_events ORDER BY rowid DESC LIMIT 512
                ) AND type='message.appended' AND EXISTS (
                    SELECT 1 FROM json_each(payload,'$.message.tool_calls') t
                    WHERE json_extract(t.value,'$.function.name') GLOB 'pc_*'
                ) ORDER BY rowid DESC LIMIT ?
            """, (max(1, min(200, int(limit))),)).fetchall()
    except sqlite3.Error:
        return None
    return [{"time": ts, "calls": n, "input": i, "output": o} for ts, n, i, o in rows]
