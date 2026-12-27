# -*- coding: utf-8 -*-
"""計算兩位評分者（MiniMax M4 / GPT-6.3 Astra）對水情通報／新聞 5 級衝擊評分之
Cohen's Kappa 一致率報告。

設計重點
--------
* 僅使用 Python 標準函式庫（**不使用 numpy / scikit-learn**）。
* 核心計算為純函式 ``compute_cohen_kappa`` 與 ``build_agreement_report``，
  可直接被單元測試 import 使用。
* 支援 unweighted / linear weighted / quadratic weighted 三種 Kappa。
* CLI 讀入兩份 JSON 評分檔，自動解包 ``{"scores": [...]}`` 等 dict 封裝，
  輸出完整一致率報告 JSON。

公式
----
觀測比例 ``o_ij = O_ij / N``；邊際 ``p_i = sum_j o_ij``、``q_j = sum_i o_ij``；
期望 ``e_ij = p_i * q_j``。

* unweighted:  ``kappa = (p_o - p_e) / (1 - p_e)``
* weighted:    ``kappa_w = 1 - (sum w_ij * o_ij) / (sum w_ij * e_ij)``
  其中 ``w_ij = |i-j| / (K-1)``（linear）或 ``((i-j) / (K-1))^2``（quadratic），
  ``i, j`` 為類別在 ``categories`` 中的序位。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_CATEGORIES: tuple[int, ...] = (1, 2, 3, 4, 5)
DEFAULT_A = "data/automation/scoring_m2/minimax_scores.json"
DEFAULT_B = "data/automation/scoring_m2/astra_scores_30.json"
DEFAULT_OUT = "data/automation/scoring_m2/kappa_report_30.json"

_EPS = 1e-12

# 評分欄位候選鍵（依優先順序）
_LEVEL_KEYS: tuple[str, ...] = (
    "impact_level",
    "impact_score",
    "impact_rating",
    "impact_severity",
    "severity_level",
    "severity",
    "level",
    "score",
    "rating",
    "grade",
    "level_value",
    "impact",
    "value",
)
_RATIONALE_KEYS: tuple[str, ...] = (
    "rationale",
    "impact_rationale",
    "reasoning",
    "reason",
    "justification",
    "explanation",
    "analysis",
    "rationale_text",
    "comment",
    "comments",
    "notes",
    "summary",
)
_QUOTE_KEYS: tuple[str, ...] = (
    "quote",
    "evidence_quote",
    "source_quote",
    "supporting_quote",
    "quote_text",
    "citation",
    "evidence",
    "snippet",
    "excerpt",
    "text",
    "source_text",
)
_LIST_WRAPPER_KEYS: tuple[str, ...] = (
    "scores",
    "items",
    "results",
    "records",
    "data",
    "entries",
    "list",
    "bulletins",
    "scoring",
    "ratings",
)


# ---------------------------------------------------------------------------
# 等級 / 欄位解析
# ---------------------------------------------------------------------------
def _coerce_level(value: object, categories: tuple[int, ...], side: str) -> int:
    """把 ``3`` / ``"3"`` / ``"L3"`` / ``"3級"`` 等輸入轉為類別整數，否則拋 ValueError。"""
    if isinstance(value, bool):
        raise ValueError(f"{side}: 不合法的評分值 {value!r}")
    if isinstance(value, int):
        level = value
    elif isinstance(value, float):
        if not float(value).is_integer():
            raise ValueError(f"{side}: 不合法的評分值 {value!r}")
        level = int(value)
    elif isinstance(value, str):
        match = re.search(r"-?\d+", value)
        if not match:
            raise ValueError(f"{side}: 無法從 {value!r} 解析評分等級")
        level = int(match.group())
    else:
        raise ValueError(f"{side}: 不合法的評分值 {value!r}")
    if level not in categories:
        raise ValueError(
            f"{side}: 評分 {level} 超出類別範圍 {categories}"
        )
    return level


def _extract_level(record: dict, categories: tuple[int, ...], side: str) -> int:
    """從單筆評分紀錄中取出 1–5 等級（容忍欄位命名差異）。"""
    for key in _LEVEL_KEYS:
        if key in record and record[key] is not None:
            try:
                return _coerce_level(record[key], categories, f"{side}[{key}]")
            except ValueError:
                continue
    # 退而求其次：掃描任何像 level/score/rating 的欄位
    for key, value in record.items():
        if not isinstance(key, str):
            continue
        if re.search(r"level|score|rating|severity|grade", key, flags=re.IGNORECASE):
            if value is None or isinstance(value, (dict, list)):
                continue
            try:
                return _coerce_level(value, categories, f"{side}[{key}]")
            except ValueError:
                continue
    raise ValueError(f"{side}: 紀錄缺少可辨識的評分等級欄位（keys={sorted(map(str, record.keys()))}）")


def _extract_text(record: dict, keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if value is not None and not isinstance(value, (dict, list)):
            return str(value)
    return None


def _natural_key(value: object) -> tuple:
    """讓 'B2' < 'B10' 的自然排序。"""
    text = str(value)
    return tuple(
        (1, int(chunk)) if chunk.isdigit() else (0, chunk)
        for chunk in re.split(r"(\d+)", text)
        if chunk != ""
    )


# ---------------------------------------------------------------------------
# 核心：Cohen's Kappa
# ---------------------------------------------------------------------------
def _validate_categories(categories: object) -> tuple[int, ...]:
    if categories is None:
        raise ValueError("categories 不可為 None")
    cats: list[int] = []
    for c in categories:
        if isinstance(c, bool) or not isinstance(c, int):
            raise ValueError(f"categories 必須為整數序列，收到 {c!r}")
        if c in cats:
            raise ValueError(f"categories 含重複類別：{c}")
        cats.append(c)
    if not cats:
        raise ValueError("categories 不可為空")
    return tuple(cats)


def compute_cohen_kappa(
    rater_a: list[int],
    rater_b: list[int],
    categories: tuple[int, ...] = DEFAULT_CATEGORIES,
    weights: str | None = None,
) -> float:
    """計算兩位評分者的 Cohen's Kappa（純標準函式庫）。

    Parameters
    ----------
    rater_a, rater_b:
        等長的評分序列。
    categories:
        有序類別（預設 ``(1, 2, 3, 4, 5)``）。
    weights:
        ``None``（unweighted）、``"linear"`` 或 ``"quadratic"``。

    Raises
    ------
    ValueError:
        長度不一致、輸入為空、評分越界或 weights 參數不合法。
    """
    cats = _validate_categories(categories)

    if rater_a is None or rater_b is None:
        raise ValueError("rater_a / rater_b 不可為 None")
    if len(rater_a) != len(rater_b):
        raise ValueError(
            f"rater_a 與 rater_b 長度不一致：{len(rater_a)} != {len(rater_b)}"
        )
    n = len(rater_a)
    if n == 0:
        raise ValueError("評分序列不可為空")

    mode: str | None
    if weights is None:
        mode = None
    else:
        mode = str(weights).strip().lower()
        if mode not in ("linear", "quadratic"):
            raise ValueError(f"不支援的 weights：{weights!r}（可用 None / 'linear' / 'quadratic'）")

    a = [_coerce_level(v, cats, f"rater_a[{i}]") for i, v in enumerate(rater_a)]
    b = [_coerce_level(v, cats, f"rater_b[{i}]") for i, v in enumerate(rater_b)]

    k = len(cats)
    index = {cat: i for i, cat in enumerate(cats)}

    # 觀測矩陣 O[i][j]
    observed = [[0 for _ in range(k)] for _ in range(k)]
    for x, y in zip(a, b):
        observed[index[x]][index[y]] += 1

    o = [[observed[i][j] / n for j in range(k)] for i in range(k)]
    p = [sum(o[i]) for i in range(k)]
    q = [sum(o[i][j] for i in range(k)) for j in range(k)]
    e = [[p[i] * q[j] for j in range(k)] for i in range(k)]

    if mode is None:
        p_o = sum(o[i][i] for i in range(k))
        p_e = sum(e[i][i] for i in range(k))
        if p_e >= 1.0 - _EPS:
            # 期望一致率已達 1（例如雙方全給同一分數）：退化情況
            return 1.0 if p_o >= 1.0 - _EPS else 0.0
        return (p_o - p_e) / (1.0 - p_e)

    if k < 2:
        raise ValueError("加權 Kappa 至少需要兩個類別")

    scale = k - 1
    numerator = 0.0
    denominator = 0.0
    for i in range(k):
        for j in range(k):
            diff = abs(i - j)
            if mode == "linear":
                w = diff / scale
            else:
                w = (diff / scale) ** 2
            numerator += w * o[i][j]
            denominator += w * e[i][j]

    if abs(denominator) <= _EPS:
        return 1.0 if abs(numerator) <= _EPS else 0.0
    return 1.0 - numerator / denominator


# ---------------------------------------------------------------------------
# 報告
# ---------------------------------------------------------------------------
def _extract_records(payload: object) -> list[dict]:
    """從 JSON 載入結果取出 list[dict]（支援 ``{"scores": [...]}`` 等封裝）。"""
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        for key in _LIST_WRAPPER_KEYS:
            value = payload.get(key)
            if isinstance(value, list):
                return [r for r in value if isinstance(r, dict)]
            if isinstance(value, dict):
                return _records_from_mapping(value)
        if payload and all(isinstance(v, dict) for v in payload.values()):
            return _records_from_mapping(payload)
        return [payload]
    raise ValueError(f"無法解析 JSON 內容（type={type(payload).__name__}）")


def _records_from_mapping(mapping: dict) -> list[dict]:
    records: list[dict] = []
    for key, value in mapping.items():
        if not isinstance(value, dict):
            continue
        record = dict(value)
        if "bulletin_id" not in record:
            record["bulletin_id"] = key
        records.append(record)
    return records


def build_agreement_report(
    scores_a: list[dict],
    scores_b: list[dict],
    id_key: str = "bulletin_id",
    label_a: str = "minimax_m4",
    label_b: str = "gpt_6_3_astra",
) -> dict:
    """比對兩份評分結果並輸出完整一致率報告。"""
    categories = DEFAULT_CATEGORIES

    def _index(rows: list[dict], side: str) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for pos, record in enumerate(rows):
            if not isinstance(record, dict):
                raise ValueError(f"{side}[{pos}] 應為 dict，收到 {type(record).__name__}")
            if id_key not in record:
                raise ValueError(f"{side}[{pos}] 缺少識別欄位 '{id_key}'")
            out[str(record[id_key])] = record
        return out

    index_a = _index(scores_a, label_a)
    index_b = _index(scores_b, label_b)

    common_ids = sorted(set(index_a) & set(index_b), key=_natural_key)
    n = len(common_ids)
    if n == 0:
        raise ValueError("兩份評分結果沒有共同 ID 可供比對")

    levels_a: list[int] = []
    levels_b: list[int] = []
    for item_id in common_ids:
        levels_a.append(_extract_level(index_a[item_id], categories, label_a))
        levels_b.append(_extract_level(index_b[item_id], categories, label_b))

    exact = sum(1 for x, y in zip(levels_a, levels_b) if x == y)
    within_1 = sum(1 for x, y in zip(levels_a, levels_b) if abs(x - y) <= 1)

    k = len(categories)
    confusion: dict[str, dict[str, int]] = {
        str(cat): {str(other): 0 for other in categories} for cat in categories
    }
    for x, y in zip(levels_a, levels_b):
        confusion[str(x)][str(y)] += 1
    confusion_counts = [
        [confusion[str(row)][str(col)] for col in categories] for row in categories
    ]

    distribution_a = {cat: 0 for cat in categories}
    distribution_b = {cat: 0 for cat in categories}
    for x in levels_a:
        distribution_a[x] += 1
    for y in levels_b:
        distribution_b[y] += 1

    disagreements: list[dict] = []
    for item_id, x, y in zip(common_ids, levels_a, levels_b):
        if x == y:
            continue
        rec_a = index_a[item_id]
        rec_b = index_b[item_id]
        disagreements.append(
            {
                "bulletin_id": rec_a.get(id_key, item_id),
                "id": rec_a.get(id_key, item_id),
                "a_level": x,
                "b_level": y,
                "abs_diff": abs(x - y),
                "a_rationale": _extract_text(rec_a, _RATIONALE_KEYS),
                "b_rationale": _extract_text(rec_b, _RATIONALE_KEYS),
                "a_quote": _extract_text(rec_a, _QUOTE_KEYS),
                "b_quote": _extract_text(rec_b, _QUOTE_KEYS),
            }
        )

    report: dict = {
        "rater_a": label_a,
        "rater_b": label_b,
        "id_key": id_key,
        "categories": list(categories),
        "n_compared": n,
        "exact_agreement_rate": exact / n,
        "exact_agreement_count": exact,
        "within_1_agreement_rate": within_1 / n,
        "within_1_agreement_count": within_1,
        "kappa_unweighted": compute_cohen_kappa(levels_a, levels_b, categories, None),
        "kappa_linear_weighted": compute_cohen_kappa(levels_a, levels_b, categories, "linear"),
        "kappa_quadratic_weighted": compute_cohen_kappa(levels_a, levels_b, categories, "quadratic"),
        "confusion_matrix": confusion,
        "confusion_matrix_counts": confusion_counts,
        "confusion_matrix_rows": list(categories),
        "confusion_matrix_cols": list(categories),
        "confusion_matrix_axes": {
            "rows": f"{label_a}（衝擊評分等級，列）",
            "cols": f"{label_b}（衝擊評分等級，欄）",
        },
        "disagreements": disagreements,
        "n_disagreements": len(disagreements),
        "distribution_a": distribution_a,
        "distribution_b": distribution_b,
        "ids_compared": list(common_ids),
    }
    return report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _resolve_input(path_text: str) -> Path:
    path = Path(path_text)
    if path.is_absolute():
        return path
    repo_candidate = REPO_ROOT / path
    if repo_candidate.exists():
        return repo_candidate
    cwd_candidate = Path.cwd() / path
    if cwd_candidate.exists():
        return cwd_candidate
    return repo_candidate


def _resolve_output(path_text: str) -> Path:
    path = Path(path_text)
    if path.is_absolute():
        return path
    return REPO_ROOT / path


def _load_records(path: Path) -> list[dict]:
    if not path.exists():
        raise FileNotFoundError(f"找不到評分檔：{path}")
    with path.open("r", encoding="utf-8-sig") as handle:
        payload = json.load(handle)
    records = _extract_records(payload)
    if not records:
        raise ValueError(f"評分檔內容為空：{path}")
    return records


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="計算 MiniMax M4 與 GPT-6.3 Astra 5 級衝擊評分之 Cohen's Kappa 一致率"
    )
    parser.add_argument("--a", default=DEFAULT_A, help="評分者 A（MiniMax M4）評分 JSON")
    parser.add_argument("--b", default=DEFAULT_B, help="評分者 B（GPT-6.3 Astra）評分 JSON")
    parser.add_argument("--out", default=DEFAULT_OUT, help="輸出報告 JSON 路徑")
    args = parser.parse_args(argv)

    path_a = _resolve_input(args.a)
    path_b = _resolve_input(args.b)
    out_path = _resolve_output(args.out)

    try:
        scores_a = _load_records(path_a)
        scores_b = _load_records(path_b)
        report = build_agreement_report(scores_a, scores_b)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"錯誤：{exc}", file=sys.stderr)
        return 1

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
        handle.write("\n")

    print(f"A: {path_a}（{len(scores_a)} 筆）")
    print(f"B: {path_b}（{len(scores_b)} 筆）")
    print(f"共同筆數 n_compared = {report['n_compared']}")
    print(f"完全一致率 = {report['exact_agreement_rate']:.4f}")
    print(f"±1 一致率 = {report['within_1_agreement_rate']:.4f}")
    print(f"Kappa (unweighted) = {report['kappa_unweighted']:.4f}")
    print(f"Kappa (linear weighted) = {report['kappa_linear_weighted']:.4f}")
    print(f"Kappa (quadratic weighted) = {report['kappa_quadratic_weighted']:.4f}")
    print(f"不一致筆數 = {report['n_disagreements']}")
    print(f"報告已寫出：{out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
