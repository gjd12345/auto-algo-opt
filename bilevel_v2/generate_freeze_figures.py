"""Generate 4 publication-grade academic figures (PDF vector + 300-DPI PNG) for the thesis freeze package.

100% data-driven from verified CSV/JSON files; zero internal engineering jargon in titles/labels.
"""
from __future__ import annotations

import csv
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from paired.protocol import ROOT, read

HANDOFF_DATA = ROOT / "docs/bilevel-v2-handoff/data"
FREEZE_DATA = ROOT / "docs/final-freeze/data"
FIG_DIR = ROOT / "docs/final-freeze/figures"

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False
plt.rcParams["pdf.fonttype"] = 42
plt.rcParams["ps.fonttype"] = 42


def _csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _find(rows: list[dict[str, str]], arm: str, ref: str) -> dict[str, str]:
    for r in rows:
        if r["arm"] == arm and r["ref"] == ref:
            return r
    raise KeyError((arm, ref))


def make_fig1_cross_problem_quality() -> None:
    """Forest plot of 3-seed equal-weight improvement & 95% CI vs strongest direct & classical across 6 panels."""
    panels = [
        ("车辆路径·新独立32例", _csv(HANDOFF_DATA / "cvrp_fresh_confirm_pairs.csv"), "bilevel_v2_s", "direct3", "classic"),
        ("车辆路径·公开12例", _csv(HANDOFF_DATA / "cvrp_3seeds_public_pairs.csv"), "bilevel_v2_s", "direct3", "classic"),
        ("旅行商·新独立24例", _csv(HANDOFF_DATA / "tsp_fresh_confirm_pairs.csv"), "bilevel_v2_s", "direct3", "classic"),
        ("旅行商·公开12例", _csv(HANDOFF_DATA / "tsplib12_public_pairs.csv"), "bilevel_v2_s", "direct3", "classic"),
        ("在线装箱·新确认32流", _csv(HANDOFF_DATA / "obp_fresh_confirm_pairs.csv"), "bilevel_v3_s", "direct2", "best_fit"),
        ("在线装箱·新大流12条", _csv(HANDOFF_DATA / "obp_fresh_large_pairs.csv"), "bilevel_v3_s", "direct2", "best_fit"),
    ]

    fig, axes = plt.subplots(1, 2, figsize=(11.5, 4.8), sharey=True)
    y_pos = np.arange(len(panels))
    colors = ["#1f5a8a", "#2b8cbe", "#74a9cf"]
    offsets = [-0.18, 0.0, 0.18]

    for ax_idx, (ref_idx, title) in enumerate(((3, "相对最强同模型直接生成成品（%）"), (4, "相对仓库经典参照基线（%）"))):
        ax = axes[ax_idx]
        ax.axvline(0.0, color="#666666", linestyle="--", linewidth=1.0, zorder=1)
        for p_idx, item in enumerate(panels):
            rows, pref, ref_name = item[1], item[2], item[ref_idx]
            for s_idx, sd in enumerate((1, 2, 3)):
                r = _find(rows, f"{pref}{sd}", ref_name)
                eq = float(r["eq_pct"])
                lo = float(r["ci_lo"])
                hi = float(r["ci_hi"])
                y = p_idx + offsets[s_idx]
                lbl = f"独立演化种子 {sd}" if (p_idx == 0 and ax_idx == 0) else None
                ax.errorbar(
                    eq, y, xerr=[[max(0.0, eq - lo)], [max(0.0, hi - eq)]],
                    fmt="o", color=colors[s_idx], capsize=3, markersize=5, linewidth=1.3, label=lbl, zorder=3
                )
        ax.set_title(title, fontsize=11, fontweight="bold")
        ax.set_xlabel("逐实例等权改善率及 95% 自助置信区间（正值表示本文更优）", fontsize=9.5)
        ax.grid(axis="x", linestyle=":", alpha=0.5)
        ax.invert_yaxis()

    axes[0].set_yticks(y_pos)
    axes[0].set_yticklabels([p[0] for p in panels], fontsize=9.5)
    axes[0].legend(loc="lower right", frameon=True, fontsize=8.5)
    fig.suptitle("三类问题六面板配对求解质量汇总（三轮独立模型演化成品）", fontsize=12.5, fontweight="bold", y=0.98)
    fig.tight_layout(rect=[0, 0, 1, 0.94])
    fig.savefig(FIG_DIR / "fig1_cross_problem_quality.pdf")
    fig.savefig(FIG_DIR / "fig1_cross_problem_quality.png", dpi=300)
    plt.close(fig)


def make_fig2_mechanism_attribution() -> None:
    """Grouped bar chart decomposing quality gains: structure/compiler vs analytical prior vs evolved rule."""
    cvrp_p = _csv(HANDOFF_DATA / "cvrp_fresh_confirm_pairs.csv")
    tsp_p = _csv(HANDOFF_DATA / "tsp_fresh_confirm_pairs.csv")
    obp_p = _csv(HANDOFF_DATA / "obp_fresh_confirm_pairs.csv")
    obp_m = read(FREEZE_DATA / "obp_mechanism_verification.json")

    def _mean3(rows, pref, ref):
        return float(np.mean([float(_find(rows, f"{pref}{i}", ref)["eq_pct"]) for i in (1, 2, 3)]))

    # Relative to classical baseline on fresh confirmation panels
    # Stage 1: Upgraded structure / compiled neutral vs classic
    s1 = [
        float(_find(cvrp_p, "cvrp_compiled_neutral", "classic")["eq_pct"]),
        float(_find(tsp_p, "tsp_same_struct_std_kick", "classic")["eq_pct"]),
        0.0,  # OBP open_aware__none neutral == Best-Fit (0.0000%)
    ]
    # Stage 2: Analytical mathematical prior on same structure vs classic
    s2 = [
        float(_find(cvrp_p, "cvrp_adaptive_fixed", "classic")["eq_pct"]),
        float(_find(tsp_p, "tsp_same_struct_b2_guided", "classic")["eq_pct"]),
        float(_find(obp_p, "obp_c3_prior", "best_fit")["eq_pct"]),
    ]
    # Stage 3: Mean of 3 evolved seeds on same structure vs classic
    s3 = [
        _mean3(cvrp_p, "bilevel_v2_s", "classic"),
        _mean3(tsp_p, "bilevel_v2_s", "classic"),
        _mean3(obp_p, "bilevel_v3_s", "best_fit"),
    ]

    labels = ["车辆路径\n（新独立 32 例）", "旅行商\n（新独立 24 例）", "在线装箱\n（新确认 32 流）"]
    x = np.arange(len(labels))
    w = 0.25

    fig, ax = plt.subplots(figsize=(8.6, 4.4))
    b1 = ax.bar(x - w, s1, width=w, label="同结构中性/编译加速核（相对经典）", color="#9ecae1", edgecolor="#2b5c8f")
    b2 = ax.bar(x, s2, width=w, label="同结构数学解析先验/定型方案（相对经典）", color="#4292c6", edgecolor="#1c4775")
    b3 = ax.bar(x + w, s3, width=w, label="三轮模型演化成品均值（相对经典）", color="#08519c", edgecolor="#042b52")

    for bars in (b1, b2, b3):
        for bar in bars:
            h = bar.get_height()
            ax.text(bar.get_x() + bar.get_width() / 2.0, h + 0.025, f"{h:+.2f}%", ha="center", va="bottom", fontsize=8.5)

    ax.axhline(0.0, color="#555555", linewidth=0.9)
    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontsize=10)
    ax.set_ylabel("相对仓库经典参照等权改善率（%）", fontsize=10)
    ax.set_title("同求解结构下的求解质量来源分解（全新未访问确认面板）", fontsize=11.5, fontweight="bold")
    ax.set_ylim(-0.08, max(s1 + s2 + s3) + 0.28)
    ax.grid(axis="y", linestyle=":", alpha=0.5)
    ax.legend(loc="upper left", frameon=True, fontsize=8.8)
    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig2_mechanism_attribution.pdf")
    fig.savefig(FIG_DIR / "fig2_mechanism_attribution.png", dpi=300)
    plt.close(fig)


def make_fig3_fixed_vs_joint() -> None:
    """Equal-budget Fixed Strong Structure vs Multi-Structure Joint Design across CVRP, TSP, OBP."""
    rows = _csv(HANDOFF_DATA / "fixed_vs_joint_comparison.csv")
    tasks = ["cvrp", "tsp", "obp"]
    tlabels = ["车辆路径\n（弱结构差异）", "旅行商\n（强范式代差）", "在线装箱\n（中等动作空间差异）"]

    vs_c, ci_c_lo, ci_c_hi = [], [], []
    vs_o, ci_o_lo, ci_o_hi = [], [], []
    for t in tasks:
        rc = [r for r in rows if r["task"] == t and r["comparison"] == "vs_fixed_classic_structure"][0]
        ro = [r for r in rows if r["task"] == t and r["comparison"] == "vs_fixed_oracle_strong_structure"][0]
        vs_c.append(float(rc["eq_pct"]))
        ci_c_lo.append(max(0.0, float(rc["eq_pct"]) - float(rc["ci_lo"])))
        ci_c_hi.append(max(0.0, float(rc["ci_hi"]) - float(rc["eq_pct"])))
        vs_o.append(float(ro["eq_pct"]))
        ci_o_lo.append(max(0.0, float(ro["eq_pct"]) - float(ro["ci_lo"])))
        ci_o_hi.append(max(0.0, float(ro["ci_hi"]) - float(ro["eq_pct"])))

    x = np.arange(len(tasks))
    w = 0.32
    fig, ax = plt.subplots(figsize=(8.6, 4.4))
    ax.axhline(0.0, color="#666666", linestyle="--", linewidth=1.0)
    ax.bar(x - w / 2, vs_c, width=w, yerr=[ci_c_lo, ci_c_hi], capsize=4, label="联合设计 vs 固定经典默认结构", color="#2b8cbe", edgecolor="#164d6b")
    ax.bar(x + w / 2, vs_o, width=w, yerr=[ci_o_lo, ci_o_hi], capsize=4, label="联合设计 vs 预设强结构固定参照（探索代价）", color="#fdae6b", edgecolor="#8c4a08")

    for i in range(len(tasks)):
        ax.text(x[i] - w / 2, vs_c[i] + (ci_c_hi[i] + 0.05 if vs_c[i] >= 0 else -ci_c_lo[i] - 0.14), f"{vs_c[i]:+.3f}%", ha="center", fontsize=8.5, fontweight="bold")
        ax.text(x[i] + w / 2, vs_o[i] + (ci_o_hi[i] + 0.05 if vs_o[i] >= 0 else -ci_o_lo[i] - 0.14), f"{vs_o[i]:+.3f}%", ha="center", fontsize=8.5)

    ax.set_xticks(x)
    ax.set_xticklabels(tlabels, fontsize=10)
    ax.set_ylabel("确认集等权改善率及 95% 置信区间（%）", fontsize=10)
    ax.set_title("严格等评价预算（24×4 开发 → 6×8 选优）固定强结构对比多结构联合设计", fontsize=11.2, fontweight="bold")
    ax.grid(axis="y", linestyle=":", alpha=0.5)
    ax.legend(loc="upper left", frameon=True, fontsize=8.8)
    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig3_fixed_vs_joint_regret.pdf")
    fig.savefig(FIG_DIR / "fig3_fixed_vs_joint_regret.png", dpi=300)
    plt.close(fig)


def make_fig4_obp_tradeoff() -> None:
    """OBP 10k/50k/100k scaling runtime and quality-compute trade-off plot."""
    trows = _csv(HANDOFF_DATA / "obp_fresh_large_timing.csv")
    lcases = _csv(HANDOFF_DATA / "obp_fresh_large_cases.csv")

    tmap = {(r["arm"], int(r["n"])): float(r["mean_s"]) for r in trows}
    # Compute mean % savings vs Best-Fit at 100k
    sav100 = {}
    for arm in ("best_fit", "direct1", "direct2", "direct3", "obp_c3_prior", "bilevel_v3_s1", "bilevel_v3_s2", "bilevel_v3_s3"):
        sub = [r for r in lcases if r["arm"] == arm and int(r["n"]) == 100000 and r["valid"] == "True"]
        sav100[arm] = float(np.mean([(1.0 - float(r["ratio_bf"])) * 100.0 for r in sub]))

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(10.5, 4.2))
    sizes = [10000, 50000, 100000]
    for arm, lbl, style, col in (
        ("best_fit", "经典最佳适应", "--o", "#666666"),
        ("direct2", "最强直接生成", "-.s", "#e6550d"),
        ("obp_c3_prior", "同结构解析先验", ":^", "#31a354"),
        ("bilevel_v3_s1", "双层演化种子 1", "-o", "#08519c"),
        ("bilevel_v3_s2", "双层演化种子 2", "-d", "#3182bd"),
        ("bilevel_v3_s3", "双层演化种子 3", "-v", "#6baed6"),
    ):
        ax1.plot([s / 1000 for s in sizes], [tmap[(arm, s)] for s in sizes], style, label=lbl, color=col, linewidth=1.6, markersize=5)
    ax1.set_xlabel("在线物品流规模（千件）", fontsize=9.5)
    ax1.set_ylabel("单流平均求解时间（秒）", fontsize=9.5)
    ax1.set_title("分规模在线计算耗时（20 秒部署时限内）", fontsize=10.5, fontweight="bold")
    ax1.grid(True, linestyle=":", alpha=0.5)
    ax1.legend(loc="upper left", fontsize=8)

    # Panel B: 100k time vs savings scatter
    for arm, lbl, col, mk in (
        ("best_fit", "最佳适应", "#666666", "o"),
        ("direct1", "直接生成 1", "#fd8d3c", "s"),
        ("direct2", "直接生成 2", "#e6550d", "s"),
        ("direct3", "直接生成 3", "#a63603", "s"),
        ("obp_c3_prior", "解析先验", "#31a354", "^"),
        ("bilevel_v3_s1", "演化种子 1", "#08519c", "D"),
        ("bilevel_v3_s2", "演化种子 2", "#3182bd", "D"),
        ("bilevel_v3_s3", "演化种子 3", "#6baed6", "D"),
    ):
        xval = tmap[(arm, 100000)]
        yval = sav100[arm]
        ax2.scatter(xval, yval, color=col, marker=mk, s=55, zorder=3)
        ax2.annotate(lbl, (xval, yval), textcoords="offset points", xytext=(5, 4), fontsize=8)
    ax2.axhline(0.0, color="#666666", linestyle="--", linewidth=0.9)
    ax2.set_xlabel("10 万件流平均耗时（秒）", fontsize=9.5)
    ax2.set_ylabel("相对经典最佳适应的箱数节省率（%）", fontsize=9.5)
    ax2.set_title("10 万件规模下的精度—计算开销权衡", fontsize=10.5, fontweight="bold")
    ax2.grid(True, linestyle=":", alpha=0.5)

    fig.tight_layout()
    fig.savefig(FIG_DIR / "fig4_obp_scaling_and_tradeoff.pdf")
    fig.savefig(FIG_DIR / "fig4_obp_scaling_and_tradeoff.png", dpi=300)
    plt.close(fig)


def main() -> None:
    FIG_DIR.mkdir(parents=True, exist_ok=True)
    make_fig1_cross_problem_quality()
    make_fig2_mechanism_attribution()
    make_fig3_fixed_vs_joint()
    make_fig4_obp_tradeoff()
    print("[FIGURES] Generated 4 PDF + 4 PNG figures in", FIG_DIR, flush=True)


if __name__ == "__main__":
    main()
