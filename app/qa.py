"""问答主流程：四语支持 + 硕博/院系分流 + 图文卡片直答 + 双轨顾问式 RAG + 官方联系卡返回。"""
from __future__ import annotations

import logging
import re
import time
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

from . import llm, prompts
from .config import settings
from .retriever import Chunk, FILLER_PREFIX_RE, KnowledgeBase
from .storage import Store

log = logging.getLogger(__name__)

SMALL_TALK_PATTERNS = [
    ("greeting", re.compile(r"^(你好|您好|哈喽|在吗|在不在|有人吗|hi|hello|hey|嗨|olá|ola|bom dia|boa tarde)[\s!！~～。.？?呀啊]*$", re.I)),
    ("thanks", re.compile(r"^(谢谢|謝謝|多谢|多謝|感谢|好的谢谢|唔該|thx|thanks|thank you|obrigado|obrigada)[\s!！~～。.你啦啊]*$", re.I)),
    ("bye", re.compile(r"^(再见|再見|拜拜|bye|goodbye|adeus|até logo|回头见)[\s!！~～。.]*$", re.I)),
]
GHOSTWRITE_RE = re.compile(r"(帮我写|代写|帮写|造假|编造|幫我寫|代寫).*(个人陈述|研究计划|推荐信|文书|简历|ps|rp|cv)", re.I)
SUBJECTIVE_ONLY_RE = re.compile(
    r"(帮我选专业|帮我定位|帮我评估|录我的概率|录取概率|能录上吗|能录吗|稳不稳|希望大不大|希望大吗|哪个专业更好就业|哪个专业好找工作|哪个更容易录|哪个更好录)",
    re.I,
)
CONCRETE_FACT_RE = re.compile(
    r"(均分|gpa|绩点|\d{2,3}\s*分|[234]\.\d|c\+|六级|四级|cet|雅思|ielts|托福|toefl|"
    r"人工智能|\bai\b|计算机|数据科学|金融科技|机电|土木|机器人|微电子|创新材料|材料|海岸|软件|自动化|电子|通信|数学|统计|"
    r"跨考|跨专业|应届|往届|双非|985|211|信息学院|信息科学|\bfic\b|工学院|\bfeg\b|协同创新|\biaibs\b|\bcds\b|"
    r"第一志愿|第二志愿|一志愿|二志愿|学费|学制|课程|方向|推荐信|网申|报名|博士|phd)",
    re.I,
)
TOPIC_ANCHOR_PATTERNS: List[Tuple[re.Pattern, str]] = [
    (re.compile(r"(数据科学|data\s*science|\bcds\b|msabdts)", re.I), "数据科学硕士 CDS"),
    (re.compile(r"(人工智能|artificial\s*intelligence|\bai\b)", re.I), "人工智能硕士 FIC"),
    (re.compile(r"(计算机科学|computer\s*science)", re.I), "计算机科学硕士 FIC"),
    (re.compile(r"(金融科技|fintech)", re.I), "金融科技硕士 FIC"),
    (re.compile(r"(机电工程|electromechanical)", re.I), "机电工程硕士 FEG"),
    (re.compile(r"(土木工程|civil\s*engineering)", re.I), "土木工程硕士 FEG"),
    (re.compile(r"(机器人|自主系统|robotics)", re.I), "机器人与自主系统硕士 FEG"),
    (re.compile(r"(创新材料|materials)", re.I), "创新材料硕士 FEG"),
    (re.compile(r"(海岸|环境与安全|coastal)", re.I), "海岸环境与安全工程硕士 FEG"),
    (re.compile(r"(微电子|microelectronics|\bime\b|\bamsv\b)", re.I), "微电子硕士"),
    (re.compile(r"(信息学院|信息科学及计算学院|\bfic\b)", re.I), "信息科学及计算学院 FIC"),
    (re.compile(r"(工学院|\bfeg\b)", re.I), "工学院 FEG"),
    (re.compile(r"(博士|\bphd\b|doctoral)", re.I), "博士 PhD"),
    (re.compile(r"(第二志愿|双志愿|两个志愿)", re.I), "第一志愿与第二志愿"),
    (re.compile(r"(推荐信|推荐人|reference)", re.I), "推荐信"),
    (re.compile(r"(宿舍|住宿|\bpgh\b)", re.I), "研究生宿舍 PGH"),
    (re.compile(r"(逗留|d签|体检)", re.I), "逗留D签注与体检"),
]
FOLLOWUP_CUE_RE = re.compile(
    r"(^(那|那么|另外|还有|请问那|如果|要是)|它|这个专业|该专业|这门课|本专业|这两个|这俩|上面那个|刚才那个|呢[？?]?$)",
    re.I,
)
FOLLOWUP_ATTR_RE = re.compile(
    r"(跨专业|跨考|编程|学费|多少钱|学制|几年|六级|四级|雅思|托福|英语|均分|gpa|门槛|要求|课程|方向|面试|笔试|截止|什么时候|能录|稳不稳)",
    re.I,
)
BARE_SUBJECTIVE_REPLY = (
    "由于澳大研究生采取择优综合审理，我无法直接预测个人录取概率或替你拍板选专业。\n\n"
    "你可以告诉我你的**目标专业（如人工智能、数据科学、机电工程等）、本科均分/GPA 或英语成绩（六级/雅思）**，"
    "我可以先帮你逐项核对**官方最低报名门槛**并客观对比专业课程差异；如果想交流具体的就读体验，也欢迎点击下方**答疑留言板**提问。"
)
OTHER_UNI_RE = re.compile(r"(香港大学|港大|香港中文大学|港中文|港科大|港城大|港理工|澳门科技大学|澳科大|澳门城市大学|澳城大)")
UM_RE = re.compile(r"(澳门大学|澳大|澳門大學|\bum\b|universidade de macau|university of macau)", re.I)

UM_FUNC_DEPARTMENTS: List[Tuple[re.Pattern, Dict[str, str]]] = [
    (
        re.compile(r"(学费|报名费|留位费|缴费|支付|分期|退费|退款|账单|电汇|汇款|debit\s*note|tuition|fee|payment)", re.I),
        {
            "id": "FO",
            "name": "澳门大学财务部（Finance Office, FO）",
            "role": "学费账单、分期缴付、留位费抵扣与汇款查询",
            "email": "fo@um.edu.mo",
            "phone": "+853 8822 8349 / 8054",
            "website": "https://fo.um.edu.mo/",
        },
    ),
    (
        re.compile(r"(宿舍|住宿|床位|pgh|单人间|双人间|宿费|房租|舍堂|横琴住宿|accommodation|hostel|dorm)", re.I),
        {
            "id": "SRS",
            "name": "学生资源处（研究生宿舍事务 SRS）",
            "role": "研究生宿舍（PGH）申请、床位分配与住宿收费标准",
            "email": "sao.pgh@um.edu.mo",
            "phone": "+853 8822 2660",
            "website": "https://srs.sao.um.edu.mo/",
        },
    ),
    (
        re.compile(r"(逗留|d签|签注|签证|体检|疫苗|保险|报到|迎新|学生证|visa|medical\s*check)", re.I),
        {
            "id": "SAO",
            "name": "学生事务部（SAO）",
            "role": "非本地新生签证/逗留许可协助、医疗保险与迎新事务",
            "email": "sao@um.edu.mo",
            "phone": "+853 8822 4901",
            "website": "https://sao.um.edu.mo/",
        },
    ),
]

_S2T = str.maketrans(
    "澳门大学硕士课程申请报名时间轮次第一二期准备材料身份证户口簿证件照成绩单毕业学位在读证明英语能力推荐信人资料"
    "审核录取结果缴纳费元港币参考编号系统登录注册填写选择志愿人工智能计算机数据科学信息工理医设计商管法社教协同"
    "创新微电子中华药横琴粤深度合作区办学点住宿舍奖助金导师套磁面试留位签注认证应往届联络邮箱电话请与及或无须必须"
    "上传个文件超过格式页检核对确认声明问题暂时找到记录补充联系网专师长姐刚发收还没怎么几多少哪里这那为什会可",
    "澳門大學碩士課程申請報名時間輪次第一二期準備材料身份證戶口簿證件照成績單畢業學位在讀證明英語能力推薦信人資料"
    "審核錄取結果繳納費元港幣參考編號系統登錄註冊填寫選擇志願人工智能計算機數據科學信息工理醫設計商管法社教協同"
    "創新微電子中華藥橫琴粵深度合作區辦學點住宿舍獎助金導師套磁面試留位簽注認證應往屆聯絡郵箱電話請與及或無須必須"
    "上載個文件超過格式頁檢核對確認聲明問題暫時找到記錄補充聯繫網專師長姐剛發收還沒怎麼幾多少哪裡這那為什會可",
)


def _offline_localize(text: str, lang: str) -> str:
    if lang == "zh-HK":
        return text.translate(_S2T)
    if lang in prompts.OFFLINE_LANG_NOTICE:
        return prompts.OFFLINE_LANG_NOTICE[lang] + text
    return text


def _sources(chunks: List[Chunk]) -> List[Dict[str, str]]:
    seen, out = set(), []
    for c in chunks:
        key = (c.title, c.source)
        if key not in seen:
            seen.add(key)
            out.append({
                "title": c.title,
                "url": c.source,
                "tier": c.meta.get("source_tier", "official"),
            })
    return out


class QAService:
    def __init__(self, kb: KnowledgeBase, store: Store):
        self.kb = kb
        self.store = store

    async def ask(
        self,
        question: str,
        session_id: str = "",
        channel: str = "web",
        history: Optional[List[Dict[str, str]]] = None,
        lang: str = "zh-CN",
        degree: str = "master",
        faculty: str = "",
        programme: str = "",
        quick_pick: bool = False,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        lang = prompts.normalize_lang(lang)
        degree = degree if degree in ("master", "phd", "all") else "master"
        faculty = (faculty or "").strip().upper()
        programme = (programme or "").strip()[:120]
        q = re.sub(r"\s+", " ", question or "").strip()[: settings.max_question_len]
        if not q:
            raise ValueError("问题不能为空")
        try:
            res = await self._answer(
                q, history or [], lang=lang, degree=degree, faculty=faculty,
                programme=programme, quick_pick=quick_pick, channel=channel,
            )
        except Exception:
            log.exception("回答失败")
            res = self._pack(prompts.fallback(settings.human_contact, lang), "error")

        unit = self.kb.unit_map.get(faculty) or self.kb.detect_unit_in_query(q)
        res["contact_card"] = self._make_contact_card(unit, q)
        res["llm_enabled"] = settings.llm_enabled and self.store.can_use_llm(settings.monthly_llm_budget_cny)
        res["answer"] = res["answer"].replace("「", "“").replace("」", "”")

        latency = int((time.perf_counter() - t0) * 1000)
        res["qa_id"] = self.store.log_qa(
            channel=channel, session_id=session_id, question=q, answer=res["answer"], mode=res["mode"],
            top_score=res.pop("top_score", 0.0), faq_id=res.pop("faq_id", None), sources=res["sources"],
            latency_ms=latency,
        )
        res["latency_ms"] = latency
        return res

    async def ask_stream(
        self,
        question: str,
        session_id: str = "",
        channel: str = "web",
        history: Optional[List[Dict[str, str]]] = None,
        lang: str = "zh-CN",
        degree: str = "master",
        faculty: str = "",
        programme: str = "",
        quick_pick: bool = False,
    ) -> AsyncIterator[Tuple[str, Dict[str, Any]]]:
        """SSE 流式打字机问答：预设气泡毫秒级直出，手动具体提问走 DeepSeek 结构化事实推理。"""
        t0 = time.perf_counter()
        lang = prompts.normalize_lang(lang)
        degree = degree if degree in ("master", "phd", "all") else "master"
        faculty = (faculty or "").strip().upper()
        programme = (programme or "").strip()[:120]
        q = re.sub(r"\s+", " ", question or "").strip()[: settings.max_question_len]
        if not q:
            raise ValueError("问题不能为空")

        hist = history or []
        hot_qs = prompts.HOT_QUESTIONS_I18N.get(lang, prompts.HOT_QUESTIONS_I18N["zh-CN"])
        llm_ready = settings.llm_enabled and self.store.can_use_llm(settings.monthly_llm_budget_cny)
        recent_user_text = " ".join(h.get("content", "") for h in hist if h.get("role") == "user")[-300:]

        # 1. 闲聊、防刷红线、纯空泛算命、快捷气泡点击（中文）或未开启/超额模式：直接走毫秒级同步直出
        is_smalltalk = any(pat.match(q) for _, pat in SMALL_TALK_PATTERNS)
        is_bare_subjective = bool(
            SUBJECTIVE_ONLY_RE.search(q) and not CONCRETE_FACT_RE.search(f"{recent_user_text} {q}")
        )
        is_guardrail = bool(
            GHOSTWRITE_RE.search(q) or (OTHER_UNI_RE.search(q) and not UM_RE.search(q)) or is_bare_subjective
        )
        faq, faq_score = self.kb.match_faq(q, degree=degree, faculty=faculty)
        use_instant_card = self._should_use_instant_faq(
            q, faq, faq_score, lang=lang, llm_ready=llm_ready, quick_pick=quick_pick, channel=channel, hot_qs=hot_qs
        )

        if is_smalltalk or is_guardrail or use_instant_card or not llm_ready:
            res = await self.ask(
                q, session_id=session_id, channel=channel, history=hist,
                lang=lang, degree=degree, faculty=faculty, programme=programme, quick_pick=quick_pick,
            )
            ans_text = res.pop("answer", "")
            if ans_text:
                yield "delta", {"delta": ans_text}
            yield "done", res
            return

        # 2. 需要走 DeepSeek 流式生成（含英/葡快捷卡片翻译，或所有用户手动输入的具体提问/对比/门槛核对）
        if faq and lang in ("en", "pt") and self._should_use_instant_faq(
            q, faq, faq_score, lang="zh-CN", llm_ready=llm_ready, quick_pick=quick_pick, channel=channel, hot_qs=hot_qs
        ):
            chunks: List[Chunk] = [faq]
            top_score = faq_score
            mode_label = "faq"
            faq_id_val: Optional[str] = faq.id
        else:
            chunks, top_score, has_db_hit = await self._prepare_rag_chunks(
                q, hist, faculty=faculty, programme=programme, faq=faq, faq_score=faq_score
            )
            mode_label = "rag"
            faq_id_val = None
            if not has_db_hit or not chunks:
                fb_res = self._fallback(q, top_score, lang)
                ans_text = fb_res.pop("answer", "")
                unit = self.kb.unit_map.get(faculty) or self.kb.detect_unit_in_query(q)
                latency = int((time.perf_counter() - t0) * 1000)
                qa_id = self.store.log_qa(
                    channel=channel, session_id=session_id, question=q, answer=ans_text, mode="fallback",
                    top_score=top_score, faq_id=None, sources=[], latency_ms=latency,
                )
                yield "delta", {"delta": ans_text}
                yield "done", {
                    "qa_id": qa_id,
                    "mode": "fallback",
                    "image": "",
                    "sources": [],
                    "suggestions": fb_res["suggestions"],
                    "contact_card": self._make_contact_card(unit, q),
                    "llm_enabled": llm_ready,
                    "latency_ms": latency,
                }
                return

        msgs = self._build_messages(q, chunks, hist, lang, degree, faculty, programme)
        buf = ""
        flushed_prefix = False
        full_parts: List[str] = []
        usage_info: Optional[Dict[str, int]] = None

        try:
            async for delta, u in llm.stream_chat_with_usage(msgs):
                if u is not None:
                    usage_info = u
                if not delta:
                    continue
                clean_d = delta.replace("「", "“").replace("」", "”")
                full_parts.append(clean_d)
                if not flushed_prefix:
                    buf += clean_d
                    if len(buf) >= 14:
                        if "NO_ANSWER" in buf:
                            break
                        flushed_prefix = True
                        yield "delta", {"delta": buf}
                        buf = ""
                else:
                    yield "delta", {"delta": clean_d}
        except llm.LLMError as e:
            log.warning("流式 LLM 调用失败，无缝降级为卡片/抽取回答：%s", e)
            if not flushed_prefix:
                res = await self._offline_fallback_pack(q, faq, faq_score, lang, degree, faculty)
                unit = self.kb.unit_map.get(faculty) or self.kb.detect_unit_in_query(q)
                res["contact_card"] = self._make_contact_card(unit, q)
                res["llm_enabled"] = False
                ans_text = res.pop("answer", "")
                latency = int((time.perf_counter() - t0) * 1000)
                res["qa_id"] = self.store.log_qa(
                    channel=channel, session_id=session_id, question=q, answer=ans_text, mode=res["mode"],
                    top_score=res.pop("top_score", 0.0), faq_id=res.pop("faq_id", None), sources=res["sources"],
                    latency_ms=latency,
                )
                res["latency_ms"] = latency
                if ans_text:
                    yield "delta", {"delta": ans_text}
                yield "done", res
                return

        if usage_info:
            self.store.record_llm_usage(
                prompt_tokens=usage_info["prompt_tokens"],
                completion_tokens=usage_info["completion_tokens"],
                cache_hit_tokens=usage_info["cache_hit_tokens"],
                input_price_per_1m=settings.llm_input_price_per_1m,
                output_price_per_1m=settings.llm_output_price_per_1m,
            )

        full_text = "".join(full_parts).strip()
        if "NO_ANSWER" in full_text or not full_text:
            fb_res = self._fallback(q, top_score, lang)
            ans_text = fb_res.pop("answer", "")
            mode_label = "fallback"
            sources_list: List[Dict[str, str]] = []
            img = ""
            sugs = fb_res["suggestions"]
            yield "delta", {"delta": ans_text}
        else:
            if not flushed_prefix and buf:
                yield "delta", {"delta": buf}
            ans_text = full_text
            sources_list = _sources(chunks[:4])
            img = self._pick_chunk_image(q, chunks, faq, faq_score)
            sugs = self.kb.related(q, exclude=faq_id_val) if lang == "zh-CN" else hot_qs[:3]

        unit = self.kb.unit_map.get(faculty) or self.kb.detect_unit_in_query(q)
        latency = int((time.perf_counter() - t0) * 1000)
        qa_id = self.store.log_qa(
            channel=channel, session_id=session_id, question=q, answer=ans_text, mode=mode_label,
            top_score=top_score, faq_id=faq_id_val, sources=sources_list, latency_ms=latency,
        )
        yield "done", {
            "qa_id": qa_id,
            "mode": mode_label,
            "image": img,
            "sources": sources_list,
            "suggestions": sugs,
            "contact_card": self._make_contact_card(unit, q),
            "llm_enabled": settings.llm_enabled and self.store.can_use_llm(settings.monthly_llm_budget_cny),
            "latency_ms": latency,
        }

    async def _offline_fallback_pack(
        self, q: str, faq: Optional[Chunk], faq_score: float, lang: str, degree: str, faculty: str
    ) -> Dict[str, Any]:
        hot_qs = prompts.HOT_QUESTIONS_I18N.get(lang, prompts.HOT_QUESTIONS_I18N["zh-CN"])
        if faq and faq_score >= settings.faq_direct_threshold:
            ans = faq.answer if lang == "zh-CN" else _offline_localize(faq.answer, lang)
            sugs = self.kb.related(q, exclude=faq.id) if lang == "zh-CN" else hot_qs[:3]
            return self._pack(ans, "faq", [faq], top_score=faq_score, faq_id=faq.id,
                              image=faq.meta.get("image", ""), suggestions=sugs)
        hits = await self.kb.hybrid_search(q, k=settings.top_k, faculty=faculty)
        top_score = hits[0][1] if hits else 0.0
        if not hits or top_score < settings.retrieval_min_score:
            return self._fallback(q, top_score, lang)
        return self._extractive(q, hits, faq_score, lang)

    def _make_contact_card(self, unit: Optional[Dict], query: str = "") -> Dict[str, Any]:
        grs = self.kb.general_contacts.get("grs", {})
        grs_dept = {
            "id": "GRS",
            "name": grs.get("name", "澳门大学研究生院（GRS）"),
            "role": "全校硕博招生政策、网申系统、成绩单与录取手续核实",
            "email": grs.get("email", "gradschool@um.edu.mo"),
            "phone": grs.get("phone", "+853 8822 4898"),
            "website": grs.get("website", "https://grs.um.edu.mo/"),
        }
        departments: List[Dict[str, str]] = []
        seen_ids = set()

        if unit:
            c = unit.get("contact", {})
            uid = unit["id"]
            seen_ids.add(uid)
            departments.append({
                "id": uid,
                "name": f"{unit['name']}（{uid}）",
                "role": "学院/研究院课程详情、笔面试与院系咨询",
                "email": c.get("email", ""),
                "phone": c.get("phone", ""),
                "website": c.get("website", ""),
            })

        for pat, dept in UM_FUNC_DEPARTMENTS:
            if pat.search(query or "") and dept["id"] not in seen_ids:
                seen_ids.add(dept["id"])
                departments.append(dict(dept))

        if "GRS" not in seen_ids:
            departments.append(grs_dept)

        card: Dict[str, Any] = {
            "grs": {
                "name": grs_dept["name"],
                "email": grs_dept["email"],
                "phone": grs_dept["phone"],
                "website": grs_dept["website"],
            },
            "departments": departments[:3],
        }
        if unit:
            c = unit.get("contact", {})
            card["unit"] = {
                "id": unit["id"],
                "name": unit["name"],
                "name_en": unit.get("name_en", ""),
                "email": c.get("email", ""),
                "phone": c.get("phone", ""),
                "website": c.get("website", ""),
                "campus_note": unit.get("campus_note", ""),
            }
        return card

    def _should_use_instant_faq(
        self,
        q: str,
        faq: Optional[Chunk],
        faq_score: float,
        *,
        lang: str,
        llm_ready: bool,
        quick_pick: bool,
        channel: str,
        hot_qs: List[str],
    ) -> bool:
        if not faq:
            return False
        if not llm_ready:
            return faq_score >= settings.faq_direct_threshold
        if lang in ("en", "pt"):
            return False
        if quick_pick or channel == "wechat":
            return faq_score >= settings.faq_direct_threshold
        norm_q = re.sub(r"[\s？?。.!！，,、()（）]", "", q)
        norm_title = re.sub(r"[\s？?。.!！，,、()（）]", "", faq.title)
        return norm_q == norm_title or q in hot_qs

    def _resolve_retrieval_query(self, q: str, history: List[Dict[str, str]], programme: str = "") -> str:
        has_own_anchor = any(pat.search(q) for pat, _ in TOPIC_ANCHOR_PATTERNS)
        carry_terms: List[str] = []
        if programme and (not has_own_anchor or re.search(r"(这个专业|该专业|这门课|本专业)", q)):
            carry_terms.append(programme)
        if not has_own_anchor and history and (
            FOLLOWUP_CUE_RE.search(q) or (len(q) <= 26 and FOLLOWUP_ATTR_RE.search(q))
        ):
            user_turns = [h.get("content", "") for h in history if h.get("role") == "user"][-3:]
            for prev in reversed(user_turns):
                matched = [label for pat, label in TOPIC_ANCHOR_PATTERNS if pat.search(prev)]
                if matched:
                    carry_terms.extend(matched[:2])
                    break
                if len(q) <= 16 and prev:
                    carry_terms.append(prev[:40])
                    break
        if carry_terms:
            prefix = " ".join(dict.fromkeys(carry_terms))
            return f"{prefix} {q}"
        return q

    async def _prepare_rag_chunks(
        self,
        q: str,
        history: List[Dict[str, str]],
        *,
        faculty: str,
        programme: str,
        faq: Optional[Chunk],
        faq_score: float,
    ) -> Tuple[List[Chunk], float, bool]:
        retrieval_q = self._resolve_retrieval_query(q, history, programme)
        hits = await self.kb.hybrid_search(retrieval_q, k=max(settings.top_k, 5), faculty=faculty)
        top_score = hits[0][1] if hits else 0.0
        chunks: List[Chunk] = [c for c, _ in hits]
        if faq and faq_score >= 0.34 and faq not in chunks:
            chunks.insert(0, faq)

        def ensure_chunk(cid: str) -> None:
            if any(c.id == cid for c in chunks):
                return
            target = next((c for c in self.kb.faqs if c.id == cid), None) or next(
                (c for c in self.kb.chunks if c.id == cid), None
            )
            if target is not None:
                chunks.append(target)

        if re.search(r"(数据科学|data\s*science|\bcds\b|msabdts)", retrieval_q, re.I):
            ensure_chunk("data-science-msc")
        if faculty == "FIC" or re.search(r"(人工智能|\bai\b|计算机|金融科技|信息学院|信息科学|\bfic\b)", retrieval_q, re.I):
            ensure_chunk("faculty#FIC")
        if faculty == "FEG" or re.search(r"(机电|土木|机器人|创新材料|海岸|工学院|\bfeg\b)", retrieval_q, re.I):
            ensure_chunk("faculty#FEG")
        if faculty and faculty in self.kb.unit_map:
            ensure_chunk(f"faculty#{faculty}")
        if re.search(r"(均分|gpa|绩点|\d{2,3}\s*分|[234]\.\d|c\+|能录|稳不稳|希望大)", retrieval_q, re.I):
            ensure_chunk("gpa-background")
        if re.search(r"(六级|四级|cet|雅思|ielts|托福|toefl|英语)", retrieval_q, re.I):
            ensure_chunk("english-requirement")
        if re.search(r"(学费|多少钱|tuition)", retrieval_q, re.I):
            ensure_chunk("tuition-fee")
        if re.search(r"(第二志愿|二志愿|双志愿|志愿搭配)", retrieval_q, re.I):
            ensure_chunk("second-choice-strategy")
        if re.search(r"(补交|补件|传错|填错|漏传|修改材料|改材料|材料有误|材料有错|不回邮件|没回邮件)", retrieval_q, re.I):
            ensure_chunk("supplement-or-amend-documents")

        trimmed = chunks[:6]
        cov0 = self._query_coverage(retrieval_q, trimmed[0]) if trimmed else 0.0
        union_cov = self._union_query_coverage(retrieval_q, trimmed[:4]) if trimmed else 0.0
        has_db_hit = (
            bool(faq and faq_score >= settings.faq_direct_threshold)
            or (bool(trimmed) and top_score >= settings.retrieval_min_score and (cov0 >= 0.35 or union_cov >= 0.48))
            or (bool(trimmed) and bool(CONCRETE_FACT_RE.search(retrieval_q)) and union_cov >= 0.45 and top_score >= 3.2)
        )
        return trimmed, top_score, has_db_hit

    def _pick_chunk_image(self, q: str, chunks: List[Chunk], faq: Optional[Chunk], faq_score: float) -> str:
        if not chunks:
            return ""
        first_img = chunks[0].meta.get("image", "")
        if not first_img:
            return ""
        if (faq and chunks[0].id == faq.id and faq_score >= 0.45) or self._query_coverage(q, chunks[0]) >= 0.38:
            return first_img
        return ""

    async def _answer(
        self,
        q: str,
        history: List[Dict[str, str]],
        lang: str,
        degree: str,
        faculty: str,
        programme: str = "",
        quick_pick: bool = False,
        channel: str = "web",
    ) -> Dict[str, Any]:
        hot_qs = prompts.HOT_QUESTIONS_I18N.get(lang, prompts.HOT_QUESTIONS_I18N["zh-CN"])
        llm_ready = settings.llm_enabled and self.store.can_use_llm(settings.monthly_llm_budget_cny)
        recent_user_text = " ".join(h.get("content", "") for h in history if h.get("role") == "user")[-300:]

        for kind, pat in SMALL_TALK_PATTERNS:
            if pat.match(q):
                msg = prompts.SMALL_TALK_I18N[kind].get(lang, prompts.SMALL_TALK[kind])
                return self._pack(msg, "smalltalk", suggestions=hot_qs[:4])
        if GHOSTWRITE_RE.search(q):
            return self._pack(
                _offline_localize("抱歉，本系统遵循学术诚信规范，不提供申请文书代写或编造服务。\n你可查询“硕士需要上传哪些申请材料”了解官方文件规格要求。", lang),
                "fallback", suggestions=hot_qs[:3],
            )
        if OTHER_UNI_RE.search(q) and not UM_RE.search(q):
            return self._pack(
                _offline_localize("抱歉，本助手仅面向**澳门大学（UM）**研究生招生答疑，暂未收录其他院校数据。", lang),
                "fallback", suggestions=hot_qs[:3],
            )

        if SUBJECTIVE_ONLY_RE.search(q):
            has_facts = bool(CONCRETE_FACT_RE.search(f"{recent_user_text} {q}"))
            if not has_facts:
                return self._pack(_offline_localize(BARE_SUBJECTIVE_REPLY, lang), "fallback", suggestions=hot_qs[:3])
            if not llm_ready:
                gpa_faq = next((f for f in self.kb.faqs if f.id == "gpa-background"), None)
                if gpa_faq and re.search(r"(均分|gpa|绩点|双非|985|211|背景|录)", q, re.I):
                    ans = gpa_faq.answer if lang == "zh-CN" else _offline_localize(gpa_faq.answer, lang)
                    return self._pack(ans, "faq", [gpa_faq], top_score=0.8, faq_id=gpa_faq.id, suggestions=hot_qs[:3])
                return self._pack(_offline_localize(BARE_SUBJECTIVE_REPLY, lang), "fallback", suggestions=hot_qs[:3])

        faq, faq_score = self.kb.match_faq(q, degree=degree, faculty=faculty)
        use_instant_card = self._should_use_instant_faq(
            q, faq, faq_score, lang=lang, llm_ready=llm_ready, quick_pick=quick_pick, channel=channel, hot_qs=hot_qs
        )
        if faq and (use_instant_card or (lang in ("en", "pt") and self._should_use_instant_faq(
            q, faq, faq_score, lang="zh-CN", llm_ready=llm_ready, quick_pick=quick_pick, channel=channel, hot_qs=hot_qs
        ))):
            img = faq.meta.get("image", "")
            if lang in ("en", "pt") and llm_ready:
                try:
                    translated, u = await llm.chat_with_usage(
                        self._build_messages(q, [faq], history, lang, degree, faculty, programme)
                    )
                    self.store.record_llm_usage(
                        prompt_tokens=u["prompt_tokens"],
                        completion_tokens=u["completion_tokens"],
                        cache_hit_tokens=u["cache_hit_tokens"],
                        input_price_per_1m=settings.llm_input_price_per_1m,
                        output_price_per_1m=settings.llm_output_price_per_1m,
                    )
                    if "NO_ANSWER" not in translated:
                        return self._pack(translated, "faq", [faq], top_score=faq_score, faq_id=faq.id,
                                          image=img, suggestions=hot_qs[:3])
                except llm.LLMError:
                    pass
            ans = faq.answer if lang == "zh-CN" else _offline_localize(faq.answer, lang)
            sugs = self.kb.related(q, exclude=faq.id) if lang == "zh-CN" else hot_qs[:3]
            return self._pack(ans, "faq", [faq], top_score=faq_score, faq_id=faq.id, image=img, suggestions=sugs)

        chunks, top_score, has_db_hit = await self._prepare_rag_chunks(
            q, history, faculty=faculty, programme=programme, faq=faq, faq_score=faq_score
        )
        if not has_db_hit or not chunks:
            return self._fallback(q, top_score, lang)

        if llm_ready:
            try:
                text, u = await llm.chat_with_usage(
                    self._build_messages(q, chunks, history, lang, degree, faculty, programme)
                )
                self.store.record_llm_usage(
                    prompt_tokens=u["prompt_tokens"],
                    completion_tokens=u["completion_tokens"],
                    cache_hit_tokens=u["cache_hit_tokens"],
                    input_price_per_1m=settings.llm_input_price_per_1m,
                    output_price_per_1m=settings.llm_output_price_per_1m,
                )
            except llm.LLMError as e:
                log.warning("LLM 调用失败，降级为抽取式回答：%s", e)
            else:
                if "NO_ANSWER" in text:
                    return self._fallback(q, top_score, lang)
                img = self._pick_chunk_image(q, chunks, faq, faq_score)
                return self._pack(text, "rag", chunks[:4], top_score=top_score, image=img,
                                  suggestions=self.kb.related(q) if lang == "zh-CN" else hot_qs[:3])

        if faq and faq_score >= settings.faq_direct_threshold:
            ans = faq.answer if lang == "zh-CN" else _offline_localize(faq.answer, lang)
            sugs = self.kb.related(q, exclude=faq.id) if lang == "zh-CN" else hot_qs[:3]
            return self._pack(
                ans, "faq", [faq], top_score=faq_score, faq_id=faq.id,
                image=faq.meta.get("image", ""), suggestions=sugs,
            )

        hits = await self.kb.hybrid_search(self._resolve_retrieval_query(q, history, programme), k=settings.top_k, faculty=faculty)
        if not hits or top_score < settings.retrieval_min_score:
            return self._fallback(q, top_score, lang)
        return self._extractive(q, hits, faq_score, lang)

    def _build_messages(
        self, q: str, chunks: List[Chunk], history: List[Dict[str, str]], lang: str, degree: str, faculty: str, programme: str = ""
    ) -> List[Dict[str, str]]:
        ctx = "\n\n".join(
            f"[{i}] [{'官网政策' if c.meta.get('source_tier') == 'official' else '网申指引'}] "
            f"标题：{c.title}\n内容：{c.answer or c.meta.get('clean_body') or c.text}"
            for i, c in enumerate(chunks, 1)
        )
        sys_prompt = prompts.SYSTEM_PROMPT.format(
            lang_rule=prompts.LANG_INSTRUCTION.get(lang, prompts.LANG_INSTRUCTION["zh-CN"])
        )
        deg_label = {"master": "硕士 (Master)", "phd": "博士 (Doctoral)", "all": "硕博通用"}.get(degree, "硕士")
        fac_label = self.kb.unit_map[faculty]["name"] if faculty in self.kb.unit_map else "未限定学院"
        prog_label = programme or "未限定具体专业"
        msgs = [{"role": "system", "content": sys_prompt}]
        for h in history[-6:]:
            if h.get("role") in ("user", "assistant") and h.get("content"):
                msgs.append({"role": h["role"], "content": str(h["content"])[:500]})
        msgs.append({
            "role": "user",
            "content": prompts.CONTEXT_TEMPLATE.format(
                degree_label=deg_label, faculty_label=fac_label, programme_label=prog_label, context=ctx, question=q
            ),
        })
        return msgs

    def _query_coverage(self, q: str, chunk: Chunk) -> float:
        q_toks = set(self.kb.tokenize(FILLER_PREFIX_RE.sub("", q.strip()) or q))
        if not q_toks:
            return 0.0
        doc_toks = set(self.kb.tokenize(f"{chunk.title}\n{chunk.text}"))
        return len(q_toks & doc_toks) / len(q_toks)

    def _union_query_coverage(self, q: str, chunks: List[Chunk]) -> float:
        q_toks = set(self.kb.tokenize(FILLER_PREFIX_RE.sub("", q.strip()) or q))
        if not q_toks or not chunks:
            return 0.0
        doc_toks = set()
        for c in chunks:
            doc_toks.update(self.kb.tokenize(f"{c.title}\n{c.text}"))
        return len(q_toks & doc_toks) / len(q_toks)

    def _extractive(
        self, q: str, hits: List[Tuple[Chunk, float]], faq_score: float, lang: str
    ) -> Dict[str, Any]:
        best, score = hits[0]
        if faq_score < settings.faq_direct_threshold and self._query_coverage(q, best) < 0.35:
            return self._fallback(q, score, lang)
        faq_hit = best if best.kind == "faq" else next(
            (c for c, s in hits[:2] if c.kind == "faq" and s >= max(settings.retrieval_min_score, score * 0.90)),
            None,
        )
        if faq_hit is not None:
            text = f"参考解答：**{faq_hit.title}**\n\n{faq_hit.answer}"
            return self._pack(
                _offline_localize(text, lang), "extractive", [faq_hit], top_score=score, faq_id=faq_hit.id,
                image=faq_hit.meta.get("image", ""), suggestions=self.kb.related(q, exclude=faq_hit.id),
            )
        doc_hits = [(c, s) for c, s in hits if c.kind == "doc"]
        chosen = doc_hits[0][0] if doc_hits else best
        raw_body = chosen.meta.get("clean_body") or chosen.answer or chosen.text
        body = raw_body if len(raw_body) <= 550 else raw_body[:550] + "……"
        text = f"**{chosen.title}**\n\n{body}\n\n{prompts.DISCLAIMER}"
        return self._pack(
            _offline_localize(text, lang), "extractive", [chosen], top_score=score,
            image=chosen.meta.get("image", ""), suggestions=self.kb.related(q),
        )

    def _fallback(self, q: str, top_score: float, lang: str) -> Dict[str, Any]:
        hot_qs = prompts.HOT_QUESTIONS_I18N.get(lang, prompts.HOT_QUESTIONS_I18N["zh-CN"])
        return self._pack(
            prompts.fallback(settings.human_contact, lang), "fallback", top_score=top_score,
            suggestions=self.kb.related(q) if lang == "zh-CN" else hot_qs[:3],
        )

    @staticmethod
    def _pack(
        answer: str,
        mode: str,
        chunks: Optional[List[Chunk]] = None,
        top_score: float = 0.0,
        faq_id: Optional[str] = None,
        image: str = "",
        suggestions: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        return {
            "answer": answer,
            "mode": mode,
            "image": image or "",
            "sources": _sources(chunks or []),
            "suggestions": suggestions or [],
            "top_score": top_score,
            "faq_id": faq_id,
        }
