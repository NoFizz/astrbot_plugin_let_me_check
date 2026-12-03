"""
让我康康 - 类型化数据模型

定义插件内部流转的数据结构，所有模块共享这些类型。
"""

from dataclasses import dataclass, field
from enum import Enum

# ── 占位符与默认提示词常量 ─────────────────────────────────────
# parser.py 生成、llm_service.py 消费（替换图片描述），必须保持同步。

IMAGE_PLACEHOLDER = "[图片]"
IMAGE_NO_URL_PLACEHOLDER = "[图片:链接缺失]"
VIDEO_PLACEHOLDER = "[视频]"
FILE_PLACEHOLDER = "[文件]"

DEFAULT_IMAGE_CAPTION_PROMPT = (
    "请用中文简洁描述这张图片的内容，作为聊天记录中该图片的转述。"
    "若图片为聊天记录截图，请完整转写其中的文字内容；"
    "若为表情包或梗图，请概括画面与传达的情绪；"
    "若为其他图片，请描述画面主体与关键细节。"
    "只输出描述文本本身，不要添加任何前缀、后缀或解释性语句。"
)

# ── 失败/降级原因码（固定字符串，便于测试与模型断言）────────────
# 任何未展开的转发层都必须留下原因码。
REASON_UNAVAILABLE = "#forward-unavailable"  # 资源过期/内层不可读/取回失败
REASON_UNSUPPORTED_CARRIER = "#forward-unsupported-carrier"  # 本机载体不支持
REASON_BUDGET = "#forward-budget"  # 次数/节点/深度预算
REASON_LOOP = "#forward-loop"  # 环引用被截断
REASON_TRUNCATED = "#forward-truncated"  # 字符/图片预算截断
REASON_ORDER_UNCERTAIN = "#forward-order-uncertain"  # 顺序无法保证

STATUS_OK = "ok"
# 结果条目的种类：message = 真实转发消息；marker = 失败/降级说明行
KIND_MESSAGE = "message"
KIND_MARKER = "marker"


class ForwardSource(Enum):
    """转发消息的检测来源"""

    COMPONENT = "component"  # Comp.Forward 标准组件
    NODES = "nodes"  # Comp.Nodes 组件
    RAW = "raw"  # 原始消息中的 forward 段


@dataclass
class ParsedMessage:
    """解析后的单条转发消息（或一条失败/降级说明行）。

    depth  : 0 = 最外层转发内的消息，1 = 其内一层子转发 ……
    status : ``ok`` / ``fallback-*`` / ``unsupported-*``（失败行带原因码）
    kind   : ``message`` 真实消息；``marker`` 说明行（content 已含原因码）
    detail : 诊断信息（如卡片 resid），**不进入注入正文**
    """

    sender: str
    content: str
    image_count: int = 0
    image_urls: list[str] = field(default_factory=list)
    has_video: bool = False
    depth: int = 0
    status: str = STATUS_OK
    kind: str = KIND_MESSAGE
    detail: str = ""


@dataclass
class ForwardDetectResult:
    """转发消息检测结果"""

    forward_id: str | None
    forward_payload: dict | None
    source: ForwardSource


@dataclass
class ProcessingResult:
    """转发消息提取的最终结果

    reason: 根级失败原因码（如顶层资源取回失败）；成功时为空串。
    根级失败仍返回空 messages，由 main.py 转为可见失败行，不冒充成功。
    """

    messages: list[ParsedMessage]
    image_urls: list[str]  # 按消息顺序扁平化，保证与占位符对齐
    reason: str = ""
