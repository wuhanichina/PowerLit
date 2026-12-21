# M14 课题组试用和性能复测

## 一次完整的试用

1. 导师新建独立试用课题，在协作设置中开启题录发现。首轮采用模拟身份、合成资料或已有明确来源许可的文献。旧课题继续沿用原有接口。
2. 成员用题名、作者、期刊名、年份或 DOI 找到相关论文。核对题录后分别申请阅读和个人 AI 使用权限。看到题名不代表有权查阅正文。
3. 导师选择文献版本、对象和截止时间。固定集合用于复算，动态集合用于跟踪新增文献。来源许可、成员资格、课题授权、单人暂停和任务限制共同决定实际范围。单人暂停优先于全组授予。解除暂停后须重新委托已取消的任务。
4. 学生先记录独立判断，再邀请个人助手补充证据。指定片段委托只可逐段取文。整篇委托可检索该篇并查看上下文。专题拆成单篇任务，各自保存回执。
5. 在工作台逐项核实助手的私人草稿。导师可要求复算或修改。跨篇引用采用 `[P1:E16]`、`[P2:E52]` 形式，P 序号取自本次任务的文献顺序。提交时重新核对文献、版本、段落、字符区间及内容摘要。只有学生确认的内容进入正式提交。
6. 结束试用后关闭临时连接、任务和模拟成员。保留汇总耗时及必要的证据定位。题录、正文和讨论记录的共享范围分别由对应系统管理。

## 来源许可

本机和远程分别统计。以下命令在附加包的 Python 环境中执行，仅输出汇总。

```console
python -m powerlit_mcp.catalog.survey --papers <metadata/papers.db>
python -m powerlit_mcp.catalog.survey --database <library.sqlite> --policy <policy.json> --legacy <approved-editions.json>
```

本机扫描题录原始 JSON 的 license 字段。出现许可链接只作为核实线索。第二条命令按实际来源策略统计题录、正文、AI 和下架范围。未使用历史核准清单时省略 `--legacy`。未核实原文的共享范围时，保持仅机主可读。共享前逐项确认文献版本、适用对象、用途、有效期和依据。授权给学生与允许向外部助手提供材料分开处理。

来源管理员在仓库外准备 JSON 数组。每篇使用 `paper_id`、`version`、`action`、`until`、`reason` 五个字段。每批只允许同一文献出现一次。批准操作按 UTC 秒设置不超过 366 天的到期时间，其他操作填 0。依据填写用于复核的非敏感说明。策略文件初始结构和数据库用途见[目录文档](catalog.md)。

| action | 作用 |
| --- | --- |
| approve-read | 仅允许在课题内进一步授予该版的人工阅读权 |
| approve-ai | 允许另行授予该版阅读和个人 AI 使用权 |
| owner-only | 取消共享正文及 AI 使用资格 |
| withdraw / restore-owner | 下架整篇或将当前版本恢复到机主阅读状态 |
| hide-metadata / restore-metadata | 隐藏或恢复题录，当前版原文须重新核准。无原文版本的题录应传空字符串 |

```console
python -m powerlit_mcp.catalog.policy --database <library.sqlite> --policy <policy.json> --changes <reviewed.json>
python -m powerlit_mcp.catalog.policy --database <library.sqlite> --policy <policy.json> --changes <reviewed.json> --apply-preview <preview>
```

第一条命令只预览。第二条在数据库代次、当前许可文件和清单均与预览一致时，通过独立文件锁和同目录原子替换应用。维护程序使用同一个锁，预先保留受保护的策略副本。恢复时重新应用之后发生的撤销决定。上线时按最小范围分批核准，先检查读者身份和实际返回内容。通用读取服务没有修改来源策略的接口。

## 授权回调与缓存

继续使用 v2 本机 Unix 通道。授权主体由工作台会话派生，个人 AI 携带连接和任务身份。身份、权限和代次在交付前再次复核。未开通相应功能的工作台可继续使用原来的操作。

| 操作或工具 | 约定 |
| --- | --- |
| discover | 限有效成员和非空课题，目录只接收 metadata，返回可共享题录及 eligible_read、eligible_agent。read 为 false，无原文、段号或上下文 |
| collection | 机主在本课题下查询已核准集合。请求和回调带 collection_id。回调提供 1–16 个含 venue、year_from、year_to、query 的条件。单条内取交集，各条间取并集，空字符串或年份 0 表示不限。只返回该版来源已批准的目录项 |
| catalog.describe_many | 仅 select，papers 包含 1–30 条唯一的文献和准确版本，按输入顺序返回。一条不符合范围或版本即整批拒绝 |
| agent | 回调包含非空 allowed_parts 时只允许 fetch 指定编号。省略此字段表示沿用该单篇任务的授权。片段权限禁止借用相邻上下文 |
| published_at | 目录发布的 UTC 秒。与每次查询时间、文献原文版本和来源许可编号分开 |

回调按每页 128 项返回范围。默认每次重新取完整授权列表。只有可信回调保证所有影响范围的变化都会更新 scope_rev 时，才可为 catalog 的 subset 显式设置 scope_cache_seconds，最大 15 秒。每次仍须在检索前后重新验证首屏、身份、版本和到期时间。过期、暂停、成员移出和重新加入均应更新授权版本。expires_at 为最早到期的 UTC 秒，0 表示没有既定截止时间。

启用上述功能后，较大集合的首页可逐篇核准候选标识及版本，含判断是否有下一页所用的额外一篇。全部通过才可直接构造结果。任何一篇不符合要求则读取完整权限清单重新筛选。系统只复用经核准的后续分页或本次首页的判定范围，后者还绑定检索条件、索引代次和来源许可。不同主体和课题不能共享判定。每次查询都重新读取当前记录并生成回执。

原文缓存只复用相同文献标识、版本和对象摘要下的分段结果及单篇 FTS 数据。每次调用重新检查当前来源文件，产生独立回执。原文未改变时重建目录不会改变段落引用。调用方遇到范围或索引变化应重新检索。不能用新版本替换既有研究中的原文。

## 个人助手接入

工作台的个人连接用于本课题委托。使用支持的远程 MCP 客户端登录时，先核对账号、课题和用途。若使用本地只读桥，在受信任的客户端配置主机名环境变量 POWERLIT_TEAM_HOST，由客户端的密钥管理器提供 ACADEMIC_HUB_AGENT_TOKEN，启动 `powerlit-team`。密钥不写进命令行或提示词。

本地只读桥提供 tasks、search、fetch、context。先查任务，再按 allowed_parts 选择可用工具。无 DOI 时保留 paper_id、version 和 fragment_id。只读桥不会提交意见。需要返回私人草稿时使用工作台提供的个人 MCP 连接。外部客户端能否直接登录需针对实际产品和账号核验。

## 隔离复测

```powershell
uv run --locked pytest -q
uv run --locked python examples/benchmark_catalog.py --size 35000 --rounds 30
```

模拟基准使用临时 SQLite 和合成 FTS，分为少量可读和全部可读两种范围，报告首轮耗时、回调次数、中位数、P95 和最大值。此基准不含服务器网络、浏览器或模型推理。

主程序在仓库根目录使用独立的开发环境运行以下命令。原有万片段检索检查仍要求低于 50 毫秒。

```powershell
$env:POWERLIT_PERF_TEST = '1'
uv run --extra dev python -m pytest tests/test_evidence_index.py -q
```

两种检索都应同时核对命中顺序、版本、片段和权限。对远程工作台分别记录服务器内部、实际网络往返以及完整任务的耗时。
