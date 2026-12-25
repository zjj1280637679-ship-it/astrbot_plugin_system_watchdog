![暗智能体，一只守着笔记本和小铃铛的夜猫头鹰](docs/images/night-watch.webp)

# 暗智能体

**给 AstrBot 一位能自己结束观察的后台助手。** 你照常聊天，它在后台留意上下文用量、响应耗时和工具运行情况。什么时候叫醒它，什么时候让它休息，都可以按对话设置。

**0.2.3**　·　AstrBot **4.30.4 / 4.30.5**　·　Python **3.12**　·　[MIT](LICENSE)

[下载安装包](https://github.com/zjj1280637679-ship-it/astrbot_plugin_system_watchdog/releases/latest)　·　[进阶指南](docs/guide.md)　·　[数据与费用](docs/privacy.md)　·　[故障排查](docs/guide.md#troubleshooting)　·　[更新记录](CHANGELOG.md)

## 你可以让它帮什么忙

比如，最近回复偶尔很慢。你想让它在响应超过 6 秒时复查一次，等到有一次成功响应不超过 2 秒，就结束这轮观察。即使之后又变慢，这条已经撤销的规则也不会再叫醒它。

![慢响应示例。6.1 秒时排队，1 分钟后的 8 秒仍在冷却，之后 2 秒成功便撤销，再次 7.5 秒不再触发。](docs/images/slow-response.svg)

上图是[临时慢响应规则](docs/guide.md#slow)的示例。你也可以让它在历史图片达到 8 张时回看，或约它十分钟后再检查一次。每个对话都有自己的规则和记录。

**默认只有一种自动唤醒条件。** 接通后台模型后，主对话上下文用量从线内升到 **超过 82%** 时排队一次。持续在线上方不会反复唤醒。[看看六轮对话里它会醒几次](docs/guide.md#redline)

## 先试一条，不用配模型

### 1　安装插件

在 AstrBot 管理页的插件管理中选择从 Git 仓库安装，粘贴这个地址。

```text
https://github.com/zjj1280637679-ship-it/astrbot_plugin_system_watchdog
```

也可以从 [Releases](https://github.com/zjj1280637679-ship-it/astrbot_plugin_system_watchdog/releases/latest) 下载 `astrbot_plugin_system_watchdog-v0.2.3.zip`，选择从文件安装。插件无需额外安装 Python 依赖。老用户请先看[升级和回退](CHANGELOG.md)，尤其是没有默认更新来源的 0.2.1 试用版。

### 2　用管理员私聊试算

第一次试用，建议在插件配置里把**允许观察的会话**选为自己的测试私聊，**后台对话提供商实例**先留空。保存并重载，在管理员私聊中发送下面这条消息。如果你改过命令前缀，记得替换开头的 `/`。

```text
/syswatch 试算 {"kind":"request","history_images":8} | kind == 'request' and history_images >= 8
```

看到 `{"matched":true}` 就说明命中了。把样本里的 `8` 改成 `7`，保留右边的条件，再试一次会得到 `{"matched":false}`。这两次试算都在本地完成，**不会登记规则，也不会调用后台模型**。

### 3　想让它真正醒来时

先发一条普通消息，等机器人回复，确保私聊已有对话编号。确认观察范围后，在插件配置中选择一个已启用、支持工具调用的**对话提供商实例**，保存并重载。逐条发送下面的命令。

```text
/syswatch 唤醒 请用一句话记录这次测试，保持现有规则不变。
/syswatch 状态
/syswatch 最近
```

`{"queued":true}` 表示已经排队。等待“已完成”次数增加，再查看“最近”。后台记录不会主动发到群里。确认模型能正常响应后，再去[设置第一条规则或定时器](docs/guide.md)。

> [!IMPORTANT]
> `sessions` 留空会观察宿主允许的所有会话，可能包括群聊。接入模型前请核对范围和旧计划。管理命令只能操作管理员当前私聊中的当前对话。

## 什么时候该让它休息

| 想做什么 | 在管理员私聊中发送 |
| --- | --- |
| 查看现有规则与定时器 | `/syswatch 列表` |
| 结束一条名为“临时慢响应”的观察 | `/syswatch 撤销 临时慢响应` |
| 暂停本对话，保留已登记规则 | `/syswatch 暂停` |
| 恢复本对话 | `/syswatch 恢复` |
| 查看更多用法 | `/syswatch 帮助` |

切换对话或只在某份 AstrBot 配置中停用插件，旧待办和定时器仍可能执行。要停止所有会话，请在插件管理中全局停用。

## 它能看到什么

- **观察范围**　从事件计算用量、数量、耗时和错误类型。插件不会把主聊天全文、原图或工具原始输出作为观察材料发给后台模型。
- **模型输入**　唤醒时会发送相关指标、你写的手动指令、规则和私有历史。摘要也可能产生费用。私有记录以明文 JSON 存在本机，别把密钥写进命令。
- **操作权限**　后台模型只管理本对话的观察规则和定时器。它会摘要自己的历史，不接管主对话压缩，也没有改写工作区文件的工具。

[了解存储路径、归档、备份与清理](docs/privacy.md)　·　[查看支持的事件、条件与限制](docs/guide.md)

## 一起改进

遇到问题时，欢迎带着一条**虚构样本**来[提交反馈](https://github.com/zjj1280637679-ship-it/astrbot_plugin_system_watchdog/issues/new/choose)。请勿公开日志里的对话、身份标识和密钥。[贡献指南](https://github.com/zjj1280637679-ship-it/astrbot_plugin_system_watchdog/blob/main/CONTRIBUTING.md)中有离线测试和隔离宿主验证方法。

插件独立实现。接入方式参考 [AstrBot 插件开发指南](https://docs.astrbot.app/dev/star/plugin-new.html)，上下文用量判断对照了 [4.30.4](https://github.com/AstrBotDevs/AstrBot/blob/v4.30.4/astrbot/core/agent/context/manager.py) 与 [4.30.5](https://github.com/AstrBotDevs/AstrBot/blob/v4.30.5/astrbot/core/agent/context/manager.py) 的宿主行为。猫头鹰图标与封面为本项目使用 AI 生成的原创插画。

由 [zjj1280637679-ship-it](https://github.com/zjj1280637679-ship-it) 维护，按 [MIT 许可证](LICENSE) 开源。
