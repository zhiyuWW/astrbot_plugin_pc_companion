"""Diagnostic only: temporary experience DB, no model, desktop input or live user data."""
import json
import tempfile
import time
from pathlib import Path

from pc_plugin import flow_kb
from pc_plugin.ops_store import OpsStore


def main():
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        flow_kb.bind(index=OpsStore(Path(tmp) / "probe.db"))
        try:
            def observe(stage, query):
                t = time.perf_counter()
                hits = flow_kb.recall(query, k=1)
                rows.append(dict(stage=stage, query=query,
                                 top=hits[0]["key"] if hits else None,
                                 latency_ms=round((time.perf_counter()-t)*1000, 3)))
            key = "pc_flow:微信/导出记录"
            observe("cold", "微信导出记录")
            flow_kb._persist(dict(key=key, title="微信导出记录", rev=1, ok=1,
                                  fail=0, trigger="微信导出记录", steps=[
                                      dict(label="点击微信记录菜单", ok=1, fail=0)],
                                  bans=[], states=[], notes=[], evidence=[], meta=None))
            for stage, query in [("repeat", "微信导出记录"), ("paraphrase", "把微信记录导出来"),
                                 ("transfer", "在浏览器导出记录"), ("negative", "微信别导出记录")]:
                observe(stage, query)
        finally:
            flow_kb.bind(index=None)
    print(json.dumps(rows, ensure_ascii=False))


if __name__ == "__main__":
    main()
