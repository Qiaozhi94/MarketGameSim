# 首局图表与随机回放增量

> 试玩已冻结。以下内容记录原型行为与验收，当前工作见[玩法研究与第一组关卡草案](../game-design-study.md)。

在[首局规格](spec.md)的基础上，开局位置和图窗采用以下行为。

- 默认在有已收盘历史、且后面还剩 52 根分钟 K 线的位置随机开局。分钟、小时和日线来自同一份冻结的 BTC/USDT 现货资料。原验收位置仍可用 `--warmup 144` 固定。结算后可重开原片段，或在有其他可选位置时随机开始另一局。
- 七个周期均可查阅本地资料所能提供的全部已揭晓 K 线，包括按 UTC 对齐的 15 分钟线和日线。图窗按屏幕宽度和缩放级别绘制可见部分。在任何缩放级别均可直接拖动，滚轮以指针位置为中心缩放，双击恢复完整图窗。形成中的 K 线只聚合当前已经走过的分钟。
- 打开页面后自动播放，每隔现实 1 秒推进 1 分钟行情。暂停后点击「下一分钟」手动推进，切换图表周期时仍以一分钟为回放步长。

验收覆盖随机起点上下界和 52 根到期、原起点重开、换到另一处真实起点，以及篡改未来数据时当前七周期响应与图像一致。浏览器旅程在合成与真实行情上验证滚轮、拖动、双击复位、自动播放及结算。 [浏览器验收脚本](../../../../tests/e2e/trading_room_browser.cjs)

## 按图表周期推进（设计）

普通练习使用选定的历史区间。切换图表周期时保留当前游标，「下一根」推进到新周期下一次收盘。如果当前处于一根 15 分钟 K 线中部，例如 10:07，第一次推进到 10:15，下一次推进到 10:30。自动播放每隔现实 1 秒执行同样的一步。

服务器在这一步内部按顺序处理已覆盖的真实分钟行情，待成交市价单仍按下一根分钟 K 线的开盘价执行。推进完成后，各周期一起更新到同一个游标。练习区间覆盖不到下一根收盘时，该周期暂停推进，玩家可切换到较短周期或选择更长的历史区间。

52 分钟窗口属于首局关卡设置。按日线或周线练习时，区间需有连续分钟行情覆盖对应的收盘边界。

研究终端、Live Market 和历史回放共用 TradingView 官方开源 Lightweight Charts 5.4.0。组件接收各端已经允许展示的 OHLCV，绘制价格和成交量。滚轮、拖动、十字光标和坐标轴缩放走官方库的交互。研究终端在单独副图显示自算的 MACD，历史回放以相对分钟标记已揭晓的 K 线。Owner Web 和 Live Market 的自包含 HTML 保存固定版本的发行脚本及适配器，历史回放从同一资源提供这两段脚本。游戏运行时使用本地资源。页面保留 TradingView 署名和链接，仓库保留原始授权与 NOTICE。 [官方库](https://github.com/tradingview/lightweight-charts/tree/v5.4.0) · [Apache-2.0](../../../../src/market_game_sim/experiment/h2/licenses/lightweight-charts/LICENSE) · [NOTICE](../../../../src/market_game_sim/experiment/h2/licenses/lightweight-charts/NOTICE)

## 图窗与扩展数据

在两种终端上统一使用任意缩放级别可拖动的时间视口，鼠标滚轮以指针为中心缩放，触控板横向滚动或 Shift 加滚轮可横移。十字光标显示所指 K 线的量价，侧边价格轴和底部时间轴可分别拖动缩放。图边留白供移动视窗。图窗偏离最新行情时可点「回到最新」。[交互参考](https://www.tradingview.com/support/solutions/43000748166-how-to-configure-your-supercharts/)。

扩展样本采用 Binance 官方 BTC/USDT 现货公开归档。分钟线覆盖 2024-02-25 至 02-28 UTC 四天，共 5,760 根。小时线覆盖从 2024-02-01 到 02-25 00:00，共 576 根。日线覆盖从 2022-09-01 到 2024-02-25 00:00，共 542 根。创建样本时核对归档 SHA-256、周期连续性和窗口边界。扩展样本每局至少有 4,320 根已收盘的分钟线。[公开归档](https://github.com/binance/binance-public-data/)

官方库的时间轴配为 0.5 CSS 像素最小柱间距。在 1× 屏幕上，缩至该密度时蜡烛实体按设备像素对齐，使用 1 个设备像素的宽度。更早的历史可继续通过拖动查看。 [最小柱间距](https://tradingview.github.io/lightweight-charts/docs/api/interfaces/TimeScaleOptions#minbarspacing) · [实体宽度实现](https://github.com/tradingview/lightweight-charts/blob/master/src/renderers/optimal-bar-width.ts)

## 原型归档与复核

试玩的引擎、页面及样本保留为工程证据。归档启动代码由[浏览器验收脚本](../../../../tests/e2e/trading_room_browser.cjs)在临时本地端口调用。复核需要原 196 分钟冻结样本和可运行 Chromium 的 Playwright。脚本输出报告和截图后退出。
