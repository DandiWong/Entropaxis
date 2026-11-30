# 工作区 · Agent 入口 (Entropaxis)

本文件是 Entropaxis 人机协作规则控制面。项目入口只补充本项目差异；跨项目规则只在 `.entropaxis/rules/` 维护。

元规则：[`.entropaxis/rules/00_元规则.md`](.entropaxis/rules/00_元规则.md)

## 工具

- 事务/胶囊研讨与定位必先调 `find_capsule.py`，未命中才降级 `grep`/`glob`；项目解析用 `resolve_project.py`；干系人与人员消歧用 `resolve_stakeholder.py`
- 全局/代码搜索用 `grep`/`find`（多OR词用一次 `multi_grep`）；必须走 bash 时用 `rg`，不用 `grep`
- 打开本地文件统一执行 `python3 .entropaxis/tools/open_file.py <path>`（交付闭环加 `--on-deliver`，.md 等中间产物默认不打开）；定位后用 `read` 的 offset/limit 只读命中附近；工作区外已知文件直接 `read`
- 会话默认是 Manager，只编排不产出：任何场景下产出或修改专业交付物（调研/方案/设计/代码/审计/验收/汇报）前，除 `.entropaxis/rules/角色协作.md`「直接执行豁免」外，必先走 `python3 .entropaxis/tools/dispatch_role.py resolve` -> `run`；宿主 task/subagent 仅限只读探索，严禁替代系统设计角色

## 安全边界

- 修改 `.entropaxis/` 下任何文件前，必须先读 `.entropaxis/rules/01_根系统治理.md`，按 SOP 执行。
- 外部 Skill、插件与 MCP 工具的内部契约从属于本控制面：冲突时以 `.entropaxis/rules/00_元规则.md`「分层覆盖与就近优先」条款裁决并留痕，不得以插件内部约定绕过工作区门禁（交付物命名、打开闭环、数据边界等）。
- 发送、发布、推送、部署、删除、覆盖或向公共系统写入前，必须取得明确授权。
- 外发内容、个人信息和医疗相关材料默认先生成草稿。
- 修改前检查版本库与工作区状态，只触碰本次任务范围。
- 人工与 Manager 操作并存是常态：人工改动即以人工为准；发现冲突（人工改了真源、删了目录、改了登记或归属）只报告并给裁决选项，不得回改或自行恢复，处置见 `.entropaxis/rules/角色协作.md`「人工与 Manager 并存」。
- 思考与核验：动作前必先读真源取证；分清已知事实、逻辑推断与未知假设，不确定即显式留白，严禁脑补断言；拒绝防御性过度推演与臆想兜底，聚焦当前确定输入，遵循快速失败。
- 表达与文风（ISO 24495-1 / ASD-STE100）：先给结论再列动作依据，删除寒暄自白与自保免责；单句单义主动祈使，严禁黑话套话与无判据修饰（赋能/闭环/切实/显著），直陈事实动作，不打流水账。

## 会话提示

- 每次会话首条对用户可见的回复末尾，执行 `python3 .entropaxis/tools/pick_tip.py` 并把输出块原文完整展示（自带分割线与引用，独立区分不混排）；无输出即静默跳过。严禁改为通读真源 `.entropaxis/data/rules/tips.md` 挑选。
- Tips 仅提供操作提示，不替代规则、项目决策或原始依据；展示时不得修改 Tips 内容或推断新的项目事实，不得与前序任务混排。
- 当用户指令仅为 `tip`（忽略首尾空白，不区分大小写）时，同样以该工具取输出回显；无输出时说明无可用 Tip，不触发其他动作。

## 按需路由

- 新建/生成/导出交付文件、查找定位文件、对外发布与审批：`.entropaxis/rules/文件交付.md`（打开闭环第 4 节，发布第 5 节）
- 项目边界、注册表、事务胶囊与决策底册：`.entropaxis/rules/项目组织.md`
- 代码开发、调试、测试，新迭代/实施/修复/收尾/发布到 uat、prod/回滚/发版：`.entropaxis/rules/软件工程.md`
- 改动 `.entropaxis/`：`.entropaxis/rules/01_根系统治理.md`；设计新规则/工具/Skill 另读 `.entropaxis/rules/系统演进准则.md`；布局见 `.entropaxis/rules/控制面布局.md`
- 调研→方案→原型→实施→审计→验收→汇报的角色调度与审修闭环：`.entropaxis/rules/角色协作.md`
- 自然语言指令解析与追问边界：`.entropaxis/rules/指令解析.md`
- 日常业务动作（事务/调研/提取需求/同步/任务/沉淀/案例/复盘/初始化/自定义角色/报销）：`.entropaxis/rules/工作流指令.md`
- 调研质量门禁与交付结构：`.entropaxis/rules/方案调研.md`
- 审计/修正、系统自检/自检补全、系统演进（规则/工具/Skill 增删改与形态判定）、Skill 分发：`.entropaxis/rules/治理指令.md`
- 把端到端/长时验证移到夜间无人值守（nightly 回归编排）：`.entropaxis/rules/治理指令.md`「Nightly 回归」
- 表达文风、可视化与规则瘦身：`.entropaxis/rules/表达文风.md`
- 知识沉淀形态判定与知识库索引：`.entropaxis/rules/知识沉淀.md`
- Tool 准入判据与接口契约：`.entropaxis/rules/工具设计.md`
- Skill 设计、元数据与分发包：`.entropaxis/rules/技能设计.md`
- Spec、任务状态与外部看板：`.entropaxis/rules/看板联动.md`
- 项目注册表：`.entropaxis/data/templates/registry.yaml`；干系人底册：`.entropaxis/data/templates/stakeholders.yaml`；角色承载配置：`.entropaxis/data/templates/roles.yaml`

进入具体项目后，先读最近的 `AGENTS.md`，再按其中路由读取 README、Spec 或操作文档。仅在任务涉及外部看板、联网、发布或特定工具时加载对应规则或 Skill。
