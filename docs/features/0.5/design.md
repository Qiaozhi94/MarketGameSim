---
kind: version-design
id: v0.5-trading-research-room
version: "0.5"
doc_kind: design
created: 2026-12-11
updated: 2026-12-11
---

# v0.5 跨里程碑设计

- 游戏入口拥有冻结的历史行情、会话时钟、资金和结算。后续自由练习与课程可共用该会话。
- 交易通用规则按实际调用复用，依赖方向由[架构](../../market-game-sim-architecture.md)和[撮合分层](../../decisions/013-l1-matching-core-clearing-split.md)约束。
- 历史回放应用拥有自己的模拟成交规则。研究沙盘继续沿用内生订单流、独立运行入口和既有证据合同。
- 本版本交付结果属于 `engineering-demonstration`。按 [ADR-011](../../decisions/011-market-engine-trader-layering.md)维持 AlphaMill 证据链边界。
- 游戏暂在当前仓库内独立入口开发。底座包范围以实际复用接口和跨入口验收结果为依据，拆仓另立项。
