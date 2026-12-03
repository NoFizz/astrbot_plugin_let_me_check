"""L2 探针：把插件产出的注入文本交给真实 AstrBot core 组装成 provider messages。

由 ``tests/test_request_assembly.py`` 以独立进程、临时 cwd 与临时
``ASTRBOT_ROOT`` 运行——pytest 进程内的 ``astrbot`` 是 stub，不能用来验证
真实 core 兼容性。

只读、离线：不发网络请求、不写生产目录（``dont_write_bytecode`` + 只读
``sys.path`` 导入）。退出码 0 表示三标记齐全且**真实索引**严格递增，最后
一行 stdout 为结构化证据（JSON）。
"""

import asyncio
import json
import os
import pathlib
import sys
from types import SimpleNamespace


def _text(value):
    return {"type": "text", "data": {"text": value}}


def _node(name, content):
    return {"sender": {"nickname": name}, "content": content}


def _fwd_inline(fid, nodes):
    return {"type": "forward", "data": {"id": fid, "content": nodes}}


S_OUTER = "SENTINEL-OUTER-7f3a"
S_MIDDLE = "SENTINEL-MIDDLE-7f3a"
S_DEEP = "SENTINEL-DEEP-7f3a"


def _three_level_payload():
    deep = [_node("深层", [_text(S_DEEP)])]
    middle = [_node("中层", [_text(S_MIDDLE), _fwd_inline("mid-1", deep)])]
    return {"messages": [_node("外层", [_text(S_OUTER), _fwd_inline("mid-1", middle)])]}


class _NoopBot:
    """顶层 payload 已内联全部层级，正常路径不产生协议调用。"""

    def __init__(self):
        self.api = self

    async def call_action(self, action, **params):  # pragma: no cover - 不应被调用
        raise AssertionError(f"内联链路不应发起协议调用: {action} {params}")


def _fail(message: str) -> int:
    print(json.dumps({"ok": False, "error": message}, ensure_ascii=False))
    return 1


def main() -> int:
    if len(sys.argv) < 3:
        return _fail("用法: l2_assembly_probe.py <插件父目录> <AstrBot 源码根>")

    plugin_parent = sys.argv[1]
    core_root = str(pathlib.Path(sys.argv[2]).resolve())

    # 只读导入真实 core：禁止写 __pycache__，且不依赖生产 ASTRBOT_ROOT
    sys.dont_write_bytecode = True
    sys.path.insert(0, plugin_parent)
    sys.path.insert(0, core_root)

    from astrbot.core.agent.message import TextPart
    from astrbot.core.provider.entities import ProviderRequest

    import astrbot  # noqa: F401 - 记录真实 core 版本
    import astrbot_plugin_let_me_check.parser as parser_mod
    from astrbot_plugin_let_me_check.llm_service import LLMService
    from astrbot_plugin_let_me_check.models import ForwardDetectResult, ForwardSource

    astrbot_file = str(pathlib.Path(astrbot.__file__).resolve())
    if not astrbot_file.startswith(core_root + os.sep):
        return _fail(f"导入的 astrbot 不在指定源码根下: {astrbot_file}")

    payload = _three_level_payload()
    detect = ForwardDetectResult(
        forward_id="inline_l2", forward_payload=payload, source=ForwardSource.COMPONENT
    )
    event = SimpleNamespace(
        bot=_NoopBot(),
        message_obj=SimpleNamespace(message=[], raw_message=None),
    )

    import inspect

    result = asyncio.run(parser_mod.extract_messages(event, detect))
    joined = "\n".join(msg.content for msg in result.messages)
    missing = [s for s in (S_OUTER, S_MIDDLE, S_DEEP) if s not in joined]
    if missing:
        return _fail(f"解析结果缺少标记: {missing}")

    # 用生产代码里的同一段包装逻辑，避免探针自造注入格式
    from astrbot_plugin_let_me_check import main as plugin_main

    if hasattr(plugin_main, "_wrap_injected_text"):
        injected = plugin_main._wrap_injected_text(
            LLMService(None, {}).build_user_message_text(
                result.messages, [], "测试用户", True
            )
        )
    else:  # 基线没有该辅助函数时直接失败，避免探针自造格式冒充通过
        return _fail("main 缺少 _wrap_injected_text，无法验证真实注入格式")

    request = ProviderRequest(
        prompt="用户提问",
        extra_user_content_parts=[TextPart(text=injected)],
    )
    context = asyncio.run(request.assemble_context())
    blocks = context.get("content") or []
    texts = [b.get("text", "") for b in blocks if b.get("type") == "text"]
    assembled = "\n".join(texts)

    sentinels = {"outer": S_OUTER, "middle": S_MIDDLE, "deep": S_DEEP}
    positions = {name: assembled.find(s) for name, s in sentinels.items()}
    ordered = [positions["outer"], positions["middle"], positions["deep"]]
    # 真实索引：必须全部命中且严格递增，不能用名字列表 membership 冒充顺序
    ok = all(pos >= 0 for pos in ordered) and ordered == sorted(set(ordered))
    print(
        json.dumps(
            {
                "ok": ok,
                "astrbot_version": getattr(astrbot, "__version__", "unknown"),
                "astrbot_file": astrbot_file,
                "assembled_blocks": len(blocks),
                "assembled_chars": len(assembled),
                "sentinel_positions": positions,
                "layer_lines": [
                    line
                    for line in assembled.splitlines()
                    if line.startswith("[层 ")
                ][:4],
                "provider_request_fields": len(
                    inspect.signature(ProviderRequest.__init__).parameters
                ),
            },
            ensure_ascii=False,
        )
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
