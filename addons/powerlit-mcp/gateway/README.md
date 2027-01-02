# PowerLit 独立登录和成员管理

这是随源码发布的可选 Linux 网关。它使用已安装的 `powerlit_mcp.catalog.owner` 和 `Catalog`，提供与本机版相同的九个只读工具。成员注册、权限审批和 OAuth 管理在网页上操作，不作为模型工具开放。单机用户无需安装本目录。

## 谁能读什么

- 管理员登录后可配对自己的客户端、批准成员、拒绝申请、撤销阅读资格或单独断开一条连接。管理员的设备配对与成员注册分别进行。
- 成员用自己的姓名、账号和密码注册，将四个英文字母的申请码私下告诉管理员。管理员核对姓名、账号和申请码，选择「批准长期只读」。申请码不区分大小写，24 小时后或累计输错五次后，由成员重新登录获取新码。申请码不能用于登录。
- 成员重新登录，在 ChatGPT 中连接并选择「允许只读访问」。成员身份仅支持 ChatGPT，按可信读者范围取文，不包含管理员私有文献。只有确认有权共享的资料才应放入共享范围。启用前核对来源策略，尤其是私有清单、版次限制和下架清单。课题授权及任务型 AI 仍使用各自的工作流。
- 成员资格长期有效，直至管理员撤销。浏览器会话为 7 天，访问令牌通常为 1 小时，刷新凭据滚动续期，连续 180 天未续期时须重新连接。这些到期都不要求重新审批。
- 管理员在「成员管理」里撤销一人，同时作废新站中该成员的会话、待确认同意和所有连接。下次读取、续期和交付前检查均以当前权限为准。已经送达的数据不能收回。拒绝或撤销后，旧账号不会自动恢复。

## 独立部署

使用 Python 3.12 以上且满足[附加包版本约束](../pyproject.toml)的环境。从附加包目录安装 `python -m pip install . -r gateway/requirements.txt`。在两个非特权 Linux 服务账号下从 `gateway` 目录执行命令。网关通过回环 HTTP 接入 TLS 代理，阅读器只用 Unix 套接字。密码散列、授权记录、目录、索引和用户配置都放在 Git 工作区以外。

两个服务使用一致的环境变量。以下地址和用户名仅为示例，须替换为实际获准的配置。

| 变量 | 配置 |
| --- | --- |
| `POWERLIT_ORIGIN` | 如 `https://powerlit.example.invalid`，必须换成自己的 HTTPS 主机，不带端口或路径 |
| `POWERLIT_STATE_DIR` | 网关专用持久化绝对目录，权限 0700，管理员、成员和连接数据库共用同一文件系统 |
| `POWERLIT_GATEWAY_RUN` | 网关管理的独立运行目录，阅读器能穿越该目录并连接其中的 access.sock |
| `POWERLIT_MEMBER_SOCKET` | 阅读器管理的独立目录下的套接字绝对路径 |
| `POWERLIT_GATEWAY_USER`、`POWERLIT_READER_USER` | 网关与阅读器的系统用户名，默认 powerlit-web 和 powerlit-reader |
| `POWERLIT_READER_GROUP` | 仅供两端通信的共同组。网关须能设置该组，阅读器的套接字须由该组持有，权限 0660 |
| `POWERLIT_AUTHORS_DB` | 可选，只读署名补充表的绝对路径 |

1. 新实例由网关账号运行 `python -B -m powerlit_owner --init`。首次创建独立管理员标识，再次执行保留原标识。使用本机磁盘及 SQLite DELETE 回滚日志，成员撤销依赖跨文件事务。备份和恢复须保持身份、授权及撤销事件一致。
2. 由网关账号运行 `python -B -m powerlit_owner --port 8080`。由阅读器账号运行 `python -B -m powerlit_owner.reader --database "$DATABASE" --policy "$POLICY"`，按需加 `--editions "$EDITIONS"`。输入见[只读目录](../docs/catalog.md)。由服务管理器建立和回收各自运行目录，勿清理在用的套接字。阅读器仅需读取已发布目录和策略，无需访问身份数据库。
3. 反向代理只向指定 HTTPS 主机提供 `/research/powerlit/`、`/.well-known/oauth-authorization-server/research/powerlit` 和 `/.well-known/oauth-protected-resource/research/powerlit/` 下对应的资源发现路径。保留 Host 和 Origin，限制请求体 32 KiB，限制登录、注册和令牌端点频率。禁记查询串、凭据、请求体和返回正文。批准路径和登录页同源。
4. 管理员打开 `/research/powerlit/`，选择「管理员登录」。在受控管理终端由网关账号执行 `python -B -m powerlit_owner.pair`，从标准输入只确认本人浏览器的配对码。切勿用管理员配对程序批准成员。
5. ChatGPT 使用 `/research/powerlit/mcp`，Grok Bot 使用 `/research/powerlit/grok/mcp`，各自通过 OAuth 同意。设备端见 [Windows 连接](../clients/windows/README.md)。服务器端 `python -B -m powerlit_owner.device_grant provision claude` 或 `gemini` 仅从安全标准输入接收设备生成的验证摘要。不要在聊天、仓库或日志里传递凭据。

已有管理员阅读服务可单独配置 `POWERLIT_CATALOG_SOCKET` 及 `POWERLIT_BATCH_SOCKET`（后者默认跟随前者）。此时需要预先存在、能由原服务校验的管理员身份。两条管理员路径都须与成员路径分开。成员不会回退到管理员通道。切换域名时逐客户端重新同意，保留旧服务、授权和在途断点，待另行批准后再处理旧入口。

## 离线验证

在已安装上述依赖的独立检出目录，从 `gateway` 运行 `python -B -m unittest discover -s tests`，用 `node --check powerlit_owner/web/owner.js` 检查前端。测试使用临时 SQLite 和合成文献，不连接正式服务。撤销回滚用例有意让数据库拒绝一次写入，预期返回 503 且原状态不变。
