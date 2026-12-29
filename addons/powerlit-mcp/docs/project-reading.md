# 项目全库枚举和整篇阅读 · v1

标准 MCP 客户端优先使用[通用批量读取工具](batch-reading.md)。本页介绍可选的独立项目只读接口，使用已有发布库。原有 MCP 的 search、fetch、context、evidence 和项目权限不变。首次接入须单独开通指定项目的读者身份。服务拒绝代填项目、用户、任务和其他账户的认证字段。

## 逐篇查清覆盖范围

1. POST status，正文为 {}。固定 snapshot、generation、total、readable_total 和 manifest_sha256。
2. POST papers，正文含 snapshot，可选 cursor 和 limit（1 到 200，默认 100）。初始 cursor 为空字符串。按 paper_id 升序取回 items。offset 为本页在清单中的零基位置。收到 done=true 且 next_cursor 为空才算读完。每页可以少于请求上限。
3. 每条保留 paper_id、version、doi、title、availability。DOI 可以为空。核对顺序严格递增、数量为 total，并按顺序将每条 paper_id、一个制表符、version、一个换行符编码成 UTF-8 后累积 SHA-256，所得值须与 manifest_sha256 一致。
4. 仅对 ready 且版本非空的条目按下面的方法读正文。分别统计 metadata_only、local_only、needs_review，不把题录计作已读全文。多个 Worker 从相同快照分工，汇总时按 paper_id 和 version 核对有无重复或遗漏。授权被撤回、来源规则变化或索引换代后停止旧批次。

## 读完整篇

POST read，正文包含 snapshot、paper_id、version，可选 cursor 和 limit（1 到 65536，默认 65536）。按响应的 next_cursor 接续。字符区间 char_range 是解析文本的 Unicode 码点偏移，左闭右开，从 0 开始。逐页核对起点与上页终点相同、区间长度与 text 一致、UTF-8 原始字节的 SHA-256 与 chunk_sha256 一致。末页终点应为 total_chars，所有页的 text 顺序直接拼接后的 SHA-256 应为 text_sha256。保留原始空白、标题和参考文献。不要将片段窗口重复拼接，也不要在拼接前去空白或转换换行。

locations 仅用于定位，含 part、paragraph、section、page、fragment_id 和本页内实际覆盖的原文全局字符区间。窗口相交的字符归前一个窗口，段间空白保留在 text 中。无对应页码时 page 为空。分节以原文标题为准，缺少标题时 section 为 Body。旧检索采用的人工章节和参考文献过滤规则只影响原有接口，不能保证所有参考文献都能经旧 fetch 取回。

完整性对照的是已发布的解析文本。核对图表原貌和公式排版仍需查原版。服务端回执记录请求生成的响应摘要、时间、代次和区间。接收端还需核对实际收到的字节，保留 receipt 和本地检查结果。

## 权限和续读

项目专属的代理为 HTTPS 请求注入 X-PowerLit-Swarm。应用不打印请求头或保存凭据，不接收来自其他工作台的账户令牌。只向指定项目的获准执行者开放，来源下架、私有条目、版本级拒绝继续生效。授权在每次取文前和响应生成后复核。游标绑定授权、快照、操作、文献标识和版本。快照只在当前发布与授权条件保持不变时有效，服务不保留旧版内容副本。

401 / 403 时停止。400 时核对字段。404 表示条目不可用。409 需重新查 status，旧游标失效后不得拼接不同版本。429 / 503 可有界退避后重试原请求。任何失败均不得自行转用其他身份或扩大读取范围。
