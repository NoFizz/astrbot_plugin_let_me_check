"""L2 入口回归：R1/R3 数据必须经过真实插件入口并被真实 core 组装进请求。

子进程隔离：物理临时 cwd + 临时 ``ASTRBOT_ROOT`` + ``PYTHONPATH=""`` +
``dont_write_bytecode``，只读导入显式指定的 AstrBot core；断言的是
``ProviderRequest.assemble_context()`` 产出的 messages 正文，而不是内部函数返回值。

证据边界：本测试只覆盖 **assemble_context() 的离线 L2 组装**；runner 边界
（``tool_loop_agent_runner`` 捕获 ``text_chat`` payload）与真实 provider 正文
属于独立证据，不由本测试断言，也不构成 L3 真机请求证据。
"""

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PROBE = Path(__file__).with_name("l2_entry_probe.py")


def test_real_entry_pipeline_reaches_core_assembly(tmp_path, astrbot_test_core_root):
    core_root = astrbot_test_core_root
    proc = subprocess.run(
        [sys.executable, str(PROBE), str(REPO_ROOT.parent), str(core_root)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=180,
        env={
            **os.environ,
            "ASTRBOT_ROOT": str(tmp_path),
            "PYTHONPATH": "",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"

    lines = [line for line in proc.stdout.strip().splitlines() if line.startswith("{")]
    assert lines, f"探针没有输出结构化证据:\n{proc.stdout}"
    evidence = json.loads(lines[-1])
    assert evidence["ok"] is True, evidence
    assert evidence["astrbot_file"].startswith(str(core_root) + os.sep)
    failed = [check for check in evidence["checks"] if not check["passed"]]
    assert not failed, evidence
