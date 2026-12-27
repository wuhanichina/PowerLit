# 全库目录、增量发布与权限

PowerLit MCP 0.9.0 增加跨论文检索和按版本授权的目录服务。已有的本机检索和[双目录同步](sync.md)继续独立运行。安装本包不会启动服务、设置后台任务或上传文件。

## 先做离线验证

以下命令在附加包根目录执行。需要 Python 3.12 至 3.14 及带 FTS5 的 SQLite。使用临时合成文件和模拟云盘，测试无需账号、网络、SSH 密钥或真实论文。

~~~powershell
uv sync --locked --python 3.13
uv run --locked pytest -q tests/check_drive.py tests/check_inventory.py tests/check_catalog.py tests/check_wire.py tests/check_publication.py
~~~

`tests/check_publication.py` 演示从题录、原文、确认清单到检索、取文的完整流程。`tests/check_drive.py` 包括数据库变更、WAL 快照、云端冲突和确认丢失。`tests/check_wire.py` 验证传输中断后从已核对的前缀继续。`tests/check_catalog.py` 包括无 DOI 论文、版本变化、授权、分页及撤销。

## 发布顺序

1. 采集程序维护 `<root>/literature/metadata/papers.db`。解析原文放在 `literature/json/`，PDF 放在 `literature/reference/`。题录为主索引，未登记的新文件不会进入普通增量批次。目录同步和数据库发布使用独立进程与状态目录。
2. 需要 Drive 时，由运营方准备已经存在并完成首次对账的文献目录，在本机配置 Rclone。`powerlit-drive` 使用已确认的远端名和根文件夹 ID。`--init` 只在已有目标通过对账后创建本地基线，不负责首次批量复制。若目标不存在或有差异，先核对目标及其数据归属。
3. 日常同步先比对相对路径、大小、文件属性与摘要。等待解析产物稳定后，先提交已登记的 JSON 和 PDF，再替换已确认的同一份题录文件。源库打开 WAL 时使用 SQLite 备份接口。云端独有文件保留，同路径冲突、索引登记消失、歧义文件名或变化中的文件会暂停对应发布。已有的远端对象只有在标识和上一次确认摘要都符合预期时才允许更新。云盘校验和写入之间不具备跨主机事务，须保持同一目标只有一个写入方。
4. `powerlit-publish` 根据 Drive 已确认的题录快照及对应原文件生成可检索数据，传输题录必要字段和正文。默认排除 PDF、分析、卡片、写作材料、原始数据库和本机路径。内容筛查可以发现部分本机路径和疑似私密字串，仍需部署者核对资料的处理范围。首次发布与后续 `powerlit-relay` 共享发布端状态。relay 只处理新的已确认检查点，支持中断续传及丢失确认后的重放。
5. 接收端 `powerlit-ingest --state <专用目录>` 通过标准输入输出处理一个批次。发布者使用 SSH 中预先配置的受限目标及专用身份。接收进程应由运行方绑定到明确的接收目录与受限命令。确认批次顺序、文件摘要和最终目录摘要后，在同一 SQLite 事务更新题录、全文索引和代次。每个读请求使用一个固定版本。失败时保留原有可读数据。
6. `powerlit-catalog` 在 Linux 上通过本机 Unix 套接字提供只读目录和取文服务。工作台由部署者另行提供，并在独立通道中校验真实身份和权限。源端、接收端和工作台各自保管所需的最小凭据。

以下示例只查看帮助。实际运行前应设置独立目录并了解每个写入操作。`powerlit-drive` 未带 `--apply` 时只预览，不会写入 Drive。其他发布命令会传输数据，请勿用正式库试运行。

~~~powershell
uv run --locked powerlit-drive --help
uv run --locked powerlit-publish --help
uv run --locked powerlit-relay --help
uv run --locked powerlit-ingest --help
uv run --locked powerlit-catalog --help
~~~

| 参数 | 作用 |
|---|---|
| `powerlit-drive --root` | 包含 literature 子目录的根目录 |
| `--remote` 和 `--folder` | Rclone 已配置的 Drive 远端名（不带冒号）与目标文件夹 ID |
| `powerlit-drive --state` | 本机基线、旧版备份和最近确认结果的私有目录 |
| `powerlit-publish`、`powerlit-relay` 的 `--library` | 上述根目录内的 literature 目录 |
| `--drive`、`--state` | 上述 Drive 确认目录，以及另设的发布端持久目录 |
| `--host`、`--identity` | 预配置的 SSH 目的地与专用身份文件路径 |
| `powerlit-catalog --database` | 接收端创建的 library.sqlite 文件，读取账号没有写权限 |
| `--policy`、`--legacy` | 私有来源策略文件，及可选的已明确批准的历史版本清单 |
| `--socket`、`--callback`、`--peer-user` | 读取通道、授权回调通道和可信宿主系统用户 |

计时器和进程启动由部署方管理。请将所有状态、凭据、授权清单和日志放到仓库与数据源目录之外。发布端遇到批量变动、已撤回原文或异常删除时应暂停并检查。旧版本数据的保留与清理由管理员安排，回退数据时仍需保留最新权限撤销记录。

## Drive 清单核对与恢复

升级后建议沿用原配置，先运行一次带 `--audit` 且不带 `--apply` 的只读检查。旧基线可以继续使用。

首次对账、指定 `--audit` 或触发定期全量核对时，程序从指定根目录按名称查找 `literature/metadata/papers.db`，再与分批清单交叉核对目录标识、数据库标识、大小和摘要。已登记且待更新的文件也必须在清单中保留原标识。平时的增量检查仍按文件变化执行，无需重新初始化已有基线。

- 子目录查询可返回空列表或 `null`。根目录缺少文献库、数据库不一致、查询报告结果不完整或受管路径有歧义时，本轮停止，保留原基线。核实目标目录、授权和云端变动后，先用 `--audit` 检查，再按原配置继续。
- 新建文件或目录前还会核对同目录下的名称。大小写、Unicode 组合形式或路径转义造成的重名需要先处理。遇到 `remote_duplicate_or_unreadable` 时，检查受管目录中的重名项、快捷方式、含斜杠的目录名和缺少摘要的文件。
- Windows 后台运行时按 Ctrl+C 会结束本轮直接启动的 rclone 进程，命令返回 130。普通错误返回 2，命令行只报告状态与错误类别。为识别搜索不完整的提示，子进程不沿用环境变量中的日志重定向和静默设置。
- 上传前会将待发布的数据库快照写入私有状态目录 `backups/`。上传成功而确认丢失时，保留本地原批次，用原配置重试。只有远端对象身份符合预期且内容与本地一致时才接续。若本地在重试前又更新，远端内容可能既不同于基线也不同于当前版本。此时保留两端文件和状态目录，核对云盘历史版本及本地备份，恢复可核实的同一批次后再同步。切勿删除基线或强行覆盖。

## 工作台接入

接口版本为 2。每次连接使用一行 UTF-8 JSON 并以换行结束。宿主从本次登录或个人 AI 连接派生 subject、project、agent、task 及 operation。目录查询不能由 AI 自行扩大范围。权限回调在检索前和交付前执行，授权版本、材料许可或索引代次变化时应重新检索。

| 调用 | 内容 |
|---|---|
| `catalog.search` | 按题名、作者、期刊、年份、DOI、文献标识检索，或选 field=fulltext 在正文中跨篇查找。结果只返回目录项，限制为每页 30 篇 |
| `catalog.describe` | 指定 paper_id，必要时校验原文版本，返回题录及可用能力 |
| `search` | 指定 paper_id、version、query 和可选章节、数量，返回原文与定位 |
| `fetch`、`context` | 指定 paper_id、version、part，返回片段或上下文。上下文半径为 0 至 3 |

首次导入用规范 DOI 或去重键识别文献。保存去重键与文献标识的映射，后补 DOI 时沿用稳定标识。version 对应原始解析文件摘要，generation 对应目录发布代次。检索回执必须保留论文、版本和片段定位。某篇论文发生换版后不能用新正文替换旧引用。

来源策略的最小空配置为 `{"grants":{},"withdrawn":[]}`。未经独立核准的全文仅允许机主本人阅读。`policy.edit` 生成按单篇版本限定的策略变更，调用方负责确认依据、加锁和原子保存。批准来源不直接授予任何成员权限。授予某位成员阅读权时，还需在应用端指定课题、成员范围和有效期。AI 还需同一用户的有效连接和单篇任务，重新授权不得恢复旧任务。仅题录授权不允许通过全文匹配推断正文。权限回调不可用时停止交付。

公开包不包含实际服务地址、系统用户、文件夹标识、部署任务、私有工作台、文献、账号或运行记录。
