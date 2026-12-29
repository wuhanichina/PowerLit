# 本机 OAuth 与项目授权

适用于受信任的本机管理员和模拟客户端。真实用户目录、校内统一身份平台、外部回调、公众 HTTPS 和多人远程运行均未配置。

## 复现

在本附加包目录打开 PowerShell。以下演练只生成合成题录与正文。所有网络请求都发往 127.0.0.1。程序要求使用新目录，结束后保留结果、规则和测试索引，并撤销测试会话。

```powershell
uv sync --locked --python 3.13
$env:PYTHONUTF8 = '1'
$root = Join-Path $env:TEMP ('powerlit-auth-' + [guid]::NewGuid().ToString('N'))
& .\.venv\Scripts\python.exe tests\verify_oauth.py --root $root
$cfg = Join-Path $root 'access.toml'
$cmd = '.\.venv\Scripts\powerlit-mcp.exe'
& $cmd --config $cfg access list
uv run --locked pytest -q
```

演练中的连接名仅用于区分本机模拟客户端。官方 Python MCP 客户端处理发现、S256 挑战、授权码交换、初始化和工具发现。测试用本机 HTTP 请求模拟用户打开同意页、提交一次性登录码、读取回调 URI；没有向真实插件或回调地址发送请求。

## 规则

见 [policy.example.json](../config/policy.example.json)。每条连接选择一个主体、一个预登记的客户端和一个项目。客户端应用可以由多名用户使用，用户彼此没有共享令牌。主账号可以在不同项目创建独立连接。

| 配置项 | 作用 |
|---|---|
| `clients` | 客户端标识、固定回环回调地址和凭据所在的环境变量名。不保存凭据值 |
| `projects.*.papers` | 用 DOI 或完整 paper_id 明确列出项目可用文献，每篇独立指定 original、analysis、writing 的允许组合 |
| `projects.*.members` | 项目成员和允许的材料类型。expires 可选，取 Unix 秒时间戳 |
| `connections` | 选择 subject、client、project 和 kinds。expires 与项目成员期限取更早者 |

最终权限为论文在该项目中的可见类型、项目成员权限和连接权限三者的交集。空集合不产生可读材料。没有默认全库授权。文献按 ID 授权，后续同 ID 新版本仍沿用这一授权。分析和范例的读取权不会自动授权原文。相同论文在项目甲可以允许原文，在项目乙可以仅允许写作范例。持有某类材料的用户可以看到对应论文题录。

每次读取重新核对连接状态。全文、DOI、标题和筛选查询在 SQL 截取结果前限制论文集合；get_paper 只返回允许的材料版本；fetch 和 context 只接受当前允许的原文片段；library_status 返回当前项目的可见计数。工具参数不决定身份。10 个只读工具共用原有身份。批量读取只允许当前授权的原文，未获授权的操作会被拒绝或返回空结果。检索仍用同一个索引的 BM25 统计量，项目之间没有物理分库。

## 管理连接

`access.toml` 复用 library、state 和可选的 outbox、examples，增加独立绝对路径 `access_db`。权限库不能放入主库、索引、待发队列或范例路径中。增量同步 不会将权限随索引恢复。示例命令沿用上节的变量。

```powershell
& $cmd --config $cfg access apply (Join-Path $root 'policy.local.json')
& $cmd --config $cfg access list
& $cmd --config $cfg access revoke alice-grid
& $cmd --config $cfg access enable alice-grid
```

- `apply` 原子替换整份规则，未列出的旧连接会失效。有效权限或客户端登记发生变化时，清除受影响连接的未用登录码、授权码和已发令牌。对同名已停用连接修改规则仍保持停用。重复应用相同规则不影响其他连接。
- `revoke` 使该连接下一次读取和刷新都失败。`enable` 允许重新授权，旧令牌仍然失效。撤权不能收回已经返回到客户端的内容。
- `access issue alice-grid` 由受信任本机管理员签发单次登录码，有效期 5 分钟。新签发会作废该连接此前未用的码。登录码只在受控本地终端和同意页使用，不要写入聊天、规则文件或日志。
- 管理命令不通过 MCP 暴露。本机文件权限是管理员边界。能直接访问主库、索引、命令行或权限库的系统用户可独立读取或管理数据，不能将本机目录共享给学生。不要为同一受限索引另开单用户服务。

## 单独启动本机服务

本机浏览器和客户端都在同一台电脑运行。为每个客户端单独提供 32–256 位 URL 安全字符组成的强随机凭据，服务及预登记客户端使用相同的对应值。示例仅在当前会话生成临时值。

```powershell
$python = '.\.venv\Scripts\python.exe'
$env:POWERLIT_OAUTH_DESKTOP = & $python -c "import secrets;print(secrets.token_urlsafe(32))"
$env:POWERLIT_OAUTH_NOTEBOOK = & $python -c "import secrets;print(secrets.token_urlsafe(32))"
$env:POWERLIT_OAUTH_STUDENT = & $python -c "import secrets;print(secrets.token_urlsafe(32))"
& $cmd --config $cfg serve --transport oauth --port 8877
```

连接地址为 `http://127.0.0.1:8877/mcp`。不设置公网监听，不接受动态客户端注册。预登记的本机机密客户端采用 client_secret_post、授权码、PKCE S256、固定回调地址、state、powerlit.read 范围及完整资源 URI。授权码 60 秒有效且单次兑换。访问令牌最长 10 分钟。刷新令牌在 7 天的总期限内轮换，成员与连接到期时间优先。重复提交已消费的刷新令牌会撤销对应的令牌系列。数据库按摘要查找凭据。临时授权请求保存在单一进程中，进程重启后需重新开始未完成的授权。

## 后续接入

当前身份确认依赖本机管理员签发的一次性码。正式接入前要确定真实身份提供方，按稳定的签发方与用户标识关联成员，分离管理员和查询进程权限，配置 HTTPS、真实预注册回调、密钥托管、速率和内容配额，测试账号停用、跨项目复制链接和共享对话的数据边界。当前 SDK 组合服务只面向本机验证。

协议参考包括 [MCP 授权规范](https://modelcontextprotocol.io/specification/latest/basic/authorization)、[OAuth 安全实践 RFC 9700](https://www.rfc-editor.org/rfc/rfc9700.html)、[资源指示 RFC 8707](https://www.rfc-editor.org/rfc/rfc8707.html)。接入前请按客户端的官方说明验证回调、凭据配置与刷新行为。
