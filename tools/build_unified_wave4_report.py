"""Build the local academic report and freeze its inputs and deliverables."""

from __future__ import annotations

import argparse
import hashlib
import math
from html import escape
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_skill_loop.path_guards import validate_output_path
from tools.run_unified_sample_efficiency import _plot_font

SOURCE = ROOT / "experiments/unified_i1_i2"
DESTINATION = SOURCE / "wave4"
THESIS = ROOT.parent / "fudan-master-thesis"
REPORT = "unified_i1_i2_academic_report.html"
INDEX = "thesis_ch2_to_ch5_material_index.md"
MANIFEST = "WAVE4_FREEZE_MANIFEST.json"
INPUTS = {
    "audit": "wave1/originality_audit_and_tiering.md", "protocol": "wave1/preregistration_protocol.json",
    "freeze": "wave1/FREEZE_MANIFEST.json", "theory": "wave2/two_layer_separability_theory.md",
    "witness": "wave2/theory_verification.json", "efficiency": "wave3a/sample_efficiency_summary.json",
    "interaction": "wave3a/two_by_two_summary.json", "initial": "wave3b/stage1_gate_decision.json",
    "design": "wave3c/stage2_design.json", "ablation": "wave3c/stage2_summary.json",
}
FIGURES = ("sample_efficiency", "sample_efficiency_cvrp", "sample_efficiency_tsp", "sample_efficiency_obp")
ABLATION = "obp_dedup_ablation"
INTERACTION = "interaction_effects"
INTERACTION_SUBTITLE = "正向原生交互优势 I = 原生收益 − 迁移收益 = −Γ（均值与 95% 置信区间；I > 0 等价于 Γ < 0，表示规则在原生结构下收益更大）"
INTERACTION_CAPTION = "图注：横轴绘出正向原生交互优势 I = 原生收益 − 迁移收益 = −Γ，与正文中 Γ = 迁移收益 − 原生收益互为相反数"
CUSTODY_SCOPE = "本研究仅执行公开评估面板指纹去重核查与公开盲测承诺时间先后核对；未访问外部封存保管库，亦未查验封存实例内容或外部托管方签发的保管证明。"
TASK = {"cvrp": "容量约束车辆路径", "tsp": "旅行商", "obp": "在线装箱"}
METHOD = {"bilevel": "双层协同演化", "eoh": "启发式规则演化", "reevo": "反思式规则演化", "eohs": "组合式规则演化"}
ARM = {"all_off": "同期对照组", "skeleton_prompt": "结构摘要提示单因子", "diversity_parents": "结构多样性选父单因子",
       "adaptive_temperature": "自适应温度单因子", "dedup_all": "三机制组合方案"}
CONDITION = {"exact_k": "固定车数", "free_fleet": "自由车数", "tsp": "环路求解",
             "m0_open": "扩展动作集检验", "m0_guard": "同动作空间容量预留保护"}
FIXED = {
    "cvrp_ext_cvrplib_abp_74": "扩展车辆路径多尺度实例集", "cvrp_ext_cvrplib_x_100": "扩展车辆路径异质实例集",
    "cvrp_ext_eohs_256": "组合式规则车辆路径基准集", "cvrp_final_accept_120": "车辆路径固定验收集",
    "cvrp_hard_large_60": "车辆路径大规模困难实例集", "tsp_ext_tsplib_euc2d": "欧氏旅行商标准实例集",
    "tsp_ext_eohs_128": "组合式规则旅行商基准集", "tsp_quality_independent_72": "旅行商独立固定测试集",
    "obp_stream_independent_60": "独立固定流", "obp_ext_eoh_weibull": "威布尔物品流",
    "obp_ext_bpplib": "标准装箱实例流",
}
QUALITY = {"mean_dev_best": "开发集", "mean_select_bins": "独立选择集", "mean_fixed_60": FIXED["obp_stream_independent_60"],
           "mean_fixed_173": FIXED["obp_ext_eoh_weibull"], "mean_fixed_70": FIXED["obp_ext_bpplib"]}
THRESHOLDS = {"tau_primary_classical": "τᵦ 经典基线主阈值", "tau_sensitivity_median": "τₐ 回顾性中位数敏感性阈值"}
FORBIDDEN = re.compile(
    r"Wave\s*[1-4]|\bM[1-6]\b|Track\s+[AB]|B-Auto|star5|i605|island605|\bP[012]\b|"
    r"\.(?:py|json|sqlite3)\b|stage1|stage2_equal_total|m0_open|m0_guard|all_off|dedup_all|"
    r"skeleton_prompt|diversity_parents|adaptive_temperature|bilevel_v3|exact_k|free_fleet|run_\w+|SHA-256|\bWAL\b|账本|开关",
    re.IGNORECASE,
)


def fingerprint(data):
    return {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


def load_evidence():
    raw = {name: (SOURCE / path).read_bytes() for name, path in INPUTS.items()}
    evidence = {name: json.loads(raw[name]) for name, path in INPUTS.items() if path.endswith(".json")}
    source_digests = {INPUTS[key]: fingerprint(data) for key, data in raw.items()}
    frozen = evidence["freeze"]
    required = {Path(INPUTS[name]).name for name in ("audit", "protocol")} | {"preregistration_protocol.md"}
    if not required <= frozen.keys():
        raise ValueError("Freeze manifest omits a required source")
    for name, expected in frozen.items():
        if Path(name).name != name:
            raise ValueError(f"Invalid frozen source name: {name}")
        relative = f"wave1/{name}"
        actual = source_digests.get(relative)
        if actual is None:
            actual = fingerprint((SOURCE / relative).read_bytes())
        if actual != expected:
            raise ValueError(f"Frozen source changed: {relative}")
        source_digests[relative] = actual
    if not evidence["witness"]["passed"] or "五问映射表" not in raw["audit"].decode("utf-8"):
        raise ValueError("Required theoretical evidence is incomplete")
    if "四环生成条件" not in raw["theory"].decode("utf-8"):
        raise ValueError("Compatibility theory is incomplete")
    compatibility = raw["theory"].decode("utf-8").split("## 在线装箱实例中的兼容限制", 1)[-1]
    arrival = re.search(r"物品序列 \$\(([\d, ]+)\)\$", compatibility)
    allowance = re.search(r"容量 (\d+)、序列 \\\(\(([\d, ]+)\)\\\).*?\*\*(\d+) 箱对 (\d+) 箱\*\*",
                          raw["audit"].decode("utf-8"))
    if arrival is None or allowance is None:
        raise ValueError("Missing counterexample parameters in frozen theory")
    evidence["compatible_arrival"] = tuple(map(int, arrival[1].split(",")))
    evidence["allowance_example"] = allowance.groups()
    if evidence["interaction"]["preregistration_sha256"] != fingerprint(raw["protocol"])["sha256"]:
        raise ValueError("The interaction report cites a different preregistration")
    design = evidence["design"]
    arms = evidence["ablation"]["arms"]
    if set(design["arms"]) != set(arms) or design["seeds"] != evidence["ablation"]["seeds"]:
        raise ValueError("Ablation summary does not match randomized design")
    rows = [row for arm in arms.values() for row in arm["per_seed"].values()]
    if (len(rows) != design["total_runs"] or sum(r["total_charged"] for r in rows) != design["total_calls_budget"]
            or any(r["total_charged"] != design["budget"]["total_cap"] or r["unsettled"] for r in rows)):
        raise ValueError("Ablation run counts or budgets differ from the design")
    return evidence, source_digests


def number(value, precision=2):
    return "—" if value is None else f"{value:.{precision}f}"


def exact(value):
    return "—" if value is None else str(value)


def rate(value):
    return f"{100 * value:.2f}%"


def table(headers, rows, caption):
    head = "".join(f'<th scope="col">{escape(str(v))}</th>' for v in headers)
    body = []
    for row in rows:
        if len(row) != len(headers):
            raise ValueError(f"Column count mismatch: {caption}")
        body.append("<tr>" + "".join(f"<td>{escape(str(v))}</td>" for v in row) + "</tr>")
    return (f'<div class="table-wrap"><table><caption>{escape(caption)}</caption>'
            f"<thead><tr>{head}</tr></thead><tbody>{''.join(body)}</tbody></table></div>")


def section(title, body, anchor):
    return f'<section id="{anchor}"><h2>{title}</h2>{body}</section>'


def original_theory():
    tiers = (
        ("第一层　核心原创", "影子最佳适配容量预留的逐前缀安全保证", "经典最佳适配作为影子参照，通过唯一槽位映射与非减额度约束推出逐前缀箱数上界。原创主张限于该组合。"),
        ("第二层　辅助性质", "分层径向积分下界、路线绕行与壳层配置超额分解、单边强制代价与巡回间隙归因", "分别是取整容量割的径向专门化、经典合并节约的精确归因、最小一树增量与交换匹配的辅助刻画。"),
        ("第三层　算法机理", "在线因果势能与动作选择", "使用当前物品及已到达样本构造余量风险与匹配窗口。支持局部偏好分离和漂移界。"),
        ("第四层　理论拓展", "边集条件代价证书与安全剪枝", "固定势下的联合强制代价可比单边求和更紧。正式求解结果仅覆盖单边筛选，边集证书属于理论扩展。"),
    )
    questions = (
        ("逐前缀容量预留", "实箱槽位与影子参照箱数", "正尺寸、唯一槽位、不可重装、非减额度", "逐到达维护槽位与额度", "显式额度评估支持逐流检验", "保证针对箱数上界，和经典竞争比区分"),
        ("车辆路径模型与评价", "可行路线划分与相对间隙", "需求可行，参考值为正", "按车数限制构造可行路线", "固定与自由车数各有评估", "车数及参考值口径分别解释"),
        ("尺度等变", "无量纲评分下的求解轨迹", "零次齐次、精确欧氏算术及固定同分判定", "同步调整候选特征与状态", "指定变换网格的数值复核", "精确数学结论有条件，浮点证据限于已测变换"),
        ("正仿射保序", "候选评分序及其变换", "统一正斜率与平移", "保留排序、并列关系及后继状态", "保序断言", "属于经典序性质，有界扰动另需认证"),
        ("分层径向界", "按仓库距离嵌套的客户层", "可行容量与边上距离差约束", "用最短路半径识别瓶颈", "分层诊断与公开实例复算", "从经典容量割专门化，逐弧取整需修正"),
        ("最短路修正", "仓库最短路半径与边上距离差", "非负对称距离及逐边约束", "以最短路半径恢复下界适用性", "取整距离的公开实例复算", "适用域限于证明所述距离模型"),
        ("绕行与配置分解", "路线几何绕行和集体容量配置", "同一客户划分及可行载荷", "指导破坏、重建和插入评分", "几何分量与路径损失分别比较", "评分归一化和裁剪区别于恒等式"),
        ("角向与径向拆分", "角向绕行与径向折返", "角向解释要求连续欧氏直达半径", "角向分量进入路线评分", "已保存总绕行与壳层结果", "径向折返缺少独立逐项记录"),
        ("单边强制代价", "重加权最小一树与单边替换", "同一根与势向量、可行巡回", "构造候选边并估计代价归因", "下界与单边增量逐例核验", "候选图截断的实证结果不证明安全剪枝"),
        ("对偶凹性及超梯度", "仿射族的逐点下包络", "当前树为最小重加权一树", "使用节点度偏差更新势向量", "已记录预算与对偶值", "实际限幅更新区别于已知目标值的理论步长"),
        ("在线归一化与前缀界", "归一化动作、固定阈值箱数界与势增量", "在线状态归纳与大件、中件隔离", "构造动作特征和前缀比较基准", "前缀下界与尺度一致性复核", "在线阈值界属于经典思路的专门化"),
    )
    return section("原创性审计与理论分级", """
<p>启发式自动设计需要区分可证明的安全性质和由实例支持的评分机理。审计按五项标准逐项核对。先确认经典先行结果，再检查本研究的新增构造、新增性质、证明前提及实现与实证证据。创新强度据此归入四层。</p>
<p>影子参照以最佳适配处理相同的在线到达序列。每个参照箱对应唯一保留槽位，虚拟槽位在首次承接实际物品时计箱。记实际箱数、参照箱数与非减额外箱额度分别为 A<sub>t</sub>、R<sub>t</sub>、b<sub>t</sub>。通过准入检查的评分满足每个前缀的 A<sub>t</sub> ≤ R<sub>t</sub> + b<sub>t</sub>。证明按到达次序归纳，利用实际余量覆盖参照余量维持可放置动作。经典最佳适配的竞争保证为上界提供参照。</p>
""" + table(("层次", "理论对象", "先行结果与证据边界"), tiers, "四层理论分级") +
        "<p>第一层与第二层的材料按五问组织。分别追踪数学对象、证明条件、求解接入、实验证据和可主张边界。未记录实际额度的既有评估与显式额度的逐流保证分别解释。</p>" +
        table(("条目", "研究对象是什么", "何时可证明", "如何进入求解", "证据在哪里", "主张到何处"), questions,
              "核心原创与辅助性质的五问映射"), "originality")


def separability(witness, compatible_arrival):
    pack = witness["four_item_online_packing"]
    restriction = witness["compatibility_restriction"]
    cycle = witness["compatible_space"]["chordless_six_cycle"]
    small = min(pack["items"])
    bonus = pack["capacity"] + 1
    labels = ("受限动作与基准规则", "受限动作与改进规则", "扩展动作与基准规则", "扩展动作与改进规则")
    return section("结构与评分规则的两层可分性", f"""
<p>在同一固定配对面板上，以期望损失衡量结构与规则的组合，损失越小越好。若仅在一种结构上改进规则，增益可能随结构改变。交叉差分度量这种依赖性，并指导应当分开设计还是联合搜索。</p>
<h3>积空间充要定理</h3><p>当所有结构与规则都能组合时，损失可写为结构效应与规则效应之和，当且仅当所有四组合交叉差分为零。加性分解时各项逐一相消。反向固定一个基准结构与一条基准规则，利用任一目标组合与基准形成的矩形即可重建加性分解。该结论继承经典离散双因素方差分析的加性无交互刻画。本研究将其用于结构与评分接口的联合设计，并定义可由固定配对面板估计的交互量。</p>
<h3>兼容二部图环判据</h3><p>当部分组合缺少共同接口时，将每个兼容组合表示为连接结构与规则的一条边。损失在兼容边上加性可分，当且仅当所有环的交替有向权和均为零。必要性来自势差沿环的消去。充分性在各连通分量的生成树上先定义势，再以每条非树边形成的基本环核验边权。仅当四环生成整个有向环空间时，有效矩形检验才充分。无弦六环的四环秩为 {cycle['four_cycle_rank']}，环和为 {cycle['cycle_sums'][0]}，故即使没有可检验的矩形，也可能存在不可分性。</p>
<h3>可手算反例与顺序寻优</h3><p>以箱容量 {pack['capacity']} 和到达序列（{'，'.join(map(str, pack['items']))}）构造一个最小量级的确定性实例。受限结构仅在已有箱均不可行时开新箱，扩展结构始终保留可行的开箱动作。两条规则均以放置后余量的相反数为基础评分。基准规则对开新箱加 {bonus} 分，改进规则只在当前物品尺寸恰为 {small} 时才对开新箱加同样的分数。同分时选择最早开启的箱。</p>
""" + table(("可行组合", "依次放入的箱", "总箱数"),
             ((label, "、".join(map(str, row["placements"])), row["loss"]) for label, row in zip(labels, pack["cells"].values(), strict=True)),
             "共享评分接口的在线装箱反例") + f"""
<p>原生增益为 {pack['G_nat']}，迁移增益为 {pack['G_tr']}，交叉差分为 {pack['Gamma']}。先固定基准规则选结构，再在所选结构内优化规则，得到 {pack['sequential_loss']} 箱。联合最优为 {pack['joint_loss']} 箱，达到由总尺寸与容量给出的下界。这证明顺序寻优可能严格次优。</p>
<h3>受限兼容矩形</h3><p>保持箱容量 {pack['capacity']} 及前两条规则，将到达序列改为 {compatible_arrival}。第三条规则以显式开箱动作的放置后余量为参照。开新箱得半分，放入已有箱在其放置后余量的两倍不超过该参照余量时得一分，否则得零分。同分时选择最早开启的箱。第二件物品到达时，已有箱的放置后余量为 {pack['capacity'] - sum(compatible_arrival[:2])}，开新箱后的余量为 {pack['capacity'] - compatible_arrival[1]}，因此该规则选择开箱，随后两件物品分别填满两个箱。</p>
<p>受限动作在该步有可用的旧箱，因而不提供显式开箱候选，第三条规则于该结构下未定义。前两条规则在两种结构上形成有效矩形。差分 Γ = {str(restriction['graph']['rectangle_differences'][0]).replace('-', '−')}。缺失组合不参与跨结构差分。</p>
""" + table(("结构", "基准规则", "改进规则", "依赖开箱参照的规则"),
            ((name, *(exact(v) for v in row)) for name, row in zip(("受限动作", "扩展动作"), restriction["losses"], strict=True)),
            "受限兼容矩形的用箱数"), "separability")


def namespaced_svg(markup, anchor):
    markup = markup[markup.index("<svg "):]
    # ReportLab uses the same clip identifier in every standalone figure.
    markup = re.sub(r'id="([^"]+)"', rf'id="{anchor}-\1"', markup)
    return re.sub(r'url\(#([^)]*)\)', rf'url(#{anchor}-\1)', markup)


def inline_figure(svg, anchor, caption, *, prepared=False):
    markup = svg.decode("utf-8")
    if not prepared:
        markup = namespaced_svg(markup, anchor)
    return f'<figure id="{anchor}">{markup}<figcaption>{escape(caption)}</figcaption></figure>'


def interaction_report(data, protocol, svg):
    new, fixed = [], []
    ordinals = "一二三四五六七八九"
    primary = [p for p in data["panels"] if p["panel_role"] == "new"]
    if not all(p["disjointness"]["disjoint"] and p["disjointness"]["public_commitments_predate_new_panel_seeds"]
               and not p["disjointness"]["sealed_custody_checked"] for p in primary):
        raise ValueError("The report requires the public-only disjointness and timing evidence")
    roster = {p["task"]: sorted({c["frozen_rule_seed"] for c in p["contrasts"] if c["rule_group"] == "B"})
              for p in primary}
    analytical = {c["condition"]: c["subsets"]["overall"] for p in primary for c in p["contrasts"]
                  if c["rule_group"] == "A" and c["solver_seed_aggregation"] != "single"}
    for panel in data["panels"]:
        task = panel["task"]
        is_new = panel["panel_role"] == "new"
        title = "新评估面板" if is_new else FIXED[panel["panel"]]
        for group in ("A", "B"):
            rows = []
            for contrast in panel["contrasts"]:
                if contrast["rule_group"] != group:
                    continue
                rule = ("解析规则" if group == "A" else
                        "演化规则" + ordinals[roster[task].index(contrast["frozen_rule_seed"])])
                aggregation = contrast["solver_seed_aggregation"]
                solve = {"instance_average": "逐算例跨次平均", "deterministic": "确定性"}.get(aggregation)
                if aggregation == "single":
                    order = protocol["tasks"][task]["solver_seeds"].index(contrast["solver_seed"])
                    solve = "求解重复" + ordinals[order]
                for key in ("overall", "common_completed"):
                    subset = contrast["subsets"][key]
                    def estimate(name):
                        value = subset.get(name) or {}
                        interval = value.get("bootstrap_ci_95")
                        center = number(value.get("mean"), 5)
                        return center if interval is None else f"{center}［{'，'.join(number(x, 5) for x in interval)}］"

                    p = subset.get("wilcoxon_p_holm")
                    rows.append((CONDITION[contrast["condition"]], rule, solve,
                                 "全部" if key == "overall" else "共同完成", subset["n"],
                                 *(estimate(v) for v in ("G_nat", "G_tr", "Gamma")), "—" if p is None else f"{p:.6g}"))
            caption = f"{TASK[task]} · {title}（{panel['instance_count']}例） · {'甲组' if group == 'A' else '乙组'}"
            (new if is_new else fixed).append(table(("约束或检验", "规则", "求解口径", "样本", "例数",
                                                       "原生增益", "迁移增益", "差分 Γ", "校正后 p"), rows, caption))
    return section("结构与规则交互的三任务配对检验", f"""
<p>每个对照在相同算例与求解随机性下比较基准规则和候选规则。原生增益是候选规则在升级结构上的损失降幅，迁移增益是在对照结构上的降幅。Γ 等于迁移增益减去原生增益，负值表示原生结构上的改进较大。表中同时列出正值、负值及接近零的估计。车辆路径与旅行商以各自的距离单位计量，在线装箱以箱数计量，各任务的差分分别解释。</p>
<p>甲组检验解析规则与结构的交互。乙组包含每项任务按独立随机种子获得的演化规则，共 {sum(map(len, roster.values()))} 条，全部原生于升级结构。该非对称原生–迁移设计评估向对照结构迁移的表现，无法推断反向迁移。固定车数与自由车数分开，且车辆路径结构对照包含重建失败后的处理差异。在线装箱分别保留扩展动作集检验和同动作空间容量预留保护。</p>
<p>解析规则在在线装箱扩展动作集检验中的差分为 {number(analytical['m0_open']['Gamma']['mean'], 3)} 箱，在同动作空间容量预留保护中为 {number(analytical['m0_guard']['Gamma']['mean'], 3)} 箱。两个条件的方向不同。旅行商解析规则的差分为 {number(analytical['tsp']['Gamma']['mean'], 3)}，应结合本任务距离尺度和区间解读。演化规则的增益随结构与重复而变化，幅度及方向均保留于表中。</p>
<p>共同完成子集仅包含同一对照下四个组合都完成的算例，全部算例口径保留预定失败损失。估计值后的方括号表示基于 {data['bootstrap_resamples']} 次重抽样的百分之九十五区间。配对符号秩检验在每项任务与面板内，跨规则、条件、求解重复及子集统一校正。未定义量以横线表示。既有固定测试集用于复评。所有公开盲测承诺均早于新面板生成种子。</p>
<p>{CUSTODY_SCOPE}</p>
""" + inline_figure(svg, "interaction", INTERACTION_CAPTION, prepared=True) +
        "<h3>新评估面板主表</h3>" + "".join(new) + "<h3>既有固定测试集复评副表</h3>" + "".join(fixed), "evaluation")


def efficiency_report(data, assets):
    checkpoints, thresholds = [], []
    endpoints = []
    for task, summary in data["tasks"].items():
        budget = summary["budget"]
        endpoint = summary["methods"]["bilevel"]["checkpoints"][str(budget)]
        endpoints.append(f"{TASK[task]}为 {number(endpoint['mean'])}")
        for method, values in summary["methods"].items():
            means = []
            for slot in summary["checkpoints"]:
                point = values["checkpoints"][str(slot)]
                means.append("—" if point is None else f"{number(point['mean'])}［{number(point['min'])}，{number(point['max'])}］")
            checkpoints.append((TASK[task], summary["dev_instance_count"], budget, METHOD[method], *means))
            for key, label in THRESHOLDS.items():
                stat = values["thresholds"][key]
                times = []
                for run in stat["per_seed"]:
                    if run["right_censored"]:
                        times.append(f"＞{run['time_at_cap']}")
                    elif run["earlier_hit_unobserved"]:
                        times.append(f"≤{run['time_at_cap']}（仅终点观测）")
                    else:
                        times.append(exact(run["b_tau"]))
                thresholds.append((TASK[task], METHOD[method], label, exact(stat["tau"]), "、".join(times),
                                   f"{stat['reached_count']}/{stat['seed_count']}（{rate(stat['reach_rate'])}）",
                                   number(stat["censored_mean"]), number(stat["censored_median"])))
    return section("端到端样本效率比较", f"""
<p>各方法在同一任务内共享开发面板、目标单位及累计调用预算。求解引擎、评分接口和求解器内部计算可能不同。横轴包含外层调用、失败请求及重复生成，故此处比较端到端样本效率。纵轴为截至该预算点的最优损失。</p>
<p>双层协同演化的预算终点平均损失在{'、'.join(endpoints)}。各表同时列出重复间范围及达标频率，以检查收益是否依赖个别重复。</p>
<p>经典基线为预注册主阈值，方法中位数为回顾性敏感性阈值。首次达到阈值所需的调用数记为 B<sub>τ</sub>。大于预算的条目表示右删失。汇总采用截到预算上限的均值和中位数。组合式规则演化仅报告预算终点的组合结果，中间曲线留空。终点达到阈值只给出首次达标的上界。在线装箱缺少该方法的现场调用基线。</p>
""" + inline_figure(assets["sample_efficiency"], "efficiency-chart", "三个任务的预算轨迹与阈值。阴影表示各次重复间的范围。") +
        table(("任务", "开发例数", "调用预算 B", "方法", "B/4", "B/2", "3B/4", "B"), checkpoints,
              "预算检查点损失均值及重复间范围") +
        table(("任务", "方法", "阈值口径", "阈值", "各次重复的首次达标调用数", "达标率", "截断均值", "截断中位数"),
              thresholds, "首次达标、右删失与端点观测"), "efficiency")


def obp_metrics(evidence):
    initial, design = evidence["initial"], evidence["design"]
    hist = evidence["protocol"]["obp_dedup"]["historical_control_metrics"]
    # The frozen historical requests comprised novel executable rules and source duplicates.
    historical_novel = hist["pooled_inner_calls"] - hist["pooled_duplicate_source"]
    first = [("历史配对基准", hist["pooled_duplicate_rate"], historical_novel),
             ("历史配对组合", initial["pooled"]["duplicate_rate"], initial["pooled"]["ok_novel_evals"])]
    arms = {key: evidence["ablation"]["arms"][key]["pooled"] for key in design["arms"]}
    return first, arms


def obp_report(evidence, first, arms, svg):
    initial, design = evidence["initial"], evidence["design"]
    pool = initial["pooled"]
    gate = evidence["protocol"]["obp_dedup"]["stage2_trigger_gate"]
    initial_rows = []
    for index, row in enumerate(initial["per_seed"].values(), 1):
        initial_rows.append((index, rate(row["hist_duplicate_rate"]), rate(row["duplicate_rate"]),
                             row["ok_novel_evals"], f"{row['hist_distinct_inner_skeletons']} → {row['distinct_inner_skeletons']}",
                             f"{row['hist_dev_best']} → {row['dev_best']}", f"{row['hist_select_bins']} → {row['select_bins']}",
                             *(row["fixed_test_scores"][name] for name in FIXED if name.startswith("obp"))))
    gate_rows = [
        ("调用预算完整", f"每次 {evidence['protocol']['obp_dedup']['total_budget_per_seed']} 次，未结算为零"),
        ("重复率降低", f"合并重复率不高于 {rate(gate['c2_pooled_duplicate_rate_max'])}，至少 {gate['c2_seeds_strictly_lower_min']} 次重复严格降低"),
        ("结构多样性及规则新颖性", f"至少 {gate['c3_seeds_skeleton_gain_ge_3_min']} 次重复的结构骨架数增加至少三种，合并新规则数至少 {gate['c3_pooled_executable_novel_min']}"),
        ("解质量满足非劣门槛", f"开发集逐次退化至多 {gate['c4_dev_best_max_regression_per_seed']} 箱，至少 {gate['c4_seeds_dev_best_le_hist_min']} 次不差于历史基准，独立选择均值至多 {gate['c4_mean_select_bins_max']} 箱"),
    ]
    combined = arms["dedup_all"]
    control = arms["all_off"]
    single = "、".join(f"{ARM[key]}为 {rate(row['duplicate_rate'])}" for key, row in arms.items() if key not in ("all_off", "dedup_all"))
    better = all(combined[key] < min(row[key] for name, row in arms.items() if name != "dedup_all") for key in QUALITY)
    quality_claim = ("组合方案在开发、独立选择和三套既有固定测试集的区组均值均为五组最低。"
                     if better else "各组解质量及其独立选择与固定测试结果见表。")
    per_arm = evidence["ablation"]["arms"]
    paired = [(per_arm["all_off"]["per_seed"][str(seed)], per_arm["dedup_all"]["per_seed"][str(seed)])
              for seed in design["seeds"]]
    differences = [combined_run["select_bins"] - control_run["select_bins"] for control_run, combined_run in paired]
    stability = (f"独立选择集上，组合方案较同期对照严格减少用箱的区组为 {sum(value < 0 for value in differences)} 个。"
                 f"逐区组的有符号差值介于 {min(differences)} 与 {max(differences)} 箱之间。")
    return section("在线装箱的去重与多样性控制", f"""
<h3>历史配对整体受控检验</h3><p>按既有实验重复配对，合并源规则重复率由 {rate(first[0][1])} 降至 {rate(first[1][1])}，新颖可执行规则由 {first[0][2]} 条增至 {first[1][2]} 条。开发集最大退化为 {pool['max_dev_regression']} 箱，{pool['dev_le_hist_seeds']} 次达到历史水平或更优。独立选择集平均由 {number(pool['hist_mean_select_bins'])} 箱变为 {number(pool['mean_select_bins'])} 箱，满足预注册非劣门槛，均值较历史基准略高。既有固定测试集列出组合方案逐次复评结果。历史配对有助于检验整体机制是否值得纳入同期消融，无法单独归因各因素。</p>
""" + table(("配对次序", "历史重复率", "组合重复率", "组合新规则", "结构骨架数", "开发最优箱数", "独立选择箱数",
             *(label for key, label in FIXED.items() if key.startswith("obp"))), initial_rows, "历史配对与既有固定测试集复评") +
        table(("预注册判据", "适用标准", "核验结果"),
              ((label, description, "满足" if passed else "未满足") for (label, description), passed in
               zip(gate_rows, initial["gate_checks"].values(), strict=True)), "同期消融的触发判据") + f"""
<h3>同期五组随机区组三因子独立消融</h3><p>在 {len(design['seeds'])} 个新随机区组中改变各组启动顺序，共完成 {design['total_runs']} 次运行及 {design['total_calls_budget']} 次计入预算的调用。同期对照组的合并重复率为 {rate(control['duplicate_rate'])}。{single}。三种单因素均减少了重复。三机制组合进一步降至 {rate(combined['duplicate_rate'])}，新颖可执行规则达到 {combined['ok_novel_evals']} 条。{quality_claim}</p>
<p>{stability}质量改善按本设计中的区组均值描述。该五组设计可考察各单因素与组合方案的观测收益。由于缺少两因素组合，完整的三因素交互项仍不可识别。固定测试集复评的结论限于所列实例。</p>
""" + inline_figure(svg, "ablation-chart", "左图为两个阶段各组的搜索产出。右图为同期独立选择与既有固定测试集的装箱损失，圆点在零线左侧表示相对同期对照少用箱。") +
        table(("同期试验组", "合并重复率", "新颖可执行规则", "平均不同结构骨架数", *QUALITY.values()),
              ((ARM[key], rate(row["duplicate_rate"]), row["ok_novel_evals"], number(row["mean_distinct_inner_skeletons"]),
                *(number(row[metric], 2 if i < 2 else 1) for i, metric in enumerate(QUALITY))) for key, row in arms.items()),
              "同期各组的搜索产出与区组平均箱数"), "packing")


def vector_bytes(drawing, font, family, title, *, namespace=None):
    from io import BytesIO

    from reportlab.graphics import renderPDF, renderSVG
    from reportlab.pdfgen.canvas import Canvas

    target = BytesIO()
    canvas = Canvas(target, pagesize=(drawing.width, drawing.height), invariant=1)
    canvas.setTitle(title)
    renderPDF.draw(drawing, canvas, 0, 0)
    canvas.save()
    svg = renderSVG.drawToString(drawing).replace(font, f"'{family}', 'Noto Sans CJK SC', sans-serif")
    if namespace is not None:
        svg = namespaced_svg(svg, namespace)
    return {"svg": svg.encode("utf-8"), "pdf": target.getvalue()}


def figure_font(name):
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    face = TTFont(name, str(_plot_font(None)))
    pdfmetrics.registerFont(face)
    return face.face.familyName.decode("utf-8")


def interaction_figure(data):
    from reportlab.graphics.shapes import Circle, Drawing, Line, String
    from reportlab.lib.colors import HexColor, white

    font = "UnifiedInteractionCJK"
    family = figure_font(font)
    ink, muted, grid, teal = map(HexColor, ("#202F39", "#566875", "#DFE5E7", "#117A73"))
    panels = [panel for panel in data["panels"] if panel["panel_role"] == "new"]
    drawing = Drawing(326 * len(panels) + 24, 395)

    def label(x, y, value, size=9, color=ink, anchor="start"):
        drawing.add(String(x, y, value, fontName=font, fontSize=size, fillColor=color, textAnchor=anchor))

    def line(x0, y0, x1, y1, color=grid):
        drawing.add(Line(x0, y0, x1, y1, strokeColor=color, strokeWidth=0.85))

    label(23, 367, "新评估面板的结构与规则交互效应", 15)
    label(23, 348, INTERACTION_SUBTITLE, 10, muted)
    subsets = (("overall", 3, ink, ink), ("common_completed", -5, teal, white))
    for index, panel in enumerate(panels):
        task = panel["task"]
        left = 23 + index * 326
        start, end = left + 113, left + 301
        center = (start + end) / 2
        label(left, 321, TASK[task], 12)
        rows = [row for row in panel["contrasts"] if row["solver_seed_aggregation"] in {"instance_average", "deterministic"}]
        intervals = [row["subsets"][key]["I"]["bootstrap_ci_95"] for row in rows for key, *_ in subsets]
        bound = max((abs(value) for interval in intervals if interval is not None for value in interval), default=0) or 1
        magnitude = 10 ** math.floor(math.log10(bound))
        extent = next(tick for tick in (1, 2, 2.5, 5, 10, 20) if tick >= bound / magnitude * 1.04) * magnitude

        def x(value):
            return center + (end - start) * value / (2 * extent)

        for tick in (-extent, -extent / 2, 0, extent / 2, extent):
            line(x(tick), 65, x(tick), 299, muted if tick == 0 else grid)
            label(x(tick), 51, f"{tick:.3g}".replace("-", "−"), 8, muted, "middle")
        unit = "用箱数" if task == "obp" else "距离单位"
        label(center, 34, f"正向原生交互优势 I = −Γ（{unit}）", 9, muted, "middle")
        seeds = sorted({row["frozen_rule_seed"] for row in rows if row["frozen_rule_seed"] is not None})
        y, prior = 298, None
        for row in rows:
            condition = row["condition"]
            if prior != condition and task != "tsp":
                label(left, y, CONDITION[condition], 9, muted)
                y -= 17
            prior = condition
            seed = row["frozen_rule_seed"]
            label(left, y - 4, "解析规则" if seed is None else "演化规则" + "一二三"[seeds.index(seed)])
            for key, dy, color, fill in subsets:
                result = row["subsets"][key]["I"]
                interval = result["bootstrap_ci_95"]
                if interval is None:
                    continue
                lo, hi = map(x, interval)
                yy = y + dy
                line(lo, yy, hi, yy, color)
                line(lo, yy - 2, lo, yy + 2, color)
                line(hi, yy - 2, hi, yy + 2, color)
                drawing.add(Circle(x(result["mean"]), yy, 2.6, strokeColor=color, fillColor=fill))
            y -= 24
    for x0, (_, _, color, fill), name in zip((26, 102), subsets, ("全部实例", "共同完成实例"), strict=True):
        drawing.add(Circle(x0, 17, 2.8, strokeColor=color, fillColor=fill))
        label(x0 + 7, 14, name, 8, muted)
    return vector_bytes(drawing, font, family, "新评估面板的结构与规则交互效应", namespace="interaction-chart")


def ablation_figure(first, arms):
    from reportlab.graphics.shapes import Circle, Drawing, Line, Rect, String
    from reportlab.lib.colors import HexColor

    font = "UnifiedPackingCJK"
    family = figure_font(font)
    ink, muted, grid, teal = map(HexColor, ("#202F39", "#566875", "#DFE5E7", "#117A73"))
    pale = HexColor("#B7D5D1")
    drawing = Drawing(1002, 352)

    def label(x, y, content, size=9, color=ink, anchor="start"):
        drawing.add(String(x, y, str(content), fontName=font, fontSize=size, fillColor=color, textAnchor=anchor))

    def line(x0, y0, x1, y1, color=grid):
        drawing.add(Line(x0, y0, x1, y1, strokeColor=color, strokeWidth=0.75))

    label(12, 325, "甲　搜索重复率与新颖可执行规则", 15)
    label(526, 325, "乙　独立选择与既有固定测试集", 15)
    line(510, 45, 510, 325)
    label(152, 293, "源规则重复率", 10, muted)
    label(322, 293, "新颖可执行规则数", 10, muted)
    names = [*first, *((ARM[key], row["duplicate_rate"], row["ok_novel_evals"]) for key, row in arms.items())]
    ys = [259, 232, 186, 159, 132, 105, 78]
    max_rate = max(value for _, value, _ in names)
    max_rules = max(count for _, _, count in names)
    for (name, duplicate, count), y in zip(names, ys, strict=True):
        label(12, y, name)
        color = teal if name == ARM["dedup_all"] else pale
        for x, width, value in ((152, 104 * duplicate / max_rate, rate(duplicate)),
                                (322, 114 * count / max_rules, count)):
            drawing.add(Rect(x, y - 1, width, 10, strokeColor=None, fillColor=color))
            label(x + width + 5, y, value, 8)
    line(12, 210, 485, 210)
    label(12, 52, "各组分别合并内层尝试　条形自零起算", 8, muted)

    label(526, 293, "圆点位置为相对对照的用箱差　数字为区组平均总箱数", 9, muted)
    metrics = tuple(QUALITY)[1:]
    centers = (677, 767, 857, 947)
    control = arms["all_off"]
    for index, (center, key) in enumerate(zip(centers, metrics, strict=True)):
        label(center, 267, QUALITY[key], 9, ink, "middle")
        limit = max(abs(row[key] - control[key]) for row in arms.values()) or 1
        line(center, 78, center, 248)
        for y, (arm, row) in zip((233, 201, 169, 137, 105), arms.items(), strict=True):
            if index == 0:
                label(526, y, ARM[arm], 8.5)
            change = row[key] - control[key]
            color = teal if arm == "dedup_all" else muted
            drawing.add(Circle(center + 33 * change / limit, y + 4, 3, strokeColor=None, fillColor=color))
            label(center, y - 9, number(row[key], 2 if index == 0 else 1), 8, color, "middle")
    label(526, 52, "各列独立缩放　灰线为同期对照", 8, muted)
    return vector_bytes(drawing, font, family, "在线装箱的去重与多样性消融")


def thesis_material(allowance_example):
    main = THESIS / "main.tex"
    chapters = re.findall(r"^\\input\{(chapters/ch\d+[^}]+)\}", main.read_text(encoding="utf-8"), re.MULTILINE)
    targets = [(THESIS / item).with_suffix(".tex") for item in chapters[1:5]]
    titles = [re.search(r"\\chapter\{([^}]+)\}", path.read_text(encoding="utf-8"))[1] for path in targets]
    capacity, items, actual, reference = allowance_example
    sequence = tuple(map(int, items.split(",")))
    content = (
        ("第二章", "四层分级、逐前缀预留保证、积空间与兼容空间定理、顺序寻优反例",
         "理论分级表、五问映射表、兼容矩形与手算表", f"原创限于预留与前缀额度组合。正额度 b₀ + ⌊ε BFₜ⌋ 允许用箱数相对最佳适配有界增加。容量 {capacity}、到达序列 {sequence} 的反例中，实际用 {actual} 箱，最佳适配用 {reference} 箱。四环判据要求生成条件。边集安全剪枝为理论拓展。"),
        ("第三章", "预算受限的双层协同设计、共享评分接口和结构选择",
         "两层可分性判据与配对设计说明", "本研究提出固定调用预算下的结构与规则联合搜索方法。证据支持所评估预算与接口下的搜索表现，经典双层优化问题的精确求解不在主张范围内。"),
        ("第四章", "首次达标、删失、结构骨架多样性与生成控制",
         "预算轨迹图、阈值达标表及两阶段消融图", "关注调用效率与跨次稳定性。组合终点只提供达标上界，消融无法识别完整交互。"),
        ("第五章", "三任务配对经验检验与在线装箱质量复评",
         "新面板交互主表、既有固定测试集副表及各任务独立预算轨迹图",
         "固定车数与自由车数分开。同动作空间与扩展动作集并列解释。跨任务损失单位保持独立。"),
    )
    headers = ("章节", "现行章节标题", "可复用的理论与方法", "可复用的表与向量图", "主张边界")
    rows = [(chapter, title, *entries) for title, (chapter, *entries) in zip(titles, content, strict=True)]
    markdown = "# 学位论文第二至第五章材料索引\n\n" + "| " + " | ".join(headers) + " |\n"
    markdown += "| " + " | ".join("---" for _ in headers) + " |\n"
    markdown += "\n".join("| " + " | ".join(row) + " |" for row in rows) + "\n"
    return headers, rows, markdown, [main, *targets]


CSS = """
@page{size:A4 landscape;margin:13mm}*{box-sizing:border-box}
body{margin:0;background:#f7f8f7;color:#202f39;font:16px/1.72 'Noto Serif CJK SC','Source Han Serif SC','SimSun',serif}
main{max-width:1270px;margin:auto;background:#fff;padding:clamp(16px,4vw,54px)}
header{border-top:5px solid #117a73;padding-top:22px}h1{font-size:clamp(25px,4vw,42px);line-height:1.3;margin:0 0 24px}
h2{color:#0d635e;border-top:1px solid #dfe5e7;padding-top:.8em;margin-top:1.7em}h3{margin:1.4em 0 .6em}
p{max-width:92ch}nav{display:flex;gap:6px 16px;flex-wrap:wrap;margin:18px 0}a{color:#0d635e}
figure{margin:20px 0 32px}figure svg{display:block;max-width:100%;width:100%;height:auto}figcaption{color:#566875;font-size:.88em}
.table-wrap{overflow-x:auto;margin:16px 0 26px}table{width:100%;border-collapse:collapse;font-size:.82em;font-variant-numeric:tabular-nums}
caption{text-align:left;font-weight:bold;color:#0d635e;padding:.25em 0}th,td{padding:.43em .55em;text-align:left;vertical-align:top;border-bottom:1px solid #dfe5e7}
thead{background:#eaf3f1;color:#202f39}tr:nth-child(even){background:#f7f9f9}#appendix-traceability{overflow-wrap:anywhere}
@media print{body{background:#fff;font-size:11pt}main{max-width:none;padding:0}nav{display:none}h2,h3,caption{break-after:avoid}
.table-wrap{overflow:visible}thead{display:table-header-group}tr,figure{break-inside:avoid}th,td{padding:.3em .36em}a{color:inherit}}
"""


def render_report(evidence, source_digests, assets, figure, materials):
    headers, rows, _, thesis_files = materials
    first, arms = obp_metrics(evidence)
    witness = evidence["witness"]["checks"]
    body = [original_theory(), separability(witness, evidence["compatible_arrival"]),
            interaction_report(evidence["interaction"], evidence["protocol"]["two_by_two"], assets[INTERACTION]),
            efficiency_report(evidence["efficiency"], assets), obp_report(evidence, first, arms, figure),
            section("学位论文第二至第五章材料索引", table(headers, rows, "章节、证据与适用边界"), "thesis")]
    appendix = table(("来源文件", "SHA-256", "字节数"),
                     ((p, info["sha256"], info["bytes"]) for p, info in source_digests.items()), "冻结输入索引")
    appendix += "<p>生成脚本：tools/build_unified_wave4_report.py。论文结构按以下只读文件核对。</p><ul>" + \
        "".join(f"<li>{escape(str(path))}</li>" for path in thesis_files) + "</ul>"
    appendix += table(("学术名称", "原始标识"),
                      ((label, key) for key, label in (*ARM.items(), *FIXED.items())), "试验组与固定测试集标识")
    design = evidence["design"]
    appendix += f"<p>同期随机化种子：{design['randomization_seed']}。区组种子：{escape(str(design['seeds']))}。"
    appendix += f"历史配对种子：{escape(str(list(evidence['initial']['per_seed'])))}。</p>"
    appendix += "<p>历史新颖规则数由 <code>pooled_inner_calls</code> 减 <code>pooled_duplicate_source</code> 得出。"
    appendix += "同期各组使用 <code>duplicate_rate</code>、<code>ok_novel_evals</code>、<code>mean_dev_best</code> 和 <code>mean_select_bins</code>。"
    appendix += "交互表保留 <code>overall</code> 与 <code>common_completed</code> 下的 <code>G_nat</code>、<code>G_tr</code>、<code>Gamma</code> 和 <code>wilcoxon_p_holm</code>。"
    appendix += "向量图来源及阶段文件的字节数与摘要见上表。</p>"
    tasks = evidence["protocol"]["two_by_two"]["tasks"]
    appendix += table(("任务", "面板生成种子", "求解种子", "演化规则种子"),
                      ((TASK[key], val["panel_seed"], str(val["solver_seeds"]), str([r["seed"] for r in val["h1_B"]]))
                       for key, val in tasks.items()), "面板与规则溯源")
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>组合优化启发式的结构、规则与可控演化</title><style>{CSS}</style></head><body><main>
<header><h1>组合优化启发式的结构、规则与可控演化</h1><p>证据覆盖数学性质、解质量、调用效率与重复稳定性。逐前缀容量预留给出在线安全保证。结构与规则的交叉差分同时刻画理论可分性与配对评价中的增益变化。在线装箱同期消融分别报告搜索产出及独立评价的解质量。</p></header>
<nav aria-label="目录"><a href="#originality">原创性审计</a><a href="#separability">可分性理论</a><a href="#evaluation">配对检验</a><a href="#efficiency">样本效率</a><a href="#packing">装箱消融</a><a href="#thesis">论文材料</a></nav>
{''.join(body)}{section('附录：源码与原始实验文件溯源索引', appendix, 'appendix-traceability')}
</main></body></html>\n"""


def build(output):
    output = validate_output_path(output)
    immutable = [THESIS.resolve(), *((SOURCE / name).resolve() for name in ("wave1", "wave2", "wave3a", "wave3b", "wave3c"))]
    names = (REPORT, INDEX, MANIFEST, *(f"figures/{name}.{suffix}" for name in (*FIGURES, INTERACTION, ABLATION)
                                       for suffix in ("svg", "pdf")))
    for path in (output, output / "figures", *(output / name for name in names)):
        resolved = validate_output_path(path)
        if any(resolved.is_relative_to(root) for root in immutable):
            raise ValueError(f"Output cannot be written to read-only report sources: {path}")

    evidence, source_digests = load_evidence()
    deliverables = {}
    for name in FIGURES:
        for suffix in ("svg", "pdf"):
            relative = f"wave3a/{name}.{suffix}"
            data = (SOURCE / relative).read_bytes()
            deliverables[f"figures/{name}.{suffix}"] = data
            source_digests[relative] = fingerprint(data)
    assets = {name: deliverables[f"figures/{name}.svg"] for name in FIGURES}
    interaction = interaction_figure(evidence["interaction"])
    deliverables.update({f"figures/{INTERACTION}.{suffix}": value for suffix, value in interaction.items()})
    assets[INTERACTION] = interaction["svg"]
    figure = ablation_figure(*obp_metrics(evidence))
    deliverables.update({f"figures/{ABLATION}.{suffix}": value for suffix, value in figure.items()})
    materials = thesis_material(evidence["allowance_example"])
    report = render_report(evidence, source_digests, assets, figure["svg"], materials)
    main, _ = report.split('<section id="appendix-traceability">', 1)
    for content in (main, materials[2], *(svg.decode("utf-8") for svg in (*assets.values(), figure["svg"]))):
        match = FORBIDDEN.search(content)
        if match:
            raise ValueError(f"Forbidden internal term in academic material: {match.group()}")
    deliverables.update({REPORT: report.encode("utf-8"), INDEX: materials[2].encode("utf-8")})
    manifest = {"schema_version": 1, "sources": source_digests,
                "deliverables": {path: fingerprint(data) for path, data in deliverables.items()}}
    deliverables[MANIFEST] = (json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    for name, data in deliverables.items():
        path = output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, default=DESTINATION)
    args = parser.parse_args(argv)
    try:
        output = build(args.out_dir)
    except ValueError as exc:
        parser.error(str(exc))
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
