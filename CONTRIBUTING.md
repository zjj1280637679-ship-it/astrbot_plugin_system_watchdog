# 和我们一起改进暗智能体

欢迎修正说明、补充可复现的例子或提交代码。提问题时请说明插件和宿主版本、运行平台、预期与实际结果。请用模拟事件替代真实聊天记录。安全问题请走[私下反馈渠道](SECURITY.md)。

## 先找对文件

| 文件 | 职责 |
| --- | --- |
| `main.py` | 连接 AstrBot 事件，估算主对话用量并处理管理员命令 |
| `desk.py` | 隔离对话、保存状态、管理待办和处理后台任务 |
| `conditions.py`、`wakeboard.py` | 检查条件表达式，处理冷却、到期和停止观察 |
| `agent.py`、`memory.py` | 调用后台模型，管理私有工具与摘要 |
| `telemetry.py` | 错误分类与后台调用标记 |
| `tests/`、`qa/` | 离线回归、打包与宿主验证 |

## 在本地检查

使用 Python 3.12，在仓库根目录分别执行以下命令。前两项只需标准库，不联网、不使用模型。第三项和第四项需要 Ruff，CI 固定使用 0.11.12。

```sh
python -I -B -X utf8 qa/check.py
python -I -B -X utf8 qa/public_check.py
ruff check .
ruff format --check .
```

离线检查覆盖规则、待办、会话隔离、私有摘要、版本与文档。提交前请为改动补一个命中样本和一个反例。涉及默认唤醒时，检查恰好 82%、首次越线、持续超线、恢复与再次越线。涉及撤销时，检查迟到的模型回包不会恢复旧规则。

## 验证安装包

在安装了目标版本 AstrBot 所需依赖的 Python 环境中运行。把 `ASTRBOT_CORE` 替换为含有 `astrbot/__init__.py` 的对应版本源码根目录，把 `OUTPUT_DIR` 替换为专用输出目录。每个兼容版本各验一次，不同版本使用不同的输出目录。

```sh
python -I -B -X utf8 qa/release.py ASTRBOT_CORE OUTPUT_DIR
python -I -B -X utf8 qa/host_check.py ASTRBOT_CORE PLUGIN_ZIP
```

第一条命令先做离线检查，再打包并验证宿主加载、命令权限、事件派发、重载和卸载。通过后输出安装 ZIP 和验收记录。第二条可单独验证从 GitHub 下载的本项目 ZIP，需与当前检出版本一致。验证使用临时工作目录、模拟模型和合成事件，不应提供生产账号或生产数据。

## 准备发行

1. 同步 `metadata.yaml`、`main.py`、`qa/check.py`、README 下载示例与更新记录中的版本号。
2. 检查 `qa/check.py` 的运行文件清单、`qa/release.py` 的打包范围和最终压缩包内容。保持入口在根目录。
3. 在每个声明支持的宿主版本上跑隔离验收。从 GitHub 下载默认分支归档后再复验。
4. 为通过检查的提交创建对应的 `vX.Y.Z` 标签，附上安装 ZIP、SHA-256 和升级说明。市场提交按 [AstrBot 发布文档](https://docs.astrbot.app/dev/star/plugin-publish.html) 单独办理。

提交贡献表示你有权按本项目的 [MIT 许可](LICENSE) 提交相关内容。引用其他项目时，请保留来源、作者与适用的许可说明。
