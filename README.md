# AstrBot ActivityWatch Scene Awareness

将 ActivityWatch 采集的桌面活动转化为 AstrBot Agent 可使用的实时场景：当前事务、窗口焦点、应用分类、离席状态和最近活动概况。

## 功能

- 增量读取 ActivityWatch 的窗口、AFK 及增强上下文事件
- 使用可选 LLM 将最近活动归纳为一个主事务和最多两个并行事务
- 在每轮 LLM 请求前注入当前场景，不写入对话历史
- 维护 ActivityWatch 应用分类，支持置信度阈值和手动确认
- 可通过 Tavily 搜索辅助识别陌生应用，仅提交应用文件名
- 发现新应用后可向指定 AstrBot 会话合并发送分类提醒
- 提供当前场景查询、分类确认和放弃确认三个 Agent Tools
- 提供插件管理面板，查看状态并处理待确认分类
- ActivityWatch 离线或用户 AFK 时停止输出过期场景

## 依赖与兼容性

- AstrBot `>=4.27.3,<5`
- Python 3.10 或更高版本（随 AstrBot 运行环境）
- 一个 AstrBot 运行环境可访问的 [ActivityWatch](https://activitywatch.net/) Server
- Python 包 `aiohttp>=3.9,<4`（安装插件时由 AstrBot 自动处理）
- 场景识别和应用 AI 分类需要已在 AstrBot 配置的 LLM Provider
- 联网辅助分类为可选功能，需要 Tavily API Key

插件通过 ActivityWatch HTTP API 工作，不要求 ActivityWatch 与 AstrBot 采用相同部署方式。默认地址是 `http://127.0.0.1:5600`；如果 AstrBot 运行在 Docker 中，`127.0.0.1` 指向容器本身，请改为容器能够访问的宿主机地址，并确认 ActivityWatch Server 已允许该网络连接。

## 安装

在 AstrBot WebUI 插件市场安装，或手动克隆到插件目录：

```bash
cd AstrBot/data/plugins
git clone https://github.com/GoblinCwl/astrbot_plugin_scene_aw.git
```

随后在 AstrBot WebUI 中重载插件。若依赖没有自动安装，可在 AstrBot 环境中执行：

```bash
pip install -r data/plugins/astrbot_plugin_scene_aw/requirements.txt
```

## 快速配置

1. 启动 ActivityWatch，并确认 AstrBot 所在环境可以访问其 HTTP API。
2. 设置 `category_sync_aw_base_url`，指向汇集各设备活动的中心服务器。
3. 为 `scene_llm_provider_id` 选择一个 AstrBot LLM Provider。
4. 如需自动维护应用分类，再设置 `category_llm_provider_id`。
5. 重载插件，在插件管理页面打开本插件的管理面板检查连接与分类状态。
6. 确认运行稳定后，再按需开启新应用主动提醒。

## 多设备与历史汇总

插件按中心服务器窗口数据桶的 `hostname` 发现设备，默认直连 `http://<hostname>:5600`。在「活动设备」编辑别名、实时 API 地址、优先级和状态。别名只用于展示和提醒。上次在线记录插件成功访问设备的时间，同步数据时间取中心服务器最新窗口事件的结束时间。

- 启用时实时采集并统计历史。停用时停止直连，保留历史。忽略时不再参与实时采集、历史汇总和新应用提醒。
- 同一设备提供 `currentwindow` 和 `afkstatus` 两种数据桶，分别记录 `data.app` 和 `data.status`（`not-afk` 或 `afk`）。实时与历史共用优先级，数字越大越优先。历史重叠时段只归属一个设备，同优先级按主机名排序。
- 最近活动和分类画像统计所有启用设备近 60 分钟的实时采样，扣除各自离席时间，重叠时段按历史统计的优先级只计一次。切换主设备保留已采集记录。
- 主设备决定当前焦点和主事务。其他设备持续活跃达到场景保持时间后独立调用模型识别并行事务，沿用识别冷却时间和事务总数上限。
- 同优先级保留当前设备。优先级更高的设备持续活跃 30 秒后接管，当前设备离席时立即重选。短暂断连保留场景，超过心跳阈值才判定离线。
- 分类统一读写中心服务器。插件不覆盖各终端的本地分类。中心服务器离线时使用缓存的设备和规则，暂停新应用提醒，恢复后补扫同步数据。

下列接口通过 AstrBot 插件 API 调用，前缀为 `/api/v1/plugins/extensions/astrbot_plugin_scene_aw`。调用方在服务端使用 `X-API-Key`，不要将密钥或带窗口标题的原始状态直接发给访客。

- `GET /dashboard/state` 保留原有字段，新增 `primary_device` 和 `devices`。无活跃设备时主设备为 null。
- `GET /activity/summary?days=7&end=2026-12-18` 按北京时间返回截至指定日期的 1–31 个自然日，默认近 7 天含今天。可选 `device` 按 hostname 筛选。返回 `daily`、`totalSeconds`、`categories`（含应用明细）、`updatedAt` 和 `lastActivity`。仅统计非离席窗口，排除 LockApp.exe。重叠时段按优先级、主机名顺序归属，不应用实时切换等待时间。


## 主要配置

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `category_sync_aw_base_url` | `http://127.0.0.1:5600` | ActivityWatch 中心服务器，沿用原分类同步地址 |
| `scan_interval_seconds` | `30` | ActivityWatch 增量扫描间隔，最小按 10 秒执行 |
| `startup_lookback_minutes` | `10` | 启动首次扫描的回溯时间 |
| `aw_offline_after_seconds` | `180` | 无 heartbeat 后判定离线的时间 |
| `scene_llm_provider_id` | 空 | 场景分析使用的 AstrBot Provider |
| `category_llm_provider_id` | 空 | 应用分类使用的 AstrBot Provider |
| `context_injection_enabled` | `true` | 向本轮 LLM 请求注入实时场景 |
| `category_classify_on_startup` | `false` | 启动时自动分类全部未知应用 |
| `category_auto_apply_confidence` | `0.9` | 普通 AI 分类自动写回的置信度阈值 |
| `tavily_api_key` | 空 | 启用陌生应用联网辅助识别 |
| `category_web_auto_apply_confidence` | `0.5` | 联网识别结果自动写回阈值 |
| `new_app_notification_enabled` | `false` | 主动发送新应用分类提醒 |
| `new_app_notification_unified_msg_origin` | 空 | 主动提醒的目标会话 UMO |

其余灵敏度、统计窗口、分类定义和提示词均可在 AstrBot 插件配置页调整。建议先使用默认值运行一段时间，再根据 ActivityWatch 数据密度微调。

## 新应用提醒

插件检查所有启用设备及中心服务器的同步记录。同名应用合并提醒，模板支持 `{device}`、`{items}`、`{count}`、`{categories}`。旧模板未填 `{device}` 时在应用名后附加设备名称。主动提醒默认关闭。启用前需要填写 `new_app_notification_unified_msg_origin`。插件发现尚未分类的新应用后，会等待一段安静时间，将多个应用合并为一条消息。

如果同时配置 Tavily、Category Provider 和分类提示词，插件会先尝试生成建议分类；否则仍会发送不含建议的提醒。Agent 只能在配置的目标会话中确认分类，且应用必须处于本次主动确认范围内。

## Agent Tools

| Tool | 作用 |
| --- | --- |
| `scene_aw_get_current_scene` | 查询实时 AW 状态、场景、焦点和更新时间 |
| `scene_aw_confirm_app_category` | 在用户明确确认后写入应用分类 |
| `scene_aw_dismiss_app_category` | 结束本次对话确认，保留网页待确认项 |

## 隐私与安全

- 窗口标题、应用名称和可选 OCR 关键词可能包含敏感信息；请保护 AstrBot、ActivityWatch 和模型服务的访问权限。
- 启用场景分析后，最近活动摘要会发送给所选 LLM Provider。
- Tavily 辅助分类只搜索应用文件名，不提交窗口标题。
- 不建议将 ActivityWatch HTTP API 直接暴露到公网；跨主机访问时应使用可信网络或反向代理访问控制。
- 插件运行态通知记录位于插件 `data` 目录，并已通过 `.gitignore` 排除，发布前不要提交本机生成的数据。

## 发布前检查

```bash
python3 -m compileall .
python3 -m json.tool _conf_schema.json >/dev/null
```

还应在实际 AstrBot 环境中验证：插件加载、ActivityWatch 连接、管理面板、一次场景识别、一次手动分类，以及启用后的一次主动提醒。

## 开发说明

本项目采用纯 **Vibe Coding** 方式开发，代码与文档由 AI 根据维护者需求生成和编辑，并由维护者在实际 AstrBot 与 ActivityWatch 环境中测试、验收和决定发布。使用或贡献代码时，请独立检查其安全性、兼容性与行为。
