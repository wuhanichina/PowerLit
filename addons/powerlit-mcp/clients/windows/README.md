# Windows 个人只读连接

这组独立脚本供已支持按客户端签发、刷新和撤销的 PowerLit 网关使用。Claude Code 以原生 HTTP 连接，Gemini 通过 stdio 适配器访问 HTTPS。两者共用[批量阅读工具](../../docs/batch-reading.md)，各自拥有独立授权。用户撤销其中一条连接时，另一条仍可继续使用。

## 在隔离环境验证

使用 Windows、Python 3.12 或以上版本。在本目录执行以下命令，测试只使用临时目录、合成凭据和模拟传输。

```powershell
python -I -B -S test_device.py
python -I -B -S test_gem_stdio.py
python -I -B -S test_enroll.py
```

这些文件随源码分发。安装主程序或 MCP wheel 均不会改动客户端配置。示例主机为 `powerlit.example.invalid`，默认拒绝联网和注册。

## 部署者接入约定

1. 将 `powerlit_device.py`、`gem_stdio.py` 和 `enroll.py` 复制到版本库外、仅本机当前用户可写的非同步目录。由部署者在该副本设置固定 HTTPS 主机名和与网关登记一致的客户端标识。刷新请求只发往对应主机，遇到重定向停止。请保留独立的测试副本。
2. 由已确认机主身份的管理程序调用 `enroll.enroll(name, provision)`。名称只允许 `claude` 或 `gemini`。管理程序负责实现受控的 `provision(name, verifier)`。它只接收名称和初始刷新凭据的 SHA-256 小写十六进制摘要（ASCII 字节，末尾换行）。网关须验证机主、预注册的客户端、唯一活动授权、只读范围和目标资源。管理命令、账号和密钥由部署者在本机管理。
3. 回调成功时返回字典。字段 `ok` 和 `active` 都为真，`grant_id` 为非空管理标识，`expires_at` 为将来的 Unix 秒，`client_id`、`resource` 和 `scope` 与设备配置严格一致。范围为 `powerlit:read offline_access`。本地以 [Windows DPAPI](https://learn.microsoft.com/en-us/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata) 加密，原子保存。每个 Windows 用户只应在自己控制的设备上注册。
4. Claude Code 配置 HTTP 服务 `powerlit_remote`，URL 为 `resource("claude")`，将 `headersHelper` 设为绝对路径的 Python 执行 `-I -B -S`、脚本绝对路径及参数 `claude`。命令按宿主的 shell 规则引用，输出只交给客户端。Gemini 将同名连接设为 stdio，使用 Python 的绝对路径，参数依次为 `-I`、`-B`、`-S`、脚本绝对路径和 `gemini`。配置文件内不放令牌。适配器只接受九项只读工具，网关负责再次校验身份、操作和文献范围。
5. 验收时先查工具清单，再在两端各读两页目录及同一对已授权版本，比较字符区间和全文校验值。重启后核对续期。使用独立测试授权验证单撤、过期及跨客户端拒绝。

## 续期和恢复

每端单独加锁，锁内读取当前状态。刷新时先建立 TLS，写入待确认标记，收到新凭据并保存后才交付访问令牌。授权有效期由网关控制。服务端应保证客户端和资源绑定、刷新轮换以及逐连接撤销。两端在同一 Windows 账户下运行，系统用户边界与客户端逻辑隔离应分别考虑。

- `provisioning` 表示初次交接尚未确认。已有本地记录不会被自动覆盖。
- `pending` 表示不能确认网关是否已消费原刷新凭据。避免直接重试或恢复历史凭据文件。
- `denied` 表示令牌端点明确返回失效。先查管理页对应连接，必要时撤销该条、移走失效的设备文件并重新登记。

凭据文件、服务地址、主机配置、授权记录和真实取文结果只留在各自受控环境。

## 网关约定和故障恢复

令牌端点位于固定主机的 `/research/powerlit/oauth/token`，资源分别以 `/claude/mcp` 和 `/gemini/mcp` 结尾。成功响应必须包含与配置完全相同的 resource 和 scope，token_type 为 Bearer，expires_in 为 1 至 3600 的整数秒。访问令牌和刷新凭据分别使用 `placcess_` 与 `plrefresh_` 前缀，后接 43 个 URL 安全字符。每次成功刷新均须返回不同的新刷新凭据。客户端会在剩余时间不超过 150 秒时主动续期。正常使用应选择长于该阈值的访问期限。

Gemini 适配器要求无会话的 JSON 网关，调用响应使用 application/json，通知可以只返回 202。需要 SSE、会话标识或强制版本头的网关应先另行验证。客户端只隐藏本地异常，服务端也须保证协议错误不带凭据或内部信息。

当设备处于 provisioning 或 pending，先由管理员在服务端按客户端核对签发状态。若已有授权，撤销这一条并确认失效；若不存在，确认没有进行中的交接。关闭这一客户端的占用进程，将失效状态文件移至私有隔离目录，再生成全新的授权。禁止用旧的加密备份覆盖当前有效状态。令牌端点明确拒绝后按同一流程处理。单条访问令牌提前失效时，受信任的本机管理程序可在确认状态仍为 active 后调用一次 `Device(name).access(rotate=True)`，不要打印返回值。


排查时只显示状态字段和轮换次数。管理员在私有安装副本中导入 powerlit_device 后，可在本机运行以下片段。请勿输出完整状态对象。若认证辅助程序在刷新过程中被客户端限时终止，即使网络已恢复，也要先检查状态。

~~~python
for name in powerlit_device.NAMES:
    client = powerlit_device.Device(name)
    if client.file.is_file():
        with powerlit_device.lock(name, client.directory):
            state = client.load()
        print(name, state["state"], state.get("rotations", 0))
~~~
