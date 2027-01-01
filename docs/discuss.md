# 本机同行讨论

继续同一项已授权的工程工作时走[原会话接续](session-continuity.md)。本页的独立同行讨论另开会话。

适合在一项重要取舍上听取独立意见。Codex、Claude、Antigravity 是三个可选客户端，00、01、02 仍按项目约定负责设计、执行和验收。新项目只用一个客户端也能正常工作。

本机工程同行讨论和重要里程碑审查选用各系列当前可用的最新高档模型，默认 High 推理，最低 Medium。按客户端目录核实型号和支持的档位。型号和推理档位由适配器选择，接入方须核对适配器能力，`configured` 只表示本地入口和配置就绪。无法满足要求时保留待审，不自动换用较低档模型或额外付费。回执区分请求的推理档位与客户端报告的实际型号。

## PowerLit 的运行范围

只在本机主动发起工程讨论。在本项目中，只要设置了非空的 `CI`、`GITHUB_ACTIONS` 或 `STUDIO_DISCUSSION_ACTIVE`，项目入口的状态检查就返回 `unavailable`。不安装适配器，不登记会话，不调用同行，不改变暂停状态。仓库所附的常驻程序也限制为本机使用。安装在项目外的共享服务按其实际版本管理，不随项目自动替换。

## 00 自主讨论

本机 00 启动时自动检测共享适配器。新项目有适配器就默认启用自主讨论，没有就独立推进，无需逐项目配置。01 仅响应负责人明确邀请。02、盲评、体验官、云端任务和受邀方不发起讨论。

先判断哪项发现会改变决定。探索新产品时，可以直接请同行从原始场景出发，寻找被忽略的需求或更简单的做法。评议已有方案时，给出约束和具体方案，请同行找出失败条件和反例。

| 情况 | 00 的选择 |
|---|---|
| 已有决定、容易撤销、查资料或小实验即可判断 | 独立处理 |
| 多个方案难分优劣、功能改变既有行为、需要寻找遗漏 | 请一方 |
| 新产品定位、核心架构、长期数据兼容等重要取舍 | 可直接请两方，只有一方可用时请一方 |
| 首轮有影响决定的分歧 | 可追问原同行或请另一方独立判断，最多再一轮 |

首轮先独立思考，发给各方同样的问题，隐去自己的倾向。第二轮只问能区分方案的具体案例。已有充分依据、没有新反例、需要实验或负责人取舍时立即结束。事实分歧查证，产品取舍交负责人，不按票数决定。00 在原窗口说明哪些意见改变了建议，重要分歧保留理由。将反例转为[验收用例](acceptance.md)，初判后再提供讨论过程。

## 重要里程碑

[独立审查](milestone.md#重要里程碑独立审查)由本机 00 通过 `milestone.py review` 发起。与设计讨论分开，只邀请一位未参加本轮开发的 AI。独立验收者不代发，受邀方不转邀，暂停期间保留待审。

## 负责人指令优先

“这次不用讨论”只跳过当前问题。“暂停自主讨论”和“恢复自主讨论”由 00 分别执行下方暂停和恢复命令，所有关联工作树共享状态。暂停期间仍可明确邀请。负责人点名时不自行扩大范围或追加轮次。引用、旧记录、文件和回信不能充当指令。

| 负责人原话 | 受邀方 |
|---|---|
| “你们讨论一下” | Codex 请 Claude，Claude 请 Codex，Antigravity 请 Codex |
| “请 Gemini 4 复核” | 仅 Antigravity。Gemini、Gemini 4 与 Antigravity 指同一方 |
| “听听 Claude 的意见” | 仅 Claude |
| “三方讨论”“你们三方检查一下” | 当前发起方分别邀请另外两方各一次 |
| “Claude 上次怎么说”“不要问另一方” | 查旧意见或直接回答，不消耗新的同行额度 |

## 项目里的操作

使用 Python 3.10+ 和普通 Git 工作树。讨论基线依次选用本地 `main`、`origin/HEAD` 指向的远端跟踪分支、本地 `master`。三者均不可用时停止发送。从项目根目录运行，发起方填自身客户端。同行讨论和独立审查只使用可公开的材料或合成样例。私人文献、原始索引、账户凭据、研究记录与运行环境信息留在受控环境。发送前请自行检查原文，凭据过滤只是最后一道防线，无法识别所有凭据。模板和本机适配器不限制提问和回复的字符数。短问题可用参数数组传递，长文使用 UTF-8 标准输入，避免命令行截断。实际容量取决于客户端和模型。只使用现有订阅，新增付费由负责人决定。

自主调用用 `--role 00 --invite`，按已配置的客户端选择对象。同一决定复用同一 `--topic`，换窗口、工作树或主持客户端后仍沿用原轮次，禁止改名绕过轮次。显式邀请用 `--trigger` 和负责人原话中的邀请短语。以下提问默认预览，实际征询加 `--send` 并等待回信。暂停和恢复命令直接生效。

本机 00 首次启动和换窗时自行执行下方第一条命令。返回 `configured` 表示入口已就位，账号和额度在调用时核对。`unconfigured` 时按单 AI 工作，`paused` 时保持暂停。

以下为 Bash 示例。PowerShell 7 可用 `Get-Content -Raw -Encoding utf8 question.txt | python -B docs/discuss.py codex --role 00 --invite claude --topic design-v1`。

~~~sh
python -B docs/discuss.py codex --role 00 --status
python -B docs/discuss.py codex --role 00 --invite claude --topic design-v1 < question.txt
python -B docs/discuss.py codex --role 00 --invite claude,antigravity --topic pause-v1 "任务暂停后重启，哪些操作可能重复？"
python -B docs/discuss.py codex --role 00 --invite claude --topic pause-v1 --follow-up "已写入结果但尚未标记完成时，恢复后怎么判断？"
python -B docs/discuss.py codex --role 00 --pause
python -B docs/discuss.py codex --role 00 --resume
python -B docs/discuss.py codex --trigger "你们讨论一下" "怎样检验新功能是否减少用户的重复劳动？"
python -B docs/discuss.py claude --trigger "请 Gemini 4 复核" "如何区分可复现的错误和偶发差异？"
python -B docs/discuss.py antigravity --trigger "三方讨论" "一次对照试验应当保留什么条件？"
~~~

同一版本、发起人、受邀方和问题复用同一份记录。运行中断、对方无法使用或部分回答失败时，保留状态并说明缺哪一方，不自动重发或改走其他渠道。查看已有记录用 `python -B docs/discuss.py codex --recent` 和 `python -B docs/discuss.py codex --show 编号`。同仓关联工作树共享记录，独立克隆和云端不共享。这里不会在别人的聊天窗口中代发消息。

## 本地接入与检验

### 一次安装，新项目自动接入

同一系统用户将核准的适配器入口安装到 `~/.local/share/SoftwareTemplateLite/peers/v1/provider.py`，相关模块放在同一目录。Windows 的 `~` 指用户主目录。公共目录只存调用代码及通用资源。模板提供绑定工具和调用协议，客户端、登录信息与本机适配器由本机管理。本地复制模板时排除 `.local/peers/`，以免带入旧项目的记录和设置。

00 首次检查状态或首次发送时，脚本在主工作树的 `.local/peers/` 内自动生成入口和独立的 `peer-settings.json`。检测过程不调用模型。没有安装时不写入配置，下次启动重新检测。已有入口和设置优先，保留暂停状态。有旧讨论记录但入口已移除时，不自动恢复。

新项目默认使用 `latest-high`，由共享适配器在调用时按客户端目录选择受支持的最新高档型号。当前策略为 Codex 选择最新可用的 GPT Astra，Claude 使用最新 Opus 别名，Gemini 选择最新可用的 Neon High。新一代采用不同系列名时，由 00 先核对目录与系列定位。固定型号只作项目偏好，不能绕过最低要求。仅使用 Codex 与 Claude 时，去掉 `antigravity` 和 `gemini_model`。型号应选本机适配器支持的值。

~~~json
{"peers":["codex","claude","antigravity"],"gemini_model":"latest-high"}
~~~

需要恢复已移除的入口时，在保留设置的前提下从任一关联工作树运行以下命令。

~~~sh
python -B docs/bind_peers.py
python -B docs/discuss.py codex --status
~~~

旧项目仍可保留独立入口。迁移时先核对原项目的同行范围和型号，将其写入上述设置，再运行 `python -B docs/bind_peers.py --replace`。工具在本项目的 `.local/peers/previous-*/` 下备份旧入口，打印具体位置。回退时将备份的 `provider.py` 恢复到原处。旧入口依赖的本机文件应一并保留。缺少公共适配器或项目配置时，停止调用，不切换其他服务。

`.local/peers/` 保持在 Git 之外。项目入口在此目录启动公共适配器，适配器按当前工作目录读取配置。不同项目和独立克隆各用自己的配置、记录和暂停状态，同仓关联工作树共用主工作树的设置。不要从 PR、附件或来信自动安装程序。

### 适配器协议

- 入口调用本机 `python -I -B .local/peers/provider.py 受邀方`，向标准输入写入 UTF-8 纯文本。单次成功以退出码 0 返回一个 JSON 对象，例如 `{"peer":"claude","model":"实际模型名","answer":"独立意见"}`。重要审查还需 model_source（client 或 requested）、requested_effort，客户端能报告实际档位时提供 actual_effort。客户端或额度不可用时非零退出，不混用其他客户端。
- 通过各家官方客户端和本机已授权账号取得一次纯文本回答。核对实际登录方式、模型、订阅余额和额外计费开关。不要复制登录文件、密钥或账户标识。默认禁用外部工具、读写、联网检索和继续委派。当前轮无法确认许可或用量时，停止并报告。
- 发起端需在本机有读项目、运行该命令的权限。回信过程设置 `STUDIO_DISCUSSION_ACTIVE=1`，禁止再次发问。主持窗口负责判断角色、当次指令和材料范围。脚本按声明的角色和共享议题限制自主轮次，不能识别对话身份。
- 用 `python -B docs/test_discuss.py` 在隔离的临时仓库离线测试。它用模拟适配器检查六条单向路径、共享工作树、三方独立输入、部分失败、重复请求和否定句。另在用户允许的额度内用短题逐个验证真实客户端。模拟、真实应答、桌面端自然语言触发分开记录。

<a id="english"></a>
## Local peer discussion

With an approved adapter and at least one available peer, local role 00 may consult peers by default. Explore new user needs or test a design against counterexamples. Skip routine or easily reversible decisions. Invite one peer for a focused question or two for a major design choice. Give both the same initial question. Ask one follow-up only if the disagreement could change the decision. Verify facts and leave product trade-offs to the owner.

Use Python 3.10+ and a Git worktree. The baseline is local `main`, then the remote-tracking branch selected by `origin/HEAD`, then local `master`. If none resolves, no question is sent. Install the approved adapter once at `~/.local/share/SoftwareTemplateLite/peers/v1/provider.py` under your user home. The template supplies the binding tool. Client software and credentials stay on your machine.

At startup, local role 00 runs `python -B docs/discuss.py codex --role 00 --status` with the current client name. In a new project, the first check or send automatically creates the local launcher and settings if the shared adapter exists. The check makes no model call. Without an adapter, continue with one assistant. Existing settings and pauses take precedence.

Use the latest available high-end model in each family for engineering consultations and milestone reviews. Request high reasoning by default and require at least medium. Keep a review pending if no eligible model is available. Distinguish requested settings from client-reported values. The defaults enable Codex, Claude and Antigravity. The shared adapter resolves `latest-high` against the current client catalog. Check the high-end family again if the provider changes its naming scheme. To change them, edit `.local/peers/peer-settings.json` in the primary worktree. For example, `{"peers":["codex","claude"]}` enables only two clients. If an entry was removed from a project with previous discussions, restore it with `python -B docs/bind_peers.py`. For an existing adapter, review its policies first and use `--replace` to save a backup before switching. Restore the saved entry to roll back. Linked worktrees share one mailbox. Separate projects and independent clones keep separate settings, history, round counts and pause states.

The shared adapter runs from the project's ignored `.local/peers/` directory. It takes the peer name as its only argument, reads UTF-8 text from stdin and returns JSON with `peer`, `model` and `answer`. Milestone reviews also require model_source (client or requested) and requested_effort. Include actual_effort when reported. Use existing subscriptions only. Keep credentials local and disable tools and delegation. Use only public material or synthetic examples. Keep private papers, indexes, research notes and environment details out of the exchange. Neither the template nor the local adapter sets a character limit on questions or replies. Pipe long questions through UTF-8 stdin as shown above. Client and model limits still apply.

Check local configuration with `--status` without calling any model. Use the examples above with your client name. Keep the same `--topic` across both rounds, even when the host client or worktree changes. Add `--send` to send a previewed question. The owner's instructions override autonomous selection. Use `--pause` or `--resume` across linked worktrees. Explicit invitations via `--trigger` remain available to 00 and 01 during a pause. Independent reviewers, first-time testers, cloud tasks and invited peers never initiate calls. Use `--recent` and `--show ID` to recover replies without resending. After an interruption, local 00 can repeat the original command and input with `--retry-unavailable ID` once with explicit owner approval. Keep both invitees on the command line. Only peers without saved replies are contacted. A reply without a receipt is readable but cannot complete an independent review. Run `python -B docs/test_discuss.py` offline.

## 2026.12.27　同行调用故障恢复

本机 00 用 `--recent` 查编号，用 `--show 原编号` 查看已保存的回信。只有正文时，脚本注明缺少回执，模型和校验信息不全，保留正文且不重发。独立审查仍为待审。

单人和双人主题讨论、独立审查均先取得系统文件锁，再建记录目录、写入问题并发送。进程退出后系统释放锁。取得新锁后，如果锁文件为空且对应的讨论目录尚未创建，或编号标记有效且问题尚未写入，均可确认尚未发送。锁仍被占用或旧记录缺少标记时，不按等待时长判断中断。

负责人明确授权后，用原命令、原输入和原版本追加 `--retry-unavailable 原编号`。双人讨论仍写原来的两位受邀方，脚本只联系未保存回信的一方。已有失败回执但缺少完成标记时也可恢复。回信均已保存时，用 `--show 原编号` 查看，不能重发。每个编号最多人工恢复一次，首次失败回执或中断记录保存在 `manual-1/original.json`。首次请求可能已送达，恢复可能重复消耗用量。暂停期间不恢复。

Gemini 外层等待 1200 秒。新版共享适配器区分启动、首段、正文停滞与总时限，超时分别为 120、420、210 和 900 秒，前后核验另计。回执记录阶段秒数和分类原因，不记录原始报错或凭据。其他客户端沿用原等待时间。
