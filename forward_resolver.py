"""转发树展开器：把内联载体就地展开成带层级/状态的消息序列。

设计要点：

* **内联优先**：段自带 ``content``/``messages``（NapCat ``parseMultiMessageContent``）
  时纯内存递归，零协议调用（M2）。
* **有界兜底**：只有 id 的嵌套层才允许调用 ``get_forward_msg``，次数受共享预算限制，
  失败必须留下可见原因码（M3）。
* **不生吞编程错误**：``NameError``/``AttributeError``/``TypeError``/``AssertionError``
  等属于代码缺陷，必须向上抛出，不能被当成"资源不可读"。
* **顺序即插入顺序**：载体在其所在位置展开，前后文字各自成行（M6）。
"""

from __future__ import annotations

import asyncio

from astrbot.api import logger

from .forward_normalizer import (
    CARRIER_ID,
    CARRIER_INLINE,
    CARRIER_JSON_CARD,
    CARRIER_NODES,
    CARRIER_REPLY_FORWARD,
    InlineCarrier,
    content_digest,
    extract_nodes,
    node_sender,
    tokens_for_node,
)
from .models import (
    FILE_PLACEHOLDER,
    IMAGE_NO_URL_PLACEHOLDER,
    IMAGE_PLACEHOLDER,
    KIND_MARKER,
    KIND_MESSAGE,
    REASON_BUDGET,
    REASON_LOOP,
    REASON_UNAVAILABLE,
    REASON_UNSUPPORTED_CARRIER,
    STATUS_OK,
    VIDEO_PLACEHOLDER,
    ForwardDetectResult,
    ParsedMessage,
    ProcessingResult,
)

#: 内联 payload 的合成 id 前缀——这类 id 不可用于协议读取
SYNTHETIC_ID_PREFIX = "inline_"

#: 属于"代码缺陷"的异常：必须向上抛，不得被当作读取失败
_PROGRAMMING_ERRORS = (NameError, AttributeError, TypeError, AssertionError)

_REASON_STATUS = {
    REASON_UNAVAILABLE: "fallback-unavailable",
    REASON_BUDGET: "fallback-budget",
    REASON_LOOP: "fallback-loop",
    REASON_UNSUPPORTED_CARRIER: "unsupported-carrier",
}


class ForwardResolver:
    """单次转发树展开的上下文（一次 ``extract_messages`` 一个实例）。"""

    def __init__(
        self,
        *,
        client,
        max_depth: int = 5,
        max_messages: int = 200,
        max_nodes: int = 500,
        max_calls: int = 32,
        timeout: float = 30.0,
        semaphore: asyncio.Semaphore | None = None,
        fetch_counter: list[int] | None = None,
    ) -> None:
        self._client = client
        self._max_depth = max(0, int(max_depth))
        self._max_messages = max(1, int(max_messages))
        self._max_nodes = max(1, int(max_nodes))
        self._max_calls = max(0, int(max_calls))
        self._timeout = timeout
        self._semaphore = semaphore
        # 跨 pending 共享的读取次数计数器（单次触发全局 ≤ max_calls）
        self._fetch_counter = fetch_counter if fetch_counter is not None else [0]

        self._seen_ids: set[str] = set()  # 已取回/已展开的资源 id（跨树去重）
        self._node_path: set[int] = set()  # 当前祖先链上的节点列表对象 id（防真环）
        self._digest_path: set[str] = set()  # 当前祖先链上的内容摘要（防同构环）

        self._node_count = 0
        self._message_count = 0
        self._budget_marker_emitted = False

    # ── 对外入口 ────────────────────────────────────────────────

    async def resolve(
        self, detect: ForwardDetectResult, parse_nested: bool = True
    ) -> ProcessingResult:
        """展开检测结果，返回带层级/原因码的结果。"""
        payload_nodes = extract_nodes(detect.forward_payload) if detect.forward_payload else []

        if payload_nodes:
            messages = await self._walk_inline(payload_nodes, depth=0, parse_nested=parse_nested)
        else:
            forward_id = (detect.forward_id or "").strip()
            if not forward_id or forward_id.startswith(SYNTHETIC_ID_PREFIX):
                # 合成 id 只可能来自内联 payload；此处说明 payload 不可用
                return ProcessingResult([], [], reason=REASON_UNAVAILABLE)
            nodes = await self._fetch(forward_id)
            if not nodes:
                return ProcessingResult([], [], reason=REASON_UNAVAILABLE)
            messages = await self._walk_inline(nodes, depth=0, parse_nested=parse_nested)

        image_urls = [url for msg in messages for url in msg.image_urls]
        return ProcessingResult(messages, image_urls)

    # ── 读取 ────────────────────────────────────────────────────

    async def _fetch(self, forward_id: str) -> list[dict] | None:
        """按字符串 id 有界读取一次；失败返回 None（编程错误向上抛）。"""
        if self._fetch_counter[0] >= self._max_calls:
            logger.warning(
                f"[让我康康] 单次触发已达转发读取上限 {self._max_calls}，停止继续读取"
            )
            return None

        self._fetch_counter[0] += 1
        self._seen_ids.add(forward_id)

        client = self._client
        if client is None:
            logger.warning("[让我康康] 无可用协议端，无法读取转发资源")
            return None
        api = getattr(client, "api", client)
        call_action = getattr(api, "call_action", None)
        if not callable(call_action):
            logger.warning("[让我康康] 协议端不支持 call_action，无法读取转发资源")
            return None

        try:
            async def _call():
                return await call_action("get_forward_msg", id=forward_id)

            if self._semaphore is not None:
                async with self._semaphore:
                    raw = await asyncio.wait_for(_call(), timeout=self._timeout)
            else:
                raw = await asyncio.wait_for(_call(), timeout=self._timeout)
        except _PROGRAMMING_ERRORS:
            raise
        except Exception as exc:  # noqa: BLE001 - 协议错误按"不可读"降级，但必须可见
            logger.error(f"[让我康康] 获取合并转发失败: {type(exc).__name__}: {exc}")
            return None

        nodes = extract_nodes(raw)
        return nodes or None

    # ── 遍历 ────────────────────────────────────────────────────

    async def _walk_inline(
        self, nodes: list[dict], depth: int, parse_nested: bool
    ) -> list[ParsedMessage]:
        """顺序遍历一层节点，载体就地展开。"""
        out: list[ParsedMessage] = []
        self._node_path.add(id(nodes))

        try:
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                if self._node_count >= self._max_nodes or self._message_count >= self._max_messages:
                    out.append(
                        self._marker(
                            "[转发内容超出单次预算，后续内容已省略]",
                            REASON_BUDGET,
                            depth,
                        )
                    )
                    break

                self._node_count += 1
                sender = node_sender(node)
                buffer: list[str] = []
                images: list[str] = []
                has_video = False
                truncated = False

                for token in tokens_for_node(node):
                    if token.kind == "text":
                        buffer.append(token.text)
                    elif token.kind == "image":
                        if token.url:
                            images.append(token.url)
                            buffer.append(IMAGE_PLACEHOLDER)
                        else:
                            buffer.append(IMAGE_NO_URL_PLACEHOLDER)
                    elif token.kind == "video":
                        has_video = True
                        buffer.append(VIDEO_PLACEHOLDER)
                    elif token.kind == "file":
                        buffer.append(FILE_PLACEHOLDER)
                    elif token.kind == "carrier":
                        self._flush(out, sender, buffer, images, has_video, depth)
                        buffer, images, has_video = [], [], False

                        expanded = await self._expand_carrier(
                            token.carrier, depth, parse_nested
                        )
                        out.extend(expanded)

                        if self._message_count >= self._max_messages:
                            out.append(
                                self._marker(
                                    "[转发内容超出单次预算，后续内容已省略]",
                                    REASON_BUDGET,
                                    depth,
                                )
                            )
                            truncated = True
                            break

                if truncated:
                    break
                self._flush(out, sender, buffer, images, has_video, depth)
        finally:
            self._node_path.discard(id(nodes))

        return out

    def _flush(
        self,
        out: list[ParsedMessage],
        sender: str,
        buffer: list[str],
        images: list[str],
        has_video: bool,
        depth: int,
    ) -> None:
        """把累积的文字/图片落成一条消息（空内容不产生消息）。"""
        content = "".join(buffer).strip()
        if not content and not images and not has_video:
            return
        if self._message_count >= self._max_messages:
            # 预算耗尽时不得静默丢正文：留一条可见说明行（只留一次）
            if not self._budget_marker_emitted:
                self._budget_marker_emitted = True
                out.append(
                    self._marker(
                        "[转发内容超出单次预算，后续内容已省略]",
                        REASON_BUDGET,
                        depth,
                    )
                )
            return
        self._message_count += 1
        out.append(
            ParsedMessage(
                sender=sender,
                content=content,
                image_count=len(images),
                image_urls=list(images),
                has_video=has_video,
                depth=depth,
                status=STATUS_OK,
                kind=KIND_MESSAGE,
            )
        )

    # ── 载体展开 ────────────────────────────────────────────────

    async def _expand_carrier(
        self, carrier: InlineCarrier | None, parent_depth: int, parse_nested: bool
    ) -> list[ParsedMessage]:
        child_depth = parent_depth + 1

        if carrier is None:
            return [self._marker("[子转发未展开：载体信息缺失]", REASON_UNAVAILABLE, parent_depth)]

        if carrier.kind == CARRIER_JSON_CARD:
            label = carrier.summary or "合并转发卡片"
            marker = self._marker(
                f"[合并转发卡片未展开：{label}｜资源不可读]",
                REASON_UNSUPPORTED_CARRIER,
                parent_depth,
                detail=carrier.resid,
            )
            return [marker]

        if carrier.kind == CARRIER_REPLY_FORWARD:
            return [
                self._marker(
                    "[引用消息内的转发未展开]", REASON_UNSUPPORTED_CARRIER, parent_depth
                )
            ]

        if not parse_nested:
            return [
                self._marker(
                    "[子转发未展开：嵌套解析已关闭]", REASON_UNAVAILABLE, parent_depth
                )
            ]

        if child_depth > self._max_depth:
            return [
                self._marker(
                    f"[子转发未展开：已达深度上限 {self._max_depth} 层]",
                    REASON_BUDGET,
                    parent_depth,
                )
            ]

        if carrier.kind in (CARRIER_INLINE, CARRIER_NODES):
            nodes = carrier.node_dicts
            if not nodes:
                return [
                    self._marker(
                        "[子转发未展开：内联内容为空]", REASON_UNAVAILABLE, parent_depth
                    )
                ]
            if self._is_loop(nodes):
                return [
                    self._marker(
                        "[子转发未展开：检测到循环引用]", REASON_LOOP, parent_depth
                    )
                ]
            return await self._walk_child(nodes, child_depth, parse_nested)

        if carrier.kind == CARRIER_ID:
            forward_id = (carrier.resource_id or "").strip()
            if not forward_id or forward_id.startswith(SYNTHETIC_ID_PREFIX):
                return [
                    self._marker(
                        "[子转发未展开：资源不可读]", REASON_UNAVAILABLE, parent_depth
                    )
                ]
            if forward_id in self._seen_ids:
                return [
                    self._marker(
                        "[子转发未展开：检测到循环引用]", REASON_LOOP, parent_depth
                    )
                ]
            if self._fetch_counter[0] >= self._max_calls:
                return [
                    self._marker(
                        "[子转发未展开：已达单次读取次数上限]", REASON_BUDGET, parent_depth
                    )
                ]
            nodes = await self._fetch(forward_id)
            if not nodes:
                return [
                    self._marker(
                        "[子转发未展开：资源不可读]", REASON_UNAVAILABLE, parent_depth
                    )
                ]
            if self._is_loop(nodes):
                return [
                    self._marker(
                        "[子转发未展开：检测到循环引用]", REASON_LOOP, parent_depth
                    )
                ]
            return await self._walk_child(nodes, child_depth, parse_nested)

        return [
            self._marker(
                f"[子转发未展开：未知载体 {carrier.kind}]",
                REASON_UNSUPPORTED_CARRIER,
                parent_depth,
            )
        ]

    # ── 环检测 ──────────────────────────────────────────────────

    def _is_loop(self, nodes: list[dict]) -> bool:
        """检查待展开节点是否已出现在祖先链上（对象环或同构环）。"""
        if id(nodes) in self._node_path:
            return True
        digest = content_digest(nodes)
        return bool(digest) and digest in self._digest_path

    async def _walk_child(
        self, nodes: list[dict], depth: int, parse_nested: bool
    ) -> list[ParsedMessage]:
        """展开子层，并把其内容摘要登记到祖先链（结束即撤销）。"""
        digest = content_digest(nodes)
        if digest:
            self._digest_path.add(digest)
        try:
            return await self._walk_inline(nodes, depth, parse_nested)
        finally:
            if digest:
                self._digest_path.discard(digest)

    # ── 说明行 ──────────────────────────────────────────────────

    def _marker(
        self, text: str, reason: str, depth: int, detail: str = ""
    ) -> ParsedMessage:
        """生成一条失败/降级说明行：正文可见、带原因码、不冒充消息。"""
        code = reason
        if code and code not in text:
            text = f"{text} {code}".strip() if text else code
        return ParsedMessage(
            sender="",
            content=text,
            depth=depth,
            status=_REASON_STATUS.get(reason, "fallback"),
            kind=KIND_MARKER,
            detail=detail,
        )
