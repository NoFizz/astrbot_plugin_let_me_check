"""t12 回归：无 id Nodes 稳定键、入口正文、超时可见降级、错误/取消传播。

四条对应 review-round-1 的 R1–R4：
- R1 真实 ``Comp.Nodes`` / raw nodes 无协议 id，必须按规范化内容生成稳定本地键；
  不同正文不碰撞、真正重复正常跳过、跨 umo 隔离、合成键永不出网。
- R2 外层提取超时/协议运行失败必须留下可见 ``#forward-unavailable``，正常条目保序，
  并清除去重允许重试；不得把编程错误或取消伪装成资源失败。
- R3 顶层 raw ``node`` 段要接上归一化展开，保留发送人与 depth 0/1/2 正文。
- R4 NameError/AttributeError/TypeError/AssertionError 与取消必须显式传到调用者。
"""

import asyncio
from types import SimpleNamespace

import pytest

from astrbot.api.message_components import Forward, Nodes, Text
from astrbot.api.provider import ProviderRequest
from astrbot_plugin_let_me_check import main as main_mod
from astrbot_plugin_let_me_check.main import let_me_check
from astrbot_plugin_let_me_check.parser import detect_forward


def make_plugin():
    config = {
        "group_chat": {"enable": True, "whitelist_enable": False, "whitelist": []},
        "private_chat": {"enable": True, "whitelist_enable": False, "whitelist": []},
        "max_messages": 200,
        "parse_nested_forward": True,
        "max_nested_depth": 5,
        "model_config": {
            "image_caption_concurrency": 5,
            "image_caption_prompt": "",
            "image_caption_enabled": True,
        },
    }
    return let_me_check(SimpleNamespace(), config)


def _text(value):
    return {"type": "text", "data": {"text": value}}


def _nodes_event(make_event, *markers, **kwargs):
    """构造带一个真实 ``Comp.Nodes`` 的消息（节点内容为唯一正文标记）。"""
    nodes = [
        SimpleNamespace(name=f"用户{i}", content=[_text(marker)])
        for i, marker in enumerate(markers)
    ]
    return make_event(segments=[Nodes(nodes=nodes)], **kwargs)


def _body(req):
    return "\n".join(
        getattr(part, "text", "") for part in req.extra_user_content_parts
    )


class _SlowBot:
    """协议调用慢于外层提取超时，用来触发可预期的 TimeoutError 降级。"""

    def __init__(self):
        self.api = self
        self.calls = []

    async def call_action(self, action, **params):
        self.calls.append((action, params))
        await asyncio.sleep(0.5)
        return {"messages": []}


class _BoomBot:
    """协议调用抛出明确编程错误。"""

    def __init__(self, exc):
        self.api = self
        self.exc = exc
        self.calls = []

    async def call_action(self, action, **params):
        self.calls.append((action, params))
        raise self.exc


# ─── R1：无 id Nodes 的稳定本地键 ─────────────────────────────


def test_nodes_carriers_get_distinct_stable_ids(make_event):
    d1 = detect_forward(_nodes_event(make_event, "R1-ALPHA"))
    d2 = detect_forward(_nodes_event(make_event, "R1-BETA"))
    d1_again = detect_forward(_nodes_event(make_event, "R1-ALPHA"))

    assert d1 is not None and d2 is not None and d1_again is not None
    assert d1.forward_id.startswith("inline_")
    assert d1.forward_id == d1_again.forward_id, "相同内容必须得到相同本地键"
    assert d1.forward_id != d2.forward_id, "不同正文不得碰撞"
    assert "R1-ALPHA" in str(d1.forward_payload)


def test_two_different_nodes_injected_into_one_request(make_event):
    """同 plugin/umo 两个不同真实 Nodes：两段正文都要进入 hook 注入体，且零协议调用。"""
    plugin = make_plugin()

    async def scenario():
        first = _nodes_event(make_event, "R1-FIRST-BODY")
        second = _nodes_event(make_event, "R1-SECOND-BODY")
        await plugin.on_message(first)
        await plugin.on_message(second)
        assert len(plugin._pending[first.unified_msg_origin]) == 2

        trigger = make_event(segments=[Text(text="看看")], umo=first.unified_msg_origin)
        req = ProviderRequest()
        await plugin.on_llm_request(trigger, req)
        body = _body(req)
        assert "R1-FIRST-BODY" in body
        assert "R1-SECOND-BODY" in body
        assert first.bot.calls == [] and second.bot.calls == []
        assert not plugin._pending.get(first.unified_msg_origin)

    asyncio.run(scenario())


def test_duplicate_nodes_message_skipped_without_exception(make_event):
    """真正重复的同内容 Nodes：正常跳过，不抛 TypeError，也不重复注入。"""
    plugin = make_plugin()

    async def scenario():
        first = _nodes_event(make_event, "R1-DUP-BODY")
        await plugin.on_message(first)
        duplicate = _nodes_event(make_event, "R1-DUP-BODY")
        await plugin.on_message(duplicate)  # 不应抛异常
        assert len(plugin._pending[first.unified_msg_origin]) == 1

        trigger = make_event(segments=[Text(text="看看")], umo=first.unified_msg_origin)
        req = ProviderRequest()
        await plugin.on_llm_request(trigger, req)
        assert _body(req).count("R1-DUP-BODY") == 1

    asyncio.run(scenario())


def test_nodes_dedup_isolated_across_umo(make_event):
    plugin = make_plugin()

    async def scenario():
        group_event = _nodes_event(
            make_event, "R1-UMO-BODY", umo="aiocqhttp:GroupMessage:111"
        )
        private_event = _nodes_event(
            make_event, "R1-UMO-BODY", umo="aiocqhttp:FriendMessage:222"
        )
        await plugin.on_message(group_event)
        await plugin.on_message(private_event)

        group_trigger = make_event(
            segments=[Text(text="看看")], umo="aiocqhttp:GroupMessage:111"
        )
        req_group = ProviderRequest()
        await plugin.on_llm_request(group_trigger, req_group)
        private_trigger = make_event(
            segments=[Text(text="看看")], umo="aiocqhttp:FriendMessage:222"
        )
        req_private = ProviderRequest()
        await plugin.on_llm_request(private_trigger, req_private)
        assert "R1-UMO-BODY" in _body(req_group)
        assert "R1-UMO-BODY" in _body(req_private)

    asyncio.run(scenario())


def test_raw_nodes_carrier_injected_and_never_fetched(make_event):
    raw = {
        "message": [
            {
                "type": "nodes",
                "data": {
                    "nodes": [
                        {"nickname": "原始节点", "content": [_text("R1-RAW-NODES")]}
                    ]
                },
            }
        ]
    }
    event = make_event(segments=[], raw_message=raw)
    detect = detect_forward(event)
    assert detect is not None
    assert detect.forward_id.startswith("inline_")

    plugin = make_plugin()

    async def scenario():
        await plugin.on_message(event)
        trigger = make_event(segments=[Text(text="看看")], umo=event.unified_msg_origin)
        req = ProviderRequest()
        await plugin.on_llm_request(trigger, req)
        assert "R1-RAW-NODES" in _body(req)
        assert event.bot.calls == []

    asyncio.run(scenario())


# ─── R3：顶层 raw node ────────────────────────────────────────


def test_top_level_raw_node_expands_three_levels_through_hooks(make_event):
    deep = {"nickname": "深层", "content": [_text("R3-DEEP")]}
    middle = {
        "nickname": "中层",
        "content": [_text("R3-MIDDLE"), {"type": "node", "data": deep}],
    }
    outer = {
        "type": "node",
        "data": {"nickname": "外层", "content": [_text("R3-OUTER"), {"type": "node", "data": middle}]},
    }
    event = make_event(segments=[], raw_message={"message": [outer]})

    detect = detect_forward(event)
    assert detect is not None
    assert detect.forward_id.startswith("inline_")
    assert detect.forward_payload is not None

    plugin = make_plugin()

    async def scenario():
        await plugin.on_message(event)
        trigger = make_event(segments=[Text(text="看看")], umo=event.unified_msg_origin)
        req = ProviderRequest()
        await plugin.on_llm_request(trigger, req)
        body = _body(req)
        assert body.index("R3-OUTER") < body.index("R3-MIDDLE") < body.index("R3-DEEP")
        assert "[层 1｜状态 ok]" in body
        assert "[层 2｜状态 ok]" in body
        assert "#forward-" not in body
        assert event.bot.calls == []

    asyncio.run(scenario())


# ─── R2：可预期失败的可见降级 ────────────────────────────────


def test_extract_timeout_is_visible_and_retryable(make_event, monkeypatch):
    monkeypatch.setattr(main_mod, "_EXTRACT_TIMEOUT", 0.05)
    plugin = make_plugin()

    async def scenario():
        event = make_event(segments=[Forward(id="slow-timeout-1")])
        event.bot = _SlowBot()
        await plugin.on_message(event)

        trigger = make_event(segments=[Text(text="看看")], umo=event.unified_msg_origin)
        req = ProviderRequest()
        await plugin.on_llm_request(trigger, req)
        body = _body(req)
        assert body.strip(), "全失败也必须留下可见说明，不能注入空正文"
        assert "#forward-unavailable" in body

        # 失败已清除去重：同一条消息可以重新暂存并重试
        await plugin.on_message(event)
        assert plugin._pending.get(event.unified_msg_origin)

    asyncio.run(scenario())


def test_timeout_failure_keeps_success_order(make_event, monkeypatch):
    monkeypatch.setattr(main_mod, "_EXTRACT_TIMEOUT", 0.05)
    plugin = make_plugin()

    async def scenario():
        ok_event = make_event(
            segments=[Forward(id="ok-order-1")],
            bot_payload={"messages": [{"sender": {"nickname": "甲"}, "content": [_text("R2-OK-BODY")]}]},
        )
        slow_event = make_event(segments=[Forward(id="slow-order-2")])
        slow_event.bot = _SlowBot()
        await plugin.on_message(ok_event)
        await plugin.on_message(slow_event)

        trigger = make_event(
            segments=[Text(text="看看")], umo=slow_event.unified_msg_origin
        )
        req = ProviderRequest()
        await plugin.on_llm_request(trigger, req)
        body = _body(req)
        assert "R2-OK-BODY" in body
        assert "#forward-unavailable" in body
        assert body.index("R2-OK-BODY") < body.index("#forward-unavailable")
        assert slow_event.bot.calls, "慢路径确实尝试过协议读取"

    asyncio.run(scenario())


# ─── R4：编程错误与取消显式传播 ──────────────────────────────


def test_programming_error_propagates_to_caller(make_event):
    plugin = make_plugin()

    async def scenario():
        event = make_event(segments=[Forward(id="boom-name-1")])
        event.bot = _BoomBot(NameError("_text_seg is not defined"))
        await plugin.on_message(event)
        trigger = make_event(segments=[Text(text="看看")], umo=event.unified_msg_origin)
        req = ProviderRequest()
        with pytest.raises(NameError):
            await plugin.on_llm_request(trigger, req)

    asyncio.run(scenario())


def test_cancellation_propagates_to_caller(make_event):
    plugin = make_plugin()

    async def scenario():
        event = make_event(segments=[Forward(id="cancel-1")])
        event.bot = _BoomBot(asyncio.CancelledError())
        await plugin.on_message(event)
        trigger = make_event(segments=[Text(text="看看")], umo=event.unified_msg_origin)
        req = ProviderRequest()
        with pytest.raises(asyncio.CancelledError):
            await plugin.on_llm_request(trigger, req)

    asyncio.run(scenario())
