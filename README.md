# Skills

五个可独立使用的 AI 助手技能。选一个最贴近当前任务的技能，说明你想要的结果、允许做的操作，以及在哪里停下。

## 选哪个技能

| 你想做什么 | 使用哪个技能 | 助手会怎么做 |
| --- | --- | --- |
| 先把想法说清楚，再决定是否执行 | [`ask-first`](./ask-first/SKILL.md) | 每轮最多问一个关键问题，整理出可复制的任务说明，等你确认后执行。 |
| 请助手推荐办法，或跟进一项多步任务 | [`follow-through`](./follow-through/SKILL.md) | 给出首选和理由。只问建议就停，委托执行时跟进获准的步骤并核对结果。 |
| 检查或整理仓库里的开发约定 | [`project-conventions`](./project-conventions/SKILL.md) | 对照代码和已有规则，检查或拟定 `CONVENTIONS.md` 与 `AGENTS.md`，获准后才写入。 |
| 用真实 HTTP 请求验证本地接口 | [`local-api-test`](./local-api-test/SKILL.md) | 核对本地服务和依赖，发送请求，对照预期，给出可复查的[联调报告](./local-api-test/references/report-template.md)。 |
| 判断功能值不值得做，或推进开发和验收 | [`product-development-workflow`](./product-development-workflow/SKILL.md) | 从当前缺少的决定或证据开始。先核对改动范围，再按授权实施和验证。 |

## 安装与调用

1. 克隆或下载本仓库。只需要一个技能时，复制它的**整个同名目录**到助手指定的技能目录。保留 `SKILL.md` 和目录内的相对路径，运行时无需复制 `docs/`。
2. 按客户端的方式刷新技能列表，确认能找到该技能。若已有同名版本，替换前先备份。
3. 下面用 `$技能名` 点名调用。不同客户端的语法和自动匹配方式可能不同。需要先确认再动手时，请明确点名，并写清停止条件。

### 先确认范围

```text
$ask-first
我想清理下载目录。先帮我定筛选规则。
确认后只列清单，不删除文件。
```

主动选用 `$ask-first` 或要求“先问清楚再做”后，同一话题沿用确认流程。“开始”只批准你看过的最新定稿。若同时改了范围，助手会先更新定稿。只问已有内容的含义，可以直接回答。

### 跟进任务或检查约定

```text
$follow-through
按报名编号核对报名表和签到表，列出未签到和编号重复的记录。
核对总数，保留原表，不发送消息。
```

```text
$project-conventions
检查现有约定与构建脚本是否一致。只列冲突和依据，不改文件。
```

### 开发功能并验证接口

```text
$product-development-workflow
$local-api-test
给订单列表增加门店筛选，翻页时保留选择。
请先说明改动范围和验证方法，等我确认后再修改并做本地联调。
同时核对接口结果和页面显示，不提交、不部署。
```

例如，某门店有 23 条订单，每页 10 条。接口联调要核实第 3 页返回了该门店的 3 条订单。页面验收还要检查翻页后是否保留门店选择、显示的订单是否一致。

只测已有接口时，可单独用 `$local-api-test GET /api/orders/123`。默认只测不会修改业务数据或触发外部操作的场景。写入测试需要明确授权和隔离环境。**报告保留请求原值，附件保留完整响应**，请使用合成数据，分享前检查报告和附件。

## 开发工作流如何推进

[七个阶段](./product-development-workflow/SKILL.md#七阶段与分流)依次是探索问题、比较方案、澄清需求、编写规格、制定计划、实施和验收。可以从需要的阶段开始。只要[分析或诊断](./product-development-workflow/SKILL.md#阶段外分析与诊断)时，说明“只查原因，暂不修复”即可。

- **需求和规格**分别回答[业务要什么、系统怎样做](./product-development-workflow/SKILL.md#业务需求与技术契约的边界)。只想在聊天里看草稿时请明确说明，正式文件遵循[保存规则](./product-development-workflow/references/artifact-contracts.md#保存规则)。
- **首次修改**默认先给出[实施检查点](./product-development-workflow/references/action-boundaries.md#实施检查点)。阶段、改动范围和本地验证可一次确认。符合条件的局部改动可[直接进入实施](./product-development-workflow/SKILL.md#直接进入阶段六)。最多三个手写文件的纯文案微调可简述检查点，仍需确认。
- **中断或改口后**先核对最新决定和当前文件，保留已有修改。超时后先查任务是否已受理或仍在处理，结果不明时避免重复提交，详见[动作与授权](./product-development-workflow/references/action-boundaries.md)。
- **实施后**默认[衔接验收](./product-development-workflow/SKILL.md#阶段六到七自动衔接)，[复用仍有效的证据](./product-development-workflow/references/verification-and-acceptance.md#既有验证证据的复用)。[验收结论](./product-development-workflow/references/verification-and-acceptance.md#交付状态)按顺序区分未通过、阻塞、待用户验收和已通过开发验收。接受阶段成果不会消除已有失败或缺项。

多个技能一起使用时，先遵守已启用的确认流程。提交、推送、部署等操作需要相应授权。技能提供操作指引，实际访问范围取决于客户端开放的工具和权限。

## 测试与参考

- 开发工作流 · [回归报告](./docs/product-development-workflow/regression.md) · [场景对照](./docs/product-development-workflow/场景对照.md) · [复测手册](./docs/product-development-workflow/复测手册.md)
- 主动跟进 · [使用说明](./docs/follow-through/README.md) · [回归报告](./docs/follow-through/verification.md) · [98 组明细](./docs/follow-through/evidence/pairs.csv) · [离线复核](./docs/follow-through/verification.md#如何复核) · [历史回归](./docs/follow-through/regression.md) · [历史明细](./docs/follow-through/results.csv)
- 开发工作流的计划、执行和验收环节参考了 [obra/superpowers](https://github.com/obra/superpowers)。

## 许可

本仓库采用 [MIT 许可证](./LICENSE)。分发时请保留版权和许可声明。
