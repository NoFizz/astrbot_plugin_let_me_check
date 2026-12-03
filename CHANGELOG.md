# Changelog

## [2.3.2] - 2026-12-04

### Changed
- 适配 AstrBot 4.30：移除旧插件注册装饰器，改用异步对话模型查询（含转发图片的模型选择）；保留 2.3.x 的按需解析、多层嵌套和配置。
- 声明 AstrBot 兼容范围 `>=4.27.3,<5`。
- 安装和维护入口迁至 [cmdst/astrbot_plugin_let_me_check](https://github.com/cmdst/astrbot_plugin_let_me_check)，保留 NoFizz 原作署名与 AGPL-3.0。

## [2.3.1] - 2026-11-13

### Fixed
- 修复 OneBot `node` 段（`data.content` 为**消息段列表**）被当成节点列表、导致中层/深层正文静默丢失的问题（t3 V1）。
- 修复真实 `Comp.Nodes`/`Comp.Node`/`Comp.Plain` 组件链路的两个问题：`ComponentType.Plain` 的 `str()` 形式未归一为 `text`；嵌套 `Nodes` 只读取不存在的 `.data` 而没有递归转换组件（t3 V2）。
- 修复首条消息单独超过字符预算时"被强制保留但没有截断标记"的问题：现在会追加 `#forward-truncated`，并区分"丢弃了后续消息"与"单条被裁剪"两种文案（t3 V3）。
- 离线组装测试使用临时 `ASTRBOT_ROOT`，从 AstrBot 源码只读导入并断言三处正文标记按实际索引出现。
- 修复真实 `Comp.Nodes` 与 raw `nodes` 载体没有协议 id 时的去重键问题：现在按规范化内容生成稳定本地键（`inline_<md5>`），不同正文不碰撞、真正重复正常跳过、跨 umo 隔离，合成键永不发起 `get_forward_msg`（t12 R1）。
- 修复顶层 raw `node` 段未被检测的问题：单个 node 段（含 `nickname` 与 `content` 段列表）现在与其他 M5 形态一样递归展开，保留发送人与 depth 0/1/2 正文（t12 R3）。
- 修复外层提取超时/协议运行失败被静默跳过的问题：现在注入 `[转发内容读取失败：资源不可读] #forward-unavailable`，正常条目保持入队顺序，并清除去重允许重试（t12 R2）。
- 修复编程错误与取消被吞的问题：`NameError`/`AttributeError`/`TypeError`/`AssertionError` 与 `CancelledError` 现在显式传播到调用者，不再伪装成成功或资源降级（t12 R4）。

### Changed
- `forward_normalizer.py` 新增组件→OneBot 段/节点的递归转换（`to_raw_segment`/`to_raw_node`），并区分 `node` 段与 `nodes` 载体。
- 版本号升至 2.3.1。
- 测试：新增 `tests/test_repair_round2.py`（R1–R4 入口级回归）与 `tests/test_entry_l2.py`+`tests/l2_entry_probe.py`（真实入口→hooks→真实 core 组装）。

## [2.3.0] - 2026-11-13

### Added
- 多层嵌套转发解析：新增 `forward_normalizer.py`（段/节点归一化、卡片解析、内容摘要）与 `forward_resolver.py`（递归展开、层级/状态、预算与环检测），`parser.py` 只保留检测入口与兼容薄封装。
- 内联 `content`/`messages`/`nodes` 载体在内存中递归展开（M2/M5），不再需要为每个嵌套层发起 `get_forward_msg`；只有仅 id 的层走有界协议兜底（M3）。
- 注入正文按层标注 `[层 N｜状态 ...]`；每层支持 `ok` / `fallback-*` / `unsupported-*` 状态。
- 失败与降级原因码：`#forward-unavailable`、`#forward-budget`、`#forward-loop`、`#forward-unsupported-carrier`、`#forward-truncated`、`#forward-order-uncertain`，任何未展开的层都会留下可见说明行。
- `com.tencent.multimsg` ark 卡片：解析 `meta.detail.resid` 与 `news[].text` 摘要并标注 `#forward-unsupported-carrier`；普通 json 卡片不会被误标。
- 读取次数预算跨暂存条目共享（单次触发合计 32 次），并新增单棵树 500 节点、单棵树 `max_messages` 条消息的可辨认截断。
- 同一条消息里文字与转发混排时标注 `#forward-order-uncertain`（M6）。
- 测试：新增 `tests/test_nested_forward.py`（L0，14 例）、`tests/test_request_assembly.py` 与 `tests/l2_assembly_probe.py`（L1 注入边界 + L2 真实 core 4.29.4 组装）。

### Fixed
- 修复基线 `except Exception` 把 `NameError` 等编程错误当成"资源不可读"吞掉的问题（`tests/test_main.py` 中 `_text_seg` 未定义即因此静默通过）：编程错误现在向上抛出。
- 修复"模型看不到深层正文"：此前嵌套层只取 id 重新拉取、完全忽略响应中的 `data.content`，内联多层内容会丢失或重复请求。
- 修复嵌套 json 段被静默丢弃（无说明、无日志）的问题。
- 修复同一批次的读取次数闸门按单条转发计算、多条 pending 时可放大 10 倍的问题。
- 修复 `tests/test_main.py` 缺失 `_text_seg` 造成的假绿，并补上"嵌套正文确实进入注入文本"的断言。

### Changed
- `ParsedMessage` 新增 `depth`/`status`/`kind`/`detail` 字段；`ProcessingResult` 新增根级失败原因码 `reason`。
- `extract_messages` 保持原签名并新增可选 `fetch_counter`（跨条目共享读取次数）。
- 截断标记追加 `#forward-truncated` 原因码，保留原有的"[内容已截断…]"人类可读说明。
- 版本号升至 2.3.0；README 增加嵌套支持矩阵、原因码速查与已知限制。

## [2.2.1] - 2026-08-11

### Fixed
- 修复转发"会话记忆"在 AstrBot 保存本轮历史后被整体覆盖而丢失的问题：转发上下文现随本轮用户消息由 AstrBot 一并持久化（图片直通内容仍为临时，不写入历史）。
- 修复同一批次多条暂存转发并行解析时协议拉取并发上限被放大（每条各自 `Semaphore(8)`，10 条可放大至约 80 并发）的问题：同批次现共享同一并发限制。
- 修复远程顶层转发内容再次引用自身时被重复拉取的问题：顶层转发 ID 现计入共享去重集合与总拉取闸门。
- 修复 `max_messages`/`max_nested_depth`/`parse_nested_forward`/`image_caption_provider_id`/`image_caption_prompt` 等配置在手工编辑或迁移污染（字符串、负数、非字符串）时可能触发类型异常的问题：非法值现安全回退默认并记录 warning。

### Changed
- 移除从未生效的 `model_config.provider_id` 配置项（AstrBot 当前钩子机制下无法在插件内切换主对话模型）。
- 单次触发注入新增总内容预算（约 2 万字符 / 20 张图片），超出部分按入队顺序截断并在注入内容末尾明确标注，日志记录保留/总条数。
- 日志统一恢复 `[让我康康]` 插件名前缀，便于混合日志定位。
- 白名单会话不匹配时记录 debug 日志（此前静默跳过，难以排查）；WebUI 提示与 README 明确要求白名单填写完整 UMO（仅填群号/QQ 号不会生效）。
- README 移除独立"环境要求"章节，功能特性、配置表、数据存储与隐私等文案与当前实际行为对齐。

### Removed
- 移除 `history.py` 模块（会话历史持久化改由 AstrBot Core 在保存本轮对话时一并完成，插件侧写库会被 Core 整体覆写）。
