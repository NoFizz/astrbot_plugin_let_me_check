"""L2 入口探针：R1/R3 真实入口 → hooks → 真实 core 组装。

由 ``tests/test_entry_l2.py`` 以独立进程、临时 cwd 与临时 ``ASTRBOT_ROOT`` 运行。
pytest 进程内的 ``astrbot`` 是 stub，只有真实 core 才能证明"模型实际收到的
messages 里含着深层正文"。

覆盖：
- R1：同 plugin/umo 两个不同真实 ``Comp.Nodes`` + 同内容重复 + 零协议调用；
- R3：顶层 raw ``node`` 三包（depth 0/1/2）经 detect→hooks→真实组装。

只读、离线：不发网络请求、不写生产目录（``dont_write_bytecode`` + 只读
``sys.path`` 导入）。退出码 0 表示全部检查通过，最后一行 stdout 为 JSON 证据。
"""

import asyncio
import json
import os
import pathlib
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

S_FIRST = "R1-NODES-FIRST-4c2e"
S_SECOND = "R1-NODES-SECOND-4c2e"
S_OUTER = "R3-RAW-OUTER-4c2e"
S_MIDDLE = "R3-RAW-MIDDLE-4c2e"
S_DEEP = "R3-RAW-DEEP-4c2e"


def _fail(message: str) -> int:
    print(json.dumps({"ok": False, "error": message}, ensure_ascii=False))
    return 1


class _NoCallBot:
    """入口链路不应产生任何协议调用；一旦调用即失败并记录。"""

    def __init__(self):
        self.api = self
        self.calls = []

    async def call_action(self, action, **params):
        self.calls.append((action, params))
        raise AssertionError(f"不应发起协议调用: {action} {params}")


def _text(value):
    return {"type": "text", "data": {"text": value}}


def main() -> int:
    if len(sys.argv) < 3:
        return _fail("用法: l2_entry_probe.py <插件父目录> <AstrBot 源码根>")

    plugin_parent = sys.argv[1]
    core_root = str(pathlib.Path(sys.argv[2]).resolve())

    sys.dont_write_bytecode = True
    sys.path.insert(0, plugin_parent)
    sys.path.insert(0, core_root)

    import astrbot
    from astrbot.core.message.components import Node, Nodes, Plain
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
        AiocqhttpMessageEvent,
    )
    from astrbot.core.provider.entities import ProviderRequest
    from astrbot_plugin_let_me_check import main as plugin_main

    astrbot_file = str(pathlib.Path(astrbot.__file__).resolve())
    if not astrbot_file.startswith(core_root + os.sep):
        return _fail(f"导入的 astrbot 不在指定源码根下: {astrbot_file}")

    def event(chain, raw=None, group="offline-A"):
        message = AstrBotMessage()
        message.type = MessageType.GROUP_MESSAGE
        message.message = chain
        message.raw_message = raw
        message.sender = MessageMember("offline-user", "Verifier")
        message.group_id = group
        message.message_id = "offline-msg"
        message.self_id = "offline-bot"
        message.message_str = "offline-question"
        return AiocqhttpMessageEvent(
            "offline-question",
            message,
            PlatformMetadata("aiocqhttp", "offline", "verify"),
            group,
            _NoCallBot(),
        )

    def nodes_event(marker, group="offline-A"):
        node = Node(content=[Plain(marker)], name="节点用户", uin="10001")
        return event([Nodes(nodes=[node])], group=group)

    def plugin():
        return plugin_main.let_me_check(
            SimpleNamespace(get_using_provider_async=AsyncMock(return_value=None)),
            {
                "group_chat": {"enable": True},
                "private_chat": {"enable": True},
                "model_config": {
                    "image_caption_prompt": "",
                    "image_caption_provider_id": "",
                    "image_caption_enabled": False,
                },
            },
        )

    def body(req):
        return "\n".join(
            part.text for part in req.extra_user_content_parts if hasattr(part, "text")
        )

    async def assembled_text(req):
        context = await req.assemble_context()
        blocks = context.get("content") or []
        return "\n".join(b.get("text", "") for b in blocks if b.get("type") == "text")

    async def scenario_nodes():
        p = plugin()
        first = nodes_event(S_FIRST)
        second = nodes_event(S_SECOND)
        await p.on_message(first)
        await p.on_message(second)
        # 同内容重复：必须正常跳过而非抛 TypeError
        duplicate = nodes_event(S_FIRST)
        await p.on_message(duplicate)

        trigger = event([Plain("看看")])
        req = ProviderRequest(prompt="用户提问")
        await p.on_llm_request(trigger, req)
        p.context.get_using_provider_async.assert_awaited_once_with(
            umo=trigger.unified_msg_origin
        )
        l1 = body(req)
        l2 = await assembled_text(req)
        bots = [first.bot, second.bot, duplicate.bot, trigger.bot]
        checks = {
            "both_bodies_in_l1": S_FIRST in l1 and S_SECOND in l1,
            "both_bodies_in_l2": S_FIRST in l2 and S_SECOND in l2,
            "duplicate_skipped_cleanly": l1.count(S_FIRST) == 1,
            "no_protocol_calls": all(not b.calls for b in bots),
        }
        return checks, {"l1_chars": len(l1), "l2_chars": len(l2)}

    async def scenario_raw_node():
        p = plugin()
        deep = {"nickname": "深层", "content": [_text(S_DEEP)]}
        middle = {
            "nickname": "中层",
            "content": [_text(S_MIDDLE), {"type": "node", "data": deep}],
        }
        raw = {
            "message": [
                {
                    "type": "node",
                    "data": {
                        "nickname": "外层",
                        "content": [_text(S_OUTER), {"type": "node", "data": middle}],
                    },
                }
            ]
        }
        staged = event([], raw=raw, group="offline-B")
        await p.on_message(staged)
        trigger = event([Plain("看看")], group="offline-B")
        req = ProviderRequest(prompt="用户提问")
        await p.on_llm_request(trigger, req)
        l1 = body(req)
        l2 = await assembled_text(req)

        def ordered(text):
            positions = [text.find(s) for s in (S_OUTER, S_MIDDLE, S_DEEP)]
            return positions, all(p >= 0 for p in positions) and positions == sorted(
                set(positions)
            )

        l1_positions, l1_ok = ordered(l1)
        l2_positions, l2_ok = ordered(l2)
        checks = {
            "three_markers_in_l1": l1_ok,
            "three_markers_in_l2": l2_ok,
            "layer_lines_in_l2": "[层 1｜状态 ok]" in l2 and "[层 2｜状态 ok]" in l2,
            "no_protocol_calls": not staged.bot.calls and not trigger.bot.calls,
        }
        return checks, {
            "l1_positions": l1_positions,
            "l2_positions": l2_positions,
            "l1_chars": len(l1),
            "l2_chars": len(l2),
        }

    async def run():
        nodes_checks, nodes_meta = await scenario_nodes()
        raw_checks, raw_meta = await scenario_raw_node()
        return (
            {f"r1/{k}": v for k, v in nodes_checks.items()}
            | {f"r3/{k}": v for k, v in raw_checks.items()},
            {"r1": nodes_meta, "r3": raw_meta},
        )

    checks, meta = asyncio.run(run())
    passed = all(checks.values())
    print(
        json.dumps(
            {
                "ok": passed,
                "astrbot_version": getattr(astrbot, "__version__", "unknown"),
                "astrbot_file": astrbot_file,
                "checks": [{"name": k, "passed": v} for k, v in checks.items()],
                "meta": meta,
            },
            ensure_ascii=False,
        )
    )
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
