"""Check the report against the frozen records and its portable artifacts."""

from collections import Counter
import hashlib
from html.parser import HTMLParser
import json
import re
from xml.etree import ElementTree

import pytest

from tools import build_unified_wave4_report as report


class Tables(HTMLParser):
    def __init__(self, markup):
        super().__init__()
        self.section = None
        self.row = self.cell = None
        self.rows = {}
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        if tag == "section":
            self.section = dict(attrs)["id"]
        elif tag == "tr":
            self.row = []
        elif tag == "td":
            self.cell = []

    def handle_endtag(self, tag):
        if tag == "td":
            self.row.append("".join(self.cell))
            self.cell = None
        elif tag == "tr" and self.row:
            self.rows.setdefault(self.section, []).append(tuple(self.row))
            self.row = None

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)


@pytest.fixture(scope="module")
def bundle(tmp_path_factory):
    output = report.build(tmp_path_factory.mktemp("academic-report"))
    document = (output / report.REPORT).read_text(encoding="utf-8")
    main, appendix = document.split('<section id="appendix-traceability">', 1)
    return output, main, appendix


def raw(name):
    return json.loads((report.SOURCE / report.INPUTS[name]).read_bytes())


def test_report_hygiene_and_freeze(bundle, tmp_path):
    output, main, appendix = bundle
    assert "附录：源码与原始实验文件溯源索引" in appendix
    assert "stage2_summary.json" in appendix and "SHA-256" in appendix
    assert main.count("<svg ") == 3
    ids = re.findall(r'\bid="([^"]+)"', main)
    assert len(ids) == len(set(ids))
    forbidden = ("Wave 1", "Wave 2", "Wave 3", "Wave 4", ".py", ".json", "m0_open", "m0_guard", "all_off",
                 "dedup_all", "skeleton_prompt", "diversity_parents", "adaptive_temperature", "stage2_equal_total",
                 "exact_k", "free_fleet", "SHA-256", "WAL", "bilevel_v3")
    manifest = json.loads((output / report.MANIFEST).read_bytes())
    documents = [main, (output / report.INDEX).read_text(encoding="utf-8")]
    for path in (output / "figures").glob("*.svg"):
        markup = path.read_text(encoding="utf-8")
        assert ElementTree.fromstring(markup).tag.endswith("}svg")
        documents.append(markup)
    assert all(term not in document for document in documents for term in forbidden)
    assert all(report.FORBIDDEN.search(document) is None for document in documents)
    assert {p.relative_to(output).as_posix() for p in output.rglob("*") if p.is_file()} == {
        *manifest["deliverables"], report.MANIFEST,
    }
    for directory, entries in ((output, manifest["deliverables"]), (report.SOURCE, manifest["sources"])):
        for name, info in entries.items():
            payload = (directory / name).read_bytes()
            assert info == {"bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
    for figure in report.FIGURES:
        for suffix in ("svg", "pdf"):
            filename = f"{figure}.{suffix}"
            assert (output / "figures" / filename).read_bytes() == (report.SOURCE / "wave3a" / filename).read_bytes()
    assert b"/FontFile2" in (output / "figures" / (report.ABLATION + ".pdf")).read_bytes()
    rebuilt = report.build(tmp_path / "another-destination")
    assert (rebuilt / report.MANIFEST).read_bytes() == (output / report.MANIFEST).read_bytes()


def test_report_experimental_and_theory_parity(bundle):
    _, main, _ = bundle
    rows = Tables(main).rows
    witness = raw("witness")["checks"]["four_item_online_packing"]
    assert [int(row[2]) for row in rows["separability"][:len(witness["cells"])]] == [
        cell["loss"] for cell in witness["cells"].values()
    ]
    assert f"得到 {witness['sequential_loss']} 箱" in main
    assert f"联合最优为 {witness['joint_loss']} 箱" in main
    restriction = raw("witness")["checks"]["compatibility_restriction"]
    assert [row[1:] for row in rows["separability"][-2:]] == [
        tuple("—" if cell is None else str(cell) for cell in row) for row in restriction["losses"]
    ]
    theory = main.split("<h3>受限兼容矩形</h3>", 1)[1].split("</section>", 1)[0]
    assert "将到达序列改为 (3, 3, 7, 7)" in theory
    assert "箱容量 10" in theory and "开新箱得半分" in theory and "差分 Γ = −1" in theory

    def displayed(metric):
        if metric is None:
            return "—"
        low, high = metric["bootstrap_ci_95"]
        return f"{metric['mean']:.5f}［{low:.5f}，{high:.5f}］"

    expected = Counter()
    for panel in raw("interaction")["panels"]:
        for contrast in panel["contrasts"]:
            for key, label in (("overall", "全部"), ("common_completed", "共同完成")):
                group = contrast["subsets"][key]
                corrected = group["wilcoxon_p_holm"]
                expected[label, str(group["n"]), *(displayed(group[v]) for v in ("G_nat", "G_tr", "Gamma")),
                         "—" if corrected is None else f"{corrected:.6g}"] += 1
    assert Counter(row[3:] for row in rows["evaluation"]) == expected

    efficiency = raw("efficiency")["tasks"]
    for task, data in efficiency.items():
        for method, stats in data["methods"].items():
            observed = next(row for row in rows["efficiency"] if row[0] == report.TASK[task] and row[3] == report.METHOD[method])
            expected_points = [stats["checkpoints"][str(slot)] for slot in data["checkpoints"]]
            assert observed[4:] == tuple("—" if x is None else f"{x['mean']:.2f}［{x['min']:.2f}，{x['max']:.2f}］"
                                         for x in expected_points)
            for key, threshold in stats["thresholds"].items():
                matching = [row for row in rows["efficiency"] if row[:3] ==
                            (report.TASK[task], report.METHOD[method], report.THRESHOLDS[key])]
                assert len(matching) == 1 and matching[0][3] == str(threshold["tau"])
                assert matching[0][5] == f"{threshold['reached_count']}/{threshold['seed_count']}（{threshold['reach_rate']:.2%}）"

    initial = raw("initial")["pooled"]
    assert f"{initial['hist_duplicate_rate']:.2%} 降至 {initial['duplicate_rate']:.2%}" in main
    historical = raw("protocol")["obp_dedup"]["historical_control_metrics"]
    assert f"{historical['pooled_inner_calls'] - historical['pooled_duplicate_source']} 条增至 {initial['ok_novel_evals']} 条" in main
    for arm, metrics in raw("ablation")["arms"].items():
        pooled = metrics["pooled"]
        row = next(row for row in rows["packing"] if row[0] == report.ARM[arm])
        assert row[1:3] == (f"{pooled['duplicate_rate']:.2%}", str(pooled["ok_novel_evals"]))
        assert row[4:] == tuple(f"{pooled[k]:.{2 if i < 2 else 1}f}" for i, k in enumerate(report.QUALITY))


@pytest.mark.parametrize("relative", ("wave1", "wave2", "wave3a"))
def test_report_rejects_protected_output(relative):
    # Fail during preflight, before opening any writer in the frozen input tree.
    with pytest.raises(ValueError, match="Output cannot be written"):
        report.build(report.SOURCE / relative / "uncreated-output")


def test_report_rejects_thesis_output():
    with pytest.raises(ValueError, match="read-only report sources"):
        report.build(report.THESIS / "uncreated-output")


def test_interaction_figure_sign_and_inline_bytes(bundle):
    output, main, _ = bundle
    svg = (output / "figures" / "interaction_effects.svg").read_bytes()
    rendered = re.search(rb'<figure id="interaction">(.*?)<figcaption>', main.encode("utf-8"), re.DOTALL)
    assert rendered[1] == svg
    labels = [node.text for node in ElementTree.fromstring(svg).iter("{http://www.w3.org/2000/svg}text")]
    assert ("正向原生交互优势 I = 原生收益 − 迁移收益 = −Γ（均值与 95% 置信区间；"
            "I > 0 等价于 Γ < 0，表示规则在原生结构下收益更大）") in labels
    assert labels.count("正向原生交互优势 I = −Γ（距离单位）") == 2
    assert "正向原生交互优势 I = −Γ（用箱数）" in labels
    assert "图注：横轴绘出正向原生交互优势 I = 原生收益 − 迁移收益 = −Γ，与正文中 Γ = 迁移收益 − 原生收益互为相反数" in main
    assert b"/FontFile2" in (output / "figures" / "interaction_effects.pdf").read_bytes()


def test_academic_scope_disclosures(bundle):
    output, main, _ = bundle
    index = (output / report.INDEX).read_text(encoding="utf-8")
    assert ("本研究仅执行公开评估面板指纹去重核查与公开盲测承诺时间先后核对；"
            "未访问外部封存保管库，亦未查验封存实例内容或外部托管方签发的保管证明。") in main
    for document in (index, main):
        assert "正额度 b₀ + ⌊ε BFₜ⌋ 允许用箱数相对最佳适配有界增加" in document
        assert "容量 7、到达序列 (1, 1) 的反例中，实际用 2 箱，最佳适配用 1 箱" in document
        assert "固定调用预算下的结构与规则联合搜索方法" in document
        assert "经典双层优化问题的精确求解不在主张范围内" in document


def test_tampered_frozen_protocol_markdown_is_rejected(tmp_path, monkeypatch):
    sources = tmp_path / "sources"
    relative = "wave1/preregistration_protocol.md"
    for name in (*report.INPUTS.values(), relative):
        path = sources / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((report.SOURCE / name).read_bytes())
    protocol = sources / relative
    original = protocol.read_bytes()
    protocol.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    monkeypatch.setattr(report, "SOURCE", sources)
    output = tmp_path / "uncreated-output"
    with pytest.raises(ValueError, match=r"Frozen source changed: wave1/preregistration_protocol\.md"):
        report.build(output)
    assert not output.exists()
