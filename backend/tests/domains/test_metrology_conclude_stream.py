"""强检结论卡流式打字机单测(2026-12-03)。

覆盖:
- _ConclusionStreamSplitter:分片喂入的字段级事件(decision 一次/
  conclusion+suggestion 增量/evidence 逐条)、逃逸序列安全边界、
  围栏/前导杂文本容错、跨 delta 的 evidence 对象
- compose_conclusion(emit=...):流式路产出合法结论 + conclusion_delta
  事件;流中断/最终 JSON 不合法自动回退同步 chat_json

契约:展示层尽力(conclusion_delta 只管快),数据层严格(最终以
_validate_conclusion 校验通过的结果为准)。
"""

import json

import pytest

from domains.metrology_assistant.tools import (
    assistant as mta,
)

CHUNKS = [{"text": "该器具列入《强检计量器具目录》", "chunkId": "doc#0"},
          {"text": "备用片段", "chunkId": "doc#1"}]


def _conclusion_obj():
    return {
        "decision": "not_mandatory",
        "conclusion": "竹木直尺不属于强制检定计量器具",
        "evidence": [
            {"text": "目录列出体温计、衡器等,未包含竹木直尺。", "chunk_refs": [1]},
            {"text": "补充依据第二片段。", "chunk_refs": [2]},
        ],
        "suggestion": "建议按使用需求校准或自行管理",
    }


def _feed_chunks(splitter, text, size):
    events = []
    for i in range(0, len(text), size):
        events.extend(splitter.feed(text[i : i + size]))
    return events


def _events_by_field(events, field):
    return [e for e in events if e.get("field") == field]


class TestSplitter:
    def test_streams_fields_across_tiny_chunks(self):
        text = json.dumps(_conclusion_obj(), ensure_ascii=False)
        splitter = mta._ConclusionStreamSplitter()
        events = _feed_chunks(splitter, text, 3)  # 3 字符一片,逼出跨片边界

        decisions = _events_by_field(events, "decision")
        assert len(decisions) == 1
        assert decisions[0]["value"] == "not_mandatory"

        conclusion = "".join(e["delta"] for e in _events_by_field(events, "conclusion"))
        assert conclusion == "竹木直尺不属于强制检定计量器具"

        suggestion = "".join(e["delta"] for e in _events_by_field(events, "suggestion"))
        assert suggestion == "建议按使用需求校准或自行管理"

        items = _events_by_field(events, "evidence_item")
        assert [e["index"] for e in items] == [0, 1]
        assert items[0]["item"]["chunk_refs"] == [1]
        assert items[1]["item"]["text"] == "补充依据第二片段。"

        # 事件顺序:decision 最先,两个 evidence_item 都在 suggestion 之前
        fields = [e["field"] for e in events]
        assert fields[0] == "decision"
        assert fields.index("suggestion") > fields.index("evidence_item")

    def test_ensure_ascii_escapes_never_corrupt_text(self):
        """\\uXXXX 转义拆在片中间:不得发出乱码,拼接结果须与原文一致。"""
        text = json.dumps(_conclusion_obj(), ensure_ascii=True)  # 中文全变 \uXXXX
        splitter = mta._ConclusionStreamSplitter()
        events = _feed_chunks(splitter, text, 2)
        conclusion = "".join(e["delta"] for e in _events_by_field(events, "conclusion"))
        assert conclusion == "竹木直尺不属于强制检定计量器具"

    def test_escaped_quote_split_across_chunks(self):
        """\\" 拆在片中间:扣住不发,最终拼接仍完整。"""
        obj = {
            "decision": "not_mandatory",
            "conclusion": '目录"未包含"竹木直尺',
            "evidence": [{"text": "依据", "chunk_refs": [1]}],
            "suggestion": "自行校准",
        }
        text = json.dumps(obj, ensure_ascii=False)
        splitter = mta._ConclusionStreamSplitter()
        events = _feed_chunks(splitter, text, 4)
        conclusion = "".join(e["delta"] for e in _events_by_field(events, "conclusion"))
        assert conclusion == '目录"未包含"竹木直尺'

    def test_tolerates_fence_and_prefix_noise(self):
        """去参降级成纯文本流时可能有围栏/前导杂文本:提取不受影响。"""
        text = "好的,以下是结果:\n```json\n" + json.dumps(_conclusion_obj(), ensure_ascii=False) + "\n```"
        splitter = mta._ConclusionStreamSplitter()
        events = _feed_chunks(splitter, text, 7)
        assert _events_by_field(events, "decision")[0]["value"] == "not_mandatory"

    def test_evidence_object_split_across_feeds_emits_once(self):
        """单个 evidence 对象拆在多个 delta 里:只发一次、内容完整。"""
        text = json.dumps(_conclusion_obj(), ensure_ascii=False)
        evidence_start = text.index('"evidence"')
        splitter = mta._ConclusionStreamSplitter()
        events1 = splitter.feed(text[:evidence_start])
        # 第一片在 evidence 数组中途截断(对象未闭合)
        events2 = splitter.feed(text[evidence_start : evidence_start + 40])
        events3 = splitter.feed(text[evidence_start + 40 :])
        assert _events_by_field(events1 + events2, "evidence_item") == []
        items = _events_by_field(events3, "evidence_item")
        assert [e["index"] for e in items] == [0, 1]
        assert items[0]["item"]["text"] == "目录列出体温计、衡器等,未包含竹木直尺。"

    def test_empty_feed_is_noop(self):
        splitter = mta._ConclusionStreamSplitter()
        assert splitter.feed("") == []
        assert splitter.feed(None) == []


class _StreamingLLM:
    """流式 FakeLLM:chat_stream 按 chunks 产出,chat_json 可注入行为。"""

    def __init__(self, stream_chunks, sync_conclusion=None, stream_error=None):
        self._chunks = stream_chunks
        self._sync = sync_conclusion
        self._error = stream_error
        self.stream_calls = []
        self.sync_calls = []

    def chat_stream(self, messages=None, temperature=None, conv_id=None, stage=None, **kw):
        self.stream_calls.append({"stage": stage, **kw})
        if self._error is not None:
            raise self._error
        yield from self._chunks

    def chat_json(self, messages=None, temperature=None, stage=None, conv_id=None, **kw):
        self.sync_calls.append(stage)
        if self._sync is None:
            raise AssertionError("不应回退同步路径")
        return self._sync


class TestComposeConclusionStreaming:
    def test_streaming_path_emits_and_validates(self):
        text = json.dumps(_conclusion_obj(), ensure_ascii=False)
        llm = _StreamingLLM([text[i : i + 12] for i in range(0, len(text), 12)])
        emitted = []  # 事件本体列表
        # 真实 ctx.emit 契约是 (kind, payload) 两参
        emit = lambda kind, event: emitted.append(event)  # noqa: E731

        answer = mta.compose_conclusion(
            llm, "竹木直尺", "", CHUNKS, "conv-1", "mandatory", emit=emit
        )

        assert answer["decision"] == "not_mandatory"
        assert llm.sync_calls == []  # 流式成功不回退同步
        assert llm.stream_calls[0]["stage"] == "assistant.conclude"
        assert llm.stream_calls[0]["response_format"] == {"type": "json_object"}
        fields = [e["field"] for e in emitted]
        assert fields[0] == "decision"
        assert "evidence_item" in fields

    def test_stream_error_falls_back_to_sync(self):
        answer_ok = _conclusion_obj()
        llm = _StreamingLLM([], sync_conclusion=answer_ok, stream_error=RuntimeError("连接中断"))

        answer = mta.compose_conclusion(
            llm, "压力表", "安全防护", CHUNKS, "conv-1", "mandatory", emit=lambda e: None
        )

        assert answer["decision"] == "not_mandatory"
        assert llm.sync_calls == ["assistant.conclude"]

    def test_stream_invalid_json_falls_back_to_sync(self):
        llm = _StreamingLLM(["这不是 JSON"], sync_conclusion=_conclusion_obj())

        answer = mta.compose_conclusion(
            llm, "压力表", "安全防护", CHUNKS, "conv-1", "mandatory", emit=lambda e: None
        )

        assert answer["decision"] == "not_mandatory"
        assert llm.sync_calls == ["assistant.conclude"]

    def test_no_emit_stays_sync(self):
        """emit 缺省(管理端/存量测试路径)必须走同步 chat_json。"""

        class SyncOnlyLLM:
            def __init__(self):
                self.called = False

            def chat_json(self, messages=None, temperature=None, stage=None, conv_id=None, **kw):
                self.called = True
                # 同步路只传 user 消息,JSON 强制指令由 client.chat_json 内部追加
                assert len(messages) == 1 and messages[0]["role"] == "user"
                return _conclusion_obj()

        llm = SyncOnlyLLM()
        answer = mta.compose_conclusion(llm, "压力表", "安全防护", CHUNKS, "conv-1", "mandatory")
        assert answer["decision"] == "not_mandatory"
        assert llm.called

    def test_variant_kind_streams_with_same_contract(self):
        """turnaround/qualification 变体走同一条流式路。"""
        obj = {
            "decision": "answered",
            "conclusion": "通常 5 个工作日",
            "evidence": [{"text": "依据", "chunk_refs": [1]}],
            "suggestion": "请以业务窗口为准",
        }
        text = json.dumps(obj, ensure_ascii=False)
        llm = _StreamingLLM([text])
        emitted = []
        emit = lambda kind, event: emitted.append(event)  # noqa: E731
        answer = mta.compose_conclusion(llm, "压力表", "", CHUNKS, "conv-1", "turnaround", emit=emit)
        assert answer["decision"] == "answered"
        assert emitted[0]["field"] == "decision"

    def test_stream_result_parsed_via_client_helper_when_plain_text(self):
        """去参降级的纯文本流(带围栏):走 client._parse_json_from_text 兜底。"""
        raw = "```json\n" + json.dumps(_conclusion_obj(), ensure_ascii=False) + "\n```"

        class PlainTextLLM(_StreamingLLM):
            def chat_stream(self, messages=None, temperature=None, conv_id=None, stage=None, **kw):
                # 模拟网关拒 response_format 后降级:围栏 + 杂文本
                yield from [raw]

            @staticmethod
            def _parse_json_from_text(text):
                start = text.index("{")
                end = text.rindex("}") + 1
                return json.loads(text[start:end])

        llm = PlainTextLLM([])
        answer = mta.compose_conclusion(
            llm, "竹木直尺", "", CHUNKS, "conv-1", "mandatory", emit=lambda kind, event: None
        )
        assert answer["decision"] == "not_mandatory"
        assert llm.sync_calls == []
