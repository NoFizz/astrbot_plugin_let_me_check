"""转发消息检测与提取入口。

职责边界：
* :func:`detect_forward` —— 从事件消息链 / 原始消息中识别"这是一条转发"，
  并尽量把内联 payload 一并取出（内联优先，避免多余协议调用）。
* :func:`extract_messages` —— 交给 :class:`~.forward_resolver.ForwardResolver`
  展开成带层级与原因码的消息序列。

历史辅助函数（``_extract_image_url`` / ``_nodes_to_raw_messages`` 等）保留为
对外可测的薄封装，实际归一化逻辑在 :mod:`astrbot_plugin_let_me_check.forward_normalizer`。
"""

from __future__ import annotations

import json
from hashlib import md5

from astrbot.api import logger
import astrbot.api.message_components as Comp

from . import forward_normalizer as _norm
from .forward_resolver import ForwardResolver
from .models import (
    REASON_UNAVAILABLE,
    ForwardDetectResult,
    ForwardSource,
    ProcessingResult,
)

#: 单次协议读取超时（秒）；调用时读取，允许测试 monkeypatch
_GET_FORWARD_TIMEOUT = 30
#: 嵌套读取并发上限；main.py 也以它构造共享信号量
_NESTED_FETCH_CONCURRENCY = 8
#: 单次触发（可能包含多条 pending）请求的转发读取总次数上限
_MAX_FORWARD_FETCH = 32
#: 单棵树允许遍历的节点数上限
_MAX_TREE_NODES = 500

#: 内联 payload 无 id 时使用的前缀（此 id 不可用于协议读取）
_SYNTHETIC_ID_PREFIX = "inline_"


# ── 检测 ────────────────────────────────────────────────────────


def detect_forward(event) -> ForwardDetectResult | None:
    """检测事件是否携带合并转发消息。

    返回 ``None`` 表示没有；否则返回带 id / 内联 payload / 来源的检测结果。
    """
    if event is None:
        return None

    message_obj = getattr(event, "message_obj", None)
    chain = getattr(message_obj, "message", None)

    try:
        from_component = _detect_from_chain(chain)
        # 原始事件里常带更完整的内联 content（NapCat parseMultMsg 注入），
        # 组件对象（Comp.Forward 只有 id）会丢掉它——因此两边都看，优先用内联正文。
        from_raw = _detect_from_raw(getattr(message_obj, "raw_message", None))

        if from_component is not None and from_component.forward_payload is not None:
            return from_component
        if from_raw is not None and from_raw.forward_payload is not None:
            return ForwardDetectResult(
                forward_id=(
                    (from_component.forward_id if from_component else None)
                    or from_raw.forward_id
                ),
                forward_payload=from_raw.forward_payload,
                source=from_component.source if from_component else from_raw.source,
            )
        return from_component or from_raw
    except Exception as exc:  # noqa: BLE001 - 检测失败按"无转发"处理并记录
        logger.error(f"[让我康康] 检测转发消息失败: {type(exc).__name__}: {exc}")
        return None


def _detect_from_chain(chain) -> ForwardDetectResult | None:
    for segment in chain or []:
        result = _detect_from_segment(segment)
        if result is not None:
            return result
    return None


def _detect_from_segment(segment) -> ForwardDetectResult | None:
    if isinstance(segment, Comp.Forward):
        payload = _payload_from_segment(segment)
        forward_id = _norm.extract_forward_id(segment)
        if payload is not None:
            return ForwardDetectResult(
                forward_id=forward_id or _synthetic_id(payload),
                forward_payload=payload,
                source=ForwardSource.COMPONENT,
            )
        if forward_id:
            return ForwardDetectResult(
                forward_id=forward_id, forward_payload=None, source=ForwardSource.COMPONENT
            )
        return None

    if isinstance(segment, Comp.Nodes):
        nodes = getattr(segment, "nodes", None) or []
        payload = {"messages": _nodes_to_raw_messages(nodes)}
        # 真实 Comp.Nodes 没有协议 id：必须按规范化内容生成稳定本地键，
        # 否则同 umo 下所有 Nodes 共用 "None" 去重键，第二段不同正文会被误删。
        return ForwardDetectResult(
            forward_id=_synthetic_id(payload),
            forward_payload=payload,
            source=ForwardSource.NODES,
        )

    return None


def _detect_from_raw(raw_message) -> ForwardDetectResult | None:
    if not isinstance(raw_message, dict):
        return None
    chain = raw_message.get("message")
    if not isinstance(chain, list):
        return None

    for segment in chain:
        seg_type, data = _norm.parse_segment(segment)
        seg_type = _norm.normalize_type(seg_type)
        if seg_type == "forward":
            nodes = _norm.extract_nodes(data)
            forward_id = _norm.extract_forward_id(segment)
            if nodes:
                return ForwardDetectResult(
                    forward_id=forward_id or _synthetic_id({"messages": nodes}),
                    forward_payload={"messages": nodes},
                    source=ForwardSource.RAW,
                )
            if forward_id:
                return ForwardDetectResult(
                    forward_id=forward_id, forward_payload=None, source=ForwardSource.RAW
                )
        elif seg_type == "nodes":
            nodes = _norm.extract_nodes(data)
            if nodes:
                payload = {"messages": nodes}
                return ForwardDetectResult(
                    forward_id=_synthetic_id(payload),
                    forward_payload=payload,
                    source=ForwardSource.RAW,
                )
        elif seg_type == "node":
            # M5：顶层单个 OneBot ``type=node`` 也是受支持形态。整个 node 段
            # （含 nickname/sender 与 content 段列表）作为一个节点交给归一化展开。
            nodes = _norm.extract_nodes(data)
            if nodes:
                payload = {"messages": nodes}
                return ForwardDetectResult(
                    forward_id=_synthetic_id(payload),
                    forward_payload=payload,
                    source=ForwardSource.RAW,
                )
    return None


def _payload_from_segment(segment) -> dict | None:
    """从 ``Comp.Forward`` 上取内联 payload（``data`` 或 ``messages`` 属性）。"""
    data = getattr(segment, "data", None)
    if isinstance(data, dict):
        nodes = _norm.extract_nodes(data)
        if nodes:
            return {"messages": nodes}

    messages = getattr(segment, "messages", None)
    if isinstance(messages, list):
        nodes = _norm.extract_nodes(messages)
        if nodes:
            return {"messages": nodes}
    return None


def _synthetic_id(payload: dict) -> str:
    """为无 id 的内联 payload 生成稳定的合成 id（不用于协议读取）。"""
    try:
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        raw = repr(payload)
    return f"{_SYNTHETIC_ID_PREFIX}{md5(raw.encode('utf-8')).hexdigest()[:16]}"


# ── 提取 ────────────────────────────────────────────────────────


async def extract_messages(
    event,
    detect_result: ForwardDetectResult,
    max_messages: int = 200,
    parse_nested: bool = True,
    max_depth: int = 5,
    fetch_semaphore=None,
    fetch_counter: list[int] | None = None,
) -> ProcessingResult:
    """展开一条转发消息（含嵌套层）。

    Args:
        event: 消息事件（提供 ``bot`` 用于协议读取）。
        detect_result: :func:`detect_forward` 的结果。
        max_messages: 单棵树最多产出多少条消息。
        parse_nested: 是否展开嵌套转发；关闭时未展开层会留下可见原因码。
        max_depth: 嵌套深度上限（0 表示不展开任何子层）。
        fetch_semaphore: 跨 pending 共享的读取信号量。
        fetch_counter: 跨 pending 共享的读取次数计数器（长度 1 的 list）。

    Returns:
        :class:`ProcessingResult`；根级失败时 ``messages`` 为空且 ``reason`` 非空。
    """
    if detect_result is None:
        return ProcessingResult([], [], reason=REASON_UNAVAILABLE)

    resolver = ForwardResolver(
        client=getattr(event, "bot", None),
        max_depth=max_depth,
        max_messages=max_messages,
        max_nodes=_MAX_TREE_NODES,
        max_calls=_MAX_FORWARD_FETCH,
        timeout=_GET_FORWARD_TIMEOUT,
        semaphore=fetch_semaphore,
        fetch_counter=fetch_counter,
    )
    return await resolver.resolve(detect_result, parse_nested=parse_nested)


# ── 兼容旧接口的薄封装 ──────────────────────────────────────────


def _extract_sender_name(node) -> str:
    return _norm.node_sender(node)


def _extract_content_chain(node) -> list:
    return _norm.node_content(node)


def _parse_segment(segment) -> tuple[str, dict]:
    return _norm.parse_segment(segment)


def _extract_image_url(segment_or_data) -> str:
    return _norm.extract_image_url(segment_or_data)


def _extract_forward_id(segment_or_data) -> str:
    return _norm.extract_forward_id(segment_or_data)


def _extract_messages_from_forward_data(forward_data) -> list[dict]:
    return _norm.extract_nodes(forward_data)


def _nodes_to_raw_messages(nodes) -> list[dict]:
    """把 ``Comp.Nodes`` 的节点对象转成 OneBot 风格的节点 dict。"""
    return [_norm.to_raw_node(node) for node in (nodes or [])]
