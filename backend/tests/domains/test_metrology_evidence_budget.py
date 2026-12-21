"""场景判定路的证据可见性契约(2026-11-19 线上事故入库)。

事故:强检目录整表块 2735 字,"压力表"行在 1136 位,_linearize_chunks
旧 600 口径把它截掉 → 强检判定 uncertain。同病根还伤外部文件库(常规
块 target 1200 字 > 600)。契约:判定路与 KG 回答路共用同一预算口径
(allocate_evidence_caps,单一事实源),长块的关键内容必须进 prompt。
"""

from domains.knowledge_graph import retrieval
from domains.metrology_assistant.tools import assistant as mta


def _table_chunk(total=2735, marker_at=1136, marker="压力仪表"):
    """模拟强检目录整表块:单块 md 表格,关键行在 600 窗口之外。"""
    text = ["# 强检计量器具目录"]
    pos = len(text[0])
    while pos < total:
        row = "| 器具 | 周期检定 | 用于贸易结算 |"
        if pos < marker_at <= pos + len(row):
            pad = marker_at - pos - 1
            row = "| " + "。" * max(pad, 0) + f" {marker} | 周期检定 |"
        text.append(row)
        pos += len(row) + 1
    return "\n".join(text)


def test_linearize_chunks_keeps_tail_of_long_chunk():
    """长块 600 位之外的关键内容必须可见(事故直接复现)。"""
    chunk = {"docName": "强检目录.md", "text": _table_chunk()}
    out = mta._linearize_chunks([chunk])
    assert "压力仪表" in out  # 旧 600 口径下永远不可见
    assert "[片段:1]" in out  # 编号契约不变(conclusion 的 chunk_refs 依赖)


def test_linearize_chunks_single_source_with_kg_path():
    """判定路与 KG 回答路同源:同一批块,两路边吃到的正文一致。"""
    chunks = [{"docName": "d", "text": "句。" * 2500, "score": 0.9}]
    kg = retrieval.linearize_context({"chunks": chunks})["chunk_texts"][0]
    scenario = mta._linearize_chunks(chunks)
    assert scenario.replace("[片段:1] ", "") in kg  # 同一段正文,KG 路带〔d〕前缀


def test_linearize_chunks_budget_floor_keeps_entries():
    """总预算耗尽:条目保留不静默丢,退 600 保底(与 KG 路同语义)。"""
    chunks = [{"docName": "d", "text": "句。" * 2500} for _ in range(20)]
    out = mta._linearize_chunks(chunks)
    assert out.count("[片段:") == 20
