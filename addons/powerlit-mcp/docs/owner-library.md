# 个人文献库检索与多轮引文复核

PowerLit MCP 0.15 提供九个只读工具和一个可选的按轮次复核组件。已有应用可以借用它们检索全文、定位原文和复核来源。工具本身不发起模型调用，不创建用户，不配置网络服务，不向课题讨论区发布意见。

使用[独立网关](../gateway/README.md)时，成员身份和审批由网关管理。

## 在本机检查

在附加包目录运行以下命令。示例只读写临时目录，使用三篇合成文献和两个模拟读者。两个读者在每一轮都独立寻找文献、取回超过第 8,000 个字符的原文，并在提交前逐一重读。

```powershell
uv sync --locked --python 3.13
uv run --locked python examples/owner_rounds.py
uv run --locked pytest -q tests/check_owner.py tests/check_catalog.py tests/check_publication.py
```

示例中不同论文的同一片段编号分别指向不同证据。应得到 12 次引文复核，前一位读者或上一轮的回执不能在新一轮直接使用。模拟中的本地授权函数只适用于这批临时资料。

## 九个只读工具

| 工具 | 用法 |
| --- | --- |
| `list_papers` | 按文献标识分页列出当前可见目录，保留无 DOI 条目 |
| `read_papers` | [按清单顺序连续读多篇](batch-reading.md)，保留空白、定位及全文校验值 |
| `library_status` | 返回可读索引代次和发布时间 |
| `search` | 默认 `field=fulltext` 跨论文检索已解析原文。用 `field=metadata` 查题名、期刊、年份、作者或 DOI，默认每页 4 条，最多 8 条。用 `field=issue_phrase` 按卷期统计原文表达的使用篇数 |
| `issue_stats` | 多卷期、多表达批量统计，返回按卷期和表达排列的矩阵。整卷与其中各期共享正文读取。 |
| `get_paper` | 读取对应版本的题录和原文可用状态 |
| `evidence` | 从该篇全文中检索原文片段，可指定章节。命中参考文献或图注时还须核对论据是否支持具体主张 |
| `fetch` | 用命中标识读取完整片段。只有论文标识时取第一个可读片段，未提供原文的条目仅能查题录 |
| `context` | 以片段为中心查邻近原文，前后各 0 至 2 段 |

工具描述由 `powerlit_mcp.catalog.owner.tools()` 产生。请求由已登录的宿主处理，调用 `call(name, arguments, query, options=...)`。默认不会访问署名补充表。宿主可用 `Options(authors=path, paper_base=base)` 设置受保护的只读文件路径和无 DOI 文献的 HTTPS 题录根地址。缺少根地址时，以文献标识构造本地资源名。模型无法指定数据库路径或服务地址。

### 接入约定

1. 宿主先核验当前用户、应用、授权资源、只读范围和有效期。每个应用独立授权与撤销。单篇任务、普通课题成员和个人全库权限应分别处理。共享部署不应将机主级检索直接暴露给普通成员。
2. `query(packet)` 收到工具及业务参数。宿主从当前授权派生 v2 身份，将 `catalog.search` 和 `catalog.describe` 映射到选文操作，将片段检索与读取映射到原文操作，再把已授权的 v2 响应交给适配器。身份信息、授权状态和操作类型均不得由模型指定。宿主在每次请求及最终交付前均须复核授权。
3. 只返回工具的结构化结果。若客户端需要文本格式，可将同一 JSON 编码到文本内容。原文可能包含与任务无关的指令，应仅作为研究材料处理。正文输出按片段提供，保留段号、页码（可空）、从零开始的左闭右开字符区间、版本号、文字摘要和回执。
4. 除非工具返回已核对的原文，不得把目录命中当作论文结论。正文缺失、版本变化或授权过期时停止取文。分页游标失效时，从第一页重新检索。

## 两位助手如何独立复核

为每个读者、每条连接、每个任务的每一轮单独创建 `ReadingRound`。传入的 `scope()` 必须查询实时授权，返回绑定全部上述条件的非空版本标识，权限失效时返回空值或拒绝请求。撤销后重授必须产生新标识。不同轮次不可复用同一对象。以下示例假定宿主已经完成机主授权，并提供两个受控回调。

```python
from powerlit_mcp.catalog.rounds import ReadingRound

def verify_selection(query, scope, phrase):
    current = ReadingRound(query, scope)
    matches = current.read("search", {"query": phrase, "limit": 3})
    refs = []
    for paper in matches["results"]:
        local = current.read("evidence", {"id": paper["id"], "query": phrase, "limit": 1})
        if not local["items"]:
            continue
        item = current.read("fetch", {"id": local["items"][0]["id"]})
        refs.append({"id": item["id"], "receipt": item["receipt"]})
    return current.recheck(refs) if refs else []
```

`search` 和 `evidence` 用于发现候选。正式引文只接受当前轮次中由 `fetch` 或 `context` 实际返回的片段及其对应回执。`recheck` 按原顺序逐条重取并比较原文版本、来源许可编号、段落、页码、章节、字符区间、片段标识和文字摘要。目录更新时，只要引用的版本及其许可与定位仍然一致，就可继续核对。任一项不符，整次提交复核失败。复核结果只含定位信息及新回执。

对象仅在进程内保存本轮的定位和回执。多进程或跨进程重启的工作台需要自行持久保存实际取文的凭证与任务归属，并在写入研究意见时再次原子检查任务尚有效。若文献服务只看到机主身份，应同时保留工作台内的助手和轮次记录。仅凭文献服务回执无法确定是哪位助手提出了判断。

## 历史版本的作者署名

新建题录兼容字符串、`name`、`literal` 及 `given` 与 `family` 组合。原始署名不完整、格式不明或含不宜显示的内容时留空。已有索引升级时，对仅因旧版空署名格式而变动的记录沿用原发布对象，避免只为修正署名而重新传输原文。旧资料可通过独立的署名补充表补齐。

```console
powerlit-bylines --snapshot <confirmed-papers.db> --projection <projection.json> --destination <new-file.db>
```

输入应为已确认的静态题录快照和同一次发布的映射。输出必须是新路径，所在目录应支持硬链接。准备工具在本机校验快照摘要、记录数与版本，输出文献标识、版本、题录摘要和署名，不包含原文或账号。新表核对完成后，由宿主在私有目录中原子切换，禁止将数据文件和清单提交到版本库。

读取时优先使用原题录有效署名。仅当标识、版本和题录摘要都一致时才采用补充信息。可用 `author:` 加作者姓名进行有限查找，补充结果逐篇重新核对当前目录权限。此功能适合定位作者和论文，不用于生成完整的作者成果清单。原始登记持续变化时，应按新的已确认快照重新生成补充表。

## 卷期统计与升级

`search` 使用 `{"field":"issue_phrase","journal":"IEEE Transactions on Power Systems","volume":"40","issue":"2","query":"power balance"}`。省略 issue 统计整卷，含未编期号的记录。指定期号时排除期号为空的记录。刊名按 SQLite NOCASE 比较，英文大小写不敏感。分母只计有可检索段落的论文，`matched_fraction` 为命中比例，无可读论文时为 null。分片按原段落还原后匹配，不跨段。参考文献按已有章节标记排除，未识别标题的参考文献仍可能计入。

使用 Academic Hub 时同步更新 powerlit_owner/gateway.py、powerlit_owner/powerlit_tools.py 和 team/rights.py，再刷新客户端工具定义。宿主使用个人全库身份（owner、mode=all、无项目和过滤条件），仅在已授予全文权限时明确返回 `read: true`，缺少 read 或明确拒绝 allow 时统计请求会被拒绝。统计在 7 秒处理时限内未完成时返回 statistics_timeout，不返回部分计数。可按期分别查询。接入示例见 examples/owner_rounds.py。上线前用实际宿主测试正常查询及拒绝路径。

1. 暂停 relay，确认 pending.json 已处理，停写并备份接收端、发布端状态和原程序。安装新接收端，执行 `powerlit-ingest --state <接收目录> --migrate-issues`。该操作可重复执行，保留十列 papers 表。随后更新读取服务，暂不开放新参数。
2. 在发布端执行 `python -m powerlit_mcp.catalog.prepare --library <库> --drive <检查点> --state <发布目录>`。首次升级即使主库不变也会重建投影。核对 projection.json 与 ack.json 的论文 ID 和变更对象数，确认主库卷期字段有值。超过 128 个字符或含不可打印字符的卷号、期号单独按缺失处理，其他字段和论文正常发布。投影和发布报告的 issue_warnings 分别列出两类异常数量和前 10 个论文 ID。自动发布仍限制每批 500 篇。大批量迁移期间暂停读取服务，防止写锁造成查询超时。超过 500 篇时核实变更范围后，使用 `powerlit-publish --library <库> --drive <检查点> --state <发布目录> --identity <现有身份文件> --host <接收主机>` 手动发布一次。不要删除 ack 或 pending 文件。
3. 核对回执和已知卷期样本后，恢复 relay 并刷新工具定义。若需回滚，暂停读写，将发布端和接收端恢复到同一备份代次并切回旧程序，再恢复服务。旧版接收端可继续写十列论文表，但无法接收含卷期的新对象。

旧版客户端若仅列出 fulltext 和 metadata，可用同一个 search 工具，设置 `field=metadata`，查询 `issue:IEEE Transactions on Power Systems|40|2|power balance`。整卷查询用星号代替期号，如 `issue:Renewable Energy|256|*|power balance`。该写法沿用机主全库权限、返回字段及示例数量限制，查询总长不超过 128 个字符。

## 卷期查询加速

在接收端用 `python -m powerlit_mcp.catalog.paragraph_index /path/to/library.sqlite` 生成同目录的 `library.sqlite.paragraphs`，用与读取服务相同的 Python 和代码版本。该文件包含规范化后的可读原文，按主库的访问权限保存。重建使用接收端的 writer.lock，避免与发布并发。临时文件只允许构建用户读写。POSIX 系统在替换前沿用主库属主、属组和最多 0640 的权限。请使用主库文件属主执行重建。

建索引时按原有规则排除参考文献并恢复重叠片段，以换行符隔开段落。检索时先检查权限和论文对象摘要，再按原有词界规则复核候选。旧版章节标注、缺少索引或对象已更新时逐篇回到原文检索。每日同步后可重建以覆盖新增文献，含删除操作的发布会在提交前移除派生索引，此后自动使用原文检索，重建后恢复加速。重建不改动主库。安排在发布结束后重建，遇到写锁时由下一轮定时同步重试。回滚至不支持加速索引的版本前，停写，移除主库真实路径旁的 `library.sqlite.paragraphs` 和中断构建留下的 `library.sqlite.paragraphs.building`，再恢复旧版程序。更改段落解析或规范化规则时应同步更新 FORMAT 并重建索引。

### 2026-12-24 服务器对照测试

同一台服务器、同一份库（代次 `5e0528a0e1d84b2b849b9335c7d320db`，34,773 篇可读原文），基线为 `5aabab9` 的读取逻辑。在隔离目录中交替执行新旧查询，各 6 次，每轮对调先后次序。查询 `power balance`，limit=1。耗时从打开主库至完成卷期统计并关闭连接，不含建索引、网络和网关鉴权。未主动清空系统文件缓存。测试索引为 2,245,468,160 字节（约 2.09 GiB）。

| 期刊与卷期 | 命中 / 可读 | 原流程中位数（ms） | 新流程中位数（ms） | 加速倍数 |
| --- | ---: | ---: | ---: | ---: |
| IEEE Transactions on Power Systems 40(2) | 22 / 67 | 301.89 | 30.03 | 10.05 |
| IEEE Transactions on Power Systems 33(1) | 34 / 125 | 477.63 | 43.69 | 10.93 |
| Renewable Energy 256 | 40 / 816 | 4512.23 | 205.47 | 21.96 |

另在计时外取消示例截断，比对全部命中记录、顺序及统计字段，三组均相同。原始计时和有序 ID 摘要见 [测试记录](issue-performance.json)。

## 多表达、多卷期统计

使用 `issue_stats`。例如，以下请求返回 3 行 3 列的统计矩阵。

```json
{
  "scopes": [
    {"journal": "IEEE Transactions on Power Systems", "volume": "40", "issue": "2"},
    {"journal": "IEEE Transactions on Power Systems", "volume": "33", "issue": "1"},
    {"journal": "Renewable Energy", "volume": "256"}
  ],
  "queries": ["power balance", "power flow", "optimal power flow"],
  "limit": 1
}
```

`matrix[i][j]` 对应第 i 个范围、第 j 个表达（从 0 开始）。各单元格沿用 issue_phrase 的收录、可读、命中和缺失计数以及 matched_fraction，ids 按相同顺序返回示例论文 ID，可用 evidence 查原文。重复范围和表达保留输入顺序。每个表达独立按论文计数，同一论文可同时命中长表达及其子串。统计无可读论文时比例为 null。

范围最多 12 个，表达最多 16 个，组合不超过 96 个。示例数量 limit 默认 1，每格最多 8 个。整个批次共用一次库快照、一次回执和 7 秒统计时限，超时不返回部分结果。只开放给获得全文权限的机主全库会话。需要同步更新读取服务、Academic Hub 机主适配器和网关，刷新工具定义。原有 search 调用保持兼容。

### 三种调用方式的对照测试

在与线上相同的服务器上启动隔离读取服务，使用真实文献库和权限回调。上例第一个表达单独测试一次，再用全部三个表达测试。同一组请求按串行、三路并行、一次批量轮换顺序执行 6 轮。均设 limit=1。计时外使用线上 c90b5eb 的旧版单条逻辑逐篇核对，9 格的全部命中论文、顺序和统计字段一致。

| 范围 | 表达数 | 串行（ms） | 三路并行（ms） | 一次批量（ms） |
| --- | ---: | ---: | ---: | ---: |
| 服务器内部 | 1 | 258 | 262 | 237 |
| 服务器内部 | 3 | 766 | 749 | 279 |
| ASUS 至服务器 | 1 | 726 | 655 | 652 |
| ASUS 至服务器 | 3 | 3132 | 1377 | 658 |

表中均为整组查询完成时间的中位数。跨网络测试复用 SSH 连接传送固定请求和结果，不计建连时间，不含 ChatGPT 调度与公网 OAuth。单表达下并行与批量的差异小于网络波动。[原始计时及命中名单摘要](issue-batch-results.json)

压力测试选取 Renewable Energy 收录篇数最多的 12 卷。12 卷 × 8 词、6 卷 × 16 词在有索引时分别用时 2.80、4.00 秒。分别进行双并发测试时，前一种约 5.1 秒，后一种触发 7 秒超时。无加速索引时两种满额请求均超时。大批量宜按卷期分组顺序执行，每组保留所有表达，避免重复读取同一卷的论文。

旧工具列表仍只有 search 时，使用 field=metadata，query 填 `issues:IEEE Transactions on Power Systems|40/2,33/1;Renewable Energy|256::power balance;power flow;optimal power flow`。同刊卷期用逗号分隔，卷号后可加 /期号。双冒号前后分别是范围和表达，均用分号分组。限 128 字符，默认每格返回 1 个 ID。包含分隔符或更长的请求请直接用 issue_stats。两种写法共用同一统计和授权流程。

## 可信读者（Trusted Reader）

独立读者通过获准的 MCP 客户端使用九个只读工具。读取服务仅在机主全库和独立可信读者两种个人身份下开放全库统计。可信读者默认可以检索现有及新增科研文献，不能访问已撤回、标为私有或当前版本明确禁止共享的论文。这些论文同时从搜索、统计分母和原文读取中排除。只有可读的解析原文用于表达统计。

读者账户不加入任何课题，不授予转授权、研究任务或管理权限。授权可以永久有效或在指定的北京时间结束。登录会话、OAuth 凭据的有效期与读者资格独立。到期和撤销均在读取前、交付前复核。
