#!/usr/bin/env python3
"""澳门大学官方网站（GRS / FIC / FEG）低频定向抓取与差异同步工具。

设计原则（面向校方合规与安全要求）：
1. 仅访问公开白名单招生页面，单线程顺序请求并内置 >=1.5 秒礼貌间隔，绝不制造并发压力；
2. 提取纯净正文计算 SHA-256 快照并记录至 SQLite `official_sync_snapshots` 表；
3. 默认 `--dry-run` 仅检查页面是否发生内容变更并打印差异摘要；传入 `--apply` 时才更新快照与入库条目。
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sys
import time
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Tuple

import httpx
import yaml

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import settings
from app.storage import Store

OFFICIAL_TARGETS: List[Dict[str, str]] = [
    {
        "key": "grs-master-programmes",
        "title": "澳门大学研究生院（GRS）硕士学位课程招生主页",
        "url": "https://grs.um.edu.mo/index.php/prospective-students/master-s-degree-postgraduate-certificate-diploma-programmes/",
        "degree": "master",
        "faculties": "",
    },
    {
        "key": "grs-doctoral-programmes",
        "title": "澳门大学研究生院（GRS）博士学位课程招生主页",
        "url": "https://grs.um.edu.mo/index.php/prospective-students/doctoral-degrees-programmes/",
        "degree": "phd",
        "faculties": "",
    },
    {
        "key": "grs-admission-requirements",
        "title": "澳门大学研究生院（GRS）入学与英语能力官方要求",
        "url": "https://grs.um.edu.mo/index.php/prospective-students/admission-requirements/",
        "degree": "all",
        "faculties": "",
    },
    {
        "key": "grs-tuition-fees",
        "title": "澳门大学研究生院（GRS）学费与报名费标准",
        "url": "https://grs.um.edu.mo/index.php/prospective-students/tuition-fees-and-other-fees/",
        "degree": "all",
        "faculties": "",
    },
    {
        "key": "fic-home",
        "title": "信息科学及计算学院（FIC）官方网站",
        "url": "https://fic.um.edu.mo/",
        "degree": "all",
        "faculties": "FIC",
    },
    {
        "key": "feg-home",
        "title": "工学院（FEG）官方网站",
        "url": "https://feg.um.edu.mo/",
        "degree": "all",
        "faculties": "FEG",
    },
    {
        "key": "cds-data-science-msc",
        "title": "数据科学研究中心（CDS / IAIBS）数据科学理学硕士官方专页",
        "url": "https://cds.iaibs.um.edu.mo/postgraduate-programme/",
        "degree": "master",
        "faculties": "FIC",
    },
]


class CleanHTMLTextExtractor(HTMLParser):
    """剥离导航、页脚、脚本与样式，仅保留正文标题与段落文本。"""

    SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "header", "form", "iframe"}
    BLOCK_TAGS = {"h1", "h2", "h3", "h4", "p", "li", "tr", "div", "section", "article"}

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._in_title = False
        self.page_title = ""
        self._buf: List[str] = []
        self.lines: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if t == "title":
            self._in_title = True
        elif t in self.BLOCK_TAGS:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if t == "title":
            self._in_title = False
        elif t in self.BLOCK_TAGS:
            self._flush()

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        s = re.sub(r"\s+", " ", data).strip()
        if not s:
            return
        if self._in_title and not self.page_title:
            self.page_title = s
        else:
            self._buf.append(s)

    def _flush(self) -> None:
        if not self._buf:
            return
        line = " ".join(self._buf).strip()
        self._buf.clear()
        if len(line) >= 6 and line not in self.lines:
            self.lines.append(line)

    def get_clean_text(self, max_chars: int = 1600) -> str:
        self._flush()
        joined = "\n".join(self.lines)
        return joined[:max_chars].strip()


def extract_official_html(raw_html: str, max_chars: int = 1600) -> Tuple[str, str, str]:
    parser = CleanHTMLTextExtractor()
    parser.feed(raw_html)
    clean_text = parser.get_clean_text(max_chars=max_chars)
    digest = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()[:16]
    return parser.page_title, clean_text, digest


def run_sync(apply_changes: bool = False, delay_sec: float = 1.5) -> int:
    store = Store(settings.db_path)
    out_yaml = settings.kb_dir / "official_crawled.yaml"
    existing_items: List[Dict] = []
    if out_yaml.exists():
        existing_items = yaml.safe_load(out_yaml.read_text(encoding="utf-8")) or []
    by_id = {str(it["id"]): it for it in existing_items if it.get("id")}

    headers = {
        "User-Agent": "UM-GraduateAdmissionsGuideSync/1.0 (polite-diff-check)",
        "Accept-Language": "zh-CN,zh-TW;q=0.9,en;q=0.8",
    }
    today = datetime.now().strftime("%Y-%m-%d")
    changed_count = 0

    with httpx.Client(timeout=15.0, follow_redirects=True, headers=headers) as client:
        for idx, target in enumerate(OFFICIAL_TARGETS):
            if idx > 0 and delay_sec > 0:
                time.sleep(delay_sec)
            key = target["key"]
            url = target["url"]
            try:
                resp = client.get(url)
                resp.raise_for_status()
                page_title, clean_text, digest = extract_official_html(resp.text)
            except Exception as exc:
                print(f"[WARN] {key} ({url}) 请求失败：{exc}")
                continue

            prev = store.get_official_snapshot(key)
            prev_hash = prev["content_hash"] if prev else ""
            state_str = "UNCHANGED" if prev_hash == digest else ("NEW" if not prev_hash else "UPDATED")
            print(f"[{state_str}] {key} | hash={digest} | len={len(clean_text)} | {page_title or target['title']}")

            if state_str != "UNCHANGED":
                changed_count += 1
                if apply_changes and clean_text:
                    store.upsert_official_snapshot(
                        page_key=key,
                        title=page_title or target["title"],
                        url=url,
                        content_hash=digest,
                        extracted_text=clean_text,
                        status="synced",
                    )
                    auto_id = f"crawled-{key}"
                    by_id[auto_id] = {
                        "id": auto_id,
                        "source_tier": "official",
                        "academic_year": "2027/2028",
                        "category": "crawled_snapshot",
                        "degree": target["degree"],
                        "faculties": [f for f in target["faculties"].split(",") if f],
                        "title": f"{target['title']}（官网抓取摘要）",
                        "keywords": [key, target["title"]],
                        "content": clean_text[:900],
                        "source_url": url,
                        "verified_at": today,
                    }

    if apply_changes and changed_count > 0:
        merged = list(by_id.values())
        out_yaml.write_text(yaml.safe_dump(merged, allow_unicode=True, sort_keys=False), encoding="utf-8")
        print(f"\n✅ 已将 {changed_count} 项官网更新写入 {out_yaml} 与 SQLite 快照表。")
    elif not apply_changes:
        print(f"\nℹ️ 预检完成：发现 {changed_count} 个页面有新内容（如需写入数据库请加 --apply 参数）。")
    else:
        print("\n✅ 所有白名单官网页面均无变化，无需更新。")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description="澳门大学官方网站低频抓取与差异同步工具")
    ap.add_argument("--apply", action="store_true", help="将抓取到的官网摘要写入 knowledge/official_crawled.yaml 及 SQLite")
    ap.add_argument("--dry-run", action="store_true", help="仅检测官网内容哈希差异，不修改本地文件（默认）")
    ap.add_argument("--delay", type=float, default=1.5, help="每次请求间隔秒数（默认 1.5s）")
    args = ap.parse_args()
    raise SystemExit(run_sync(apply_changes=args.apply, delay_sec=args.delay))


if __name__ == "__main__":
    main()
