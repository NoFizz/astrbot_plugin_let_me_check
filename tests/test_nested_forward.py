"""多层嵌套转发解析回归（L0）。

这些用例覆盖旧实现只认顶层 payload / 内层 id 再取的局限：
丢弃 `data.content` 内联正文、忽略 json 卡片、无层级/原因码、且 `except Exception`
会把编程错误（NameError）当成"读取失败"吞掉。
"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from astrbot.api.message_components import Forward

import astrbot_plugin_let_me_check.parser as parser_mod

# 三个包的唯一标记：外 / 中 / 深
S_OUTER = "SENTINEL-OUTER-7f3a"
S_MIDDLE = "SENTINEL-MIDDLE-7f3a"
S_DEEP = "SENTINEL-DEEP-7f3a"


# ─── payload 构造辅助（OneBot v11 / NapCat 真实形状）────────────────


def _text(value):
    return {"type": "text", "data": {"text": value}}


def _node(name, content):
    return {"sender": {"nickname": name}, "content": content}


def _fwd_inline(fid, nodes):
    """嵌套 forward 段：自带内联 content（M2 主通道）。"""
    return {"type": "forward", "data": {"id": fid, "content": nodes}}


def _fwd_id(fid):
    """嵌套 forward 段：仅 id（M3 有界兜底）。"""
    return {"type": "forward", "data": {"id": fid}}


def _nodes_seg(nodes):
    """内联 nodes 载体（M5）。"""
    return {"type": "nodes", "data": {"nodes": nodes}}


def _json_card(summary, resid="1234567890123456789"):
    """com.tencent.multimsg ark 卡片被 NapCat 转成的 json 段（M4）。"""
    payload = {
        "app": "com.tencent.multimsg",
        "meta": {
            "detail": {
                "resid": resid,
                "news": [{"text": summary}],
                "prompt": "[合并转发]",
            }
        },
    }
    return {"type": "json", "data": {"data": json.dumps(payload, ensure_ascii=False)}}


def _three_level_payload():
    """外(0) → 中(1) → 深(2)，全部靠内联 content 传递。"""
    deep = [_node("深层", [_text(S_DEEP)])]
    middle = [_node("中层", [_text(S_MIDDLE), _fwd_inline("mid-1", deep)])]
    return {"messages": [_node("外层", [_text(S_OUTER), _fwd_inline("mid-1", middle)])]}


class RoutingBot:
    """按 get_forward_msg(id=...) 返回不同 payload 的协议端替身。"""

    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = []
        self.api = self

    async def call_action(self, action, **params):
        fid = str(params.get("id", ""))
        self.calls.append(fid)
        return self.mapping.get(fid)


class BoomBot:
    """call_action 抛编程错误（NameError），用于验证不被吞。"""

    def __init__(self):
        self.api = self

    async def call_action(self, action, **params):
        raise NameError("_text_seg is not defined")


def _extract(event, **kwargs):
    detect = parser_mod.detect_forward(event)
    assert detect is not None
    return asyncio.run(parser_mod.extract_messages(event, detect, **kwargs))


def _joined(result):
    return "\n".join(msg.content for msg in result.messages)


def _depth_of(result, sentinel):
    for msg in result.messages:
        if sentinel in msg.content:
            return msg.depth
    raise AssertionError(f"标记未出现在提取结果中: {sentinel}")


# ─── M2：内联 content 主通道 ──────────────────────────────────────


def test_three_level_inline_chain_exposes_all_sentinels(make_event):
    """外/中/深三标记必须同时进入提取结果，且层级分别为 0/1/2。"""
    event = make_event(segments=[Forward(data=_three_level_payload())])
    result = _extract(event)

    joined = _joined(result)
    for sentinel in (S_OUTER, S_MIDDLE, S_DEEP):
        assert sentinel in joined, f"内联递归未消费到: {sentinel}"
    assert _depth_of(result, S_OUTER) == 0
    assert _depth_of(result, S_MIDDLE) == 1
    assert _depth_of(result, S_DEEP) == 2
    # 支持形态不得用降级码冒充完成
    assert "#forward-unavailable" not in joined
    assert "#forward-unsupported-carrier" not in joined


def test_nested_inline_content_does_not_consume_fetch_budget(make_event):
    """M2 是纯内存递归：全部内联时不得产生额外协议调用。"""
    event = make_event(segments=[Forward(data=_three_level_payload())])
    result = _extract(event)
    assert S_DEEP in _joined(result)
    assert event.bot.calls == []


# ─── M3：仅 id 的有界兜底 ─────────────────────────────────────────


def test_id_only_nested_forward_uses_bounded_fallback(make_event):
    """仅 id 的嵌套层按字符串 id 有界取回，成功后同样给出层级。"""
    top = {
        "messages": [
            _node(
                "外层",
                [
                    _text(S_OUTER),
                    _fwd_id("m-2"),
                ],
            )
        ]
    }
    event = make_event(segments=[Forward(data=top)])
    event.bot = RoutingBot(
        {
            "m-2": {
                "messages": [
                    _node("中层", [_text(S_MIDDLE), _fwd_id("d-2")]),
                ]
            },
            "d-2": {"messages": [_node("深层", [_text(S_DEEP)])]},
        }
    )

    result = _extract(event)
    joined = _joined(result)
    for sentinel in (S_OUTER, S_MIDDLE, S_DEEP):
        assert sentinel in joined
    assert _depth_of(result, S_MIDDLE) == 1
    assert _depth_of(result, S_DEEP) == 2
    assert event.bot.calls == ["m-2", "d-2"]


def test_unreadable_id_only_nested_forward_is_visible(make_event):
    """取回失败必须留下可见原因码，不得静默丢段。"""
    top = {
        "messages": [
            _node("外层", [_text(S_OUTER), _fwd_id("gone-1")]),
        ]
    }
    event = make_event(segments=[Forward(data=top)])
    event.bot = RoutingBot({})  # 任何 id 都取不到

    result = _extract(event)
    joined = _joined(result)
    assert S_OUTER in joined
    assert "#forward-unavailable" in joined


# ─── M4：multimsg 卡片摘要可见 + 降级码 ──────────────────────────


def test_multimsg_card_shows_summary_and_reason(make_event):
    """json 卡片：摘要可见，且明确标注未展开。"""
    top = {
        "messages": [
            _node("外层", [_text(S_OUTER), _json_card("卡片摘要XYZ")]),
        ]
    }
    event = make_event(segments=[Forward(data=top)])
    result = _extract(event)
    joined = _joined(result)
    assert "卡片摘要XYZ" in joined, "卡片摘要不得随 json 段一起消失"
    assert "#forward-unsupported-carrier" in joined


def test_non_multimsg_json_is_not_marked_unsupported(make_event):
    """非合并转发卡片（普通 json）不应产生转发降级码。"""
    top = {"messages": [_node("外层", [_text(S_OUTER), _json_card("x", resid="")])]}
    raw = json.loads(top["messages"][0]["content"][1]["data"]["data"])
    raw["app"] = "com.tencent.miniapp_01"
    top["messages"][0]["content"][1]["data"]["data"] = json.dumps(raw, ensure_ascii=False)

    event = make_event(segments=[Forward(data=top)])
    joined = _joined(_extract(event))
    assert "#forward-unsupported-carrier" not in joined


# ─── M5：嵌套 node/nodes 内联是支持形态 ──────────────────────────


def test_nested_nodes_carrier_is_expanded(make_event):
    """嵌套层的 nodes 内联必须展开，而不是用降级码代替。"""
    top = {
        "messages": [
            _node("外层", [_text(S_OUTER), _nodes_seg([_node("内联", [_text(S_DEEP)])])]),
        ]
    }
    event = make_event(segments=[Forward(data=top)])
    result = _extract(event)
    joined = _joined(result)
    assert S_DEEP in joined
    assert _depth_of(result, S_DEEP) == 1
    assert "#forward-unsupported-carrier" not in joined


# ─── 深度 / 节点 / 循环预算 ──────────────────────────────────────


def test_depth_limit_marks_budget_visibly(make_event):
    """max_depth=1：深层不展开，但必须出现 #forward-budget。"""
    event = make_event(segments=[Forward(data=_three_level_payload())])
    result = _extract(event, max_depth=1)
    joined = _joined(result)
    assert S_OUTER in joined
    assert S_MIDDLE in joined
    assert S_DEEP not in joined, "max_depth=1 属预期截断，深层不应被展开"
    assert "#forward-budget" in joined


def test_loop_reference_marks_loop(make_event):
    """环引用被截断且留 #forward-loop，同一 id 只取一次。"""
    event = make_event(segments=[Forward(id="loop-1")])
    event.bot = RoutingBot(
        {
            "loop-1": {
                "messages": [
                    _node("循环", [_text("循环体"), _fwd_id("loop-1")]),
                ]
            }
        }
    )
    result = _extract(event)
    joined = _joined(result)
    assert "循环体" in joined
    assert "#forward-loop" in joined
    assert event.bot.calls == ["loop-1"]


def test_max_messages_truncation_marks_budget(make_event):
    """节点预算截断要可见，且保留的消息数量正确。"""
    nodes = [_node(f"U{i}", [_text(f"m{i}")]) for i in range(5)]
    event = make_event(segments=[Forward(data={"messages": nodes})])
    result = _extract(event, max_messages=2)

    real = [m for m in result.messages if m.kind == "message"]
    assert len(real) == 2
    joined = _joined(result)
    assert "#forward-budget" in joined


# ─── 顺序与混合内容 ─────────────────────────────────────────────


def test_inline_nested_content_keeps_position(make_event):
    """嵌套内容插入到所在段的位置，前后文字不丢、不换序。"""
    top = {
        "messages": [
            _node(
                "外层",
                [
                    _text("前段文字"),
                    _fwd_inline("mid-3", [_node("中层", [_text(S_MIDDLE)])]),
                    _text("后段文字"),
                ],
            )
        ]
    }
    event = make_event(segments=[Forward(data=top)])
    joined = _joined(_extract(event))
    assert joined.index("前段文字") < joined.index(S_MIDDLE) < joined.index("后段文字")


def test_image_inside_deep_layer_is_preserved(make_event):
    """深层图片占位与 URL 仍需保留，不得因嵌套丢图。"""
    image_url = "https://img.example.com/deep.jpg"
    deep = [
        _node(
            "深层",
            [
                _text(S_DEEP),
                {"type": "image", "data": {"url": image_url}},
            ],
        )
    ]
    middle = [_node("中层", [_text(S_MIDDLE), _fwd_inline("mid-4", deep)])]
    top = {"messages": [_node("外层", [_text(S_OUTER), _fwd_inline("mid-4", middle)])]}
    event = make_event(segments=[Forward(data=top)])
    result = _extract(event)

    assert image_url in result.image_urls
    deep_msg = next(m for m in result.messages if S_DEEP in m.content)
    assert deep_msg.image_count == 1
    assert "[图片]" in deep_msg.content


# ─── 失败可见：编程错误不得被吞 ─────────────────────────────────


def test_programming_error_is_not_swallowed(make_event):
    """NameError 等编程错误必须向上抛出，不得伪装成"资源不可读"。"""
    event = make_event(segments=[Forward(id="boom-1")])
    event.bot = BoomBot()
    with pytest.raises(NameError):
        _extract(event)


def test_inline_payload_from_raw_message_preferred_over_refetch(make_event):
    """组件层只有 id、原始事件带内联 content 时，必须用内联正文而不是再取一次。

    真实链路里 ``Comp.Forward`` 只保留 ``id``（pydantic 默认忽略额外字段），
    内联 content 在 ``message_obj.raw_message["message"]`` 中，忽略它就白白多打一次协议。
    """
    raw = {
        "message": [
            {
                "type": "forward",
                "data": {"id": "raw-inline-1", "content": _three_level_payload()["messages"]},
            }
        ]
    }
    event = make_event(segments=[Forward(id="raw-inline-1")], raw_message=raw)
    result = _extract(event)

    joined = _joined(result)
    for sentinel in (S_OUTER, S_MIDDLE, S_DEEP):
        assert sentinel in joined
    assert event.bot.calls == [], "内联正文可用时不应再发起 get_forward_msg"


def test_reply_quote_text_preserved(make_event):
    """M7：引用消息里的普通引用文本必须保留，不能被吞掉。"""
    reply = {
        "type": "reply",
        "data": {"id": "q-1", "message_str": "被引用的那句话", "chain": [_text("被引用的那句话")]},
    }
    event = make_event(segments=[Forward(data={"messages": [_node("A", [reply, _text("回复")])]})])
    joined = _joined(_extract(event))

    assert "被引用的那句话" in joined
    assert "#forward-unsupported-carrier" not in joined


def test_reply_with_forward_visible_not_swallowed(make_event):
    """M7：引用里再套转发不展开，但引用文本保留并给出明确原因码。"""
    reply = {
        "type": "reply",
        "data": {
            "id": "q-2",
            "message_str": "引用里带转发",
            "chain": [_text("引用里带转发"), {"type": "forward", "data": {"id": "quote-fwd-1"}}],
        },
    }
    event = make_event(segments=[Forward(data={"messages": [_node("A", [reply])]})])
    result = _extract(event)
    joined = _joined(result)

    assert "引用里带转发" in joined
    assert "#forward-unsupported-carrier" in joined
    # 引用内的转发不做协议展开，也不与 core 的 get_msg 重复膨胀
    assert event.bot.calls == []


# ─── V1/V2 回归：OneBot node 段与真实 Nodes 组件 ─────────────────


def test_onebot_node_segment_content_list_expands_three_levels(make_event):
    """V1：``type=node`` 段的 data.content 是**段列表**，不是节点列表。"""
    deep_seg = {"type": "node", "data": {"nickname": "深层", "content": [_text(S_DEEP)]}}
    middle_seg = {
        "type": "node",
        "data": {"nickname": "中层", "content": [_text(S_MIDDLE), deep_seg]},
    }
    outer = _node("外层", [_text(S_OUTER), middle_seg])
    raw = {"message": [{"type": "forward", "data": {"id": "raw-node", "content": [outer]}}]}

    event = make_event(raw_message=raw)
    result = _extract(event)
    joined = _joined(result)

    for sentinel in (S_OUTER, S_MIDDLE, S_DEEP):
        assert sentinel in joined, f"node 段链路丢失正文: {sentinel}"
    assert _depth_of(result, S_MIDDLE) == 1
    assert _depth_of(result, S_DEEP) == 2
    assert event.bot.calls == []


def test_nested_component_nodes_recursion(make_event):
    """V2：真实 ``Comp.Nodes/Node/Plain`` 组件的嵌套必须递归转换。"""
    from astrbot.api.message_components import Nodes

    deep = SimpleNamespace(
        type="Node", name="深层", uin="3", content=[SimpleNamespace(type="Plain", text=S_DEEP)]
    )
    middle = SimpleNamespace(
        type="Node",
        name="中层",
        uin="2",
        content=[SimpleNamespace(type="Plain", text=S_MIDDLE), SimpleNamespace(type="Nodes", nodes=[deep])],
    )
    outer = SimpleNamespace(
        type="Node",
        name="外层",
        uin="1",
        content=[SimpleNamespace(type="Plain", text=S_OUTER), SimpleNamespace(type="Nodes", nodes=[middle])],
    )

    event = make_event(segments=[Nodes(nodes=[outer])])
    result = _extract(event)
    joined = _joined(result)

    for sentinel in (S_OUTER, S_MIDDLE, S_DEEP):
        assert sentinel in joined, f"真实组件链路丢失正文: {sentinel}"
    assert _depth_of(result, S_MIDDLE) == 1
    assert _depth_of(result, S_DEEP) == 2
    assert "#forward-unavailable" not in joined


def test_component_enum_type_normalized_to_text():
    """``ComponentType.Plain`` 的 ``str()`` 是 ``ComponentType.Plain``，必须归一为 text。"""
    raw = parser_mod._nodes_to_raw_messages(
        [SimpleNamespace(type="Node", name="A", uin="1", content=[SimpleNamespace(type="Plain", text="hi")])]
    )
    assert raw[0]["content"][0] == {"type": "text", "data": {"text": "hi"}}


def test_extract_nodes_keeps_segment_list_as_anonymous_node():
    """段列表不能被当成节点列表丢弃，必须包成匿名节点保留正文。"""
    from astrbot_plugin_let_me_check import forward_normalizer as norm

    nodes = norm.extract_nodes([_text("hello")])
    assert len(nodes) == 1
    assert nodes[0]["content"][0] == _text("hello")


def test_extract_nodes_distinguishes_node_from_segment_list():
    from astrbot_plugin_let_me_check import forward_normalizer as norm

    node = {"sender": {"nickname": "A"}, "content": [_text("hi")]}
    assert norm.extract_nodes(node) == [node]
    assert norm.extract_nodes([node]) == [node]
    # 节点与段列表的 content 都是 list，必须靠形状区分
    assert norm._looks_like_node(node) is True
    assert norm._looks_like_node({"type": "node", "data": {"nickname": "A"}}) is False
