"""Publish structural priors as an immutable, independently pinned KB release."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

REPO = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(REPO))

from agent_skill_loop.bilevel_v3.prompt_safety import FROZEN_NAMES
from knowledge_tools.core import (
    activate_verified_release,
    build_release,
    read_json,
    sha256_bytes,
    sha256_file,
    validate_release,
    write_json,
)
from research_agent.tools.kb_tools import KnowledgeBaseTool, verify_pinned_release

RELEASE_ID = "20261209-bilevel-prior-kb-v3"
STORE_DIR = REPO / "knowledge_store"
BASELINE_RELEASE = STORE_DIR / "releases" / "20261127-main-co-workbench-m6-final"
SOURCE_ID = "src-bilevel-prior-cards-20261209"
SOURCE = {
    "id": SOURCE_ID,
    "url": "https://github.com/gjd12345/auto-algo-opt",
    "title": "Structural priors for bilevel heuristic design",
    "authors": ["auto-algo-opt contributors"],
    "year": 2026,
    "read_depth": "full_text_local",
    "selected": True,
    "selection_reason": "Records operator contracts, mathematical structure, and failure mechanisms independent of instance identities.",
}

FAMILIES = {
    "cvrp": ("cvrp", "standard_cvrp", ""),
    "tsp": (
        "tsp", "standard_tsp",
        "采用对称边代价与单一闭合巡回，按需区分几何候选与有对偶信息的候选。",
    ),
    "obp": (
        "online_bin_packing", "online_bp",
        "采用同容量箱与不可撤销的逐件放置，特征只依赖当前物品与已观察前缀。",
    ),
}

ROLES = {
    "op": ("atomic_operator", "method", "local_implementation"),
    "math": ("math_structure", "evidence", "math_observation"),
    "bound": ("boundary_physics", "evidence", "failure_antipattern"),
}

CONFIG_DIRECTIVE = re.compile(
    r"\b(?:must|always|only|unconditionally|never)\s+(?:select|choose|use|enable|"
    r"disable|pick|set|prefer|configure|adopt)\b"
    r"|\b(?:must|should)\s+(?:always\s+)?be\s+(?:selected|chosen|used|enabled|"
    r"disabled|picked|set|preferred|configured|adopted)\b"
    r"|\b(?:hard[- ]?code|default\s+to)\b"
    r"|(?:必须|务必|只能|一律|始终|无条件|不得)\s*(?:选择|选用|采用|使用|启用|禁用|设为|配置为)",
    re.IGNORECASE,
)


def assert_zero_leakage(path: Path, content: str) -> None:
    normalized = unicodedata.normalize("NFKC", content)
    for pattern in (FROZEN_NAMES, CONFIG_DIRECTIVE):
        match = pattern.search(normalized)
        if match:
            raise ValueError(f"zero-leakage check failed for {path.name}: {match.group()!r}")


@dataclass(frozen=True)
class Card:
    kind: str
    family: str
    slug: str
    title: str
    definition: str
    compat_rules: tuple[str, ...]
    failure_symptoms: tuple[str, ...]
    prompt_guidance: str
    limitation: str
    slot: str | None = None
    option_value: str | None = None
    evolvable: bool = False

    @property
    def entry_id(self) -> str:
        return f"bilevel-{self.kind}-{self.family}-{self.slug}"


def operator(
    family: str, slot: str, option: str, title: str, definition: str,
    compatibility: str, symptom: str, guidance: str, limitation: str,
    *, evolvable: bool = False,
) -> Card:
    slug = f"{slot}-{option}".replace("_", "-")
    return Card("op", family, slug, title, definition, (compatibility,),
                (symptom,), guidance, limitation, slot, option, evolvable)


OPERATORS = (
    operator("cvrp", "destroy", "string_sisr", "连续客户串移除",
             "从种子客户附近移除一个或多个现有路线上的连续客户串，为重新连接释放成组位置。",
             "移除后将客户交给容量感知的重建步骤，并记录原有分配。", "stagnation",
             "让移除评分同时反映绕行节省、径向位置和可重插空间。",
             "路线过短时，连续串的结构优势会减弱。", evolvable=True),
    operator("cvrp", "destroy", "radial_random", "径向随机移除",
             "按客户到仓库的归一化半径形成采样偏置，在有限移除预算内随机抽取客户。",
             "保持采样顺序的可复现性，并保留各被移除客户的需求。", "recreate_failure",
             "观察采样半径与重建失败的关系，并给不同半径区间保留探索机会。",
             "径向相近的客户可能位于不同方向，单靠半径无法判断路线邻近。", evolvable=True),
    operator("cvrp", "destroy", "none", "跳过移除",
             "保留现有客户分配，向重建阶段传递空待插集合，随后由局部搜索尝试改进。",
             "重建步骤接受空集合。", "stagnation",
             "检查其余邻域能否独立改变导致停滞的分配。",
             "依赖成组移除的路线调整在此路径上不可达。"),
    operator("cvrp", "recreate", "regret_blink", "确定性后悔值插入",
             "逐步枚举允许的插入动作，以最佳与次佳插入成本之差表示后悔值。"
             "冻结实现按后悔值和插入增量评分，扣除新增超载惩罚后取最高分，同分取枚举顺序中的首项。",
             "只有一个候选时后悔值为零；动作筛选遵循容量与车辆约束。", "recreate_failure",
             "用确定性的后悔值评分区分候选稀缺性与插入增量，并检验能否补齐所有客户。",
             "重建不随机跳过候选，结果仍取决于当前路径及可枚举的插入动作。"),
    operator("cvrp", "recreate", "greedy_best_insert", "贪心最小增量插入",
             "重复选取当前可接受位置中增加路线长度最少的客户与位置。",
             "按车队约束与当前容量策略判定插入资格。", "tight_capacity_lockin",
             "检查先插入的客户是否占用了其他客户唯一可用的位置。",
             "即时距离收益无法衡量后续可行插入位置的损失。"),
    operator("cvrp", "local_search", "full_cross_route", "跨路线局部搜索",
             "在路线间尝试客户移位或交换，并与路线内的顺序改进配合。",
             "增量评估同时更新受影响路线的负载和长度，并保持车队约束。", "tight_capacity_lockin",
             "比较移位与交换各自能跨越的容量约束，并记录拒绝原因。",
             "邻域大小随路线数量和候选客户数增长。"),
    operator("cvrp", "local_search", "intra_2opt_only", "仅路线内二边交换",
             "在同一路线中切断两条边并翻转中间片段，保持客户所属路线。",
             "用对称代价计算边界增量，非对称代价还需计入片段内部边。", "stagnation",
             "用路线内边长改善区分顺序问题与客户分配问题。",
             "客户归属与路线负载不变，无法修正跨路线失衡。"),
    operator("cvrp", "infeasible_excursion", "adaptive_penalty", "自适应容量超载惩罚",
             "用距离加超载罚项评估暂态解，随近期可行率或超载程度调整惩罚强度。",
             "保留独立的可行 incumbent，并只发布通过容量与车队校验的方案。", "feasibility_recovery_failure",
             "观察离开及返回可行域的次数和持续步数，并界定允许的超载幅度。",
             "惩罚过小会延迟恢复，过大则可能重新封死改进路径。"),
    operator("cvrp", "infeasible_excursion", "strict_feasible", "严格容量可行搜索",
             "在接纳搜索动作之前拒绝超载方案，求解过程始终保留容量可行状态。",
             "从可行解出发，并为重建失败保留回滚路径。", "tight_capacity_lockin",
             "检查停滞阶段能否通过可行的组合交换改变客户分配。",
             "当单步可行邻域不连通时，可行终点间可能没有单步改进路径。"),
    operator("tsp", "candidate_graph", "alpha_1tree", "一树 α 候选边图",
             "在节点势修正后的最小一树上计算强制边的代价增量，并按 α 值排列候选边。",
             "在同一节点势、根节点与边代价下比较强制一树和最小一树。", "high_dual_gap",
             "结合上下界间隙检查低 α 候选的可信度，并在同分时保持确定顺序。",
             "候选图是邻域筛选结果，低 α 本身无法证明边属于最优巡回。"),
    operator("tsp", "candidate_graph", "geometric_knn", "几何近邻候选边图",
             "按边长排序取近邻。对偶列为中性哨兵：`alpha_norm=0, dual_gap_norm=0, alpha_rank=1.0`，两端点的秩列均为 1.0。",
             "评分对哨兵采用几何或惩罚计数语义，候选图来源由上下文明确标识。", "stagnation",
             "检查评分是否把中性哨兵误读为零对偶间隙或低 α 证据。",
             "近邻覆盖会遗漏跨簇连接，且图中没有一树下界信息。"),
    operator("tsp", "local_search", "two_three_or_opt", "二边、三边与片段搬移",
             "在二边交换及短片段搬移之外，考察三边重连以扩大巡回邻域。",
             "重连后每个节点仍恰好访问一次，且只有一个闭合巡回。", "budget_overrun",
             "对比各类动作的边代价增量、命中率与候选枚举成本。",
             "稀疏候选图或较短预算可能限制三边重连的实际覆盖。"),
    operator("tsp", "local_search", "two_or_opt", "二边交换与片段搬移",
             "结合二边翻转和短连续片段搬移，覆盖方向调整与局部位置调整。",
             "片段的插入位置要与被移除片段分离，并维持巡回闭合。", "stagnation",
             "跟踪片段长度、改善量和候选限制之间的关系。",
             "一些需同时更换三个连接的重连方式仍不可达。"),
    operator("tsp", "local_search", "two_opt_only", "仅二边交换",
             "断开巡回中的两条非相邻边，通过反转一段节点顺序形成新巡回。",
             "边界增量计算依赖对称边代价。", "cycle_trap",
             "在找不到改进时，区分候选裁剪与邻域本身的局限。",
             "二边交换的局部最优仍可能被搬移或更高阶重连改进。"),
    operator("tsp", "perturbation", "gls_double_bridge", "引导局部搜索与双桥扰动",
             "引导局部搜索累积巡回边的惩罚，停滞时通过四切口的双桥重连跨越局部极小。",
             "扰动后校验闭合巡回，小规模巡回无法形成有效切口时跳过扰动。", "cycle_trap",
             "用原始代价保存最佳巡回，并观察扰动后能否进入不同的局部极小。",
             "扰动过频会压缩局部搜索预算，也可能破坏有价值的巡回片段。"),
    operator("tsp", "perturbation", "gls_only", "仅引导局部搜索惩罚",
             "通过调整边惩罚改变局部搜索的增广目标，迭代之间沿用现有巡回。",
             "惩罚用于搜索，最佳解仍按原始巡回代价比较。", "cycle_trap",
             "用重复巡回和连续无改进次数识别惩罚驱动的循环。",
             "固定候选覆盖与确定性同分处理仍可能使相同巡回来回出现。"),
    operator("obp", "action_space", "anyfit", "现有箱优先动作空间",
             "存在可接纳当前物品的已开箱时，只对这些箱评分。否则开新箱。",
             "用精确剩余容量判定资格，并保持确定性同分规则。", "below_best_fit",
             "在候选集合固定时比较余量排序、互补匹配与紧配合边界。",
             "当保留现有余量更有价值时，动作空间无法主动开箱。"),
    operator("obp", "action_space", "open_aware", "允许主动开箱的动作空间",
             "把开新箱与可行已开箱放在同一次动作比较中，显式表示开箱的即时成本。",
             "开箱与放入现有箱均须满足容量要求，决策只观察当前前缀。", "over_opening",
             "记录主动开箱率，并对照相同前缀下的参考放置轨迹。",
             "前缀分布漂移时，当前保留的余量未必能与后续物品匹配。"),
    operator("obp", "guard_mode", "none", "无预留保护",
             "在动作空间内按评分选择放置位置，无参考轨迹提供额外余量预留。",
             "在线性、容量可行性和同分规则独立于保护层维持。", "over_opening",
             "分别跟踪开箱频率、精确匹配和余量分布的变化。",
             "评分偏移可以直接导致提前开箱或破坏可用互补空间。"),
    operator("obp", "guard_mode", "tight_guard", "严格余量预留保护",
             "沿在线参考分配轨迹保留可用箱及其所需余量，仅在预留仍可兑现时允许偏离。",
             "参考轨迹与实际轨迹均从同一已观察前缀更新。", "stagnation",
             "记录每次被保护层挡住的偏离，判断限制来自开箱额度还是预留余量。",
             "较紧的预留可能压制本来可行的改进动作。"),
    operator("obp", "guard_mode", "relaxed_guard", "宽松余量预留保护",
             "以在线参考轨迹为基准，在显式定义的余量或开箱额度内放宽允许的偏离。",
             "用无量纲容差和可核算的裕量，并保留参考状态更新。", "over_opening",
             "在相同前缀上比较放宽前后的预留缺口及主动开箱次数。",
             "参考保证只在所声明的放宽预算与约束范围内成立。"),
    operator("obp", "feature_profile", "full_complementary", "完整互补特征",
             "组合归一化余量、生存比例、窄宽匹配窗口、潜势增量和前缀分布统计。",
             "特征增量的前后余量共用同一个已观察前缀与边界约定。", "distribution_shift_regression",
             "用相同决策前缀分辨余量、匹配比例和统计矩各自的作用。",
             "短前缀的统计波动较大，漂移也会降低历史频率的预测价值。"),
    operator("obp", "feature_profile", "residual_only", "仅使用归一化余量",
             "按物品大小、放置前余量及放置后余量构建局部评分，不引入分布估计。",
             "按容量归一化，并用精确数值判定可行和恰好填满。", "below_best_fit",
             "先验证剩余空间的单调性，再分析评分何时无法区分等余量状态。",
             "余量相同的状态可能具有不同的互补价值。"),
)

STRUCTURAL_PRIORS = (
    Card("math", "cvrp", "radial-shell-excess", "无量纲半径、需求与分层径向壳层超额",
         "设正尺度 R 为最大仓库半径、Q 为容量，使用 rᵢ/R 和 qᵢ/Q。对归一化半径 z，"
         "令 D(z) 为外侧总需求，N(z) 为到达外侧的路线数。壳层超额为 "
         "2R∫₀¹[N(z) − ⌈D(z)/Q⌉] dz，可按相邻半径之间的常值层精确求和。",
         ("容量可行路线给出逐层上界 N(z) ≥ ⌈D(z)/Q⌉，径向距离应与边代价满足三角界。",),
         ("scale_invariance_violation",),
         "分别使用归一化壳层超额、绕行和路线余量，以区分跨层重复服务与路线内折返。",
         "零半径情形需要独立处理。舍入造成三角界失效时，可用非负边权下从仓库出发的最短路半径。"),
    Card("math", "cvrp", "feasibility-penalty-interval", "穿越容量壁垒的临界惩罚区间",
         "对两步路径的归一化长度 ℓ₀、ℓ₁、ℓ₂，令中间方案的归一化超载量为 h > 0，"
         "首尾超载量为零。当 ℓ₁ + λ̄h 同时低于 ℓ₀ 且高于 ℓ₂ 时，两步的惩罚目标严格递减。"
         "等价地，(ℓ₂ − ℓ₁)/h < λ̄ < (ℓ₀ − ℓ₁)/h，其中 λ̄ = λQ/R。"
         "一个固定车数的构造例给出的临界开区间约为 λ̄ ∈ (1.87, 2.16)。",
         ("比较路径上的三个状态时使用同一距离尺度与超载定义，并保留最好的可行解。",),
         ("tight_capacity_lockin", "feasibility_recovery_failure"),
         "从拟议邻域路径的长度与超载差推导上下界，并检查可行终点和回滚条件。",
         "数值端点经过舍入，且随壁垒路径变化。区间可能为空，端点对应至少一步同分。"),
    Card("math", "tsp", "one-tree-alpha", "Held–Karp 一树下界与强制边 α 度量",
         "以非根节点的生成树加根节点的两条边构成一树。以 cᵢⱼ + πᵢ + πⱼ 修正边代价，"
         "最小一树代价减去 2Σπᵢ 得到下界 L。α(e) 等于强制纳入边 e 后的最小一树代价增量。",
         ("强制与未强制的一树共享根、代价和节点势。",),
         ("high_dual_gap",),
         "给定可行上界 U，用 α(e) > U − L 排除最优巡回包含 e 的可能，并保留未被证书排除的候选。",
         "低 α 只是候选信号。下界越松，可证排除的边通常越少。"),
    Card("math", "tsp", "gls-features", "引导局部搜索的无量纲边长、对偶间隙与秩",
         "取正长度尺度 σ，将边长、强制边增量及可行上界与一树下界之差除以 σ。"
         "alpha_rank_u 与 alpha_rank_v 分别表示 α 在两个端点处归一化后的排序位置。",
         ("采用相同 σ 才能比较 α 和对偶间隙。几何候选的零增量、零间隙与秩 1.0 均为中性哨兵。",),
         ("high_dual_gap", "stagnation"),
         "分别处理边长、累积惩罚和对偶证据，避免将端点排序位置解释为绝对代价。",
         "秩取决于候选集合及同分规则，且两端点的秩可能不同。"),
    Card("math", "obp", "prefix-dyadic-invariance", "严格在线前缀不变性与精确二进尺度不变性",
         "对共享长度 t 前缀的两个输入流，在相同初始状态与随机来源下，前 t 个动作一致。"
         "将二进有理数容量 C、物品和余量放在共同二进分母上用整数作可行性判断，"
         "再从精确比值生成归一化特征。",
         ("正比例缩放后的输入须精确表示，比较与破同分规则也须保持比例等价。",),
         ("scale_invariance_violation",),
         "分别检查替换未观察后缀以及精确缩放时，前缀动作序列是否一致。",
         "先舍入再缩放可能改变紧配合资格，读取流总量或未来统计也会破坏因果条件。"),
    Card("math", "obp", "complementary-potential", "互补匹配潜势、生存单调性与前缀统计矩",
         "以已观察的无量纲尺寸 X 定义生存比例 S(r)=P(X>r) 和近匹配比例 "
         "M(r;ε)=P(r−ε≤X≤r)。S 随 r 增大而不增。可用 "
         "Φ(r)=rS(r)−ηM(r;ε) 比较放入前后的潜势差，并以均值、标准差与大件比例描述前缀。",
         ("两个候选余量上的 S、M 与统计矩使用同一个因果前缀，匹配窗宽度按容量归一化。",),
         ("distribution_shift_regression", "below_best_fit"),
         "同时关注余量大小与可被近似填满的频率，分别分析分布漂移和小样本波动。",
         "S 的单调性不能推出 rS(r) 或 Φ(r) 单调，历史频率也不构成未来到达的保证。"),
    Card("bound", "cvrp", "heavy-demand-domain", "重需求组合在对数和平方根处的定义域陷阱",
         "两个客户各自满足容量约束时，其合并需求仍可能超过容量，使归一化组合余量变负。"
         "对负余量取平方根，或对非正余量取对数，可得到非有限评分或执行错误。",
         ("先判断可行性与函数定义域。若允许暂态超载，使用在有符号余量上保持有限的变换。",),
         ("nonfinite_score", "compile_or_runtime_error"),
         "检查负、零、正余量的边界，分别观察评分函数编译和批量执行是否有效。",
         "向量化的选择表达式可能同时求值两个分支，掩码前的非法输入仍需处理。"),
    Card("bound", "cvrp", "tight-capacity-lockin", "紧容量下的可行性锁定",
         "车辆余量很小时，一次移位或交换可能都超载，即使多步重分配存在更短的可行终点。"
         "允许受限的暂态超载或增加保可行的复合邻域，可改变状态可达性。",
         ("暂态超载与最终输出分开校验，并为超载或搜索步数设置退出条件。",),
         ("stagnation", "tight_capacity_lockin"),
         "用容量拒绝率和跨路线动作的成功率识别锁定，再比较复合动作或有界越界路径。",
         "可达性取决于车数约束和邻域定义，允许超载也不能保证在预算内恢复。"),
    Card("bound", "tsp", "neighborhood-cycle", "弱邻域与无扰动引导搜索的循环停滞",
         "在候选边覆盖有限且重连动作很少时，惩罚变化可能把搜索带回相同巡回或局部极小。",
         ("检测环时将同一对称巡回的循环平移和反向归为同一状态，并记录惩罚状态。",),
         ("stagnation", "cycle_trap"),
         "结合重复巡回和连续无改进长度判断是否需要补充邻域或独立扰动。",
         "重复巡回时惩罚表可能仍在变化，因此重复巡回只提示停滞风险。"),
    Card("bound", "tsp", "low-alpha-overpenalty", "过度惩罚低 α 边与最优片段破坏",
         "强制纳入某条边只需很小的一树增量时，它可能是高质量巡回片段的组成部分。"
         "若对这样的边施加过强的惩罚，增广搜索可能反复拆掉有用片段。",
         ("检查 α 与上界间隙是否来自可比的一树证据，且仍以原始代价保留最佳巡回。",),
         ("stagnation", "high_dual_gap"),
         "记录被反复惩罚的低 α 边及其相邻片段，并用实际巡回质量衡量惩罚影响。",
         "低 α 不能单独证明边属于最优巡回，较大的对偶间隙会弱化排除证书。"),
    Card("bound", "obp", "exact-fit", "零余量精确匹配的评分边界",
         "精确匹配填满现有箱，余量代价为零。正尺寸前缀在零余量处有 `surv_after == 1.0`。"
         "若把该生存比例作为独立负分项，恰好填满的动作可能反而被降级。",
         ("用精确容量算术识别零余量，使精确匹配优先于其他可行动作的软评分。",),
         ("stagnation", "below_best_fit", "exact_fit_missed"),
         "检查潜势惩罚是否在零余量消失，并比较精确匹配与最小正余量的实际排序。",
         "浮点表示和容差可能把微小正余量误判成零，因而改变动作排序。"),
    Card("bound", "obp", "eager-opening-drift", "无保护主动开箱的跨分布漂移风险",
         "主动开箱用即时箱成本换取保留余量。若后续尺寸分布偏离已见前缀，预留空间可能长期无法使用。",
         ("比较候选与在线参考时沿用同一前缀，并把主动开箱和无可用箱时的开箱分开计数。",),
         ("distribution_shift_regression", "over_opening"),
         "用前缀开箱差、预留兑现率和同一已见前缀下的参考状态追踪漂移影响。",
         "已观察的匹配比例无法对突变后的到达给出保证。"),
    Card("bound", "obp", "absolute-threshold", "绝对容量阈值破坏尺度不变性",
         "当容量、物品和余量同时乘正因子时，写死的有单位余量阈值会改变分支，"
         "即使所有可行放置关系保持一致。",
         ("按容量表达余量阈值并保持相同的比较边界、精确可行性和同分规则。",),
         ("scale_invariance_violation",),
         "在精确可缩放的前缀上比较动作，并逐一检查可行性、阈值分支和同分次序。",
         "无法精确表示的缩放可能改变边界处的输入，需和规则本身的尺度缺陷区分。"),
)


def _write_card(entries_dir: Path, card: Card) -> None:
    role, entry_type, tier = ROLES[card.kind]
    family, variant, adaptation_note = FAMILIES[card.family]
    attributes = {
        "knowledge_tier": tier,
        "problem_variant": variant,
        "bilevel_meta": {
            "card_role": role,
            "problem_family": family,
            "slot": card.slot,
            "option_value": card.option_value,
            "evolvable": card.evolvable,
            "compat_rules": list(card.compat_rules),
            "failure_symptoms": list(card.failure_symptoms),
            "prompt_guidance": card.prompt_guidance,
        },
    }
    if adaptation_note:
        attributes["variant_adaptation_note"] = adaptation_note
    symptoms = "、".join(f"`{symptom}`" for symptom in card.failure_symptoms)
    controls = f"对应槽位 `{card.slot}` 与选项 `{card.option_value}`。\n\n" if card.slot else ""
    markdown = (
        f"# {card.title}\n\n"
        f"## 定义或方法步骤\n\n{controls}{card.definition}\n\n"
        f"## 适用条件、假设与限制\n\n{' '.join(card.compat_rules)}\n\n"
        f"## 来源及支持的具体结论\n\n"
        f"来源记录：`{SOURCE_ID}`。{card.prompt_guidance}\n\n"
        f"## 代码和评测关联\n\n可观察信号：{symptoms}。\n\n"
        f"## 未确认项与冲突证据\n\n{card.limitation}\n"
    )
    metadata = {
        "id": card.entry_id,
        "title": card.title,
        "type": entry_type,
        "category": entry_type,
        "problem_family": family,
        "tags": [f"bilevel_card:{role}", family],
        "summary": card.definition,
        "status": "reviewed",
        "source_refs": [SOURCE_ID],
        "evidence_refs": [],
        "code_refs": [],
        "relations": {"sources": [SOURCE_ID]},
        "attributes": attributes,
        "content_sha256": sha256_bytes(markdown.encode("utf-8")),
    }
    payloads = {
        entries_dir / f"{card.entry_id}.json": json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
        entries_dir / f"{card.entry_id}.md": markdown,
    }
    for path, content in payloads.items():
        assert_zero_leakage(path, content)
        if path.exists():
            raise FileExistsError(f"card already exists in baseline: {path.name}")
    for path, content in payloads.items():
        path.write_text(content, encoding="utf-8", newline="\n")


def _stage_workbench(baseline: Path, bundle: Path, dashboard: Path) -> None:
    index = read_json(baseline / "suites" / "index.json")
    index["suites"] = [
        row for row in index.get("suites", [])
        if row.get("split") in {"dev", "dev_train"}
        and not re.search(r"(?:^|[_\s-])(?:held[_\s-]?out|select(?:ion)?|final|blind)(?:$|[_\s-])",
                          f'{row["suite_id"]}_{row.get("suite_role", "")}', re.IGNORECASE)
    ]
    suite_ids = {row["suite_id"] for row in index["suites"]}
    allowed_suite_files = {row["path"] for row in index["suites"]}
    allowed_suite_files.update(
        f"{folder}/{suite_id}.json"
        for suite_id in suite_ids
        for folder in ("routes", "traces")
    )
    manifest = read_json(baseline / "workbench_manifest.json")
    files = []
    for item in manifest["files"]:
        relative = item["path"]
        if (relative.startswith(("suites/", "routes/", "traces/"))
                and relative != "suites/index.json" and relative not in allowed_suite_files):
            continue
        target = bundle / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if relative == "suites/index.json":
            write_json(target, index)
            item = {**item, "sha256": sha256_file(target), "size": target.stat().st_size}
        else:
            shutil.copyfile(baseline / relative, target)
        files.append(item)
    manifest["files"] = files
    manifest["suite_count"] = len(index["suites"])
    write_json(bundle / "workbench_manifest.json", manifest)

    assets = dashboard / "workbench_data"
    assets.mkdir(parents=True)
    shutil.copyfile(baseline / "dashboard.html", dashboard / "dashboard.html")
    allowed_suite_scripts = {f"suite_{suite_id}.js" for suite_id in suite_ids}
    for source in (baseline / "workbench_data").iterdir():
        if source.name.startswith("suite_") and source.name not in allowed_suite_scripts:
            continue
        target = assets / source.name
        if source.name == "core.js":
            prefix = "window.__WB_CORE__="
            script = source.read_text(encoding="utf-8").strip()
            if not script.startswith(prefix) or not script.endswith(";"):
                raise ValueError("unexpected workbench core bundle format")
            core = json.loads(script[len(prefix):-1])
            core["suites"] = index["suites"]
            core.pop("h003_preview", None)
            if "summary" in core:
                summary = core["summary"]
                summary["suites"] = {
                    suite_id: row for suite_id, row in summary["suites"].items() if suite_id in suite_ids
                }
            if "selection" in core:
                selection = core["selection"]
                selection["analyses"] = {
                    name: row for name, row in selection["analyses"].items()
                    if row["suite_id"] in suite_ids
                    and ("train_suite_id" not in row or row["train_suite_id"] in suite_ids)
                }
            if "scale_stress" in core:
                stress = core["scale_stress"]
                stress["records"] = [row for row in stress["records"] if row["suite_id"] in suite_ids]
                stress["record_count"] = len(stress["records"])
            if "published_results" in core:
                published = core["published_results"]
                records = [row for row in published["records"] if row["suite_id"] in suite_ids]
                counts = Counter(row["verification_status"] for row in records)
                published.update(
                    records=records, total_record_count=len(records),
                    verified_count=counts["verified_from_paper_table"],
                    pending_count=counts["pending_pdf_or_repo_table_extraction"],
                )
            compact = json.dumps(core, ensure_ascii=False, separators=(",", ":"))
            target.write_text(f"{prefix}{compact};\n", encoding="utf-8", newline="\n")
        else:
            shutil.copyfile(source, target)


def _release_directory(store_dir: Path, release_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", release_id):
        raise ValueError("release_id must contain only letters, digits, '.', '_' or '-'")
    releases_dir = store_dir / "releases"
    if releases_dir.resolve() != releases_dir:
        raise ValueError("store releases directory must not redirect through a link")
    release_dir = releases_dir / release_id
    if release_dir.resolve() != release_dir:
        raise ValueError("release directory must not redirect through a link")
    return release_dir


def build_bilevel_kb_release(
    *,
    baseline_release: Path = BASELINE_RELEASE,
    store_dir: Path = STORE_DIR,
    release_id: str = RELEASE_ID,
    activate: bool = False,
) -> dict[str, Any]:
    baseline_release = baseline_release.resolve(strict=True)
    store_dir = store_dir.resolve()
    repo_store = STORE_DIR.resolve()
    if store_dir in {(repo_store / name).resolve() for name in ("current", "current.path")}:
        raise ValueError("store directory cannot be a repository pointer")
    releases_dir = _release_directory(store_dir, release_id).parent
    if releases_dir.is_relative_to(baseline_release) or (
        store_dir != repo_store and releases_dir.is_relative_to(repo_store / "releases")
    ):
        raise ValueError("store directory must be outside immutable releases")
    baseline_validation = validate_release(baseline_release)
    if not baseline_validation["ok"]:
        raise ValueError(f"baseline release validation failed: {baseline_validation['errors']}")
    with TemporaryDirectory(prefix="bilevel-kb-") as temp_dir:
        scratch = Path(temp_dir)
        workspace = shutil.copytree(
            baseline_release, scratch / "workspace",
            ignore=shutil.ignore_patterns(
                "suites", "routes", "traces", "results", "published_results",
                "dashboard.html", "workbench_data", "workbench_manifest.json",
            ),
        )
        workbench_stage = scratch / "workbench"
        dashboard_stage = scratch / "dashboard"
        _stage_workbench(baseline_release, workbench_stage, dashboard_stage)

        source_path = workspace / "sources.json"
        sources = read_json(source_path)
        if any(source["id"] == SOURCE_ID for source in sources["sources"]):
            raise ValueError(f"source already exists in baseline: {SOURCE_ID}")
        sources["sources"].append(SOURCE)
        write_json(source_path, sources)
        for card in (*OPERATORS, *STRUCTURAL_PRIORS):
            _write_card(workspace / "entries", card)

        # The canonical builder validates the staged workspace before publishing.
        result = build_release(
            workspace, store_dir, release_id=release_id, workbench_bundle=workbench_stage,
            dashboard_dir=dashboard_stage, activate=False,
        )
        release_dir = Path(result["release"])
        digest = result["manifest_sha256"]
        validation = validate_release(release_dir)
        if not validation["ok"]:
            raise ValueError(f"release validation failed: {validation['errors']}")
        verify_pinned_release(release_dir, release_id=release_id, manifest_sha256=digest)
        kb = KnowledgeBaseTool(
            scratch / "kb-check", kb_store_path=release_dir,
            pinned_release_id=release_id, pinned_manifest_sha256=digest,
        )
        check_card = STRUCTURAL_PRIORS[-1]
        family, _, _ = FAMILIES[check_card.family]
        role, _, _ = ROLES[check_card.kind]
        query = f"{role} {check_card.failure_symptoms[0]}"
        search = kb.search(query=query, problem_family=family, limit=10)
        if check_card.entry_id not in {hit["id"] for hit in search["results"]}:
            raise ValueError(f"pinned KB failed to retrieve {check_card.entry_id}")
        if activate:
            result["pointer"] = activate_verified_release(store_dir, release_dir)["pointer"]
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-release", type=Path, default=BASELINE_RELEASE)
    parser.add_argument("--store-dir", type=Path, default=STORE_DIR)
    parser.add_argument("--release-id", default=RELEASE_ID)
    activation = parser.add_mutually_exclusive_group()
    activation.add_argument("--activate", action="store_true", help="Update current after building and verifying.")
    activation.add_argument("--activate-only", action="store_true", help="Verify and activate an existing release.")
    parser.add_argument("--expected-manifest-sha256", help="Required manifest digest for --activate-only.")
    parser.add_argument("--output-json", type=Path, help="Write the build result to a new JSON file.")
    args = parser.parse_args(argv)
    if args.activate_only != (args.expected_manifest_sha256 is not None):
        parser.error("--activate-only and --expected-manifest-sha256 must be used together")
    if args.expected_manifest_sha256 and not re.fullmatch(r"[a-f0-9]{64}", args.expected_manifest_sha256):
        parser.error("--expected-manifest-sha256 must be a lowercase SHA256 digest")
    if args.output_json is not None:
        output = args.output_json.resolve()
        stores = (STORE_DIR.resolve(), args.store_dir.resolve())
        release_roots = (*(store / "releases" for store in stores),
                         args.baseline_release.resolve())
        if any(output.is_relative_to(root.resolve()) for root in release_roots):
            parser.error("--output-json must be outside immutable releases")
        if output in {(store / name).resolve() for store in stores for name in ("current", "current.path")}:
            parser.error("--output-json cannot be a store pointer")
        if args.output_json.exists() or args.output_json.is_symlink():
            parser.error("--output-json must name a new file")
    if args.activate_only:
        store_dir = args.store_dir.resolve()
        release_dir = _release_directory(store_dir, args.release_id)
        verify_pinned_release(
            release_dir, release_id=args.release_id, manifest_sha256=args.expected_manifest_sha256,
        )
        result = activate_verified_release(store_dir, release_dir)
    else:
        result = build_bilevel_kb_release(
            baseline_release=args.baseline_release, store_dir=args.store_dir,
            release_id=args.release_id, activate=args.activate,
        )
    payload = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output_json is not None:
        with args.output_json.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
    print(payload, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
