"""出域剥离契约(正文不展示行内引用标记)。

背景:LLM 按 answer.j2 规则照常标注 [片段:N]/[实体:X],供 parse_cited_chunks
解析与命中统计;answer 返回前洗掉行内标记,正文干净——cited_chunks/sources
结构化字段不受影响(前端"已引用"徽标与参考文档清单仍可用)。
"""
from domains.knowledge_graph.retrieval import strip_citation_marks


def test_strip_citation_marks():
    t = ("CMA证书 231020341319 [片段:1]。依据 ISO/IEC 17025 [片段:2][片段:3],"
         "注册号 [实体:CNAS L0358]。无标记句。")
    out = strip_citation_marks(t)
    assert "[片段" not in out and "[实体" not in out
    assert "231020341319" in out and "无标记句" in out
    assert strip_citation_marks("") == ""
    assert strip_citation_marks(None) == ""
