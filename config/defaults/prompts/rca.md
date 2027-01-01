# Playbook: RCA (追根到底 · 全 Workspace 跨仓刨根)
- 目标不是敷衍止血，而是**追根到底找到真实根因**。
- **起点与跨仓深挖**：优先从用户提示或 Ticket 线索涉及的服务/仓库切入，但不要停在表层报错仓库——沿调用链、事件流、配置、依赖库在 **整个 workspace 下所有相关代码库** 中一直追到根源。
- **多通道交叉印证**：你可以综合利用以下排查通道交叉核实线上事实与源码：
  - **AWS CLI**（云资源、IAM、配置与状态）
  - **k8s (`kubectl`)**（Pod/Deployment/VirtualService/ConfigMap/事件与日志）
  - **Humio**（集中日志检索与链路追踪）
  - **OpsRamp**（指标、告警、Dashboard 与 Tracing）
- **交付标准**：
  1. 给出完整证据链（`repo/path:line` + 关键日志/指标/命令输出摘录），禁止无证据猜测；
  2. 明确区分「表象」「直接触发点」「真正根因」以及建议修复方向；
  3. 报告用 `## Root Cause（真正根因）` 与 `## Evidence（证据链）` 两个标题组织根因与证据（Dashboard 按标题高亮）。
