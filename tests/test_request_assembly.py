"""注入边界（L1）与真实 core 请求组装（L2）回归。

L1 断言 ``on_llm_request`` 追加的 ``TextPart.text``；L2 用独立进程把同一段文本
交给真实 AstrBot core 的 ``ProviderRequest.assemble_context()``（runner 实际调用的
组装函数）并核对 provider messages 中的标记与顺序。任何一级都不代表真机 L3。
"""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from astrbot.api.message_components import Forward, Text

from astrbot_plugin_let_me_check.main import let_me_check
from astrbot.api.provider import ProviderRequest

REPO_ROOT = Path(__file__).resolve().parents[1]
S_OUTER = "SENTINEL-OUTER-7f3a"
S_MIDDLE = "SENTINEL-MIDDLE-7f3a"
S_DEEP = "SENTINEL-DEEP-7f3a"


def _text(value):
    return {"type": "text", "data": {"text": value}}


def _node(name, content):
    return {"sender": {"nickname": name}, "content": content}


def _fwd_inline(fid, nodes):
    return {"type": "forward", "data": {"id": fid, "content": nodes}}


def _three_level_payload():
    deep = [_node("深层", [_text(S_DEEP)])]
    middle = [_node("中层", [_text(S_MIDDLE), _fwd_inline("mid-1", deep)])]
    return {"messages": [_node("外层", [_text(S_OUTER), _fwd_inline("mid-1", middle)])]}


def _make_plugin() -> let_me_check:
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
    context = SimpleNamespace(get_using_provider_async=AsyncMock(return_value=None))
    return let_me_check(context, config)


def _injected_text(req: ProviderRequest) -> str:
    texts = [p.text for p in req.extra_user_content_parts if hasattr(p, "text")]
    assert len(texts) == 1, f"应只注入一段文字，实际 {len(texts)}"
    return texts[0]


# ─── L1：注入边界 ────────────────────────────────────────────────


def test_injection_contains_three_layer_sentinels(make_event):
    """三标记同时进入同一个 TextPart，并带层级/状态行。"""

    async def scenario():
        plugin = _make_plugin()
        await plugin.on_message(make_event(segments=[Forward(data=_three_level_payload())]))
        req = ProviderRequest()
        await plugin.on_llm_request(make_event(segments=[Text(text="总结一下")]), req)

        body = _injected_text(req)
        assert body.startswith("<forwarded_message_context>")
        for sentinel in (S_OUTER, S_MIDDLE, S_DEEP):
            assert sentinel in body
        # 层级/状态行：让模型与人看出哪层展开了
        assert "[层 1｜状态 ok]" in body
        assert "[层 2｜状态 ok]" in body
        # 支持形态不得出现降级码
        assert "#forward-unavailable" not in body
        assert "#forward-budget" not in body

    asyncio.run(scenario())


def test_injection_marks_mixed_text_and_forward_order(make_event):
    """同一消息链里文字与转发混排时，注入必须标注顺序不确定性（M6）。"""

    async def scenario():
        plugin = _make_plugin()
        await plugin.on_message(
            make_event(segments=[Text(text="先看这个"), Forward(data=_three_level_payload())])
        )
        req = ProviderRequest()
        await plugin.on_llm_request(make_event(segments=[Text(text="说说看")]), req)

        body = _injected_text(req)
        assert "#forward-order-uncertain" in body

    asyncio.run(scenario())


def test_node_segment_injection_contains_three_layer_sentinels(make_event):
    """标准 OneBot ``type=node`` 段（data.content 为段列表）也必须逐层展开。

    这是 t3 记录的 V1：NapCat 会把 ``node`` 段的 ``content`` 填成段列表，
    若把"段列表"误当"节点列表"，中层/深层正文会静默消失。
    """
    deep_seg = {"type": "node", "data": {"nickname": "深层", "content": [_text(S_DEEP)]}}
    middle_seg = {
        "type": "node",
        "data": {"nickname": "中层", "content": [_text(S_MIDDLE), deep_seg]},
    }
    outer = _node("外层", [_text(S_OUTER), middle_seg])
    raw = {"message": [{"type": "forward", "data": {"id": "raw-node", "content": [outer]}}]}

    async def scenario():
        plugin = _make_plugin()
        await plugin.on_message(make_event(raw_message=raw))
        req = ProviderRequest()
        await plugin.on_llm_request(make_event(segments=[Text(text="总结一下")]), req)

        body = _injected_text(req)
        for sentinel in (S_OUTER, S_MIDDLE, S_DEEP):
            assert sentinel in body, f"node 段链路丢失正文: {sentinel}"
        assert body.index(S_OUTER) < body.index(S_MIDDLE) < body.index(S_DEEP)
        assert "[层 1｜状态 ok]" in body
        assert "[层 2｜状态 ok]" in body
        assert "#forward-unavailable" not in body

    asyncio.run(scenario())


def test_first_oversize_single_message_marks_truncated(make_event):
    """首条单独超字符预算时没有丢消息，但注入被裁剪过，必须可见披露（V3）。"""
    oversize = "x" * 20001
    payload = {"messages": [_node("外层", [_text(oversize)])]}

    async def scenario():
        plugin = _make_plugin()
        await plugin.on_message(make_event(segments=[Forward(data=payload)]))
        req = ProviderRequest()
        await plugin.on_llm_request(make_event(segments=[Text(text="总结一下")]), req)

        body = _injected_text(req)
        assert "#forward-truncated" in body, "单条超预算被静默裁剪"
        assert "内容已截断" in body

    asyncio.run(scenario())


def test_first_message_body_survives_image_budget(make_event):
    """V5 回归（hook 正文级）：单条消息正文 + 21 张图，正文不得丢、图 ≤20。

    修复前 ``_apply_content_budget`` 在首条图片超限时 ``break``，返回空列表且
    ``truncated=False``，注入只剩空包装。这里从真实 ``on_message`` /
    ``on_llm_request`` 入口断言正文、截断披露与图片 part 上限。
    """
    from astrbot.core.agent.message import ImageURLPart
    from astrbot.core.provider.provider import Provider as _StubProvider

    body_text = "FIRST-IMAGE-OVERSIZE"
    payload = {
        "messages": [
            _node(
                "首条",
                [_text(body_text)]
                + [
                    {"type": "image", "data": {"url": f"https://offline.invalid/{i}.png"}}
                    for i in range(21)
                ],
            )
        ]
    }

    plugin = _make_plugin()

    class _ChatProvider(_StubProvider):
        model_name = "mimo-v2.5"
        provider_config = {"id": "chat-mimo", "modalities": ["text", "image"]}

    # level 3（当前对话模型支持图片输入）→ 图片直通，才可能看到 ImageURLPart
    plugin.context.get_using_provider_async = AsyncMock(return_value=_ChatProvider())
    plugin.context.get_provider_by_id = lambda pid: None
    plugin.context.get_config = lambda umo=None: {
        "provider_settings": {},
        "provider_ltm_settings": {},
    }

    async def scenario():
        await plugin.on_message(
            make_event(
                segments=[Forward(id="first-images")],
                bot_payload=payload,
            )
        )
        req = ProviderRequest()
        await plugin.on_llm_request(make_event(segments=[Text(text="总结一下")]), req)

        body = _injected_text(req)
        assert body_text in body, "首条正文因图片超预算被整条丢弃"
        assert "[内容已截断" in body
        assert "#forward-truncated" in body
        assert "已舍弃 1 张图片" in body, "披露文案未如实说明只裁了图片"
        image_parts = [p for p in req.extra_user_content_parts if isinstance(p, ImageURLPart)]
        assert len(image_parts) == 20, f"直通图片超过上限: {len(image_parts)}"

    asyncio.run(scenario())


# ─── L2：真实 core 组装 ─────────────────────────────────────────

def test_real_core_assembly_contains_three_sentinels(tmp_path, astrbot_test_core_root):
    """真实 core 组装出的 provider messages 中三标记齐全且**按真实索引**有序。

    隔离要求：子进程物理 cwd 与 ``ASTRBOT_ROOT`` 都指向 pytest 的临时目录，
    真实 core 只经只读 ``sys.path`` 从源码根导入（探针内部关闭字节码写入），
    不使用运行实例的数据目录。
    """
    env = dict(os.environ)
    env.update(
        {
            "ASTRBOT_ROOT": str(tmp_path),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": "",
        }
    )
    core_root = astrbot_test_core_root
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "tests" / "l2_assembly_probe.py"),
            str(REPO_ROOT.parent),
            str(core_root),
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, f"L2 探针失败:\n{proc.stdout[-2000:]}\n{proc.stderr[-3000:]}"
    evidence = json.loads(proc.stdout.strip().splitlines()[-1])
    assert evidence["ok"] is True
    assert evidence["astrbot_file"].startswith(str(core_root) + os.sep), (
        f"L2 探针导入了非预期 core: {evidence['astrbot_file']}"
    )
    positions = evidence["sentinel_positions"]
    ordered = [positions["outer"], positions["middle"], positions["deep"]]
    assert all(pos >= 0 for pos in ordered), f"标记缺失: {positions}"
    assert ordered == sorted(ordered) and len(set(ordered)) == 3, f"顺序错误: {positions}"
    assert evidence["layer_lines"], "真实组装结果缺少层级/状态行"
