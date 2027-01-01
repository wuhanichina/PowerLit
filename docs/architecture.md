# PowerLit 系统架构

研究者从题录进入原文，核对证据后再形成分析。主程序管理本机文献，MCP 提供可选的只读访问。两者独立安装。

| 模块 | 输入与职责 | 输出与核对入口 |
|---|---|---|
| [主程序](../src/powerlit/) | 归档 PDF、管理题录和解析结果 | 受控文献目录及本机数据库，见[推荐工作流](../README.md#推荐工作流) |
| [证据索引](../src/powerlit/services/evidence_index.py) | 将解析结果组织为可检索片段 | 版本、来源、命中与过滤，见[索引测试](../tests/test_evidence_index.py) |
| [MCP 附加包](../addons/powerlit-mcp/) | 在授权范围内访问目录和原文 | [目录](../addons/powerlit-mcp/docs/catalog.md)、[批量阅读](../addons/powerlit-mcp/docs/batch-reading.md)及取文回执 |
| [同步](../addons/powerlit-mcp/docs/sync.md) | 按清单验证增量，切换可用快照 | 保留发布代次，失败恢复与正文授权分别处理 |
| [工程协作](index.md) | 维护方案、交接固定版本、验证合并结果 | 工程记录与文献资料分开，原会话绑定留在仓库外或本机忽略目录 |

主程序使用 [Python 与依赖声明](../pyproject.toml)和[锁文件](../uv.lock)。附加包使用[单独的声明](../addons/powerlit-mcp/pyproject.toml)和[锁文件](../addons/powerlit-mcp/uv.lock)。工程脚本按[验收说明](acceptance.md)在隔离环境运行。更改协作模板不触发文献导入、索引重建、服务升级或重新授权。
