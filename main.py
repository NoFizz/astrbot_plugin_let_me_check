"""
让我康康 - AstrBot 合并转发消息智能分析插件

功能：
- 按需解析：收到合并转发消息仅暂存（零 Token 消耗），LLM 触发时统一解析注入
- 多层嵌套：内联 content 纯内存递归，仅 id 层走有界协议兜底
- 纯转发消息（私聊）不触发 LLM，等待用户后续消息一并解析
- 支持嵌套转发解析与图片内容转述（可开关）
- 群聊/私聊独立开关与白名单控制

作者: NoFizz
许可证: AGPL-3.0
"""

import asyncio
import hashlib
import time

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star

from .llm_service import LLMService, _provider_label
from .models import (
    DEFAULT_IMAGE_CAPTION_PROMPT,
    KIND_MARKER,
    REASON_ORDER_UNCERTAIN,
    REASON_TRUNCATED,
    REASON_UNAVAILABLE,
    ForwardDetectResult,
    ParsedMessage,
    ProcessingResult,
)
from .parser import _NESTED_FETCH_CONCURRENCY, detect_forward, extract_messages

# 平台适配检查
try:
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
        AiocqhttpMessageEvent,
    )

    IS_AIOCQHTTP = True
except ImportError:
    IS_AIOCQHTTP = False
    AiocqhttpMessageEvent = None

# 暂存队列常量（不进配置 schema）
_PENDING_MAX = 10  # 每会话暂存上限
_PENDING_TTL = 86400  # 暂存有效期 24h（秒）
_EXTRACT_TIMEOUT = 30  # 单条转发解析超时
_CAPTION_TIMEOUT = 120  # 图片转述超时
# 单次触发注入的总内容预算（内部常量，待实测后再考虑暴露为配置项）
_MAX_TOTAL_CHARS = 20000  # 合并文本总字符上限
_MAX_TOTAL_IMAGES = 20  # 直通/转述图片总数上限

# 明确属于程序缺陷的异常集合：必须向调用者显式失败，不能伪装成"资源不可读"。
_PROGRAMMING_ERRORS = (NameError, AttributeError, TypeError, AssertionError)


def _short_id(forward_id) -> str:
    """日志用短 id。防御 None/非字符串，避免日志切片本身抛错丢正文。"""
    if forward_id is None:
        return "<none>"
    text = str(forward_id)
    return text if len(text) <= 20 else f"{text[:20]}…"


def _apply_content_budget(
    messages: list[ParsedMessage],
    image_urls: list[str],
    max_chars: int,
    max_images: int,
) -> tuple[list[ParsedMessage], list[str], bool]:
    """按入队顺序应用总内容预算，返回 (保留消息, 保留图片URL, 是否截断)。

    字符预算按 sender + content 累计；图片预算按消息的 image_count 累计，
    图片 URL 与消息顺序对齐切分。字符超预算时后续消息整体截断；图片超预算
    只裁剪图片、**不丢正文**；首条即使单独超出字符预算也强制保留（保证注入
    非空）。

    Args:
        messages: 解析出的全部消息（已按入队顺序合并）
        image_urls: 与 messages 顺序对齐的扁平化图片 URL 列表
        max_chars: 总字符上限
        max_images: 总图片数上限

    Returns:
        (保留的消息列表, 保留的图片 URL 列表, 是否发生截断)
    """
    kept_messages: list[ParsedMessage] = []
    kept_urls: list[str] = []
    total_chars = 0
    total_images = 0
    url_idx = 0
    dropped = False
    for msg in messages:
        msg_urls = image_urls[url_idx : url_idx + msg.image_count]
        url_idx += msg.image_count
        msg_chars = len(msg.sender) + len(msg.content)
        if kept_messages and total_chars + msg_chars > max_chars:
            dropped = True
            break
        if kept_messages and total_images + msg.image_count > max_images:
            # 既有语义：非首条消息超出剩余图片预算时，其后按顺序整体截断
            dropped = True
            break
        # 首条不因图片超预算被丢弃：保留正文，只把注入图片裁到上限
        allowed_images = min(msg.image_count, max(0, max_images - total_images))
        if allowed_images < msg.image_count:
            dropped = True
        kept_messages.append(msg)
        kept_urls.extend(msg_urls[:allowed_images])
        total_chars += msg_chars
        total_images += allowed_images
    # 首条被强制保留、但单独超出字符预算：没有真正裁剪任何内容，也必须如实披露
    oversized_first = total_chars > max_chars
    return kept_messages, kept_urls, dropped or oversized_first


def _wrap_injected_text(merged_text: str) -> str:
    """把转发上下文包成注入到用户消息中的最终文本。

    单独成函数，便于 L1/L2 取证复用同一段包装逻辑，避免测试自造格式。
    """
    return f"<forwarded_message_context>\n{merged_text}\n</forwarded_message_context>"


def _has_mixed_forward_chain(event) -> bool:
    """消息链是否"转发 + 其他内容"混排（此时无法保证原始顺序，M6）。"""
    chain = getattr(getattr(event, "message_obj", None), "message", None) or []
    has_forward = False
    has_other = False
    for segment in chain:
        if isinstance(segment, (Comp.Forward, Comp.Nodes)):
            has_forward = True
        else:
            has_other = True
    return has_forward and has_other


class let_me_check(Star):
    """智能合并转发消息分析插件"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self._load_config()

        # 服务模块
        self._llm = LLMService(context, self.model_config)

        # 去重缓存
        self._dedup_cache: dict[str, float] = {}
        self._dedup_ttl = 3600
        self._dedup_max_size = 1024

        # 按需解析暂存队列: umo -> [(event, detect_result, timestamp)]
        self._pending: dict[
            str, list[tuple[AstrMessageEvent, ForwardDetectResult, float]]
        ] = {}

    def _load_config(self):
        """加载配置项。

        对运行时类型与范围做防御性校验（用户配置可能被迁移、手工编辑污染），
        非法值回退默认值并记 warning，保证下游比较/字符串操作不抛异常。
        """
        self.group_chat = self.config.get("group_chat", {})
        self.private_chat = self.config.get("private_chat", {})
        self.max_messages = self._clamp_int(
            self.config.get("max_messages", 200), default=200, minimum=1, maximum=2000
        )
        raw_nested = self.config.get("parse_nested_forward", True)
        if not isinstance(raw_nested, bool):
            logger.warning(
                f"[让我康康] parse_nested_forward 配置值 {raw_nested!r} 不是布尔值，已回退为 True"
            )
            raw_nested = True
        self.parse_nested_forward = raw_nested
        self.max_nested_depth = self._clamp_int(
            self.config.get("max_nested_depth", 5), default=5, minimum=0, maximum=10
        )
        self.model_config = self._load_model_config()

    def _clamp_int(self, value, default: int, minimum: int, maximum: int) -> int:
        """将配置值安全转换为 int 并裁剪到 [minimum, maximum]，失败时回退默认值。"""
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            logger.warning(
                f"[让我康康] 配置值 {value!r} 不是整数，已回退到默认值 {default}"
            )
            return default
        if parsed < minimum or parsed > maximum:
            logger.warning(
                f"[让我康康] 配置值 {value!r} 超出范围 [{minimum}, {maximum}]，已裁剪"
            )
            return max(minimum, min(maximum, parsed))
        return parsed

    def _load_model_config(self) -> dict:
        """读取模型配置，保证结构为 dict 且字符串项类型正确。"""
        raw = self.config.get("model_config", {})
        if not isinstance(raw, dict):
            logger.warning(
                f"[让我康康] model_config 配置值 {raw!r} 不是对象，已回退为空"
            )
            raw = {}
        mc = dict(raw)
        for key in ("image_caption_provider_id", "image_caption_prompt"):
            if not isinstance(mc.get(key), str):
                logger.warning(
                    f"[让我康康] model_config.{key} 配置值 {mc.get(key)!r} 不是字符串，已回退为空"
                )
                mc[key] = ""
        return mc

    # ─── 事件处理 ─────────────────────────────────────────────

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
        """主管道 LLM 请求钩子：按需解析暂存的转发消息。

        纯转发消息（消息链中仅含 Forward/Nodes）调用 event.stop_event()
        吞掉本次 LLM 调用——该转发已在 on_message 中入队，等待后续消息触发。
        含实质内容的消息（文本/图片/At 等）取出该会话全部暂存，
        逐条解析后合并注入请求，并将合并文本写入会话历史。
        """
        if not IS_AIOCQHTTP or not isinstance(event, AiocqhttpMessageEvent):
            return

        umo = event.unified_msg_origin
        is_group = bool(event.get_group_id())

        if not self._is_enabled_for_chat(umo, is_group):
            return

        # 纯转发：中止本次 LLM 调用，转发已由 on_message 入队
        if self._is_pure_forward(event):
            event.stop_event()
            logger.info("[让我康康] 纯转发消息，中止本次 LLM 调用（等待后续消息触发）")
            return

        # 有实质内容 → 触发解析：取出全部暂存
        pending = self._drain_pending(umo)
        if not pending:
            return

        (
            merged_text,
            direct_image_urls,
            caption_label,
            caption_count,
        ) = await self._process_pending(umo, pending)
        if not merged_text:
            logger.error("[让我康康] 全部暂存转发解析失败，跳过注入")
            return

        from astrbot.core.agent.message import ImageURLPart, TextPart

        # 注入：
        # - 文字 part 不标 temp：AstrBot 在 LLM 完成后整体保存本轮历史时，
        #   会过滤 _no_save 内容并保留其余内容——转发文本随用户消息持久化，
        #   即 README 承诺的"会话记忆"（Core 保存时机晚于插件侧任何写入，
        #   插件自行写库会被其整体覆写，故不再使用 write_forward_pair）。
        # - 图片 part 标 temp：直通图片 URL 仅本次请求可见，不写入历史
        #   （避免历史膨胀与后续请求重复下载）。
        # 文字与图片同请求注入，一并交给主管道模型解析（不分开调用）
        req.extra_user_content_parts.append(
            TextPart(text=_wrap_injected_text(merged_text))
        )
        # 图片直通：当前对话模型支持图片输入时，图片原生随请求发给模型（无需转述）
        for url in direct_image_urls:
            req.extra_user_content_parts.append(
                ImageURLPart(image_url=ImageURLPart.ImageURL(url=url)).mark_as_temp()
            )

        # 合并注入日志：一次触发只输出一条；标注解析模型全名
        chat_label = ""
        try:
            chat_provider = await self.context.get_using_provider_async(umo=umo)
            if chat_provider:
                chat_label = _provider_label(chat_provider)
        except Exception as e:
            logger.warning(f"[让我康康] 获取当前对话模型失败: {type(e).__name__}: {e}")

        n_text = len(pending)
        if direct_image_urls:
            # 图片直通：文字与图片均由同一对话模型解析
            logger.info(
                f"[让我康康] 已注入转发上下文（文字 {n_text} 段 + 图片 {len(direct_image_urls)} 张）"
                f"| 解析模型: {chat_label or '未知'}"
            )
        elif caption_label:
            # 图片转述：文字由对话模型解析，图片由转述模型描述
            logger.info(
                f"[让我康康] 已注入转发上下文（文字 {n_text} 段 + 图片转述 {caption_count} 张）"
                f"| 文字: {chat_label or '未知'} / 图片: {caption_label}"
            )
        else:
            logger.info(
                f"[让我康康] 已注入转发上下文（文字 {n_text} 段）| 解析模型: {chat_label or '未知'}"
            )

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        """消息处理器 - 检测合并转发消息并暂存（不解析，零 Token 消耗）"""
        if not IS_AIOCQHTTP or not isinstance(event, AiocqhttpMessageEvent):
            return

        umo = event.unified_msg_origin
        is_group = bool(event.get_group_id())

        if not self._is_enabled_for_chat(umo, is_group):
            return

        # 检测转发消息
        detect_result = detect_forward(event)
        if not detect_result:
            return

        # 去重检查
        if self._check_dedup(detect_result.forward_id, umo):
            logger.debug(
                f"[让我康康] 消息已处理过，跳过: {_short_id(detect_result.forward_id)}"
            )
            return

        # 仅暂存（不解析），等待 LLM 触发时统一解析
        self._enqueue_pending(umo, event, detect_result)
        logger.info(
            f"[让我康康] 检测到转发消息，已暂存 | id={detect_result.forward_id} | 来源={detect_result.source.value}"
        )

    # ─── 暂存队列 ─────────────────────────────────────────────

    def _enqueue_pending(self, umo: str, event, detect_result):
        """将转发暂存到会话队列，超限时淘汰最旧条目（FIFO）"""
        self._cleanup_expired_pending(umo)
        queue = self._pending.setdefault(umo, [])
        queue.append((event, detect_result, time.monotonic()))
        if len(queue) > _PENDING_MAX:
            dropped = queue.pop(0)
            self._remove_dedup(dropped[1].forward_id, umo)
            logger.debug(
                f"[让我康康] 暂存队列超限，淘汰最旧条目: {_short_id(dropped[1].forward_id)}"
            )

    def _cleanup_expired_pending(self, umo: str):
        """惰性清理过期暂存条目（TTL 24h）"""
        queue = self._pending.get(umo)
        if not queue:
            return
        now = time.monotonic()
        expired = [i for i, (_, _, ts) in enumerate(queue) if now - ts > _PENDING_TTL]
        for i in reversed(expired):
            self._remove_dedup(queue[i][1].forward_id, umo)
            queue.pop(i)
        if not queue:
            self._pending.pop(umo, None)

    def _drain_pending(self, umo: str) -> list:
        """取出并清空该会话的全部暂存条目"""
        self._cleanup_expired_pending(umo)
        return self._pending.pop(umo, [])

    def _is_pure_forward(self, event) -> bool:
        """判断当前消息是否为纯转发（消息链中仅含 Forward/Nodes 组件）。

        含任一非转发组件（text/image/at/reply 等）即视为含实质内容。
        """
        chain = getattr(event.message_obj, "message", None)
        if not chain:
            return False
        return all(isinstance(seg, (Comp.Forward, Comp.Nodes)) for seg in chain)

    # ─── 按需解析 ─────────────────────────────────────────────

    async def _process_pending(
        self, umo: str, pending: list
    ) -> tuple[str | None, list[str], str | None, int]:
        """逐条解析暂存转发并合并为注入文本。

        单条失败/为空：跳过该条并 _remove_dedup（允许重试），继续其余。
        全部失败：返回 (None, [], None, 0)（纯转发场景已在 on_llm_request 顶部吞掉）。
        多条合并后按总内容预算（_MAX_TOTAL_CHARS/_MAX_TOTAL_IMAGES）截断，
        截断时在文本末尾追加固定"[内容已截断…]"标记。

        Args:
            umo: 统一消息来源标识
            pending: _drain_pending 返回的暂存条目列表

        Returns:
            (合并后的用户消息文本, 直通图片 URL 列表, 图片转述模型全名, 转述图片张数)；
            全部失败时返回 (None, [], None, 0)
        """
        if not pending:
            return None, [], None, 0

        all_messages: list[ParsedMessage] = []
        all_image_urls: list[str] = []
        any_success = False

        # 同一批次的全部转发共享同一个协议拉取信号量与读取次数预算：
        # 否则每条 pending 各自新建 Semaphore(8)，并行时会把嵌套并发上限放大 N 倍；
        # 读取次数若不共享，10 条 pending 各自 32 次会放大成 320 次。
        fetch_semaphore = asyncio.Semaphore(_NESTED_FETCH_CONCURRENCY)
        fetch_counter = [0]
        tasks = [
            asyncio.wait_for(
                extract_messages(
                    entry_event,
                    detect_result,
                    max_messages=self.max_messages,
                    parse_nested=self.parse_nested_forward,
                    max_depth=self.max_nested_depth,
                    fetch_semaphore=fetch_semaphore,
                    fetch_counter=fetch_counter,
                ),
                timeout=_EXTRACT_TIMEOUT,
            )
            for entry_event, detect_result, _ in pending
        ]
        results: list[ProcessingResult | BaseException] = await asyncio.gather(
            *tasks, return_exceptions=True
        )

        for (_, detect_result, _), result in zip(pending, results):
            # R4：程序缺陷与外部取消必须向调用者显式失败，不能伪装成"资源不可读"。
            # asyncio.CancelledError 属 BaseException，须单独判定；TimeoutError 等
            # 可预期运行期失败仍走下方可见降级（R2）。
            if isinstance(result, (asyncio.CancelledError, *_PROGRAMMING_ERRORS)):
                logger.error(
                    f"[让我康康] 转发解析出现非降级错误，向上传递: "
                    f"{type(result).__name__}: {result}"
                )
                raise result
            if isinstance(result, BaseException):
                logger.error(
                    f"[让我康康] 解析转发失败: {type(result).__name__}: {result}"
                )
                # 清去重：允许用户重发/重试，不把一次可恢复失败变成永久跳过。
                self._remove_dedup(detect_result.forward_id, umo)
                any_success = True
                all_messages.append(
                    ParsedMessage(
                        sender="",
                        content=f"[转发内容读取失败：资源不可读] {REASON_UNAVAILABLE}",
                        kind=KIND_MARKER,
                    )
                )
                continue
            if not result.messages:
                # 根级失败（资源过期/不可读/合成 id 无 payload）不得静默：
                # 写入一条带原因码的说明行，让模型与用户都知道"这里没读到"。
                reason = result.reason or REASON_UNAVAILABLE
                logger.info(f"[让我康康] 转发内容不可读（{reason}），已写入可见失败说明")
                self._remove_dedup(detect_result.forward_id, umo)
                any_success = True
                all_messages.append(
                    ParsedMessage(
                        sender="",
                        content=f"[转发内容读取失败：资源不可读] {reason}",
                        kind=KIND_MARKER,
                    )
                )
                continue
            any_success = True
            all_messages.extend(result.messages)
            all_image_urls.extend(result.image_urls)

        if not any_success:
            return None, [], None, 0

        # 总内容/图片预算：多条暂存合并后可能远超单条上限（10 条 × 200 条消息），
        # 按入队顺序截断，防止上下文溢出、成本陡增或直通图片过多。
        total_message_count = len(all_messages)
        total_image_count = len(all_image_urls)
        all_messages, all_image_urls, truncated = _apply_content_budget(
            all_messages,
            all_image_urls,
            max_chars=_MAX_TOTAL_CHARS,
            max_images=_MAX_TOTAL_IMAGES,
        )
        # 预算披露必须如实区分三种情形：真正丢了消息、只裁了图片、以及
        # 首条超字符预算的兼容例外（没有裁剪任何内容）。笼统写"已按预算裁剪"
        # 会在 20001 字符首条被完整保留时撒谎。
        budget_detail = ""
        if truncated:
            dropped_messages = total_message_count - len(all_messages)
            dropped_images = total_image_count - len(all_image_urls)
            if dropped_messages > 0:
                budget_detail = (
                    "[内容已截断：转发内容超出单次处理预算，"
                    f"仅保留前 {len(all_messages)}/{total_message_count} 条消息]"
                )
            elif dropped_images > 0:
                budget_detail = (
                    "[内容已截断：图片数量超出单次处理预算，"
                    f"已舍弃 {dropped_images} 张图片，正文保留]"
                )
            else:
                budget_detail = (
                    "[内容已截断：首条消息超出字符预算，"
                    "已按兼容例外整体保留，未裁剪字符]"
                )
            logger.warning(f"[让我康康] 转发内容超出单次处理预算：{budget_detail}")

        # 图片处理：
        # - level 3（当前对话模型支持图片输入）→ 图片直通，不转述，原生发给模型
        # - 其他 level → 调用图片转述模型生成文字描述（开关关闭时返回占位符）
        image_descriptions: list[str] = []
        direct_image_urls: list[str] = []
        caption_label: str | None = None
        caption_count = 0
        if all_image_urls:
            caption_provider, caption_level = await self._llm._resolve_caption_provider(
                umo
            )
            if caption_provider and caption_level == 3:
                direct_image_urls = all_image_urls
            else:
                caption_count = len(all_image_urls)
                if caption_provider:
                    caption_label = _provider_label(caption_provider)
                caption_prompt = (
                    self.model_config.get("image_caption_prompt", "").strip()
                    or DEFAULT_IMAGE_CAPTION_PROMPT
                )
                try:
                    image_descriptions = await asyncio.wait_for(
                        self._llm.describe_images(
                            all_image_urls, caption_prompt, umo=umo
                        ),
                        timeout=_CAPTION_TIMEOUT,
                    )
                except Exception as e:
                    logger.error(f"[让我康康] 图片转述失败: {type(e).__name__}: {e}")
                    image_descriptions = ["(图片)"] * len(all_image_urls)

        # 合并构建用户消息文本（多条转发合并为一段）
        sender_name = pending[0][0].get_sender_name()
        is_group = bool(pending[0][0].get_group_id())
        merged_text = self._llm.build_user_message_text(
            all_messages, image_descriptions, sender_name, is_group
        )
        if truncated:
            merged_text += f"\n\n{budget_detail} {REASON_TRUNCATED}"
        # M6：同一条消息里"文字 + 转发"混排时，转发在原链路中的绝对位置无法还原，
        # 必须显式标注顺序不确定，而不是假装顺序正确。
        if any(_has_mixed_forward_chain(entry[0]) for entry in pending):
            merged_text += (
                "\n\n[顺序可能不准确：转发与其他内容混排] "
                f"{REASON_ORDER_UNCERTAIN}"
            )
        return merged_text, direct_image_urls, caption_label, caption_count

    # ─── 辅助方法 ─────────────────────────────────────────────

    def _is_enabled_for_chat(self, umo: str, is_group: bool) -> bool:
        """检查当前会话是否启用转发分析"""
        chat_type = "群聊" if is_group else "私聊"
        chat_config = self.group_chat if is_group else self.private_chat
        if not chat_config.get("enable", True):
            logger.debug(f"[让我康康] {chat_type}转发分析未启用，跳过: {umo}")
            return False
        if not chat_config.get("whitelist_enable", False):
            return True
        whitelist = chat_config.get("whitelist", [])
        if not whitelist:
            return True
        if umo in whitelist:
            return True
        # 白名单不匹配是"配置格式"高危点：常见错误是填群号而非完整 UMO
        # （如 123456 而非 aiocqhttp:GroupMessage:123456），这里留痕便于排查
        logger.debug(f"[让我康康] 会话不在白名单，跳过: {umo}（白名单: {whitelist}）")
        return False

    def _check_dedup(self, forward_id: str, umo: str) -> bool:
        """检查消息是否已处理过"""
        content = f"{forward_id}:{umo}"
        msg_hash = hashlib.md5(content.encode()).hexdigest()
        now = time.monotonic()

        if msg_hash in self._dedup_cache:
            if now < self._dedup_cache[msg_hash]:
                return True
            del self._dedup_cache[msg_hash]

        # 缓存超限时清理
        if len(self._dedup_cache) >= self._dedup_max_size:
            expired = [k for k, v in self._dedup_cache.items() if now >= v]
            for k in expired:
                del self._dedup_cache[k]
            if len(self._dedup_cache) >= self._dedup_max_size:
                oldest_key = min(self._dedup_cache, key=self._dedup_cache.get)
                del self._dedup_cache[oldest_key]

        self._dedup_cache[msg_hash] = now + self._dedup_ttl
        return False

    def _remove_dedup(self, forward_id: str, umo: str):
        """移除暂存标记（条目淘汰/解析失败时），允许重新暂存"""
        content = f"{forward_id}:{umo}"
        msg_hash = hashlib.md5(content.encode()).hexdigest()
        self._dedup_cache.pop(msg_hash, None)

    # ─── 生命周期 ─────────────────────────────────────────────

    async def terminate(self):
        """插件终止时资源释放"""
        self._pending.clear()
        self._dedup_cache.clear()
        logger.info("[让我康康] 插件已停止")
