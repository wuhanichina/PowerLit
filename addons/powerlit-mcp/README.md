# PowerLit MCP 0.15.0

此附加包为 PowerLit 提供只读文献检索、原文定位、项目授权及版本复核。Python 依赖、配置和索引均独立于主程序。安装主程序时不会加载附加包。原文、AI 分析和写作范例分别检索。

[独立登录与成员管理](gateway/README.md)是 0.15.0 新增的可选网关。成员自行注册，管理员核对四位英文字母后批准长期只读访问，并可随时撤销。原有九个 MCP 工具及本机安装方式保持不变。

参阅 [PowerLit 设计纲领](../../VISION.md)，了解原文查证、跨论文比较和课题协作在整个项目中的位置。

[全库目录、增量发布与权限](docs/catalog.md) 支持在题录与全文之间切换，按项目、成员和个人 AI 任务限定查询范围。桌面单机检索仍可独立使用。

[个人文献库与多轮查证](docs/owner-library.md) 提供九个只读工具的适配接口、按版本补充作者署名的方法，以及跨论文、跨轮次的引文复核示例。

[M14 课题组试用和性能复测](docs/group-pilot.md) 说明可共享题录、来源许可、课题文献集合、指定片段委托和增量更新。试用功能需配合支持相应操作的工作台。

[跨客户端批量读取](docs/batch-reading.md) 提供稳定的授权目录和多篇整文续读。按同一论文版本拼接各页，逐篇核对字符范围和全文摘要。

[Windows 个人只读连接](clients/windows/README.md)提供 Claude Code 和 Gemini 的独立客户端辅助程序。各端可单独续期与撤销。示例配置默认不联网，已有部署不会被自动改写。

## 用合成文献试运行

在 `addons/powerlit-mcp` 目录中执行以下 PowerShell 命令。演示程序只在系统临时目录内生成三篇合成资料，核对第 8,000 字符以后的片段及相邻上下文，退出后释放临时目录。无需账号或真实文献。

```powershell
uv sync --locked --python 3.13
uv run --locked python examples/synthetic_library.py
uv run --locked python examples/batch_reading.py
uv run --locked pytest -q
```

- [增量同步与版本恢复](docs/sync.md) 演示新增、修改、删除、断点续传和只读索引切换。
- [OAuth 和项目授权](docs/access.md) 提供独立账号与论文范围的合成配置。
- [按项目查证与个人 AI](docs/review.md) 说明文献清单、版本检查、引用回执和只读客户端。

公开源码包含通用功能、配置样例、合成演示与测试。部署地址、服务器账户、实例配置、文献正文及个人研究记录由部署者自行保管。

## 安装和查询

在本目录执行以下 PowerShell 命令。示例按 Windows 的 PowerLit 目录编写，可将绝对路径改为自己的位置。Python 3.12–3.14，SQLite 需支持 FTS5 与 MATERIALIZED 公用表表达式。开发和验证使用 Python 3.13。

```powershell
uv sync --locked --python 3.13
$env:PYTHONUTF8 = "1"
$cfg = 'C:\Example\mcp\local.toml'
$cmd = '.\.venv\Scripts\powerlit-mcp.exe'
New-Item -ItemType Directory -Force -Path (Split-Path $cfg -Parent) | Out-Null
if (-not (Test-Path -LiteralPath $cfg)) {
    Copy-Item -LiteralPath .\config\local.example.toml -Destination $cfg
}
& $cmd --config $cfg doctor
& $cmd --config $cfg scan
```

- `library` 指向包含 `metadata/papers.db` 和 `json/` 的文献目录。`state` 指向独立的可写目录。两棵目录树必须互不包含。索引含原文，请放在本机受控目录，避开代码仓库和外部同步目录。
- `doctor` 检查表结构、题录数、内存 FTS5 和现有索引状态。`scan` 检查全部登记路径和 JSON 并汇总问题。`scan --list-issues` 可在本机显示需核对的 DOI 和相对路径。该明细不由 MCP 提供。
- 首次构建或需要刷新时，执行 `& $cmd --config $cfg build`。默认遇到材料核验异常会取消发布，已发布索引仍可查询。核对问题后需要仅发布合格部分时，执行 `& $cmd --config $cfg build --allow-skips`。不修订源文件。已经有可用索引时，可直接执行以下查询。

```powershell
& $cmd --config $cfg status
& $cmd --config $cfg query 'probabilistic power flow' --limit 3
& $cmd --config $cfg query '概率潮流' --year-from 2015 --limit 3
& $cmd --config $cfg query 'methods' --kind analysis --limit 2
$hits = & $cmd --config $cfg query '电压' --limit 1 | ConvertFrom-Json
if ($hits) {
    & $cmd --config $cfg paper $hits[0].metadata.paper_id
    & $cmd --config $cfg read $hits[0].id --radius 1
}
```

## 连接本机客户端

优先使用 stdio。客户端按需启动进程，进程退出后连接结束。以下是常见客户端的配置片段，请按实际安装位置调整。

```json
{
  "mcpServers": {
    "powerlit-local": {
      "command": "C:\\Example\\PowerLit\\addons\\powerlit-mcp\\.venv\\Scripts\\powerlit-mcp.exe",
      "args": ["--config", "C:\\Example\\mcp\\local.toml", "serve"],
      "env": {"PYTHONUTF8": "1"}
    }
  }
}
```

也可使用本机 Streamable HTTP 调试。为当前会话设置随机令牌并通过客户端的密钥管理功能提供相同的 Bearer 凭据。服务地址为 `http://127.0.0.1:8876/mcp`。关闭进程后服务停止。勿将令牌写入代码或仓库配置。

```powershell
$env:POWERLIT_MCP_TOKEN = & .\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(32))"
& $cmd --config $cfg serve --transport http --port 8876
```

以上两种单用户连接都能读取当前本机索引中的全部材料。HTTP 固定令牌只用于本机连接验证。配置 access_db 后只能以 OAuth 模式启动 MCP 服务。客户端若使用外部模型，可能将查询结果传给对应平台，使用真实材料前应确认分发范围。

## 工具和返回值

| 工具 | 用法 |
|---|---|
| `list_papers(snapshot, cursor, limit)` | 无关键词枚举获准题录，首次可不传参数 |
| `read_papers(snapshot, papers, cursor, limit)` | 按顺序读 1–8 篇同批次原文，游标与论文顺序绑定 |
| `search(query)` | 搜原文片段，名额不足时补充匹配题名的论文首片段。结果含 id、title、url |
| `fetch(id)` | 返回一个原文结果项，含逐字文本和来源信息 |
| `get_paper(identifier)` | 按 DOI 或 paper_id 取题录、材料版本和原文首片段 ID。题录可能尚无正文 |
| `evidence(phrase, limit, doi, venue, year_from, year_to, section)` | 搜原文，后六项可选。venue 按期刊名匹配，section 按章节名子串筛选 |
| `context(id, radius)` | 读取相同版本前后各 0–3 个片段，可沿相邻 ID 继续阅读 |
| `analysis(phrase, limit, doi)` | 搜 AI 分析或卡片的结构化内容，返回 AI_not_evidence |
| `examples(phrase, limit, doi)` | 搜人工选编的例句，返回 style_only |
| `library_status()` | 返回当前代号、构建时间、收录及异常统计 |

全文检索按词序匹配连续短语。英文按 unicode61 分词，连续汉字生成相邻双字词，SQLite FTS5 用 BM25 排序。支持 2–128 字符，默认 5 条、最多 20 条。英文不做任意词内子串匹配，不自动翻译、扩展缩写或合并跨段词组。以 DOI 为完整查询时返回首片段。题录链接优先用 DOI，缺 DOI 时返回版本 URN。查证时使用 fetch 的文本和定位字段。

正文按 Markdown 标题及空行分段，标题计段。单片最多 1,600 字符，长段重叠 160 字符。`char_range` 为源 JSON 的 `content` 中从零开始、左闭右开的 Unicode 字符区间。`paragraph` 和 `part` 从 1 开始。页码只来自能唯一匹配整片文本的页记录，`page_index` 按零基序号换算，缺少可靠页记录时返回 null。PDF 实际页与期刊印刷页应分别理解。`version` 为材料文件 SHA-256，`generation` 是整批索引代号。片段标识包含论文、材料、版本和切分规则，更新后旧 ID 不能指向新文本。

## 数据与刷新

- 源端使用 SQLite `mode=ro`、`query_only` 和短读事务。题录优先用 DOI 识别，缺 DOI 时沿用 PowerLit 的 dedupe_key 并核对题名。登记路径兼容 Windows 和旧系统绝对路径，按 `literature/json/` 后的相对路径重定位。仅允许实际 JSON 目录内的文件。未登记文件不自动发布。
- 原文、AI 分析及写作范例分开建 FTS 表。旧分析的原文版本关系标为 unverified，引用时必须回查正文。卡片只提取分析字段，不读取卡片中的本地文件链接，忽略 unknown 占位值。
- 写作范例可在 TOML 中指定 `examples` 指向独立 UTF-8 JSONL。每行采用下列结构，使用 `paper` 返回的 original 版本号替换示意值。仅收录与当前正文版本吻合的例句。下例为合成内容。

```json
{"doi":"10.0000/demo.grid","text":"The operating point is held fixed across all cases.","purpose":"算例条件","provenance":"合成改写","source_version":"填写原文 JSON 的 SHA-256"}
```

- `build` 目前执行本机全量重建，单次只运行一个构建进程。临时库通过 FTS 完整性和 SQLite quick_check 后封存，原子替换 `CURRENT`。每次工具调用都重新读取指针并打开只读快照。旧代保留供已有读者使用，构建时需为新旧两份索引预留空间。不要覆写已封存文件。
- 数据库和 JSON 文件未使用跨文件事务。建议在本机一批解析完成后刷新，构建期间源文件可能继续更新。增量同步使用单独配置和目录，不会自动接管原有快照。OAuth 使用独立权限库。

## 测试

在本目录执行 `uv run --locked pytest -q`。附加包使用 `check_*.py` 发现规则，让主项目的常规 pytest 不依赖 MCP。默认只使用临时合成库，包含完整的 stdio 与本机 HTTP 客户端测试。

真实库检查仅在显式执行下列命令时运行。它要求已建好包含电力系统中英文论文、页映射与分析材料的索引，使用临时回环端口，退出时自动关闭，输出汇总和逐次时延。工具用 12 个固定专业查询预热后顺序测量，检查返回原文和页映射。适用于当前研究库，其他语料应相应调整查询集合。

```powershell
& .\.venv\Scripts\python.exe tests\verify_local.py --config $cfg --repeats 10
```

### 按卷期统计表达使用篇数

机主全库接口示例（参数仅作演示）

```json
{"field":"issue_phrase","journal":"IEEE Transactions on Power Systems","volume":"40","issue":"2","query":"power balance","limit":4}
```

调用 `search` 时填写库内刊名全称。纯数字卷期忽略前导零。逐篇检索可读原文片段，沿用 evidence 的参考文献过滤规则。英文按词界匹配，忽略大小写，连续空白合并为一个空格。中文按连续字符串匹配。每个论文 ID 最多计一次。

- `indexed` 为库内该卷期收录篇数，`readable` 为其中有可检索片段的篇数，`matched` 为命中篇数。使用比例 `matched_fraction` 按 matched / readable 计算，分母为零时不计算。
- `missing_volume_or_issue` 为全刊卷号或期号缺失的记录数，其中 `missing_volume` 统计全刊缺卷记录，`missing_issue_in_volume` 统计指定卷内无期号记录。省略 issue 时统计整卷，包含无期号记录。库内收录数与出版目录总数可能不同。
- `limit` 只控制返回的命中示例数。用示例 id 调用 evidence 可查看原文。

升级、超过 500 篇的首次迁移、权限回调及回滚流程见[个人文献库说明](docs/owner-library.md)。
