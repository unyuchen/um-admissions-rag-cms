"""知识库加载 + 检索（含同义词单遍词边界替换、TF-IDF 问句匹配、硕博实体对齐、2026改组院系索引与混合检索）。"""
from __future__ import annotations

import logging
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import yaml

log = logging.getLogger(__name__)

CJK = r"\u3400-\u4dbf\u4e00-\u9fff"
TOKEN_RE = re.compile(rf"[{CJK}]+|[a-z0-9]+(?:\.[0-9]+)?")
CJK_RE = re.compile(rf"[{CJK}]+")
STOP_CHARS = set("的了吗呢啊呀吧么是我你他她它在有和与及或请问想要会能就都也还这那哪个些对到给着过没")
STOP_BIGRAMS = {"请问", "怎么", "如何", "什么", "我想", "一下", "你们", "可以", "哪些", "是否", "有没", "没有", "需不", "不需", "想问", "问下", "部分"}
FILLER_PREFIX_RE = re.compile(r"^(?:学长|学姐|老师|同学|你好|您好|麻烦|打扰了|想问一下|想问下|请问一下|请问|想请教一下|想请教|问一下|问下)+[，,、：:\s]*")


@dataclass
class Chunk:
    id: str
    title: str
    text: str
    kind: str  # "faq" | "doc"
    source: str = ""
    answer: str = ""
    meta: Dict = field(default_factory=dict)


def _cosine(a: Dict[str, float], b: Dict[str, float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(v * b.get(k, 0.0) for k, v in a.items())
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    return dot / (na * nb) if na and nb else 0.0


def _vec_cos(a: List[float], b: List[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class BM25:
    def __init__(self, docs: List[List[str]], k1: float = 1.5, b: float = 0.75):
        self.k1, self.b = k1, b
        self.tf = [Counter(d) for d in docs]
        self.dl = [len(d) for d in docs]
        self.avgdl = (sum(self.dl) / len(docs)) if docs else 1.0
        df: Counter = Counter()
        for d in docs:
            df.update(set(d))
        n = len(docs)
        self.idf = {w: math.log(1 + (n - c + 0.5) / (c + 0.5)) for w, c in df.items()}

    def scores(self, query: List[str]) -> List[float]:
        res = [0.0] * len(self.tf)
        uniq = set(query)
        if not uniq:
            return res
        q_norm = math.sqrt(len(uniq))
        for w in uniq:
            idf = self.idf.get(w)
            if not idf:
                continue
            for i, tf in enumerate(self.tf):
                f = tf.get(w)
                if f:
                    norm = self.k1 * (1 - self.b + self.b * self.dl[i] / self.avgdl)
                    res[i] += idf * f * (self.k1 + 1) / (f + norm)
        return [s / q_norm for s in res]


class KnowledgeBase:
    def __init__(self, kb_dir: Path):
        self.kb_dir = Path(kb_dir)
        self.synonyms: List[Tuple[str, str]] = []
        self._syn_re: Optional[re.Pattern] = None
        self._syn_map: Dict[str, str] = {}
        self.chunks: List[Chunk] = []
        self.faqs: List[Chunk] = []
        self.general_contacts: Dict = {}
        self.timelines: Dict = {}
        self.units: List[Dict] = []
        self.unit_map: Dict[str, Dict] = {}
        self._faq_vecs: List[List[Dict[str, float]]] = []
        self._faq_idf: Dict[str, float] = {}
        self._bm25: Optional[BM25] = None
        self._emb: Optional[List[List[float]]] = None

    def normalize(self, text: str) -> str:
        text = unicodedata.normalize("NFKC", text).lower()
        if self._syn_re:
            text = self._syn_re.sub(lambda m: self._syn_map[m.group(0)], text)
        return text

    def tokenize(self, text: str) -> List[str]:
        tokens: List[str] = []
        for seg in TOKEN_RE.findall(self.normalize(text)):
            if CJK_RE.fullmatch(seg):
                tokens.extend(c for c in seg if c not in STOP_CHARS)
                tokens.extend(b for b in (seg[i:i + 2] for i in range(len(seg) - 1)) if b not in STOP_BIGRAMS)
            else:
                tokens.append(seg)
        return tokens

    def load(self, overrides: Optional[Dict] = None) -> "KnowledgeBase":
        ov = overrides or {}
        self.synonyms = self._load_synonyms()
        self._build_synonym_regex()
        self.faqs = self._load_faq(ov.get("faqs") or {})
        crawled = self._load_official_crawled()
        docs = self._load_docs()
        fac_chunks = self._load_faculties(
            prog_overrides=ov.get("programmes") or {},
            timeline_override=ov.get("timelines"),
            contact_overrides=ov.get("contacts") or {},
        )
        self.chunks = self.faqs + crawled + docs + fac_chunks
        all_q_tokens = [
            self.tokenize(q) for c in self.faqs for q in [c.title] + c.meta.get("similar", [])
        ]
        df: Counter = Counter()
        for toks in all_q_tokens:
            df.update(set(toks))
        nq = max(len(all_q_tokens), 1)
        self._faq_idf = {w: math.log(1.0 + nq / (c + 0.5)) for w, c in df.items()}
        self._faq_vecs = [
            [self._tfidf(self.tokenize(q)) for q in [c.title] + c.meta.get("similar", [])] for c in self.faqs
        ]
        self._bm25 = BM25([self.tokenize(f"{c.title}\n{c.text}") for c in self.chunks])
        self._emb = None
        log.info("知识库加载完成：FAQ %d 条，文档片段 %d 个，院系单位 %d 个", len(self.faqs), len(docs), len(self.units))
        return self

    def _load_synonyms(self) -> List[Tuple[str, str]]:
        path = self.kb_dir / "synonyms.yaml"
        if not path.exists():
            return []
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        pairs = []
        for canonical, variants in data.items():
            for v in variants or []:
                pairs.append((unicodedata.normalize("NFKC", str(v)).lower(), str(canonical).lower()))
        return sorted(pairs, key=lambda p: -len(p[0]))

    def _build_synonym_regex(self) -> None:
        if not self.synonyms:
            self._syn_re, self._syn_map = None, {}
            return
        mapping: Dict[str, str] = {}
        for src, dst in self.synonyms:
            if src:
                mapping[src] = dst
            if dst:
                mapping.setdefault(dst, dst)
        parts = []
        for term in sorted(mapping, key=lambda s: -len(s)):
            esc = re.escape(term)
            if re.fullmatch(r"[a-z0-9._-]+", term):
                parts.append(rf"(?<![a-z0-9]){esc}(?![a-z0-9])")
            else:
                parts.append(esc)
        self._syn_map = mapping
        self._syn_re = re.compile("|".join(parts))

    @staticmethod
    def _build_faq_chunk(it: Dict) -> Chunk:
        similar = [str(s).strip() for s in (it.get("similar") or []) if str(s).strip()]
        tags = [str(t).strip() for t in (it.get("tags") or []) if str(t).strip()]
        has_step = bool(it.get("step") or it.get("image") or "网申实操" in tags)
        tier = str(it.get("source_tier") or ("guide" if has_step else "official"))
        ans = str(it.get("answer") or "").strip()
        return Chunk(
            id=str(it["id"]),
            title=str(it["question"]).strip(),
            text="\n".join(similar + [ans]),
            kind="faq",
            source=str(it.get("source") or ""),
            answer=ans,
            meta={
                "similar": similar,
                "tags": tags,
                "hot": bool(it.get("hot")),
                "updated": str(it.get("updated", "")),
                "degree": str(it.get("degree", "all")),
                "faculties": [str(f).upper() for f in (it.get("faculties") or []) if str(f).strip()],
                "step": it.get("step"),
                "image": str(it.get("image", "")),
                "source_tier": tier,
                "academic_year": str(it.get("academic_year", "2027/2028")),
            },
        )

    def _load_faq(self, faq_overrides: Optional[Dict] = None) -> List[Chunk]:
        ov_map = faq_overrides or {}
        path = self.kb_dir / "faq.yaml"
        raw_items = (yaml.safe_load(path.read_text(encoding="utf-8")) or []) if path.exists() else []
        self.base_faqs_list: List[Dict] = []
        self.base_faqs_map: Dict[str, Dict] = {}
        for it in raw_items:
            fid = str(it["id"])
            clean_it = dict(it)
            clean_it["id"] = fid
            self.base_faqs_list.append(clean_it)
            self.base_faqs_map[fid] = clean_it

        out: List[Chunk] = []
        # 1. 先加载通过可视化后台新增的自定义问答条目（排在前列）
        for fid, ov in ov_map.items():
            if fid not in self.base_faqs_map and not ov.get("is_deleted"):
                d = dict(ov.get("data") or {})
                d["id"] = fid
                if d.get("question") and d.get("answer"):
                    out.append(self._build_faq_chunk(d))

        # 2. 加载内置条目并合并覆盖层（若被停用则跳过检索索引）
        for base_it in self.base_faqs_list:
            fid = base_it["id"]
            ov = ov_map.get(fid)
            if ov:
                if ov.get("is_deleted"):
                    continue
                merged = dict(base_it)
                merged.update({k: v for k, v in (ov.get("data") or {}).items() if v is not None})
                merged["id"] = fid
                out.append(self._build_faq_chunk(merged))
            else:
                out.append(self._build_faq_chunk(base_it))
        return out

    def _load_official_crawled(self) -> List[Chunk]:
        path = self.kb_dir / "official_crawled.yaml"
        if not path.exists():
            return []
        items = yaml.safe_load(path.read_text(encoding="utf-8")) or []
        out: List[Chunk] = []
        for it in items:
            kws = [str(k) for k in (it.get("keywords") or [])]
            body = str(it.get("content", "")).strip()
            if not body:
                continue
            out.append(Chunk(
                id=str(it["id"]),
                title=str(it["title"]),
                text=body + ("\n关键词：" + " ".join(kws) if kws else ""),
                kind="doc",
                source=str(it.get("source_url", "https://grs.um.edu.mo/")),
                meta={
                    "clean_body": body,
                    "keywords": kws,
                    "degree": str(it.get("degree", "all")),
                    "faculties": [str(f) for f in (it.get("faculties") or [])],
                    "source_tier": str(it.get("source_tier", "official")),
                    "academic_year": str(it.get("academic_year", "2027/2028")),
                    "verified_at": str(it.get("verified_at", "")),
                },
            ))
        return out

    def _load_docs(self, max_len: int = 600) -> List[Chunk]:
        out: List[Chunk] = []
        for path in sorted((self.kb_dir / "docs").glob("*.md")):
            raw = path.read_text(encoding="utf-8")
            m = re.search(r"<!--\s*source:\s*(\S+)\s*-->", raw)
            source = m.group(1) if m else ""
            doc_title, section, buf = path.stem, path.stem, []
            sections: List[Tuple[str, str]] = []
            for line in raw.splitlines():
                h = re.match(r"^(#{1,3})\s+(.*)", line)
                if h:
                    if buf:
                        sections.append((section, "\n".join(buf).strip()))
                    buf = []
                    if len(h.group(1)) == 1:
                        doc_title = section = h.group(2).strip()
                    else:
                        section = f"{doc_title} › {h.group(2).strip()}"
                elif not line.strip().startswith("<!--"):
                    buf.append(line)
            if buf:
                sections.append((section, "\n".join(buf).strip()))
            for idx, (title, body) in enumerate(s for s in sections if s[1]):
                for j, piece in enumerate(self._split(body, max_len)):
                    out.append(Chunk(
                        id=f"{path.stem}#{idx}.{j}",
                        title=title,
                        text=piece,
                        kind="doc",
                        source=source,
                        meta={"source_tier": "guide", "academic_year": "2027/2028"},
                    ))
        return out

    @staticmethod
    def _make_prog_key(unit_id: str, degree: str, kind: str, p: Dict, idx: int) -> str:
        ident = (p.get("code") or p.get("id") or p.get("name") or f"idx{idx}").strip()
        ident = re.sub(r"\s+", "_", ident)[:50]
        return f"{unit_id.upper()}|{degree}|{kind}|{ident}"

    def _load_faculties(
        self,
        prog_overrides: Optional[Dict] = None,
        timeline_override: Optional[Dict] = None,
        contact_overrides: Optional[Dict] = None,
    ) -> List[Chunk]:
        prog_ov = prog_overrides or {}
        ct_ov = contact_overrides or {}
        path = self.kb_dir / "faculties.yaml"
        if not path.exists():
            self.general_contacts, self.timelines, self.units, self.unit_map, self.joint_programmes = {}, {}, [], {}, []
            self.base_programmes_catalog = []
            return []
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        self.general_contacts = data.get("general_contacts", {})
        self.timelines = data.get("timelines", {})
        if isinstance(timeline_override, dict) and timeline_override:
            for k, v in timeline_override.items():
                if isinstance(v, dict):
                    self.timelines[k] = dict(self.timelines.get(k) or {}, **v)
                else:
                    self.timelines[k] = v

        if "GRS" in ct_ov and "grs" in self.general_contacts:
            grs_ct = ct_ov["GRS"]
            for fld in ("website", "email", "phone", "address"):
                if grs_ct.get(fld):
                    self.general_contacts["grs"][fld] = grs_ct[fld]

        self.units = data.get("units", [])
        self.joint_programmes = data.get("joint_programmes", [])
        self.unit_map = {u["id"]: u for u in self.units}

        for u in self.units:
            uid = u["id"]
            if uid in ct_ov:
                c_row = ct_ov[uid]
                u.setdefault("contact", {})
                for fld in ("website", "programmes_url", "email", "phone", "address"):
                    if c_row.get(fld):
                        u["contact"][fld] = c_row[fld]
            for p in u.get("master_programmes", []):
                p["kind"] = "direct"
            for p in u.get("doctoral_programmes", []):
                p["kind"] = "direct"
            u["joint_master_programmes"] = []
            u["joint_doctoral_programmes"] = []

        for jp in self.joint_programmes:
            deg = jp.get("degree", "master")
            target_key = "joint_doctoral_programmes" if deg == "phd" else "joint_master_programmes"
            for pl in jp.get("placements", []):
                uid = pl.get("unit", "")
                u = self.unit_map.get(uid)
                if not u:
                    continue
                u[target_key].append({
                    "id": jp.get("id", ""),
                    "name": jp["name"],
                    "code": jp.get("code", ""),
                    "url": pl.get("url") or jp.get("url", ""),
                    "keywords": jp.get("keywords", []),
                    "kind": "joint",
                    "apply_unit": jp.get("apply_unit", uid),
                    "badge": pl.get("badge", "跨院共建 / 联合招生"),
                    "note": pl.get("note", ""),
                })

        # 记录原始专业快照并合并 SQLite 专业覆盖层
        self.base_programmes_catalog: List[Dict] = []
        slot_defs = [
            ("master", "direct", "master_programmes"),
            ("master", "joint", "joint_master_programmes"),
            ("phd", "direct", "doctoral_programmes"),
            ("phd", "joint", "joint_doctoral_programmes"),
        ]
        for u in self.units:
            uid = u["id"]
            for deg, pkind, list_key in slot_defs:
                orig_list = u.get(list_key, [])
                merged_list: List[Dict] = []
                for idx, p in enumerate(orig_list):
                    pk = self._make_prog_key(uid, deg, pkind, p, idx)
                    base_copy = dict(p, prog_key=pk, unit_id=uid, degree=deg, kind=pkind)
                    self.base_programmes_catalog.append(base_copy)
                    ov = prog_ov.get(pk)
                    if ov:
                        if ov.get("is_deleted"):
                            continue
                        updated_p = dict(p)
                        updated_p.update({k: v for k, v in (ov.get("data") or {}).items() if v is not None})
                        updated_p["prog_key"] = pk
                        updated_p["kind"] = pkind
                        merged_list.append(updated_p)
                    else:
                        p_with_k = dict(p, prog_key=pk)
                        merged_list.append(p_with_k)
                # 追加可视化后台新增的专业
                for pk, ov in prog_ov.items():
                    if (
                        ov.get("is_custom")
                        and not ov.get("is_deleted")
                        and ov.get("unit_id", "").upper() == uid.upper()
                        and ov.get("degree") == deg
                        and ov.get("prog_kind") == pkind
                    ):
                        d = dict(ov.get("data") or {})
                        if d.get("name"):
                            d["prog_key"] = pk
                            d["kind"] = pkind
                            merged_list.append(d)
                u[list_key] = merged_list

        chunks: List[Chunk] = []
        from .config import settings
        active_ids = settings.active_unit_ids

        for u in self.units:
            c = u.get("contact", {})
            legacy = f"（原属/关联：{', '.join(u['legacy_names'])}）" if u.get("legacy_names") else ""
            if active_ids is not None and u["id"].upper() not in active_ids:
                body_lines = [
                    f"**{u['name']}（{u['id']} · {u.get('name_en', '')}）** {legacy}",
                    "- 说明：本站目前重点收录“信息科学及计算学院（FIC）”与“工学院（FEG）”的专业信息；如需查询本单位课程详情，请直接访问下方官方网站或联系学院办公室。",
                    f"- 官方网址：{c.get('website', '')} ｜ 办公地点：{c.get('address', '')}",
                    f"- 官方联系邮箱：`{c.get('email', '')}` ｜ 电话：`{c.get('phone', '')}`",
                ]
                body = "\n".join(body_lines)
                chunks.append(Chunk(
                    id=f"faculty#{u['id']}",
                    title=f"{u['name']} ({u['id']}) 官方网址与联系方式",
                    text=body + "\n关键词：" + " ".join(u.get("legacy_names", [])),
                    kind="doc",
                    source=c.get("website", "https://grs.um.edu.mo/"),
                    meta={"unit_id": u["id"], "clean_body": body, "source_tier": "official", "academic_year": "2027/2028"},
                ))
                continue

            m_progs = u.get("master_programmes", [])
            jm_progs = u.get("joint_master_programmes", [])
            d_progs = u.get("doctoral_programmes", [])
            jd_progs = u.get("joint_doctoral_programmes", [])
            m_names = [p["name"] + (f" ({p['code']})" if p.get("code") else "") for p in m_progs]
            jm_names = [
                f"{p['name']}" + (f" ({p['code']})" if p.get("code") else "") + f"［{p.get('badge', '')}；{p.get('note', '')}］"
                for p in jm_progs
            ]
            d_names = [p["name"] + (f" ({p['code']})" if p.get("code") else "") for p in d_progs]
            jd_names = [
                f"{p['name']}" + (f" ({p['code']})" if p.get("code") else "") + f"［{p.get('badge', '')}］"
                for p in jd_progs
            ]
            all_progs = m_progs + jm_progs + d_progs + jd_progs
            kws = [kw for p in all_progs for kw in p.get("keywords", [])]
            rules = "\n".join(f"- {r}" for r in u.get("special_rules", []))
            body_lines = [
                f"**{u['name']}（{u['id']} · {u.get('name_en', '')}）** {legacy}",
                f"- 校区与定位：{u.get('campus_note', '')}",
                f"- 本院直属硕士课程：{'；'.join(m_names) if m_names else '见跨院共建/联合招生项目'}",
            ]
            if jm_names:
                body_lines.append(f"- 实质招生 / 跨院共建硕士项目：{'；'.join(jm_names)}")
            body_lines.append(f"- 本院直属博士课程：{'；'.join(d_names) if d_names else '见跨院联招博士方向'}")
            if jd_names:
                body_lines.append(f"- 跨院联招博士项目：{'；'.join(jd_names)}")
            body_lines.extend([
                f"- 报考特别提醒：\n{rules}",
                f"- 官方网址：{c.get('website', '')} ｜ 办公地点：{c.get('address', '')}",
                f"- 官方联系邮箱：`{c.get('email', '')}` ｜ 电话：`{c.get('phone', '')}`",
            ])
            body = "\n".join(body_lines)
            chunks.append(Chunk(
                id=f"faculty#{u['id']}",
                title=f"{u['name']} ({u['id']}) 硕博专业与官方联系方式",
                text=body + "\n关键词：" + " ".join(kws + u.get("legacy_names", [])),
                kind="doc",
                source=c.get("programmes_url") or c.get("website", "https://grs.um.edu.mo/"),
                meta={"unit_id": u["id"], "clean_body": body, "source_tier": "official", "academic_year": "2027/2028"},
            ))
        return chunks

    def all_catalog_rows(self) -> List[Dict]:
        rows: List[Dict] = []
        for c in self.chunks:
            facs = c.meta.get("faculties") or ([c.meta["unit_id"]] if c.meta.get("unit_id") else [])
            kws = c.meta.get("keywords") or c.meta.get("similar") or c.meta.get("tags") or []
            rows.append({
                "entry_id": c.id,
                "source_tier": c.meta.get("source_tier", "official"),
                "academic_year": c.meta.get("academic_year", "2027/2028"),
                "category": c.kind,
                "degree": c.meta.get("degree", "all"),
                "faculties": ",".join(str(x) for x in facs),
                "title": c.title,
                "keywords": " | ".join(str(x) for x in kws),
                "content": c.answer or c.meta.get("clean_body") or c.text,
                "source_url": c.source or "",
                "image": c.meta.get("image", ""),
            })
        return rows

    def all_contact_rows(self) -> List[Dict]:
        rows: List[Dict[str, Any]] = []
        grs = self.general_contacts.get("grs")
        if grs:
            rows.append({
                "unit_id": grs.get("id", "GRS"),
                "sort_order": 0,
                "category": grs.get("group", "总院统筹与网申系统"),
                "name_zh": grs.get("name", "澳门大学研究生院"),
                "name_en": grs.get("name_en", "Graduate School"),
                "website": grs.get("website", "https://grs.um.edu.mo/"),
                "programmes_url": grs.get("apply_portal") or grs.get("programmes_url", ""),
                "email": grs.get("email", ""),
                "phone": grs.get("phone", ""),
                "address": grs.get("address", ""),
                "legacy_note": grs.get("scope", ""),
            })
        for idx, u in enumerate(self.units, start=1):
            c = u.get("contact", {})
            legacy = f"原属/关联：{', '.join(u['legacy_names'])}" if u.get("legacy_names") else (u.get("campus_note") or "")
            rows.append({
                "unit_id": u["id"],
                "sort_order": idx,
                "category": u.get("group", "学院与研究院"),
                "name_zh": u["name"],
                "name_en": u.get("name_en", ""),
                "website": c.get("website", ""),
                "programmes_url": c.get("programmes_url") or c.get("website", ""),
                "email": c.get("email", ""),
                "phone": c.get("phone", ""),
                "address": c.get("address", ""),
                "legacy_note": legacy,
            })
        return rows

    @staticmethod
    def _unit_progs(u: Dict, degree: str = "all") -> List[Dict]:
        if degree == "master":
            return u.get("master_programmes", []) + u.get("joint_master_programmes", [])
        if degree == "phd":
            return u.get("doctoral_programmes", []) + u.get("joint_doctoral_programmes", [])
        return (
            u.get("master_programmes", [])
            + u.get("joint_master_programmes", [])
            + u.get("doctoral_programmes", [])
            + u.get("joint_doctoral_programmes", [])
        )

    def search_units(self, q: str = "", degree: str = "all", include_hidden: bool = False) -> List[Dict]:
        from .config import settings
        active_ids = None if include_hidden else settings.active_unit_ids
        q = (q or "").strip().lower()
        base_units = self.units if active_ids is None else [u for u in self.units if u["id"].upper() in active_ids]
        pool = [u for u in base_units if self._unit_progs(u, degree)] if degree in ("master", "phd") else base_units
        if not q:
            return pool
        nq = self.normalize(q)
        scored = []
        for u in pool:
            progs = self._unit_progs(u, degree)
            hay = " ".join([
                u["id"], u["name"], u.get("name_en", ""), " ".join(u.get("legacy_names", [])),
                " ".join(
                    p["name"] + " " + str(p.get("code", "")) + " " + str(p.get("badge", "")) + " " + " ".join(p.get("keywords", []))
                    for p in progs
                ),
            ]).lower()
            nhay = self.normalize(hay)
            score = 0
            if q == u["id"].lower() or q == u["name"].lower():
                score += 20
            elif q in u["name"].lower():
                score += 6
            if q in hay or nq in nhay:
                score += 5
            for p in progs:
                matched = q in p["name"].lower() or any(q in kw.lower() or kw.lower() in q for kw in p.get("keywords", []))
                if matched:
                    score += 12 if p.get("kind") == "direct" or p.get("apply_unit") == u["id"] else 6
            if score > 0:
                scored.append((score, u))
        return [u for _, u in sorted(scored, key=lambda x: -x[0])]

    def detect_unit_in_query(self, query: str) -> Optional[Dict]:
        from .config import settings
        active_ids = settings.active_unit_ids
        low = query.lower()
        for u in sorted(self.units, key=lambda x: -len(x["name"])):
            uname = u["name"].lower()
            if uname == "理学院" and "管理学院" in low and "理学院" not in low.replace("管理学院", ""):
                pass
            elif uname in low or re.search(rf"(?<![a-z0-9]){re.escape(u['id'].lower())}(?![a-z0-9])", low):
                return u
            if any(len(leg) >= 3 and leg.lower() in low for leg in u.get("legacy_names", [])):
                return u
        prog_units = self.units if active_ids is None else [u for u in self.units if u["id"].upper() in active_ids]
        for u in prog_units:
            for p in self._unit_progs(u, "all"):
                if p.get("kind") == "joint" and p.get("apply_unit") != u["id"]:
                    continue
                if p.get("code") and p["code"].lower() in low:
                    return u
                if any(len(kw) >= 2 and kw.lower() in low for kw in p.get("keywords", [])):
                    return u
        return None

    @staticmethod
    def _split(text: str, max_len: int) -> List[str]:
        if len(text) <= max_len:
            return [text]
        parts, cur = [], ""
        for para in re.split(r"\n\s*\n", text):
            if cur and len(cur) + len(para) > max_len:
                parts.append(cur.strip())
                cur = ""
            cur += para + "\n\n"
        if cur.strip():
            parts.append(cur.strip())
        return parts

    def _tfidf(self, tokens: List[str]) -> Dict[str, float]:
        tf = Counter(tokens)
        return {w: (1.0 + math.log(c)) * self._faq_idf.get(w, 2.2) for w, c in tf.items()}

    @staticmethod
    def _degree_factor(norm_q: str, tags: List[str], item_degree: str = "all", user_degree: str = "all") -> float:
        ask_m, ask_p = "硕士" in norm_q, "博士" in norm_q
        if not ask_m and not ask_p:
            ask_m, ask_p = (user_degree == "master"), (user_degree == "phd")
        tag_m = "硕士" in tags or item_degree == "master"
        tag_p = "博士" in tags or item_degree == "phd"
        if ask_m and not ask_p and tag_p and not tag_m:
            return 0.65
        if ask_p and not ask_m and tag_m and not tag_p:
            return 0.65
        return 1.0

    def match_faq(self, query: str, degree: str = "all", faculty: str = "") -> Tuple[Optional[Chunk], float]:
        cleaned = FILLER_PREFIX_RE.sub("", query.strip()) or query
        norm_q = self.normalize(cleaned)
        q = self._tfidf(self.tokenize(cleaned))
        best, best_score = None, 0.0
        for faq, vecs in zip(self.faqs, self._faq_vecs):
            meta = faq.meta
            s = max((_cosine(q, v) for v in vecs), default=0.0)
            s *= self._degree_factor(norm_q, meta.get("tags", []), meta.get("degree", "all"), degree)
            if faculty and faculty in meta.get("faculties", []):
                s *= 1.08
            if s > best_score:
                best, best_score = faq, s
        return best, best_score

    def search(self, query: str, k: int = 4, faculty: str = "") -> List[Tuple[Chunk, float]]:
        if not self._bm25 or not self.chunks:
            return []
        scores = self._bm25.scores(self.tokenize(query))
        for i, c in enumerate(self.chunks):
            if c.meta.get("source_tier") == "official" and scores[i] > 0:
                scores[i] *= 1.08
            if faculty and (c.meta.get("unit_id") == faculty or faculty in c.meta.get("faculties", [])):
                scores[i] *= 1.25
        ranked = sorted(range(len(scores)), key=lambda i: -scores[i])[:k]
        return [(self.chunks[i], scores[i]) for i in ranked if scores[i] > 0]

    async def hybrid_search(self, query: str, k: int = 4, faculty: str = "") -> List[Tuple[Chunk, float]]:
        from . import llm
        from .config import settings

        bm = self.search(query, k=max(k * 3, 10), faculty=faculty)
        if not settings.embed_enabled:
            return bm[:k]
        try:
            if self._emb is None:
                self._emb = await llm.embed([f"{c.title}\n{c.text}" for c in self.chunks])
            qv = (await llm.embed([query]))[0]
        except Exception as e:
            log.warning("向量检索失败，降级为 BM25：%s", e)
            return bm[:k]
        sims = [_vec_cos(qv, v) for v in self._emb]
        vec_rank = sorted(range(len(sims)), key=lambda i: -sims[i])[: max(k * 3, 10)]
        bm_score = {c.id: s for c, s in bm}
        rrf: Dict[int, float] = {}
        id2idx = {c.id: i for i, c in enumerate(self.chunks)}
        for r, (c, _) in enumerate(bm):
            rrf[id2idx[c.id]] = rrf.get(id2idx[c.id], 0) + 1 / (60 + r)
        for r, i in enumerate(vec_rank):
            rrf[i] = rrf.get(i, 0) + 1 / (60 + r)
        top = sorted(rrf, key=lambda i: -rrf[i])[:k]
        return [(self.chunks[i], bm_score.get(self.chunks[i].id, sims[i] * 10)) for i in top]

    def hot_questions(self, n: int = 6) -> List[str]:
        hot = [f.title for f in self.faqs if f.meta.get("hot")]
        return (hot or [f.title for f in self.faqs])[:n]

    def related(self, query: str, exclude: Optional[str] = None, n: int = 3) -> List[str]:
        q = self._tfidf(self.tokenize(query))
        scored = sorted(
            ((max(_cosine(q, v) for v in vecs), f.title) for f, vecs in zip(self.faqs, self._faq_vecs) if f.id != exclude),
            reverse=True,
        )
        return [t for s, t in scored[:n] if s > 0.15]
