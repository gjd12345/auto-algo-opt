# 启发式算法自动设计研究档案

按研究阶段整理开发文档。第五阶段第 24、25 节给出中小规模研究结论与证据。公开大规模评价与完整算法生成对照单列如下。

历史技术索引沿用原始证据目录及命令。逐例数据、运行日志、缓存、个人答辩材料和大型源码快照保存在本地。

## 同期 DeepSeek 双层搜索与完整程序生成

- [同模型 960 次请求的逐轮分析与终评](../../paired/findings.md) · [双层框架执行审查](../../paired/framework.md)
- [开发轨迹](../../paired/tables/trajectory.csv) · [入选成品](../../paired/tables/selected.csv) · [逐例成本](../../paired/tables/cases.csv) · [配对分析](../../paired/tables/comparisons.csv)
- 以下早期 Codex 直接生成对照仍按冻结成品比较解释。两批实验的设计条件与算法不同，分开报告。

## 收束阶段的两项补充实验

- [大规模组合优化求解质量评价](../../finalbench/01.md)
- [大语言模型直接生成算法与数学引导自动设计的比较](../../finalbench/02.md)
- [最终科研成果汇总与论文接入材料](../../finalbench/03.md)
- [复算与证据对应](../../finalbench/REPRODUCE.txt) · [逐例数据](../../finalbench/cases.csv) · [配对统计](../../finalbench/pairs.csv) · [表格](../../finalbench/results.tex) · [校验清单](../../finalbench/SHA256SUMS)

## 部署配置

使用 Python 3.11 和项目依赖，从仓库根目录运行：

```powershell
py -3.11 -B -m joint solve docs/heuristic-design-research/plans/pathwise.json result.json --dev-index 0
```

## 独立复审与研究规划

- [01｜科研现状与主要成果独立评价](<01-independent-review/01｜科研现状与主要成果独立评价.md>)
- [02｜数学理论与算法实现审查报告](<01-independent-review/02｜数学理论与算法实现审查报告.md>)
- [03｜实验结果与科研证据复核报告](<01-independent-review/03｜实验结果与科研证据复核报告.md>)
- [04｜论文与科研成果一致性审查报告](<01-independent-review/04｜论文与科研成果一致性审查报告.md>)
- [05｜后续研究规划与实施优先级](<01-independent-review/05｜后续研究规划与实施优先级.md>)
- [06｜技术核验证据索引](<01-independent-review/06｜技术核验证据索引.md>)
- [07｜中期后研究总规划与受控实验设计](<01-independent-review/07｜中期后研究总规划与受控实验设计.md>)
- [08｜基于优化潜力的自适应双层设计研究规划](<01-independent-review/08｜基于优化潜力的自适应双层设计研究规划.md>)
- [技术底稿](<01-independent-review/checks/kernels/技术底稿.md>)
- [证据底稿](<01-independent-review/checks/mechanisms/证据底稿.md>)
- [第一阶段独立判断](<01-independent-review/phases/第一阶段独立判断.md>)
- [第二三阶段独立判断](<01-independent-review/phases/第二三阶段独立判断.md>)

## 中期后研究深化

- [goal-objective](<02-postmid/baseline/goal-objective.md>)
- [goal-objective](<02-postmid/extension/goal-objective.md>)
- [01｜中期后研究深化总报告](<02-postmid/extension/reports/01｜中期后研究深化总报告.md>)
- [02｜数学结构、有效决策与可优化空间](<02-postmid/extension/reports/02｜数学结构、有效决策与可优化空间.md>)
- [03｜基于优化潜力的自适应联合设计方法](<02-postmid/extension/reports/03｜基于优化潜力的自适应联合设计方法.md>)
- [04｜机制实验与求解质量综合评价](<02-postmid/extension/reports/04｜机制实验与求解质量综合评价.md>)
- [05｜毕业论文成果映射与写作准备](<02-postmid/extension/reports/05｜毕业论文成果映射与写作准备.md>)
- [06｜技术证据与可复现性索引](<02-postmid/extension/reports/06｜技术证据与可复现性索引.md>)
- [01｜中期后研究深化总报告](<02-postmid/reports/01｜中期后研究深化总报告.md>)
- [02｜数学结构、有效决策与可优化空间](<02-postmid/reports/02｜数学结构、有效决策与可优化空间.md>)
- [03｜基于优化潜力的自适应联合设计方法](<02-postmid/reports/03｜基于优化潜力的自适应联合设计方法.md>)
- [04｜机制实验与求解质量综合评价](<02-postmid/reports/04｜机制实验与求解质量综合评价.md>)
- [05｜毕业论文成果映射与写作准备](<02-postmid/reports/05｜毕业论文成果映射与写作准备.md>)
- [06｜技术证据与可复现性索引](<02-postmid/reports/06｜技术证据与可复现性索引.md>)

## 数学结构与评分策略

- [fleet](<03-scoring/fleet.md>)
- [goal-objective](<03-scoring/goal-objective.md>)
- [packing](<03-scoring/packing.md>)
- [01｜研究深化与求解质量提升总报告](<03-scoring/reports/01｜研究深化与求解质量提升总报告.md>)
- [02｜数学结构与有效决策空间理论](<03-scoring/reports/02｜数学结构与有效决策空间理论.md>)
- [03｜有限时限下的分阶段与自适应评分策略](<03-scoring/reports/03｜有限时限下的分阶段与自适应评分策略.md>)
- [04｜评分策略机制实验与综合性能评价](<03-scoring/reports/04｜评分策略机制实验与综合性能评价.md>)
- [05｜两项创新成果归并与毕业论文写作准备](<03-scoring/reports/05｜两项创新成果归并与毕业论文写作准备.md>)
- [06｜技术证据与可复现性索引](<03-scoring/reports/06｜技术证据与可复现性索引.md>)
- [tsp](<03-scoring/tsp.md>)

## 统一双层设计

- [01｜统一双层设计架构与研究判断](<04-joint-design/reports/01｜统一双层设计架构与研究判断.md>)
- [02｜统一架构的机制与求解质量实验](<04-joint-design/reports/02｜统一架构的机制与求解质量实验.md>)
- [03｜部署与技术证据索引](<04-joint-design/reports/03｜部署与技术证据索引.md>)

## 有限预算设计与收尾

- [00｜双层设计的研究结论与取舍](<05-budgeted-design/00｜双层设计的研究结论与取舍.md>)
- [09｜双参照选择与规则有效性](<05-budgeted-design/09｜双参照选择与规则有效性.md>)
- [10｜容量约束下的配对重组算子](<05-budgeted-design/10｜容量约束下的配对重组算子.md>)
- [11｜固定破坏状态下的配对与顺序干预](<05-budgeted-design/11｜固定破坏状态下的配对与顺序干预.md>)
- [12｜由排序边界生成内层候选](<05-budgeted-design/12｜由排序边界生成内层候选.md>)
- [13｜互补修复与终点机会成本](<05-budgeted-design/13｜互补修复与终点机会成本.md>)
- [14｜终局结构的自动选择与片段交换](<05-budgeted-design/14｜终局结构的自动选择与片段交换.md>)
- [15｜条件求解程序的自动合成](<05-budgeted-design/15｜条件求解程序的自动合成.md>)
- [16｜三路线交换与自适应程度选择](<05-budgeted-design/16｜三路线交换与自适应程度选择.md>)
- [17｜局部搜索覆盖条件与遗漏动作](<05-budgeted-design/17｜局部搜索覆盖条件与遗漏动作.md>)
- [18｜逐实例预算递推与实装结果](<05-budgeted-design/18｜逐实例预算递推与实装结果.md>)
- [19｜自动合成程序复现与证据入口](<05-budgeted-design/19｜自动合成程序复现与证据入口.md>)
- [20｜主搜索与终局程序的联合价值](<05-budgeted-design/20｜主搜索与终局程序的联合价值.md>)
- [21｜短客户链循环与渐进搜索](<05-budgeted-design/21｜短客户链循环与渐进搜索.md>)
- [22｜求解结构与顶点评分联合设计](<05-budgeted-design/22｜求解结构与顶点评分联合设计.md>)
- [23｜路线投影上界与有证据的提前停止](<05-budgeted-design/23｜路线投影上界与有证据的提前停止.md>)
- [24｜研究收束与两项创新结论](<05-budgeted-design/24｜研究收束与两项创新结论.md>)
- [25｜收尾证据与成品索引](<05-budgeted-design/25｜收尾证据与成品索引.md>)
- [exposure](<05-budgeted-design/exposure.md>)
- [08｜有限预算下的筛选与选优损失](<05-budgeted-design/extension/08｜有限预算下的筛选与选优损失.md>)
- [01｜欧氏重插中的新路线支配与紧界](<05-budgeted-design/reports/01｜欧氏重插中的新路线支配与紧界.md>)
- [02｜有限评价预算下的配对选择](<05-budgeted-design/reports/02｜有限评价预算下的配对选择.md>)
- [03｜从评分公式到邻域联合设计](<05-budgeted-design/reports/03｜从评分公式到邻域联合设计.md>)
- [04｜配对选优与独立评价](<05-budgeted-design/reports/04｜配对选优与独立评价.md>)
- [05｜历史迁移与实例条件选择](<05-budgeted-design/reports/05｜历史迁移与实例条件选择.md>)
- [06｜结构与拆分位置的联合选择](<05-budgeted-design/reports/06｜结构与拆分位置的联合选择.md>)
- [07｜技术证据与复算入口](<05-budgeted-design/reports/07｜技术证据与复算入口.md>)

## 数学结构与有效决策空间的增量研究

[数学与决策](../../decision/01.md) · [双层选择](../../decision/02.md) · [求解质量](../../decision/03.md) · [论文接入](../../decision/04.md) · [技术证据](../../decision/evidence.md) · [逐轮回放](../../decision/iterations.md)
