# 课题文献与个人 AI

## 选择原文与检索范围

`powerlit-plan outline` 读取已登记的解析 JSON，输出标题、版本、段落、切片边界和候选图注。先核对来源、许可和授权对象，再选择可见章节。章节的段落首尾编号均包含在范围内，图注可以跨多个片段。

~~~powershell
uv run --locked powerlit-plan --help
uv run --locked powerlit-review --help
uv run --locked powerlit-verify --help
~~~

- `powerlit_mcp.review.ReviewPlan` 定义单篇案例的 DOI、版本、授权对象摘要、课题、角色、有效期和章节范围。需要预先批准的对象和独立的快照目录。测试中的 `tests/check_reusable.py` 展示了如何从合成论文建立临时项目。
- `powerlit-review` 准备和运行项目服务。管理端签发和撤销连接，读者端只能检索和取文。管理锁依赖 POSIX 的 fcntl。请在受控的管理进程中处理凭据，避免将输出保存至共享日志。
- `powerlit-verify` 在本地独立重放请求，核对角色、项目、授权范围、文献版本、片段、时间顺序和正文摘要。取文回执可以确认身份和定位，论证是否得到充分支持仍需阅读上下文。
- `powerlit_mcp.workbench.Desk` 与 `powerlit_mcp.remote_desk.Evidence` 用于本机和受限的工作台集成。宿主从可信登录会话取得主体及项目范围。接入方负责用户管理、任务分配、权限回调和运行环境。服务器部署和讨论界面独立于本包。
- `powerlit_mcp.phrases` 为三篇开放论文提供中文短语辅助检索。仅在当前授权范围内使用已登记的原文词组，保留实际英文检索词及原文位置。示例包括 [风光供电](https://doi.org/10.1038/s41467-021-26355-z)、[日前备用](https://doi.org/10.1038/s41467-026-69015-w) 和 [非洲电力普及](https://doi.org/10.1038/s41467-024-48450-7)。没有附带论文正文。

## 可选只读客户端

`powerlit-team` 通过本机 stdio 向兼容的 AI 客户端提供 tasks、search、fetch、context 四项工具。部署者需自行提供兼容的 HTTPS 工作台，配置个人 AI 连接，并将任务限定到所属人及指定论文。该客户端不具备提交或发布能力。

1. 使用管理员确认过的主机名。通过环境变量 `POWERLIT_TEAM_HOST` 指定，或在个人主目录的 `.config/powerlit-mcp/team-host` 文件中写入一行主机名。仅填入 DNS 名，如 `research.example.org`，不用协议、路径或端口。环境变量优先，未指定时不会连接到任何默认站点。
2. 在客户端的私密设置中提供 `ACADEMIC_HUB_AGENT_TOKEN`，从独立环境运行 `powerlit-team`。不要把该值写入仓库、共享配置或聊天消息。
3. 程序向配置站点的 `/research/agent/` 下相应操作发送 HTTPS POST 请求。工具参数不能修改站点。每条连接使用独立进程和身份。结束后在工作台撤销该连接。

本机单人检索命令 `powerlit-mcp` 不要求以上两项配置。
