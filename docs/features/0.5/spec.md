---
kind: version-spec
id: v0.5-trading-research-room
version: "0.5"
status: draft
research_claim_status: not-applicable
research_claim_required: false
evidence_class: engineering-demonstration
created: 2026-12-11
updated: 2026-12-11
---

# v0.5 交易系统研究室

独立的游戏入口，用冻结的真实行情练习交易。初版只交付一局可重玩的浏览器试玩。项目目的与成果门见 [PRD §15](../../market-game-sim-prd.md#15-交付路线图)，技术边界见[设计](design.md)。

| 里程碑 | 成果门 |
|---|---|
| [0.5.1 真实行情首局](0.5.1-historical-replay-game/spec.md) | 在浏览器完整交易、结算、重开，记录实际复用的底座接口。 |

## 功能需求

- **FR-801**：冻结行情开局与同钟回放。见 [0.5.1 需求](0.5.1-historical-replay-game/spec.md#4-需求)。
- **FR-802**：手动现货交易、到期平仓和净盈亏判定。见 [0.5.1 需求](0.5.1-historical-replay-game/spec.md#4-需求)。
- **FR-803**：固定片段重开、结果可复现和研究边界隔离。见 [0.5.1 需求](0.5.1-historical-replay-game/spec.md#4-需求)。

[追踪矩阵](traceability.json)记录需求到退出条件的映射。
