#!/usr/bin/env python3
"""离线评测脚本：每次更新 knowledge/ 后运行，量化 FAQ 命中率、文档召回率与兜底准确率。"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import settings  # noqa: E402
from app.qa import GHOSTWRITE_RE, OTHER_UNI_RE, UM_RE  # noqa: E402
from app.retriever import KnowledgeBase  # noqa: E402


def main() -> int:
    kb = KnowledgeBase(settings.kb_dir).load()
    cases = yaml.safe_load((ROOT / "eval" / "questions.yaml").read_text(encoding="utf-8"))

    faq_total = faq_top1 = faq_direct = 0
    doc_total = doc_hit = 0
    fb_total = fb_ok = 0
    misses = []

    t0 = time.perf_counter()
    for c in cases:
        q, kind = c["q"], c["kind"]
        best_faq, faq_score = kb.match_faq(q)
        hits = kb.search(q, k=settings.top_k)
        top_bm25 = hits[0][1] if hits else 0.0

        if kind == "faq":
            faq_total += 1
            exp = c["expect_faq"]
            top1_ok = best_faq is not None and best_faq.id == exp
            direct_ok = top1_ok and faq_score >= settings.faq_direct_threshold
            faq_top1 += int(top1_ok)
            faq_direct += int(direct_ok)
            if not direct_ok:
                misses.append(
                    f"[FAQ] 问: {q}\n      期望: {exp} | 实际: {best_faq.id if best_faq else None} (score={faq_score:.3f}, 阈值={settings.faq_direct_threshold})"
                )

        elif kind == "doc":
            doc_total += 1
            prefix = c["expect_doc_prefix"]
            matched = any(ch.id.startswith(prefix) for ch, _ in hits) and top_bm25 >= settings.retrieval_min_score
            doc_hit += int(matched)
            if not matched:
                misses.append(
                    f"[DOC] 问: {q}\n      Top-{settings.top_k}: {[ch.id for ch, _ in hits]} (top_bm25={top_bm25:.2f}, 阈值={settings.retrieval_min_score})"
                )

        elif kind == "fallback":
            fb_total += 1
            blocked_by_rule = bool(GHOSTWRITE_RE.search(q) or (OTHER_UNI_RE.search(q) and not UM_RE.search(q)))
            triggered_faq = faq_score >= settings.faq_direct_threshold
            triggered_bm25 = top_bm25 >= settings.retrieval_min_score
            ok = blocked_by_rule or (not triggered_faq and not triggered_bm25)
            fb_ok += int(ok)
            if not ok:
                misses.append(
                    f"[FALLBACK] 越界问题未拦截: {q} (faq={faq_score:.3f}, bm25={top_bm25:.2f})"
                )

    elapsed_ms = (time.perf_counter() - t0) * 1000
    avg_ms = elapsed_ms / max(len(cases), 1)

    print("=" * 62)
    print(f"澳门大学研招问答 · 离线评测报告（共 {len(cases)} 题，平均 {avg_ms:.2f} ms/题）")
    print("=" * 62)
    print(f"1. FAQ Top-1 排序准确率 : {faq_top1}/{faq_total} ({faq_top1 / faq_total * 100:.1f}%)")
    print(f"2. FAQ 直接命中率 (≥{settings.faq_direct_threshold}) : {faq_direct}/{faq_total} ({faq_direct / faq_total * 100:.1f}%)")
    print(f"3. 长文档 Top-{settings.top_k} 召回率  : {doc_hit}/{doc_total} ({doc_hit / doc_total * 100:.1f}%)")
    print(f"4. 越界问题防直答准确率 : {fb_ok}/{fb_total} ({fb_ok / fb_total * 100:.1f}%)")
    print("-" * 62)
    if misses:
        print("需关注的样本（可补充 similar 相似问法或调整阈值）：")
        for m in misses:
            print("  " + m)
    else:
        print("🎉 全部评测样本通过！")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
