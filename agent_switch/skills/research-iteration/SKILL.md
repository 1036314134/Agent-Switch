---
name: research-iteration
description: 通过 Agent Switch 的 MCP 指南接手论文迭代。兼容已有的 research-iteration 调用。
---

# 论文持续迭代

只供主会话使用。先读取 Agent Switch 的 `research_guide` 和项目 `research_status`，按服务端返回的当前指南操作。子节点不派工。仅讨论、评估或查询时不启动任务。

派工后用 `wait=true` 静默等待，外层工具也保持长等待。超时续等原 ID，不轮询、不并行改稿。若工具不可用，检查 Agent Switch 连接。
