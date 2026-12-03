<h1 align="center">让我康康</h1>

<p align="center">
  <img src="./logo.png" width="128" height="128" alt="让我康康">
</p>

<p align="center">
  <img src="https://img.shields.io/badge/version-2.3.2-blue?style=flat" alt="version">
  <img src="https://img.shields.io/badge/license-AGPL--3.0-green?style=flat" alt="license">
  <img src="https://img.shields.io/badge/python-3.10+-blue?style=flat" alt="python">
</p>

自动解析QQ合并转发消息（支持多层嵌套转发和图片转述），结合会话上下文调用LLM生成自然回复，支持群聊/私聊独立开关与白名单控制。

<p align="center">
  <img src="https://count.getloli.com/@astrbot_plugin_let_me_check?theme=moebooru" alt="Moe Counter">
</p>

## 功能简介

收到 QQ 合并转发消息时，本插件会自动展开其中的聊天记录（转发里再套转发也能一层层解开），再结合当前对话的上下文让 LLM 看懂内容，生成自然的回复。转发消息里的图片，当前对话模型支持图片时会随请求原生发送，否则自动转成文字说明，机器人不用点开图片也知道大家在聊什么。

**支持平台**：aiocqhttp（OneBot v11，兼容 NapCat、LLOneBot、Lagrange 等协议端）

## 内容列表

- [功能简介](#功能简介)
- [功能特性](#功能特性)
- [安装](#安装)
- [配置说明](#配置说明)
- [使用示例](#使用示例)
- [数据存储与隐私](#数据存储与隐私)
- [故障排查](#故障排查)
- [维护者](#维护者)
- [如何贡献](#如何贡献)
- [许可证](#许可证)

## 功能特性

- **自动解析合并转发**：收到 QQ 合并转发消息自动展开内容，不用逐条点开查看
- **多层嵌套转发**：转发里再套转发，内联 `content` 的层在内存中递归展开（零额外协议调用），只有 id 的层才做有限次数的协议兜底读取；注入正文按层标注 `[层 N｜状态 ...]`
- **失败可见**：读不到、超深度、超预算、环引用、不支持的载体都会留下带原因码的说明行（`#forward-*`），不会静默丢段、也不冒充解析成功
- **图片智能处理**：当前对话模型支持图片输入时图片原生直通发送；否则按配置的转述链自动转成文字说明
- **回复时带上转发内容**：机器人回你消息时，会自动带上你转发过的内容，相当于让机器人"看到"了这些消息
- **群聊私聊分别开关**：群聊和私聊可以各自决定是否启用
- **重复消息自动去重**：同一段转发短时间内重复发送，只解析一次（1 小时内有效）
- **会话记忆**：解析出的转发内容会随本轮问答存入 AstrBot 会话历史，之后的对话都能接着用
- **内容预算保护**：单次触发注入有总字符与图片上限，超出部分按收到顺序截断并明确标注，防止上下文溢出与成本陡增

## 安装

插件元数据声明支持 AstrBot `>=4.27.3,<5`；本版在 4.30.3 做过离线请求组装验证。需要 Python 3.10+ 和 aiocqhttp（OneBot v11）平台。

**安装固定版本（推荐）**：下载 [v2.3.2 源码 ZIP](https://github.com/cmdst/astrbot_plugin_let_me_check/archive/refs/tags/v2.3.2.zip)。首次安装可通过 AstrBot WebUI 上传 ZIP，也可手动解压，使 `metadata.yaml` 位于 `AstrBot/data/plugins/astrbot_plugin_let_me_check/` 下。若采用 Git，请在 AstrBot 的 `data/plugins` 下执行（目标插件目录须不存在）：

```bash
git clone --branch v2.3.2 --depth 1 https://github.com/cmdst/astrbot_plugin_let_me_check.git
```

[当前维护仓库](https://github.com/cmdst/astrbot_plugin_let_me_check) 的默认分支 `main` 仍是 2.2.1。AstrBot 4.30.3 从仓库根地址安装或更新时读取默认分支，可能装回旧版；插件市场也不保证指向 v2.3.2。请用上面的固定版本安装。

升级或回退前先备份现有插件及配置，不要将不同版本的文件混合覆盖。启用或重载后，在 WebUI 插件管理中核对版本为 **2.3.2** 且加载无报错。插件无需额外第三方依赖；如安装旧版，使用对应版本的文档。

## 配置说明

在 AstrBot WebUI 插件管理中点击本插件进行配置，所有配置项均有悬浮提示。

### 群聊 / 私聊

| 配置项 | 类型 | 默认值 | 说明 |
|--------|------|--------|------|
| 启用 `enable` | bool | true | 是否对该类型会话启用转发解析 |
| 启用白名单 `whitelist_enable` | bool | false | 开启后仅白名单中的会话生效 |
| 白名单 `whitelist` | list | [] | 完整 UMO 列表，格式如 `aiocqhttp:GroupMessage:123456`（注意：只填群号/QQ 号不会生效） |

### 解析设置

| 配置项 | 类型 | 默认值 | 说明 |
|--------|------|--------|------|
| 最大处理消息数 `max_messages` | int | 200 | **单条转发**最多解析的聊天记录条数（1-2000）；单次触发注入多条暂存转发时，合计还受总预算约束（约 2 万字符 / 20 张图片），超出部分按收到顺序截断并以 `#forward-truncated` 标注 |
| 解析嵌套转发 `parse_nested_forward` | bool | true | 是否展开嵌套的合并转发；关闭后子转发层留下 `#forward-unavailable` 说明行，而不是静默丢弃 |
| 最大嵌套深度 `max_nested_depth` | int | 5 | 嵌套解析的最大递归层数（0-10，0 表示不展开子层）；超过深度的子转发以 `#forward-budget` 标注 |

### 嵌套转发支持矩阵

解析按"载体形态"逐层独立判定，每一层都遵循同一套规则：

| 形态 | 数据来源 | 处理方式 | 结果标注 |
|------|----------|----------|----------|
| M1 顶层转发 | 消息本身 | 按 id 或内联 payload 展开 | `[层 0]`（最外层不加前缀） |
| M2 内联 `content` | 协议端响应/事件里的 `data.content`、`data.messages` | 纯内存递归，**不产生额外 `get_forward_msg` 调用** | `[层 N｜状态 ok]` |
| M3 仅 id | 段里只有 `id`/`resid` | 有界协议兜底：单次触发最多 32 次读取、并发上限 8、单次 30 秒超时 | 成功 `[层 N｜状态 ok]`；失败 `#forward-unavailable` |
| M4 `com.tencent.multimsg` 卡片 | `json` 段的 `meta.detail` | 暂不展开：仅展示卡片摘要；`resid` 只作内部诊断字段、不写入注入正文；该形态的正文读取能力尚未取证（NapCat 对这类 ark 卡片只产出 `json` 段） | `#forward-unsupported-carrier` |
| M5 `node`/`nodes` 内联 | `data.nodes`、`data.content`（OneBot `node` 段的段列表）或 `Comp.Nodes`/`Comp.Node` | 直接展开（段列表会按节点处理并保留正文） | `[层 N｜状态 ok]` |
| M6 文字与转发混排 | 同一条消息链 | 按出现顺序就地插入；无法还原绝对位置时显式标注 | `#forward-order-uncertain` |
| M7 引用消息里的转发 | `reply` 段内嵌 forward | 不展开，但引用文本不吞、不与核心 `get_msg` 重复膨胀 | `#forward-unsupported-carrier` |

`node` 段与 `nodes` 段的 `content` 都是列表，但前者是**消息段列表**、后者是**节点列表**；插件按内容形状区分，两种形态都会逐层展开，不会因为形状相近而丢正文。

预算与保护：单棵树最多 500 个节点、最多 `max_messages` 条消息；同一 id 只读取一次（去重键为 `forward id`/`resid`/内容摘要）；环引用、深度与次数超限都会留下原因码。

### 原因码速查

| 原因码 | 含义 |
|--------|------|
| `#forward-unavailable` | 资源过期/内层消息不可读/读取失败（含内联 payload 为空） |
| `#forward-budget` | 深度、节点数、消息数或读取次数超预算 |
| `#forward-loop` | 检测到环引用（同一 id 或同构内容重复出现在祖先链上） |
| `#forward-unsupported-carrier` | 本机不支持的载体（如 multimsg 卡片、引用内转发） |
| `#forward-truncated` | 字符/图片总预算截断 |
| `#forward-order-uncertain` | 文字与转发混排，原始顺序无法保证 |

> 说明：内联 `content` 的展开路径不需要任何协议调用，因此不受"顶层转发可读性"限制；只有 id 的层才依赖协议端的 `get_forward_msg`。若协议端返回的错误信息只说明"内层消息不可读"，插件不会据此推断整条链路不可用，而是逐层继续判定。

### 模型配置

| 配置项 | 类型 | 默认值 | 说明 |
|--------|------|--------|------|
| 图片转述模型提供商 `image_caption_provider_id` | string | 空 | 留空则依次使用"默认图片转述模型"→"当前对话模型（需支持图片输入）"→"群聊图片转述模型"；完整回退链见下方"图片转述回退链" |
| 图片转述提示词 `image_caption_prompt` | text | 请用中文简洁描述这张图片的内容，作为聊天记录中该图片的转述。若图片为聊天记录截图，请完整转写其中的文字内容；若为表情包或梗图，请概括画面与传达的情绪；若为其他图片，请描述画面主体与关键细节。只输出描述文本本身，不要添加任何前缀、后缀或解释性语句。 | 发送给图片转述模型的提示词 |
| 启用图片转述 `image_caption_enabled` | bool | true | 开启后调用图片转述模型生成文字描述；关闭后图片仅显示为占位符（当前对话模型支持图片输入时直通发送，不受此开关控制） |
| 图片转述并发数 `image_caption_concurrency` | int | 5 | 同时调用图片转述模型的最大并发数 |

### 图片转述回退链

转发消息中的图片需要"转述"（生成文字描述）时，插件按以下优先级选择图片转述模型，命中即止：

1. **插件内指定**：配置项"图片转述模型提供商"（`image_caption_provider_id`）非空且可解析 → 使用该模型；配置了但无效 → 记 warning 并继续
2. **默认图片转述模型**：会话配置 `provider_settings.default_image_caption_provider_id` → 有则使用，否则静默继续
3. **当前对话模型**：若支持图片输入（`modalities` 含 `image`；未配置视为支持全部）→ 图片**直通**：作为 `ImageURLPart` 随原请求直接发送给模型，不转述、不额外消耗请求；否则记 warning 继续
4. **群聊图片转述模型**：会话配置 `provider_ltm_settings.image_caption_provider_id` → 有则使用，否则静默继续
5. 全部不可用 → 记 error 日志，图片降级为占位符 `(图片)`

说明：
- **直通不受开关控制**：命中第 3 级时图片随 LLM 请求直接发送，不受"启用图片转述"开关影响；该开关只作用于第 1/2/4 级的转述路径（关闭时图片显示为占位符）
- **转述失败降级**：转述超时（120 秒）或异常时，图片同样降级为 `(图片)` 占位符，不阻塞消息处理
- **直通与转述均计入图片预算**：单次触发注入的图片总数上限为 20 张（含直通与转述），超出部分按收到顺序截断
- 转述模型的完整标识会记入日志（如 `example-provider/image-model`），便于对照 AstrBot WebUI 配置

## 使用示例

本插件无用户命令，采用事件驱动方式自动工作。

**按需解析（默认）**：
1. 群聊中有人发送合并转发消息 → 插件仅暂存，不解析、不消耗 Token
2. 用户 @机器人 并提问（如"如何评价"）→ 主管道触发 LLM 请求
3. 插件解析暂存的全部转发（含图片转述/直通，按入队顺序合并，受总预算约束），注入请求
4. 主管道 LLM 结合转发内容生成回复，转发内容随本轮问答写入会话历史

**私聊直发纯转发**：纯转发消息本身不触发 LLM（已吞掉该次调用）；用户后续发送任意消息时，自动带上该转发一并解析。

## 数据存储与隐私

- **内存去重缓存**：使用 MD5 哈希记录已处理的转发消息，1 小时有效期，不持久化到磁盘。
- **会话历史**：解析后的转发内容会随本轮问答由 AstrBot 写入会话历史，供后续对话引用；直通图片仅本次请求可见，不写入历史。
- 本插件不调用任何外部第三方 API（LLM 调用走 AstrBot 已配置的模型提供商）。

## 故障排查

| 问题 | 可能原因 | 解决方法 |
|------|----------|----------|
| 转发消息未被解析 | 协议端不支持 `get_forward_msg` API | 使用 NapCat、Lagrange 等支持的协议端 |
| 图片转述不生效 | 未配置可用的多模态模型 | 在 AstrBot 配置中设置"默认图片转述模型"或插件内指定 |
| 发送转发后机器人不回复 | 按需解析模式下纯转发不触发 LLM，属正常行为 | 在转发后继续发送一条消息（如 @机器人 提问）触发解析 |
| 转发内容被截断 | 单次触发注入有字符（约 2 万）/图片（20 张）预算限制 | 属正常保护机制；被截断部分会在注入内容末尾标注 `#forward-truncated`，且日志会记录保留/总条数 |
| 注入内容里出现 `#forward-unavailable` | 该层资源已过期或为内层消息，协议端无法再读 | 属协议端限制；内联 `content` 的层不受影响，会照常展开 |
| 注入内容里出现 `#forward-unsupported-carrier` | 该层是 `com.tencent.multimsg` 卡片或引用内转发 | 属载体限制，当前仅提供摘要，不展开正文 |
| 注入内容里出现 `#forward-budget` | 触发了深度/节点/次数预算 | 可调大 `max_nested_depth`（0-10）或 `max_messages`；读取次数上限为内部保护（单次触发 32 次） |

## 维护者

- 原作者：**NoFizz**（[原始仓库](https://github.com/NoFizz/astrbot_plugin_let_me_check)）
- 当前维护：**大肥鱼**（[cmdst/astrbot_plugin_let_me_check](https://github.com/cmdst/astrbot_plugin_let_me_check)）

## 如何贡献

代码贡献请向[当前维护仓库提交 Pull Request](https://github.com/cmdst/astrbot_plugin_let_me_check/pulls)。反馈问题时，请删除聊天正文、QQ 号和访问凭据。

## 已知限制

- 多层嵌套的解析、注入与请求组装已在 AstrBot 4.30.3 上离线验证；未验证真实 QQ 协议端和线上模型收到的最终请求。开发者如需复跑组装测试，可在装有 AstrBot 依赖的 Python 环境中设置 `ASTRBOT_TEST_CORE_ROOT` 指向 AstrBot 源码根后运行 `python -m pytest tests/`。未设置时仅跳过两项真实 core 组装测试；探针使用隔离的临时数据根。
- `com.tencent.multimsg` 卡片与引用消息内的转发目前只提供摘要/说明行，不展开正文。
- 嵌套展开是逐条顺序进行的（受共享读取次数与超时保护），极端宽/深的转发树可能触发单次解析超时；该条会在注入正文里留下 `[转发内容读取失败：资源不可读] #forward-unavailable` 说明，并清除去重标记，允许用户重发后重试。
- 首条消息单独超过字符预算时不会被丢弃、也不会裁剪字符，但会追加 `#forward-truncated` 说明，避免把「兼容例外保留」误当成完整预算内正文；若首条图片超预算，只把注入图片裁到上限，正文保留。

## 许可证

本项目基于 [AGPL-3.0](LICENSE) 许可证开源。
