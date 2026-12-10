# docs —— 文档地图与所有权索引

本文只记录**什么信息由谁拥有**和入口链接，不复制状态、需求、合同或设计正文。从本文
出发最多两次点击可到达任一权威文档。

## 信息 → 唯一拥有者

| 信息 | 唯一拥有者 |
|---|---|
| 产品目标、范围、安全边界、阶段成果与交易者介入顺序 | [`docs/market-game-sim-prd.md`](market-game-sim-prd.md) |
| 全局模块边界与技术不变量 | [`docs/market-game-sim-architecture.md`](market-game-sim-architecture.md) |
| **owner 研究问题与 owner-facing 设计第一判据** | [`docs/research/owner-research-question.md`](research/owner-research-question.md) |
| 指标、研究方法与解释边界 | [`docs/research/`](research/methodology.md)（methodology、metrics-dictionary） |
| 外生价格锚的候选形态与取舍（**草稿，待裁决**，非决策） | [`docs/research/exogenous-price-anchor-options.md`](research/exogenous-price-anchor-options.md) |
| 跨 Feature 实现合同 | [`docs/contracts/`](contracts/matching.md) |
| 长期架构决策（ADR） | [`docs/decisions/`](decisions/000-template.md) |
| 交易系统研究室的游戏范围与首个里程碑 | [v0.5 版本规格](features/0.5/spec.md) |
| Feature/里程碑行为与状态 | 对应 `spec.md`（见 [`docs/features/README.md`](features/README.md)） |
| Feature/里程碑实现方案 | 对应 `design.md`（见 [`docs/features/README.md`](features/README.md)） |
| requirement owner 与 exit | 对应版本的 `traceability.json`（[v0.4 研究](features/0.4/traceability.json)、[v0.5 试玩](features/0.5/traceability.json)） |
| 开发纪律与质量门 | [`docs/SOP.md`](SOP.md) |
| 当前项目入口和强提醒 | [`CLAUDE.md`](../CLAUDE.md) |
| 漏洞披露与密钥处置 | [`SECURITY.md`](../SECURITY.md) |
| 实验协议与结果索引 | [`docs/experiments/`](experiments/experiment-template.md) |
| 性能基准与判定协议 | [`benchmarks/`](../benchmarks/README.md) |
| 检视与复盘报告 | [`docs/reviews/`](reviews/RETROSPECTIVE.md) |

## 文档职责边界

- README、CLAUDE、版本 README 只是**派生入口**，不得成为状态/需求/合同的第二份
  机器可读声明。
- `spec.md` frontmatter 是状态唯一真源；design/tasks 不得声明独立状态。
- architecture 不复制字段级合同；Feature design 不重新定义全局不变量。
- release / RETROSPECTIVE 不是当前产品或实现真相源。
- **owner-facing 交付（终端、实验、观察面、场景参数）与北极星冲突时以北极星为准**，
  或先修订北极星再动工；北极星只拥有「owner 想研究什么」与 owner 侧设计判据，
  结论形态与可证伪要求仍由 [`PRD §13.5/§15`](market-game-sim-prd.md) 拥有。

## 验证入口

唯一公开验证入口：`python tools/verify.py`（真源、生命周期、链接、所有权、pytest、
ruff）。
