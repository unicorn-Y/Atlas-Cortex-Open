# Atlas Cortex

Atlas 的跨设备、跨 Agent 记忆系统源码快照（2026-12-22）。

## 组成

- `core/atlas/cortex/`：存储、采集适配器、召回、日记、习惯、反思、同步、治理与 MCP。
- `core/atlas/api/cortex_router.py`：REST 和 HTTP MCP 路由。
- `apps/cortex-watch/`：监控桌面应用。
- `frontend/src/renderer/`：记忆页面与 Cortex 组件。
- `scripts/`：守护及维护入口。
- `core/tests/`：Cortex 测试源码。

## 使用

将这些路径合并至兼容的 Atlas 源码树，按 Atlas 的 Python 与前端依赖配置环境，在 FastAPI 应用中挂载 `cortex_router.router`。MCP 入口为 `python -m atlas.cortex.mcp_stdio`。桌面监控的启动方式见 `apps/cortex-watch/` 内脚本。前端依赖 Atlas 的公共组件和服务。

运行数据库、WAL、日志、备份及密钥保留在本机，不包含在此源码仓库中。初始化样例使用合成数据。来源与文件清单见 `SOURCE_MANIFEST.json`。

公开版移除了个人日记、会话标识和设备别名。守护进程的远端检查需显式设置 `CORTEX_GUARD_SSH_HOST`。
