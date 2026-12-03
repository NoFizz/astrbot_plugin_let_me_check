"""段/节点归一化：把 OneBot v11、NapCat 与 AstrBot 组件的多种形状收敛成一套 token。

本模块只做**无副作用**的纯函数转换，不发起任何协议调用，也不决定预算与降级策略
（那是 ``forward_resolver.py`` 的职责）。核心入口：

* :func:`parse_segment` —— 段 -> ``(type, data)``
* :func:`extract_nodes` —— 各种 payload 形状 -> ``list[dict]`` 节点
* :func:`tokens_for_node` —— 节点 -> 保序 token（文字/图片/视频/文件/载体）
* :func:`parse_card` —— ``com.tencent.multimsg`` ark 卡片 -> ``(是否合并转发, 摘要, resid)``
* :func:`content_digest` —— 节点骨架摘要，用于环检测
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

# 段类型别名：不同实现（OneBot/NapCat/AstrBot）用词不同
_TYPE_ALIASES = {
    "plain": "text",
    "string": "text",
    "textmessage": "text",
    "forward_msg": "forward",
    "forwardmessage": "forward",
    "multimsg": "forward",
    "node_list": "nodes",
    "nodes_list": "nodes",
}

#: 载体种类（供 resolver 决定展开策略）
CARRIER_INLINE = "forward-inline"  # 段自带 content/messages（M2 主通道）
CARRIER_NODES = "nodes"  # node/nodes 内联（M5）
CARRIER_ID = "forward-id"  # 仅 id，需要协议兜底（M3）
CARRIER_JSON_CARD = "json-card"  # com.tencent.multimsg ark 卡片（M4）
CARRIER_REPLY_FORWARD = "reply-forward"  # 引用消息里套转发（M7，不支持但可见）


@dataclass
class InlineCarrier:
    """消息内部引用的"另一棵转发树"，尚未展开。"""

    kind: str
    node_dicts: list[dict] = field(default_factory=list)
    resource_id: str = ""
    summary: str = ""
    resid: str = ""


@dataclass
class Token:
    """节点内容按出现顺序切出的最小单元。"""

    kind: str  # text | image | video | file | carrier
    text: str = ""
    url: str = ""
    carrier: InlineCarrier | None = None


# ── 段解析 ──────────────────────────────────────────────────────


def _field(segment, data: dict, *names: str):
    """依次在 data dict 与对象属性上取值，返回第一个非 None。"""
    for name in names:
        if isinstance(data, dict) and data.get(name) is not None:
            return data.get(name)
        value = getattr(segment, name, None)
        if value is not None:
            return value
    return None


def parse_segment(segment) -> tuple[str, dict]:
    """把单个消息段解析成 ``(type, data)``，容忍 dict / 字符串 / 组件对象。"""
    if isinstance(segment, str):
        return "text", {"text": segment}
    if isinstance(segment, dict):
        seg_type = segment.get("type") or segment.get("msg_type") or ""
        data = segment.get("data")
        if not isinstance(data, dict):
            data = {}
        # 少数实现把字段平铺在段上，合并进来但让 data 优先
        for key in ("text", "url", "file", "id", "resid", "content", "nodes", "data"):
            if key in segment and key not in data:
                data = {**data, key: segment[key]}
        return str(seg_type).lower(), data
    seg_type = getattr(segment, "type", None)
    if seg_type is None:
        seg_type = type(segment).__name__
    else:
        # 真实 AstrBot 组件是 ``ComponentType`` 枚举，``str()`` 会得到
        # ``"ComponentType.Plain"``；优先取枚举名，才能与段类型别名对上。
        seg_type = getattr(seg_type, "name", None) or str(seg_type)
    data = getattr(segment, "data", None)
    if not isinstance(data, dict):
        data = {}
    return str(seg_type).lower(), data


def normalize_type(seg_type: str) -> str:
    """统一段类型名（小写 + 别名折叠）。"""
    name = (seg_type or "").strip().lower()
    return _TYPE_ALIASES.get(name, name)


def _coerce(segment_or_data) -> tuple[object | None, dict]:
    """把"段或 data"统一成 ``(可选段对象, data dict)``。

    调用方常直接传 OneBot 段（``{"type": "image", "data": {...}}``）或已拆好的
    data（``{"url": ...}``），这里同时兼容两种形状。
    """
    if isinstance(segment_or_data, dict):
        if "type" in segment_or_data or "msg_type" in segment_or_data:
            data = segment_or_data.get("data")
            if not isinstance(data, dict):
                data = {
                    key: value
                    for key, value in segment_or_data.items()
                    if key not in ("type", "msg_type")
                }
            return None, data
        return None, segment_or_data
    segment = segment_or_data
    data = getattr(segment, "data", None)
    return segment, data if isinstance(data, dict) else {}


def extract_image_url(segment_or_data) -> str:
    """取出可用的 http(s) 图片地址；取不到返回空串。"""
    segment, data = _coerce(segment_or_data)
    for name in ("url", "source_url", "src", "origin", "origin_url", "file", "path"):
        value = _field(segment, data, name)
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value
    return ""


def extract_forward_id(segment_or_data) -> str:
    """取出转发资源 id（``id`` / ``resid`` / ``forward_id``）；取不到返回空串。"""
    segment, data = _coerce(segment_or_data)
    for name in ("id", "resid", "forward_id", "msg_id"):
        value = _field(segment, data, name)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


#: 节点（而不是消息段）通常携带的发送者/时间字段
_NODE_HINT_KEYS = (
    "sender",
    "nickname",
    "card",
    "user_id",
    "uin",
    "message_id",
    "time",
    "name",
)


def _is_segment_dict(item) -> bool:
    """OneBot 消息段：``{"type": ..., "data": {...}}``。"""
    return isinstance(item, dict) and "type" in item and isinstance(item.get("data"), dict)


def _node_chain(item):
    """节点自带的消息链列表（``content`` / ``message`` / ``raw_message``）。"""
    if not isinstance(item, dict):
        return None
    for key in ("content", "message", "raw_message"):
        value = item.get(key)
        if isinstance(value, list):
            return value
    return None


def _looks_like_node(item) -> bool:
    """判断一个 dict 是"节点"而不是"消息段"。

    OneBot 节点的 ``content`` 是**段列表**，而转发段的 ``data.content`` 是
    **节点列表**——两者都叫 content，只能靠内容项形状区分；否则会把段当成
    节点、静默丢掉正文。
    """
    if not isinstance(item, dict) or _is_segment_dict(item):
        return False
    chain = _node_chain(item)
    if chain is None:
        return False
    if any(key in item for key in _NODE_HINT_KEYS):
        return True
    children = [child for child in chain if isinstance(child, dict)]
    return bool(children) and not any(_looks_like_node(child) for child in children)


def extract_nodes(payload) -> list[dict]:
    """从各种 payload 形状里取出节点列表。

    支持：``list``、``{"messages": [...]}``、``{"message": [...]}``、
    ``{"nodes": [...]}``、单节点 dict、节点的 ``content`` 段列表（包成匿名
    节点），以及 ``{"data": {...}}`` 递归。
    """
    if payload is None:
        return []
    if isinstance(payload, list):
        items = [
            item if isinstance(item, dict) else to_raw_node(item) for item in payload
        ]
        items = [item for item in items if isinstance(item, dict)]
        if not items:
            return []
        nodes = [item for item in items if _looks_like_node(item)]
        if nodes:
            return nodes
        if all(_is_segment_dict(item) for item in items):
            # 段列表（OneBot node / 消息链）：包成一个匿名节点，正文不丢
            return [{"content": items}]
        return items
    if isinstance(payload, dict):
        if _looks_like_node(payload) and isinstance(payload.get("content"), list):
            return [payload]
        for key in ("messages", "message", "nodes", "node_list"):
            value = payload.get(key)
            if isinstance(value, list):
                return extract_nodes(value)
        value = payload.get("content")
        if isinstance(value, list):
            return extract_nodes(value)
        nested = payload.get("data")
        if isinstance(nested, dict) and nested is not payload:
            return extract_nodes(nested)
    return []


def node_sender(node: dict) -> str:
    """节点发送者昵称，缺省为"未知用户"。"""
    if not isinstance(node, dict):
        return "未知用户"
    sender = node.get("sender")
    if isinstance(sender, dict):
        for key in ("nickname", "card", "name"):
            value = sender.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    for key in ("nickname", "name", "sender_name"):
        value = node.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "未知用户"


def node_content(node: dict) -> list:
    """节点消息链（``content`` / ``message`` / ``raw_message``）。"""
    if not isinstance(node, dict):
        return []
    for key in ("content", "message", "raw_message"):
        value = node.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, str) and value:
            return [value]
    return []


# ── 组件 / 节点归一化 ───────────────────────────────────────────


def to_raw_segment(component) -> dict:
    """把 AstrBot 组件（或其嵌套结构）转成 OneBot 风格的段 dict。"""
    if isinstance(component, dict):
        return component
    seg_type, data = parse_segment(component)
    kind = normalize_type(seg_type)

    if kind == "text":
        value = _field(component, data, "text", "content")
        return {"type": "text", "data": {"text": "" if value is None else str(value)}}
    if kind in ("image", "video"):
        return {
            "type": kind,
            "data": {
                "url": extract_image_url(component),
                "file": str(_field(component, data, "file") or ""),
            },
        }
    if kind in ("file", "record"):
        return {
            "type": kind,
            "data": {
                "file": str(_field(component, data, "file", "name", "filename") or "")
            },
        }
    if kind == "forward":
        payload: dict = {"id": extract_forward_id(component)}
        inline = _nodes_from_segment(component, data)
        if inline:
            payload["messages"] = inline
        return {"type": "forward", "data": payload}
    if kind == "nodes":
        children = getattr(component, "nodes", None)
        if not isinstance(children, list):
            children = data.get("nodes") if isinstance(data, dict) else None
        return {
            "type": "nodes",
            "data": {"nodes": [to_raw_node(child) for child in (children or [])]},
        }
    if kind == "node":
        return {"type": "node", "data": to_raw_node(component)}
    if kind == "json":
        raw = data.get("data") if isinstance(data, dict) else None
        if raw is None:
            raw = data if isinstance(data, dict) and data else {}
        return {"type": "json", "data": {"data": raw}}
    if kind == "reply":
        return {
            "type": "reply",
            "data": {
                "id": str(_field(component, data, "id") or ""),
                "message_str": str(_field(component, data, "message_str", "text") or ""),
                "chain": [to_raw_segment(item) for item in _reply_chain(component, data)],
            },
        }
    return {"type": kind or "unknown", "data": data if isinstance(data, dict) else {}}


def to_raw_node(node) -> dict:
    """把 AstrBot ``Node`` / 任意节点对象转成 OneBot 风格节点 dict。"""
    if isinstance(node, dict):
        return node
    name = _field(node, {}, "name", "nickname", "card") or "未知用户"
    uin = _field(node, {}, "uin", "user_id") or ""
    chain = getattr(node, "content", None)
    if not isinstance(chain, list):
        chain = getattr(node, "message", None)
    if not isinstance(chain, list):
        chain = []
    return {
        "sender": {"nickname": str(name), "user_id": str(uin)},
        "nickname": str(name),
        "content": [to_raw_segment(component) for component in chain],
    }


# ── 卡片解析 ────────────────────────────────────────────────────


def parse_card(data: dict) -> tuple[bool, str, str] | None:
    """解析 json 段，返回 ``(是否合并转发卡片, 摘要, resid)``。

    只认 ``com.tencent.multimsg`` 或带 ``meta.detail.resid`` 的卡片；
    其他 json 卡片返回 ``None``（不得误标为转发降级）。
    """
    if not isinstance(data, dict):
        return None
    raw = data.get("data")
    if raw is None and ("app" in data or "meta" in data):
        # AstrBot ``Json(data=卡片dict)``：data 本身就是卡片对象
        raw = data
    if isinstance(raw, str):
        try:
            obj = json.loads(raw)
        except (TypeError, ValueError):
            return None
    elif isinstance(raw, dict):
        obj = raw
    else:
        return None
    if not isinstance(obj, dict):
        return None

    app = str(obj.get("app") or obj.get("appid") or "").lower()
    meta = obj.get("meta") if isinstance(obj.get("meta"), dict) else {}
    detail = meta.get("detail") if isinstance(meta.get("detail"), dict) else {}
    resid = str(detail.get("resid") or obj.get("resid") or "").strip()

    is_multimsg = "multimsg" in app or bool(resid)
    if not is_multimsg:
        return None

    summary_parts: list[str] = []
    news = detail.get("news")
    if isinstance(news, list):
        for item in news:
            if not isinstance(item, dict):
                continue
            text = item.get("text") or item.get("summary") or item.get("desc")
            if isinstance(text, str) and text.strip():
                summary_parts.append(text.strip())
    summary = " ".join(summary_parts)
    if not summary:
        for key in ("prompt", "summary", "desc", "title"):
            value = detail.get(key) or meta.get(key) or obj.get(key)
            if isinstance(value, str) and value.strip():
                summary = value.strip()
                break
    return True, summary, resid


# ── token 切分 ──────────────────────────────────────────────────


def _nodes_from_segment(segment, data: dict) -> list[dict]:
    """载体段内联出的节点列表（组件 ``.nodes`` 或 data 上的节点字段）。"""
    component_nodes = getattr(segment, "nodes", None)
    if isinstance(component_nodes, list) and component_nodes:
        return [to_raw_node(node) for node in component_nodes]
    if isinstance(data, dict):
        for key in ("messages", "message", "nodes", "node_list", "content"):
            value = data.get(key)
            if isinstance(value, list) and value:
                return extract_nodes(value)
    return []


def _reply_chain(segment, data: dict) -> list:
    chain = _field(segment, data, "chain", "content", "message")
    return chain if isinstance(chain, list) else []


def tokens_for_segment(segment) -> list[Token]:
    """把一个消息段转成 token 列表（保持原顺序）。"""
    seg_type, data = parse_segment(segment)
    seg_type = normalize_type(seg_type)

    if seg_type in ("text", "plain"):
        value = _field(segment, data, "text", "content")
        return [Token("text", text=value)] if isinstance(value, str) and value else []

    if seg_type == "image":
        return [Token("image", url=extract_image_url(segment))]

    if seg_type == "video":
        return [Token("video")]

    if seg_type in ("file", "record"):
        return [Token("file")]

    if seg_type == "forward":
        nodes = _nodes_from_segment(segment, data)
        forward_id = extract_forward_id(segment)
        if nodes:
            return [
                Token(
                    "carrier",
                    carrier=InlineCarrier(CARRIER_INLINE, node_dicts=nodes, resource_id=forward_id),
                )
            ]
        return [Token("carrier", carrier=InlineCarrier(CARRIER_ID, resource_id=forward_id))]

    if seg_type == "nodes":
        nodes = _nodes_from_segment(segment, data)
        if nodes:
            return [Token("carrier", carrier=InlineCarrier(CARRIER_NODES, node_dicts=nodes))]
        return []

    if seg_type == "node":
        # OneBot node 段：``data`` 本身就是节点（其 content 是段列表）；
        # AstrBot ``Comp.Node`` 则要从组件对象转换。
        if isinstance(data, dict) and isinstance(data.get("content"), list):
            node = data
        elif isinstance(segment, dict):
            node = None
        else:
            node = to_raw_node(segment)
        return [
            Token(
                "carrier",
                carrier=InlineCarrier(CARRIER_NODES, node_dicts=[node] if node else []),
            )
        ]

    if seg_type == "json":
        card = parse_card(data)
        if card is None:
            return []
        _is_multimsg, summary, resid = card
        return [
            Token(
                "carrier",
                carrier=InlineCarrier(
                    CARRIER_JSON_CARD, resource_id=resid, summary=summary, resid=resid
                ),
            )
        ]

    if seg_type == "reply":
        tokens: list[Token] = []
        # 不吞引用文本：引用内容本身是正文的一部分（M7）
        quote = _field(segment, data, "message_str", "text")
        if isinstance(quote, str) and quote.strip():
            tokens.append(Token("text", text=f"[引用] {quote.strip()}"))
        chain = _reply_chain(segment, data)
        if any(
            normalize_type(parse_segment(item)[0]) in ("forward", "nodes") for item in chain
        ):
            tokens.append(Token("carrier", carrier=InlineCarrier(CARRIER_REPLY_FORWARD)))
        return tokens

    # at/face/其他非正文段：不产生正文，避免噪音
    return []


def tokens_for_node(node: dict) -> list[Token]:
    """节点内所有段的 token 序列（保序）。"""
    tokens: list[Token] = []
    for segment in node_content(node):
        tokens.extend(tokens_for_segment(segment))
    return tokens


# ── 内容摘要（环检测）──────────────────────────────────────────


def _skeleton(nodes: list[dict], depth: int, max_depth: int = 6):
    if depth > max_depth:
        return "..."
    skeleton = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        segments = []
        for segment in node_content(node):
            seg_type, data = parse_segment(segment)
            seg_type = normalize_type(seg_type)
            if seg_type in ("text", "plain"):
                value = _field(segment, data, "text", "content")
                segments.append(["t", value if isinstance(value, str) else ""])
            elif seg_type == "image":
                segments.append(["i", extract_image_url(segment)])
            elif seg_type == "json":
                card = parse_card(data)
                segments.append(["c", card[2] if card else "json"])
            elif seg_type in ("forward", "nodes", "node"):
                if (
                    seg_type == "node"
                    and isinstance(data, dict)
                    and isinstance(data.get("content"), list)
                ):
                    child = [data]
                else:
                    child = _nodes_from_segment(segment, data)
                segments.append(
                    [
                        "f",
                        extract_forward_id(segment),
                        _skeleton(child, depth + 1, max_depth) if child else None,
                    ]
                )
        skeleton.append([node_sender(node), segments])
    return skeleton


def content_digest(nodes: list[dict]) -> str:
    """节点骨架的稳定摘要；无法序列化（如真环）时返回空串。"""
    try:
        payload = json.dumps(_skeleton(nodes, 0), ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return ""
    return hashlib.md5(payload.encode("utf-8")).hexdigest()[:16]
