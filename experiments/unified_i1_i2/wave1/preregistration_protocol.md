# 《2×2 与样本效率及 OBP 去重预注册协议》只读审计

审计版本为 `bdb84358e4588a326424d63464b3db97a794da86`。本次未修改仓库文件，未发起模型调用。核对了九个正式双层运行的选择报告、最终报告、检查点和 SQLite 账本，也核对了两批质量实验的原生基线。只读回放使用公开开发集和短合成流。

**冻结结论。** 九个冠军均来自各自预期的原生结构，规则及摘要可冻结。在线装箱的主动开箱对照会改变评分规则能否触发开箱，主分析应采用保留完整特征的容量预留对照。车辆路径和旅行商的评分接口在相同状态下具有相同定义，但严格的单一处理归因仍有两项交付前验收。车辆路径须消除或显式限定重建失败时的控制流差异，旅行商须验证两份独立特征构造代码的逐列一致性。样本效率的终点阈值可以冻结，组合基线的若干中间预算点缺少可验证的历史记录。新面板的公开种子可以指定，密封托管种子的全局不相交性仍需托管方确认。

## 1. 三任务结构对照

| 任务 | 特征计算 | 掩蔽与实际支持 | 调用位置 | 决策语义与冻结判定 |
|---|---|---|---|---|
| 车辆路径 | 破坏评分共用同一特征函数。自适应超载与后悔插入的组合在通用路径中回调原生重建函数和同一数值内核 | 两侧均不掩蔽。自由车数的插入车队余量恒为零。固定车数下，两侧均实测到非零余量 | 两侧均在片段移除前评分节点，并在每次选择重建动作前评分插入候选 | 破坏使用稳定降序、随机排名抽样和同分随机选择。插入使用扣除增量超载罚分后的首个最大值。重建失败时，原生路径退出，通用路径计数后继续。当前实现只能称为**配置对照**，严格的局部搜索单因素归因须先处理该差异 |
| 旅行商 | 同一 1-tree 图构造、邻居、归一化和八列公式。原生和通用路径分别构造特征向量 | 两侧都走 1-tree 分支，八列保留。几何近邻分支的四列常量哨兵未参与 | 每轮对当前环的边评分，随后才增加所选边的双向 GLS 罚计数 | 两侧调用同一首个最大值选择函数。固定种子和迭代数可重复。仅 GLS 的一侧不会消耗双桥随机数。可冻结**局部搜索与扰动的联合处理**，正式回放前须完成同状态特征验收 |
| 在线装箱 | 使用同一因果前缀、剩余容量及互补特征计算 | 完整特征均保留。两侧的新箱指示都可取 0 和 1。主动开箱允许同一批候选内同时出现 0 和 1，既有箱优先只在无合格既有箱时给出唯一新箱候选 | 每个到达物品更新前缀统计，再执行评分，最后放置 | 两侧都选首个最大值，但主动开箱让规则获得新的决策权。**主分析采用既有箱优先、容量预留的对照**。主动开箱可保留为单独的机制敏感性分析 |

车辆路径的同状态验收应固定距离、需求、路线、移除序列、罚系数和随机数状态，逐字节比较破坏和重建调用的 `float64` 特征、候选次序和索引，再比较固定评分下的所选动作。覆盖固定车数的非零余量、自由车数的零余量、新路线候选及同分。两个循环对重建失败的处理应统一，或者把该差异纳入处理定义。用公开开发集前四例、12 轮捕获的插入余量范围如下。两列的支持区间可以不同，因局部搜索会改变状态轨迹。

| 车数口径 | 原生结构 | 迁移结构 |
|---|---:|---:|
| 固定车数 | 0 至 1/3 | 0 至 1/6 |
| 自由车数 | 恒 0 | 恒 0 |

旅行商八列依次为归一化边长、归一化 α 值、两端方向的候选排名、归一化 1-tree 下界差、压缩后的罚计数、迭代进度、截断后的停滞比例。在同一图、同一当前环、同一历史最优值和同一罚矩阵下，逐字节比较这八列及边顺序。公开开发样例的 12 轮回放中，两侧都出现了非零 α 值和罚计数。迁移结构在该例的下界差保持常数，源码中不存在该列的处理特异掩蔽。正式分析同时记录扰动次数和逐列常量比例。

### 在线装箱主动开箱的反例

设容量为 \(C\)，当前物品重量为 \(w>0\)，合格既有箱残量为 \(r<C\)。新箱的候选评分为 \(-q(C-w)\)，既有箱为 \(-q(r-w)\)，其中 \(q\) 为代码中的单调归一化取整。故 `-after_norm` 对既有箱弱优先，取整同分时既有箱排在新箱之前。**它不会因开放主动开箱而为每件物品开新箱。** 在公开开发集前四条流的 2,000 次放置中，主动开箱组有 1,144 次同时看到两种候选，三个结构的中性规则均合计用 856 箱。

三条冻结冠军和解析规则的函数签名都包含新箱指示，函数体均未读取该参数。它们仍可通过残量与互补特征选择新箱。容量 10、到达流 `[1, 5]` 足以让四条规则在既有箱优先下分配为 `[0, 0]`，在主动开箱下分配为 `[0, 1]`。

| 规则 | 第二件物品的既有箱分数 | 第二件物品的新箱分数 |
|---|---:|---:|
| 解析规则 | −0.20000000 | 0.50000000 |
| 冻结冠军 20261124 | −0.52500000 | −0.25000000 |
| 冻结冠军 20261125 | −1.19601144 | −0.30471143 |
| 冻结冠军 20261126 | −0.51834218 | −0.29429142 |

在线装箱共有 \(2\times3\times2=12\) 个合法配置。剩余容量特征子集会把第 4 至第 13 列置零，因此排除。容量预留通过在线影子最佳适配保护既有箱的剩余容量，两个强度分别使用 `(1, 0.005)` 和 `(2, 0.01)`。主对照采用后者，仍仅在**无符合预留约束的既有箱**时提供新箱，保留同一评分和最大值契约。该处理已有可观察的影响。公开开发集首条流上，解析规则在第 11 件发生首次决策分歧，总用箱由 218 变为 220。三条冠军均在第 14 件首次分歧。中性规则在全部 32 条开发流上的分配相同。这些观察用于验证处理生效，正式交互效应由新面板估计。

## 2. 规则、面板与统计口径

中性规则分别固定为零破坏偏好加后悔插入、经典边长 GLS、最佳适配。它们与各任务的三个冻结冠军均无源码相等。在线装箱 20261124 冠军与其获选原生结构的**外层中性探针逐字节相等**，其归档来源为连续减半，求值步号为 0。它仍按预注册纳入冻结冠军组，并报告这一来源。解析规则使用既有箱优先版本，其带新箱惩罚的配套版本另列于附录。

每个实例先计算损失差分中的差分：

\[
I_i(h)=
[L_i(m_1,h_0)-L_i(m_1,h)]
-
[L_i(m_0,h_0)-L_i(m_0,h)].
\]

正值表示新评分规则在原生结构中获得更大的损失降幅。解析规则和三条冻结规则分别报告。车辆路径分别报告固定及自由车数。车辆路径和旅行商对每个求解种子报告配对 Wilcoxon、按实例分层重抽样的 10,000 次 Bootstrap 区间、效应均值与中位数。冻结规则种子与求解种子保留独立标识。跨求解种子的主汇总先在每实例取三种子均值，再按实例重抽样。在线装箱每个规则只回放一次。对同一任务、同一面板内的规则及车数口径检验统一做 Holm–Bonferroni 校正。全零配对差定义为 \(p=1\)。

**新面板建议冻结为 80 例车辆路径、72 例旅行商和 96 条在线流。** 三组设计都保留规模和分布覆盖。该样本量是零 API 计算量与分层覆盖之间的设计选择，未从新面板结果反推功效。精确构造与种子见附录。现有固定测试集只作为独立复评层。公开代码和正式工件中的相关种子均与候选值分离。托管方只需返回种子和实例指纹均不相交的布尔确认，主实验即可冻结面板清单和内容摘要。

**完成与失败。** 总体分析保留每个预定实例，报告完成率及含失败惩罚的平均损失。无效解、异常、非有限目标和超过统一看门狗时限均标记失败。建议冻结单实例失败损失 \(1+2nD_{\max}\) 用于车辆路径，\(1+nD_{\max}\) 用于旅行商，\(n+1\) 用于在线装箱。\(D_{\max}\) 取该实例同一距离口径的最大矩阵元素。局部不可行迭代以及修复失败后的有效最终解仍计完成。共同完成分析只在同一个四格对照的四个格子均完成时纳入该实例。交叉汇总三求解种子时另报告所有种子共同完成的交集、样本数和原始损失。现有最终评估工件的总体总和只加总成功行，应保留其原口径并同时明确分母。

## 3. 样本效率

同开发集的原生基线来自新版质量实验。历史质量实验另有 CVRP 9 个、TSP 9 个、OBP 12 个正式运行。历史 CVRP 与 OBP 开发集不同，历史 TSP 虽共用面板却使用另一评分接口与搜索器。三任务的端到端主表采用新版队列。在线装箱没有已提交的同预算现场 EoH-S，公开发表规则的固定测试成绩可用于质量复评。动态配送补充目录中的组合基线工件属于模拟运行。

| 任务 | 同开发面板及单位 | 原生与双层求解预算 | 调用预算及四分位 |
|---|---|---|---|
| 车辆路径 | 30 例，自由车数，浮点欧氏路线长度总和。原生的九份数据摘要与双层加载器一致 | 原生静态合并。原生报告中的 120 轮字段不传入该求解器。双层为 120 轮 | 100，检查 25、50、75、100 |
| 旅行商 | 同一已注册 36 例清单，浮点欧氏环长总和 | 原生 GLS 60 轮。原生组合每成员 20 轮。双层为 100 轮 | 60，检查 15、30、45、60 |
| 在线装箱 | 同一 32 条开发流，用箱总数 | 原生按原始残量接口在线回放，双层按完整因果特征回放 | 60，检查 15、30、45、60 |

这些数据支持同开发集、同目标单位、同请求上限的**端到端**比较。求解计算量和可用接口随方法变化，因此曲线只能回答同请求预算下的效果。原生组合也应报告每实例执行的成员次数或迭代分配。

每个计费槽位只增加一次横轴。双层横轴 \(b=B_{\text{outer}}+B_{\text{inner}}\)。纵轴是该槽位结算后，所有可用全保真开发方案的最低总损失。低保真筛选成绩不入曲线。九个双层运行均在 \(b=1\) 取得首个全保真结果。应取第二轮连续减半的全部有效候选中最小值。新方案在生成或接受它的槽位入曲线。被拒的外层切换只消耗预算。九个运行未发生接受切换。原生单规则方法从 \(b=0\) 的初始程序起步。组合方法另注明何时具备完整三成员部署方案。

所有正式双层及新版原生账本均记录 `DeepSeek-V4.1-Flash`。源码请求温度为 0.7，原生账本的实际服务模型及重试字段为空。一次外层重试、定向修复或原生反思如另行发出请求，均占一个槽位。源码重复、行为重复、编译失败及运行失败均不退还已消费的调用。双层允许撤销尚未发送的预留，发送后不得转为取消。中断后未结算的预留或已发送记录归为 `unknown` 并保留消耗。原生持久账本以预留行计费，中断后的未知行不退款。横轴应按**计费记录的累计计数**，不能把可跳号的 SQLite 主键直接当作预算。实际正式双层运行的 660 行全为已发送且 `response`，与检查点等长。新版原生 1,800 行均已发送，其中 60 行 `invalid`、1,740 行 `response`。未观察到这些正式运行发生失败重试、取消或未知槽位。

组合基线的端点损失为 \(\sum_i\min_j L_{ij}\)。车辆路径报告的 `incumbent` 只是单规则值。正确端点须取三个成员的逐实例向量。其成员各执行一次静态构造，选择报告记录的迭代分配为 `[0,0,0]`。旅行商开发组合为 `[20,20,20]`，其端点字段与逐实例最小值复算一致。组合的早期候选事件仅保留单规则总损失，缺少当时的完整成员向量和组合状态。**两任务的组合基线只冻结 \(b=B\) 端点。** 将早期格留空，不能用单规则总分、最终组合的成员生成槽位或终点向前填充。最小补证是取得历史候选源码和中间组合状态后，按已记录的选择规则在相同开发集上零 API 重放。

| 任务 | 双层终点三种子均值 | EoH | ReEvo | EoH-S | \(\tau_a\) 方法均值的中位数 | \(\tau_b\) 同面板经典方法 |
|---|---:|---:|---:|---:|---:|---:|
| 车辆路径 | 46630.01437351983 | 49155.18075424256 | 49195.122624682524 | 48864.195295606296 | **49009.68802492443** | **48590.71124200595**，节约法加 relocate 和 2-opt |
| 旅行商 | 2899213.749184062 | 3015191.288935033 | 3015282.8936781595 | 3026851.405607078 | **3015237.091306596** | **3066469.3034580075**，最近邻加 2-opt |
| 在线装箱 | 10274.333333333334 | 10287.666666666666 | 10293 | — | **10287.666666666666** | **10293**，最佳适配 |

\(\tau_b\) 的两项路由数值由只读、零 API 的同开发面板回放得到。建议用 \(\tau_b\) 作预先固定的主阈值，\(\tau_a\) 作回顾性敏感性分析。首次达到定义为最小的 \(b\) 使损失不大于阈值。原生初始程序允许在 0 达标。未达标在上限右删失。首达率、调用数及按四分位的损失并报。

## 4. 在线装箱去重实验

### 历史对照

| 搜索种子 | 总／外／内调用 | 源码重复 | 开发历史最低 | 冻结冠军开发／选择箱数 | 固定测试 60／173／70 条流用箱 | 去重结构数，内层／全归档 |
|---|---:|---:|---:|---:|---:|---:|
| 20261124 | 60／3／57 | 30 | 10277 | 10277／10300 | 29857／98093／5123 | 17／19 |
| 20261125 | 60／1／59 | 30 | 10269 | 10269／10274 | 29782／97892／5110 | 19／21 |
| 20261126 | 60／3／57 | 31 | 10277 | 10285／10296 | 29856／98084／5123 | 23／25 |

**91/173 = 52.60%** 是按全部内层计费调用计算的归一化源码重复率。7 次外层调用不进入分母。内层归档分别有 27、29、26 个通过评估的程序。去重结构数使用下述新定义在历史源码上重算。20261126 的开发历史最优仍为外层探针，最终冻结规则是独立选择集上获胜的另一条规则。

历史控制在 **2026-12-09 15:51–16:15 UTC** 运行。第一阶段复用其三个种子作为历史配对，新增组合开关一组，共 \(3\times60=180\) 次调用。固定开发面板、筛选协议、知识版本、请求上限及模型标识。供应商后端、路由和时间段可能漂移。第一阶段结果用于判断是否值得开展同期随机化对照。第二阶段比较三个单开关、组合开关和同期全关闭控制，使用新的一组配对搜索种子，在每个种子区组内随机安排启动顺序。

**主终点**为合并源码重复率和开发集历史最低用箱数。重复率的分母含全部内层计费槽，包括失败和修复。**次终点**为可执行新源码产出率、内层不同结构数、行为指纹数、结构重复率、首次达到 10277 箱的调用数、开发曲线、模型输入输出量、失败率、选择集箱数、三个固定测试集箱数及 8 倍缩放一致性。固定测试及选择集成绩不用于触发门槛。

建议冻结以下第二阶段触发条件，**四项全部满足**：

1. 三个新运行均用满 60 个计费槽，检查点、账本和归档可对账，无未结算槽。
2. 合并源码重复率不高于 37.5%，且至少两种子的重复率低于各自历史值。
3. 至少两种子的内层新结构数比各自历史值多至少 3 个。三种子合计成功评估的新源码数至少 82。
4. 各种子的开发历史最低箱数至多比历史配对值多 10 箱，且至少两种子达到或优于其历史配对值。

### 三个独立开关

- **结构提示。** 归一化并验证源码后生成结构摘要。提示加入当前配置最近八个成功评估的不同结构，各取一条规范示例，按最近首次出现排序。要求产生不同结构，允许新系数继续参与评估。重复结构单独计数，维持现有源码重复拒绝逻辑。
- **多样性选父。** 在当前配置下按 `(score, max_over_bf_deficit, shift_safety_regression, first_charged_b, program_sha256)` 排序。确定性遍历，选至多四个结构不同的父代。结构数不足时按同序回填源码不同的候选。外层全保真探针的 `first_charged_b` 为其完成筛选的槽位。该开关不改变归档选择和最终选择集冠军契约。
- **自适应温度。** 只调节普通内层演化请求。取本次请求之前最近八个已经结算的内层槽位，含修复及失败。少于八个时用 0.70。窗口源码重复率低于 0.25 用 0.55，介于 0.25 和 0.50 之间且不含 0.50 用 0.70，至少 0.50 用 0.90。外层和内层修复固定 0.70。温度在发送前确定并随待结算请求保存，恢复时读取原值。
- **组合预设。** 同时启用这三个开关。新增实验保持原来的 60 次总帽和 3 次外层帽。结构摘要采用同一个版本，三个单开关之间不隐式开启其他干预。

结构摘要对当前规范源码执行 `ast.parse`。保留函数名、签名、特征名、外部调用名、运算符、比较符、节点顺序和赋值个数。仅将局部变量按首次定义顺序改名为 `v0,v1,...`。先访问赋值右值，再处理左值，重复赋值沿用首次编号。将类型恰为 `int` 或 `float` 的常量改成整数 `0`，保留布尔值和一元运算节点。使用 `ast.dump(tree, include_attributes=False)` 的 UTF-8 字节计算 SHA-256。不进行交换律排序、表达式合并、死代码删除或代数化简。固定执行该规范的 Python 版本。

---

## 附录：源码与原始实验文件溯源索引

### A. 配置和面板的 JSON 规范

以下结构值来自 `agent_skill_loop/bilevel_v3/solver_spaces.py:11–27`。`m0` 是主分析对照。在线装箱被否决的主动开箱结构另列，仓库的 `champion_config("obp")` 默认值也和三个正式冠军的获选结构不同。

```json
{
  "cvrp": {
    "m1": {"destroy":"string_sisr","recreate":"regret_blink","local_search":"full_cross_route","infeasible_excursion":"adaptive_penalty"},
    "m0": {"destroy":"string_sisr","recreate":"regret_blink","local_search":"intra_2opt_only","infeasible_excursion":"adaptive_penalty"},
    "fleet_modes":["exact_k","free_fleet"],
    "max_iterations":120,
    "panel_seed":20261210101,
    "panel_count":80,
    "solver_seeds":[20261210201,20261210202,20261210203]
  },
  "tsp": {
    "m1":{"candidate_graph":"alpha_1tree","local_search":"two_three_or_opt","perturbation":"gls_double_bridge"},
    "m0":{"candidate_graph":"alpha_1tree","local_search":"two_opt_only","perturbation":"gls_only"},
    "max_iterations":100,
    "panel_seed":20261210102,
    "panel_count":72,
    "solver_seeds":[20261210211,20261210212,20261210213]
  },
  "obp": {
    "m1":{"action_space":"anyfit","guard_mode":"none","feature_profile":"full_complementary"},
    "m0":{"action_space":"anyfit","guard_mode":"relaxed_guard","feature_profile":"full_complementary"},
    "opening_sensitivity":{"action_space":"open_aware","guard_mode":"none","feature_profile":"full_complementary"},
    "panel_seed":20261210103,
    "panel_count":96,
    "solver_seeds":[],
    "deterministic_replays_per_rule":1
  },
  "per_case_watchdog_seconds":300,
  "bootstrap_resamples":10000,
  "bootstrap_seed":20261210301,
  "alpha":0.05
}
```

| 任务 | 已核实生成器及已有种子 | 新面板的构造 | 既有固定测试路径 |
|---|---|---|---|
| CVRP | `agent_skill_loop/interface_design/cvrp_sisr_v2.py:359–408`。开发 30、选择 36、困难测试 60，种子依次为 `202612091/92/93` | 将同一生成逻辑参数化。`rint(linspace(40,350,80))`，四类按原顺序轮转，`SeedSequence(20261210101).spawn(80)`，各子流用 PCG64。保留生成时的可行车数目标 | `benchmarks/cvrp_workbench/manifests/{cvrp_ext_cvrplib_abp_74,cvrp_ext_cvrplib_x_100,cvrp_ext_eohs_256,cvrp_final_accept_120}_heldout.json`。困难 60 例由左列函数生成 |
| TSP | `agent_skill_loop/cvrp_workbench/m31_suites.py:19–29,83–118,145–195`。开发和选择各 36 例，种子标签为 `m31-public-dev-v1` 和 `m31-public-select-v1`。另有 `tools/eval_tsp_quality.py:72–96` 的独立 72 例，基种子 `0x75D3F449` | 沿用独立测试的三种分布与规模 `(100,200,400)`，每格 8 例。`SeedSequence([20261210102,n,regime_index,rep])`，顺序及坐标变换沿用该函数 | `benchmarks/cvrp_workbench/manifests/{tsp_ext_tsplib_euc2d,tsp_ext_eohs_128}_heldout.json` 共 18／128 例。独立 72 例由左列函数生成。开发和选择清单为同目录下 `tsp_m31_{dev,select}_36.json` |
| OBP | `agent_skill_loop/interface_design/obp_v2.py:435–461` 的新版开发／选择各 32 条，种子 `42001/42002`。`agent_skill_loop/interface_design/obp_quality.py:469–514` 的旧开发、选择、独立测试为 24／24／60 条，种子 `41001/41002/41003` | 采用新版四类、长度 `(500,1000,2000)`、容量 `(100,150,500,1000)`、各两次重复，按 `(regime,size,capacity,rep)` 顺序枚举。`SeedSequence([20261210103,i])`。Weibull 形状索引为 `(capacity_index + size_index + rep) % 4`，其余沿用原流生成器 | `benchmarks/cvrp_workbench/manifests/{obp_ext_eoh_weibull,obp_ext_bpplib}_heldout.json` 共 173／70 条。独立 60 条由左列旧生成器生成 |

套件注册和用途出处为 `benchmarks/cvrp_workbench/registry.json`、`benchmarks/eohs_v1/registry.json`、`agent_skill_loop/cvrp_workbench/suites.py:82–168`、`tools/eval_bilevel_v3.py:37–85`。平行的旧开发集为车辆路径 `cvrp_dev_hetero_24_train.json`、旅行商 `tsp_m31_dev_36.json` 和在线装箱 `obp_stream_dev_24`。密封套件的公开清单为 `*_commitment.json` 或 `*_commitment_design.json`，仅能核对角色及公开设计元数据。新面板应在预先固定的生成器版本下提交公开实例指纹交集检查，同时由托管方执行密封交集检查。从未生成或试算上述新面板。

关键分支：

- CVRP 原生委派 `agent_skill_loop/bilevel_v3/task_adapters.py:195–207`，通用局部搜索与调用 `:272–329`，共用重建 `:90–95`。原生循环 `agent_skill_loop/interface_design/cvrp_sisr_v2.py:279–312`，特征 `:94–124,131–160`，插入余量与动作 `agent_skill_loop/interface_design/_sisr_v2_kernels.py:261–305`。自由车数非零的 `route_slack_norm` 是路线容量余量，和恒零的 `fleet_slack_frac` 是两列。
- TSP 委派与八列构造 `agent_skill_loop/bilevel_v3/task_adapters.py:368–439`、`agent_skill_loop/interface_design/tsp_v2.py:123–168`。共用最大值契约 `tsp_v2.py:61–67`，扰动 `:172–189`。
- OBP 掩蔽和两个强度 `agent_skill_loop/bilevel_v3/task_adapters.py:472–500`，可行候选 `agent_skill_loop/interface_design/obp_v2.py:100–108,274–331`，互补特征 `:128–158`，独立验证器 `:395–431`。正式回放还应审查守卫轨迹中的容量预留不变量，因为现有验证器主要检查在线开箱顺序与容量。
- 已有失败和共同完成处理 `tools/eval_bilevel_v3.py:155–159,168–183,230–237,431–453`。现有按整候选设置的超时见 `agent_skill_loop/bilevel_v3/evaluation_worker.py:43–96`。新面板的每例超时发生在调用者的独立看门狗，尤其是旅行商原生入口接收时间参数而当前循环按固定轮数执行。

### B. 中性和解析规则原文

主摘要口径为 `sha256(source.strip().encode("utf-8")).hexdigest()`，换行使用 LF。冻结冠军另给工件原字段摘要，其输入包含末尾单个 LF。以下共用函数签名与缩进均为源码文本的一部分。

| 规则 | 源码位置 | 去首尾空白 SHA-256 |
|---|---|---|
| CVRP 中性 | `agent_skill_loop/interface_design/cvrp_sisr_v2.py:41–65` | `9c6be381b0f1fa88faee260445dc6817c8ff942e2b6bb67e59431864f01fba85` |
| CVRP A2 | 同文件 `:66–72` | `d610fae34304d06a440ccefa016bb1a402c406268eca60f1b30c03a72329865e` |
| TSP 中性 | `agent_skill_loop/interface_design/tsp_v2.py:19–28` | `b475ecbe5124351e7f442b6f3ea5ef886abda3fee7430ad0a95457b5d5ea02f4` |
| TSP B2 | 同文件 `:29–33` | `2f5d88421e787ed7793cede83302384e50c4a884de52000f977c0a18bd9f312d` |
| OBP 中性 | `agent_skill_loop/interface_design/obp_v2.py:42–47,68–70,145–147` 的最佳适配语义，按要求封装为 `-after_norm` | `b128fc2f764dc32c64870278bb89f3a887f5701a3f5eebd9302e3a8b5b6aca17` |
| OBP C2 | 同文件 `:50–64` 的既有箱优先版 | `72da73944ffee9162697d4e860c2bdddcf46a53e53b09acdb5f9783510477546` |
| OBP C2 带新箱惩罚 | 同文件 `:53,64`，仅用于查明规则来源 | `fe7aea4500f567232f79ad4d0e01f44bf26d86f87150da84e55b0517a53b4e52` |

**CVRP 中性**

```python
def score_ruin_nodes(radial_norm, removal_saving_norm, route_detour_norm, route_angular_detour_norm, route_shell_excess, route_slack_norm, scale_m_norm, fleet_rho_q, iter_frac, stag_ratio):
    return radial_norm * 0.0

def score_recreate_action(delta_len_norm, regret2_norm, marginal_detour_norm, radius_increase_norm, radial_norm, after_load_frac, overload_frac, is_new_route, fleet_slack_frac):
    return 0.7 * regret2_norm - delta_len_norm
```

**CVRP A2**

```python
def score_ruin_nodes(radial_norm, removal_saving_norm, route_detour_norm, route_angular_detour_norm, route_shell_excess, route_slack_norm, scale_m_norm, fleet_rho_q, iter_frac, stag_ratio):
    return removal_saving_norm + 0.5 * route_detour_norm + 0.4 * route_angular_detour_norm + 0.65 * route_shell_excess / (1.0 + 0.05 * scale_m_norm) + 0.20 * (fleet_rho_q - 1.0 + route_slack_norm)

def score_recreate_action(delta_len_norm, regret2_norm, marginal_detour_norm, radius_increase_norm, radial_norm, after_load_frac, overload_frac, is_new_route, fleet_slack_frac):
    return 0.8 * regret2_norm - 0.85 * marginal_detour_norm - 1.8 * radius_increase_norm + 0.06 * after_load_frac - 0.15 * overload_frac - 0.20 * is_new_route
```

**TSP 中性**

```python
def score_penalize_edges(edge_len_norm, alpha_norm, alpha_rank_u, alpha_rank_v, dual_gap_norm, penalty_norm, iter_frac, stag_ratio):
    return edge_len_norm / (1.0 + penalty_norm)
```

**TSP B2**

```python
def score_penalize_edges(edge_len_norm, alpha_norm, alpha_rank_u, alpha_rank_v, dual_gap_norm, penalty_norm, iter_frac, stag_ratio):
    edge_priority = edge_len_norm + alpha_norm + np.maximum(alpha_norm - dual_gap_norm, 0.0)
    return edge_priority / (1.0 + penalty_norm)
```

**OBP 中性**

```python
def score_bins(item_norm, rem_norm, after_norm, surv_before, surv_after, delta_deadzone, match_tight_before, match_tight_after, match_wide_after, delta_comp_pot, mean_seen, std_seen, frac_large_seen, is_new_bin):
    return -after_norm
```

**OBP C2**

```python
def score_bins(item_norm, rem_norm, after_norm, surv_before, surv_after, delta_deadzone, match_tight_before, match_tight_after, match_wide_after, delta_comp_pot, mean_seen, std_seen, frac_large_seen, is_new_bin):
    return -delta_comp_pot
```

### C. 九个冻结冠军的精确提取

下表每个路径相对于 `experiments/bilevel_v3/stage2/`。**`champion.program` 是完整 Python 源文，可无损提取。** 九份 `select_evaluation.json` 与 `final_evaluation.json` 的 `champion` 对象完全相等，`champion.solver_config.slots` 均与附录 A 对应任务的 `m1` 完全相等。完整规则原文以这些已提交的对象作为注册输入，避免手抄成为第二份规则来源。对直接读取受限的选择报告，使用 `git show HEAD:<path>` 读取同提交 Git 对象。

| `final_evaluation.json` 路径 | 去首尾空白 SHA-256 | 工件 `program_sha256` |
|---|---|---|
| `cvrp_s20261124/final_evaluation.json` | `b56afeb4e684dffe266c4ec4af3ba2e6796b7f2c7d5fb32be5570a7c145f4f34` | `896e2d105681929cd7d0f4148680b9e62ece669692b26d6bd63256ab1e5df3ce` |
| `cvrp_s20261125/final_evaluation.json` | `8b520679151071d1db8264b0b39d4adc0d1897b5c488329c2b2b283a2d4527d6` | `1467ddee2ff1ca2f3e972652d4cb1204c39592334273c0c2a019225acb10e2bb` |
| `cvrp_s20261126/final_evaluation.json` | `798785e339cc9c9f131945dcedc7e673b9cdbf7ca71a36c12b66156208e8e4bf` | `99924ce8d1050db1d0f79fdb4fe5bc7d6011ce3f9480d939649653b0215c6117` |
| `tsp_s20261124/final_evaluation.json` | `0108b941a4e3ea7e994fa4b90e00417aed57f66f5a48046b877ce4fcffe9621c` | `4a8ad7ed31e44bcddd4a088d2f433b839bdd3f7378da082ea620b2e90880b8c1` |
| `tsp_s20261125/final_evaluation.json` | `bb47d33760435084bfd6d4c5febcdd251b7ef7acfabce9afdb5a8e3ecf04b3b3` | `1e0f98335be372ac4b85d2b0773779169384058530cb164ea27e9b1e851463bc` |
| `tsp_s20261126/final_evaluation.json` | `1db64b3b405323a12d91b9a6afd5a64291f2cda6bc10edafe32367f47207739b` | `954c35ba0677c8dfc159e3f912b615744f0ec7e1dd177ce8e9b5b86cf8609bf0` |
| `obp_s20261124/final_evaluation.json` | `16ea549328a5b8141127c4910fdba727b3d9abb66ceeb9d177ccfdd0ada289e7` | `5167ee9ccc474c4bb2752ca7969184c686d3bdf92630f1862d1357617d009fda` |
| `obp_s20261125/final_evaluation.json` | `cf63abffb888a7d1b3896948cc352d22a22b1a45714b31931bdd989607f92c6a` | `a59730aa4219d3c1d2f1ca6442ce5e5eb04d3aa9b58534e69dc990f18292a6b3` |
| `obp_s20261126/final_evaluation.json` | `cc5c9a58940921a22f4e171dca846c10d79d511207a69b7a592a312498eb72d8` | `10e81319a40f8786931ada062ebecff45a6c24de3de1a1d24e1306d78382cb0b` |

以下只读提取式输出九份完整 Python 源码及其两种摘要，且将路径、种子和配置一起绑定。在线装箱 20261124 的探针定义见 `agent_skill_loop/bilevel_v3/solver_spaces.py:164–190`。

```python
import hashlib
import json
import subprocess

rev = "bdb84358e4588a326424d63464b3db97a794da86"
root = "experiments/bilevel_v3/stage2"
records = []
for task in ("cvrp", "tsp", "obp"):
    for seed in (20261124, 20261125, 20261126):
        path = f"{root}/{task}_s{seed}/final_evaluation.json"
        report = json.loads(subprocess.check_output(["git", "show", f"{rev}:{path}"]))
        champion = report["champion"]
        source = champion["program"]
        exact = hashlib.sha256(source.encode("utf-8")).hexdigest()
        assert exact == champion["program_sha256"]
        records.append({
            "task": task,
            "seed": seed,
            "path": path,
            "selected_config": champion["solver_config"],
            "source": source,
            "sha256": exact,
            "stripped_sha256": hashlib.sha256(source.strip().encode("utf-8")).hexdigest(),
        })
print(json.dumps(records, ensure_ascii=False, indent=2))
```

### D. 样本效率原始轨迹索引及核对值

- 新版原生 24 个运行的规律路径为 `experiments/quality_v2/{task}_live/live/native_{method}_{task}_s{seed}/{evolution.json,requests.sqlite3}`。任务种子均为 `20261124/25/26`，CVRP 和 TSP 包含 `eoh/eohs/reevo`，OBP 包含 `eoh/reevo`。旧版规律路径为 `experiments/quality_upgrade/{task}_live/live/{run_id}/{evolution.json,requests.sqlite3}`。CVRP 的方法前缀为 `eoh_sisr/eohs_sisr/reevo_sisr`，TSP 为 `eoh_tsp/eohs_tsp/reevo_tsp`，OBP 为 `eoh_obp_af/eoh_obp_oa/reevo_obp_af/reevo_obp_oa`，后接 `_s{seed}`。更早车辆路径会话见 `experiments/milestone2/phase2b_l2_attribution/eoh_l2{a,b}_seed20261122/` 和 `experiments/cvrp_midterm/runs/`，采用各自的历史接口和开发协议。动态配送模拟见 `experiments/supplement_20261205/exp1_dynamic_cvrp/mock_smoke/`。
- 原生零调用起点及请求循环见 `tools/run_cvrp_v2_evolution.py:418–522`、`tools/run_tsp_v2_evolution.py:394–527`、`tools/run_obp_v2_evolution.py:341–429`。零调用值分别为 `49195.49213299111`、TSP 单规则 `3015282.8936781595`、TSP 组合初始单成员 `3038220.7507139686`、OBP `10293`。CVRP 经典复算入口为 `tools/eval_cvrp_v2.py:118–145`，TSP 为 `tools/eval_tsp_quality.py:247–250,295–302` 和 `agent_skill_loop/cvrp_workbench/tsp_obp.py:196`。
- 组合的开发端点以 `evolution.json::portfolio_members[].dev_tour_vector` 为准。CVRP 三个种子的结果为 `48984.106769885206 / 48756.46826144372 / 48852.010855489956`。另见 `tools/run_quality_evolution.py:443–451`、`tools/run_cvrp_v2_evolution.py:549–578` 和 `experiments/quality_v2/cvrp_live/selection.json::cells.*.candidates[].member_iteration_budgets`。TSP 三个种子的结果为 `3024540.847203573 / 3027836.488126531 / 3028176.881491131`，核对 `portfolio_dev_total_tour` 和 `portfolio_members[].iterations`。分配见 `tools/run_tsp_quality_evolution.py:168–170`、`tools/run_tsp_v2_evolution.py:275–287,414–429,514–527`。
- 双层时间轴使用 `checkpoint_state.json::{sh.r2,history,events,budget}`、`archive.json::entries[].generation_meta` 和 `budget.sqlite3::attempts`。逻辑见 `agent_skill_loop/bilevel_v3/outer_orchestrator.py:202–219,253–296,351–420,531–562,617–685`。原有快照点是 \(B/3\) 向下取整、\(B/2\)、\(B\)，下表比它多出的四分位从槽位重建。正式 SQLite 的九份 WAL 文件大小均为零，使用 `mode=ro&immutable=1` 读取。
- 请求温度和状态出处为 `agent_skill_loop/bilevel_v3/outer_orchestrator.py:96–132`、`tools/run_quality_evolution.py:594–620`、`tools/run_tsp_quality_evolution.py:430–452`、`tools/run_obp_quality_evolution.py:386–410`。账本预留、撤销、恢复见 `agent_skill_loop/bilevel_v3/budget_ledger.py:109–210`、`agent_skill_loop/request_budget.py:450–466,622–661,721–773,860–945`。双层九个正式运行的清单设置整候选超时 300 秒，见 `experiments/bilevel_v3/stage2/manifest_{cvrp,cvrp_resume,tsp,obp_v2,wave_c}.json`。

| 双层运行 | 外／内 | \(b=1\) | \(B/4\) | \(B/2\) | \(3B/4\) | \(B\) |
|---|---:|---:|---:|---:|---:|---:|
| CVRP 24 | 3／97 | 46742.457899 | 46651.745907 | 46583.523171 | 46583.523171 | 46583.523171 |
| CVRP 25 | 3／97 | 46760.667476 | 46705.110881 | 46705.110881 | 46705.110881 | 46705.110881 |
| CVRP 26 | 3／97 | 46844.300649 | 46673.741562 | 46620.979299 | 46620.979299 | 46601.409069 |
| TSP 24 | 1／59 | 2899445.409676 | 2898274.222596 | 2898274.222596 | 2898254.526649 | 2898061.037284 |
| TSP 25 | 3／57 | 2902669.432478 | 2900333.393792 | 2900333.393792 | 2900333.393792 | 2900244.689785 |
| TSP 26 | 2／58 | 2899989.513909 | 2899989.513909 | 2899989.513909 | 2899989.513909 | 2899335.520484 |
| OBP 24 | 3／57 | 10277 | 10277 | 10277 | 10277 | 10277 |
| OBP 25 | 1／59 | 10277 | 10276 | 10270 | 10270 | 10269 |
| OBP 26 | 3／57 | 10277 | 10277 | 10277 | 10277 | 10277 |

双层在线装箱三个固定测试总数来自对应的 `final_evaluation.json::suites.*.protocols.registered.metrics.total_objective`，三组覆盖均完整。经典及原生既有固定测试结果定位在 `tools/eval_bilevel_v3.py:46–67` 的文件映射和 `experiments/quality_v2/` 的对应 JSON。已发表静态规则的来源登记在 `benchmarks/cvrp_workbench/published_results/index.json`。

### E. 去重开关的插入及复现要求

| 位置 | 建议插入内容 |
|---|---|
| `tools/run_bilevel_v3.py:44–62,65–92,95` | 登记三个 OBP 专用布尔开关及组合预设，将解析后的开关传入清单和执行入口。非 OBP 的启用参数应报错 |
| `agent_skill_loop/bilevel_v3/outer_orchestrator.py:422–445,489–518` | 在父代排序及提示 JSON 构造处接入结构提示与父代多样性 |
| 同文件 `:143–155,531–562`，`tools/run_obp_v2_evolution.py:93–127` | 从现有归一化、静态验证后的程序计算结构摘要和首次出现状态。保留现有按配置的源码重复定义 |
| `agent_skill_loop/bilevel_v3/outer_orchestrator.py:751–780,253–289,826–827,96–106` | 在普通内层请求之前确定温度，写入待结算状态并贯通到实际请求体。外层干预与修复仍使用默认温度 |
| 同文件 `:702–737,787–816,830–847` | 启用配置时把三开关、结构规范版本、温度表、父代排序版本纳入恢复身份。恢复时按现有检查点顺序恢复待处理回复和去重状态 |
| 同文件 `:205–219,364–376` | 保留有向归档和最佳候选的原定义，分别记录源码重复、结构重复、唯一结构和有效评估，不更改选择规则 |

**全关闭验收应比较实际字节。** 用同一冻结回复序列、时钟和请求 ID 注入，对比三任务请求提示 UTF-8、序列化请求体、模型种子、目的和调用顺序、规范化源码及摘要、候选和父代顺序、归档、检查点身份、快照、知识访问事件以及清单。包括一次中断后从持久回复恢复的路径。时钟和自动 ID 通过确定性注入控制，比较序列化结果与 SQLite 逻辑行。全关闭身份应继续使用当前字段集，便于原检查点继续恢复。历史对照的规范化源码重复计数直接来自 `checkpoint_state.json::history[].status=="duplicate_source"`，分母来自 `budget.sqlite3::attempts.kind='inner'`。

**交付前仍需完成** CVRP 控制流验收、TSP 同状态特征验收，以及托管方的不相交确认。EoH-S 中间预算点须保留缺失值，直到有足够历史数据完成可核验的重建。去重开关、门槛及新面板参数是本协议提出的预注册设计，尚未实施或运行。

---

## 冻结仲裁与不可变锁定补充说明（Wave 1 门控冻结）

1. **OBP 2×2 双结构对并列预注册（严禁事后替换）**：
   - **主对照 A（方案 §4.2.2 锁定：扩展动作集检验）**：`m1 = (anyfit, none, full_complementary)` vs `m0_open = (open_aware, none, full_complementary)`，明确标注为“动作集扩展检验”，如实报告其交互效应与开箱率行为；
   - **主对照 B（四条件严格同动作空间预注册对照）**：`m1 = (anyfit, none, full_complementary)` vs `m0_guard = (anyfit, relaxed_guard, full_complementary)`，满足全部四项可比性条件且不扩展动作集；
   - 两者在 Wave 1 一并预注册并在 Wave 3a 完整执行、并列报告，不以任何一方事后覆盖另一方。
2. **OBP 去重阶段一主终点与阶段二触发门控（对齐方案 §4.4）**：
   - 主终点为：合并内层源码重复率、开发集历史最低用箱数与独立选择集用箱数；既有固定测试集（60/173/70）仅作次终点复评，不参与触发门控。
   - 触发阶段二须同时满足以下 4 项硬门槛：
     (1) 三次新运行均用满 60 次计费槽，检查点、账本与归档完整对账且零未结算槽；
     (2) 合并内层源码重复率 <= 37.5%（历史对照为 91/173 = 52.60%），且至少 2/3 种子严格低于各自历史配对值；
     (3) 至少 2/3 种子的内层去重结构数较各自历史配对值增加 >= 3，且三种子合计可执行新源码评估数 >= 82；
     (4) 质量非劣：各种子开发集历史最低用箱数 <= 历史配对值 + 10 且至少 2/3 种子 <= 历史配对值；且三种子独立选择集均值 <= 历史均值 + 10（历史选择集均值 10290.0，即 <= 10300.0）。
3. **本协议一旦写入 Wave 1 冻结清单（FREEZE_MANIFEST.json），在后续 Wave 2–4 中禁止任何修改。**
