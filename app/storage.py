"""问答日志、反馈、院系官网通讯录与答疑留言板存储（SQLite）。"""
import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS qa_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    channel     TEXT,
    session_id  TEXT,
    question    TEXT NOT NULL,
    answer      TEXT,
    mode        TEXT,
    top_score   REAL,
    faq_id      TEXT,
    sources     TEXT,
    latency_ms  INTEGER
);
CREATE TABLE IF NOT EXISTS feedback (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       REAL NOT NULL,
    qa_id    INTEGER NOT NULL,
    rating   INTEGER NOT NULL,
    comment  TEXT
);
CREATE TABLE IF NOT EXISTS message_board (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    lookup_code  TEXT UNIQUE NOT NULL,
    created_at   REAL NOT NULL,
    nickname     TEXT,
    is_anonymous INTEGER NOT NULL DEFAULT 1,
    allow_public INTEGER NOT NULL DEFAULT 1,
    degree       TEXT DEFAULT 'master',
    faculty      TEXT DEFAULT '',
    question     TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending',
    answer       TEXT DEFAULT '',
    answered_at  REAL,
    batch_label  TEXT DEFAULT '',
    is_published INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS faculty_contacts (
    unit_id        TEXT PRIMARY KEY,
    sort_order     INTEGER NOT NULL DEFAULT 100,
    category       TEXT NOT NULL,
    name_zh        TEXT NOT NULL,
    name_en        TEXT NOT NULL DEFAULT '',
    website        TEXT NOT NULL DEFAULT '',
    programmes_url TEXT NOT NULL DEFAULT '',
    email          TEXT NOT NULL DEFAULT '',
    phone          TEXT NOT NULL DEFAULT '',
    address        TEXT NOT NULL DEFAULT '',
    legacy_note    TEXT NOT NULL DEFAULT '',
    is_custom      INTEGER NOT NULL DEFAULT 0,
    updated_at     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS llm_daily_usage (
    day_key           TEXT PRIMARY KEY,
    calls             INTEGER NOT NULL DEFAULT 0,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cost_cny          REAL NOT NULL DEFAULT 0.0
);
CREATE TABLE IF NOT EXISTS knowledge_entries (
    entry_id       TEXT PRIMARY KEY,
    source_tier    TEXT NOT NULL DEFAULT 'official',
    academic_year  TEXT NOT NULL DEFAULT '2027/2028',
    category       TEXT NOT NULL DEFAULT 'general',
    degree         TEXT NOT NULL DEFAULT 'all',
    faculties      TEXT NOT NULL DEFAULT '',
    title          TEXT NOT NULL,
    keywords       TEXT NOT NULL DEFAULT '',
    content        TEXT NOT NULL,
    source_url     TEXT NOT NULL DEFAULT '',
    image          TEXT NOT NULL DEFAULT '',
    is_active      INTEGER NOT NULL DEFAULT 1,
    updated_at     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS official_sync_snapshots (
    page_key       TEXT PRIMARY KEY,
    title          TEXT NOT NULL,
    url            TEXT NOT NULL,
    content_hash   TEXT NOT NULL DEFAULT '',
    extracted_text TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'ok',
    checked_at     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS staff_accounts (
    username       TEXT PRIMARY KEY,
    aliases        TEXT NOT NULL DEFAULT '',
    display_name   TEXT NOT NULL,
    role           TEXT NOT NULL DEFAULT 'coordinator',
    badge_label    TEXT NOT NULL DEFAULT '🎓 校园大使解答',
    pw_salt        TEXT NOT NULL,
    pw_hash        TEXT NOT NULL,
    is_custom_pw   INTEGER NOT NULL DEFAULT 0,
    updated_at     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS site_ui_config (
    config_key   TEXT PRIMARY KEY,
    value_json   TEXT NOT NULL,
    updated_by   TEXT NOT NULL DEFAULT '',
    updated_at   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_faq_overrides (
    faq_id       TEXT PRIMARY KEY,
    is_deleted   INTEGER NOT NULL DEFAULT 0,
    is_custom    INTEGER NOT NULL DEFAULT 0,
    data_json    TEXT NOT NULL,
    updated_by   TEXT NOT NULL DEFAULT '',
    updated_at   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_programme_overrides (
    prog_key     TEXT PRIMARY KEY,
    unit_id      TEXT NOT NULL,
    degree       TEXT NOT NULL DEFAULT 'master',
    prog_kind    TEXT NOT NULL DEFAULT 'direct',
    is_deleted   INTEGER NOT NULL DEFAULT 0,
    is_custom    INTEGER NOT NULL DEFAULT 0,
    data_json    TEXT NOT NULL,
    updated_by   TEXT NOT NULL DEFAULT '',
    updated_at   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cms_revisions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at   REAL NOT NULL,
    actor        TEXT NOT NULL,
    target_type  TEXT NOT NULL,
    target_key   TEXT NOT NULL,
    summary      TEXT NOT NULL,
    prev_json    TEXT,
    is_reverted  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_qa_mode ON qa_log(mode);
CREATE INDEX IF NOT EXISTS idx_qa_ts ON qa_log(ts);
CREATE INDEX IF NOT EXISTS idx_mb_pub ON message_board(status, is_published, answered_at);
CREATE INDEX IF NOT EXISTS idx_mb_code ON message_board(lookup_code);
CREATE INDEX IF NOT EXISTS idx_fc_sort ON faculty_contacts(sort_order);
CREATE INDEX IF NOT EXISTS idx_ke_tier ON knowledge_entries(source_tier, is_active);
CREATE INDEX IF NOT EXISTS idx_cms_rev_ts ON cms_revisions(created_at DESC);
"""

_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_SEED_VERSION_TAG = "v8_2026_12"


def _hash_pw(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000).hex()


def _gen_code() -> str:
    return "UM-" + "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))


def current_batch_label() -> str:
    y, w, _ = datetime.now().isocalendar()
    return f"{y}年第{w}期精选答疑"


def hash_id(raw: Optional[str]) -> str:
    return hashlib.sha256((raw or "").encode()).hexdigest()[:16] if raw else ""


class Store:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, timeout=10.0, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self.conn.execute("PRAGMA busy_timeout=5000;")
        self.conn.executescript(SCHEMA)
        self.lock = threading.Lock()
        self._ensure_migrations()
        self._seed_sample_board()

    def _ensure_migrations(self) -> None:
        with self.lock:
            cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(message_board)").fetchall()}
            if "replied_by" not in cols:
                self.conn.execute("ALTER TABLE message_board ADD COLUMN replied_by TEXT NOT NULL DEFAULT ''")
            if "responder_title" not in cols:
                self.conn.execute("ALTER TABLE message_board ADD COLUMN responder_title TEXT NOT NULL DEFAULT '🎓 校园大使解答'")
            self.conn.execute(
                "UPDATE message_board SET responder_title='🏛️ 学院 Staff 回复' "
                "WHERE responder_title LIKE '%主任%' OR responder_title LIKE '%老师%'"
            )
            self.conn.commit()

    def _seed_sample_board(self) -> None:
        """幂等初始化/升级高频留言板问答（含 8 条完整解答 + 3 条热门待答问题），保留真实用户留言。"""
        with self.lock:
            already = self.conn.execute(
                "SELECT COUNT(*) FROM message_board WHERE lookup_code LIKE 'UM-SEED%' AND batch_label LIKE ?",
                (f"%{_SEED_VERSION_TAG}%",),
            ).fetchone()[0]
            if already >= 10:
                return
            # 清理旧版演示种子，并移除非信息学院（FIC）/ 工学院（FEG）及非通用的历史留言
            self.conn.execute(
                "DELETE FROM message_board WHERE lookup_code LIKE 'UM-DEMO%' OR lookup_code LIKE 'UM-SEED%' "
                "OR UPPER(TRIM(COALESCE(faculty, ''))) NOT IN ('', 'FIC', 'FEG')"
            )
            now = time.time()
            tag = f"高频精选 · {_SEED_VERSION_TAG}"
            samples = [
                # ---- 8 条最高频已解答问题（仅保留 FIC、FEG 与全校通用网申流程） ----
                (
                    "UM-SEED01", now - 86400 * 5, "", 1, 1, "master", "FIC",
                    "提交网申快一个月了，看到群里同专业有人已经拿到了推研/Offer，我的状态还是 Submitted，这是不是被“默拒”了？一般什么时候下 Offer？",
                    "answered",
                    "完全不用慌，这**不是默拒**！澳大硕博没有全校统一的“放榜日”，核心原因有三点：\n"
                    "1. **分轮滚动审理**：各学院招生委员会按自身节奏分批审理，发放期从每年底一直持续到次年 4—6 月，同一专业不同背景的同学出结果相差一两个月非常常见；\n"
                    "2. **一、二志愿联动确认**：如果你填了两个志愿，若第二志愿先拟录取而第一志愿尚未审完，研究生院会先联系第一志愿给出明确结论后才发通知；\n"
                    "3. **自查三件事**：确认已生成正式编号（`XP-CX-XXXX-X`）、确认两位推荐人状态均为“已提交”、每天检查注册邮箱及垃圾箱有无补件（`Pending Documents`）或面试邮件。",
                    now - 86400 * 4.5, tag, 1, "🎓 校园大使解答",
                ),
                (
                    "UM-SEED02", now - 86400 * 4.4, "软件工程大四同学", 0, 1, "master", "FIC",
                    "请问第一志愿报信息学院的人工智能（MSICAI），同时填第二志愿的话，第一、第二志愿是同时审核还是先审完第一志愿再审第二志愿？",
                    "answered",
                    "1. **并行审核机制**：第一志愿和第二志愿是**同时并行推进审核**的。如果第一志愿发放了 Offer 且你确认接受，申请流程即告结束；\n"
                    "2. **第一志愿优先保护**：若第二志愿先完成评审拟发放 Offer，而此时第一志愿尚未给出结论，学校会**先联系第一志愿做出决定（录取或拒绝）**，只有当第一志愿明确拒绝后，才会向你下发第二志愿的 Offer，因此不会出现“二志愿把一志愿顶掉”的情况；\n"
                    "3. **填报提示**：正式提交后不可修改志愿，网申系统选专业页面不按学院分类，直接在课程总表中勾选具体专业名称与代码即可。",
                    now - 86400 * 4.0, tag, 1, "🎓 校园大使解答",
                ),
                (
                    "UM-SEED03", now - 86400 * 3.8, "电子信息备考同学", 0, 1, "master", "FIC",
                    "为什么进网申系统（naweb_grs）选专业时没有学院划分？另外“数据科学”官网怎么不在协同创新研究院（ICI）了，具体有哪些范畴和要求？",
                    "answered",
                    "帮你把**数据科学最新课程专页**与**网申选课规则**一次理清：\n"
                    "1. **数据科学课程专页已迁至 `CDS / IAIBS`**：原设于协同创新研究院（ICI）的数据科学研究中心（CDS）现已划归人工智能与脑科学研究院（IAIBS），官方课程介绍与 8 大范畴培养方案请直接访问 https://cds.iaibs.um.edu.mo/postgraduate-programme/ （注意本科均分一般须达 **GPA 2.8/4.0 或百分制 75 分**以上）；\n"
                    "2. **FIC 核心授课与网申勾选规则**：数据科学 4 门必修核心基础课及“人工智能应用”等核心方向由**信息科学及计算学院（FIC）**师资授课与实质招生；网申系统不按学院分类，直接在专业总表中找到 `Master of Science in Data Science` 对应的具体范畴（如人工智能应用、金融科技等）勾选即可；报“微电子学”时同理注意区分 2 年制理学硕士（MSc）与 3 年制哲学硕士（MPhil）。",
                    now - 86400 * 3.5, tag, 1, "🏛️ 学院 Staff 回复",
                ),
                (
                    "UM-SEED04", now - 86400 * 3.2, "自动化本科同学", 0, 1, "master", "FEG",
                    "本科自动化专业，均分 81.5，六级 495 分，想查询工学院（FEG）硕士第二期报名的官方基本均分与英语门槛要求是什么？",
                    "answered",
                    "依据澳门大学研究生院（GRS）及工学院公布的基本入学规定：\n"
                    "1. **学业均分门槛**：学士学位毕业总平均分须达到相等于 **C+ 或以上**（按澳大换算标准一般对应 4.0 制 GPA 2.3、20 分制 14 分或 **100 分制 70 分**，具体视本科院校评分体系而定）；\n"
                    "2. **英语能力要求**：非全英文授课本科申请人须提交达标语言成绩，其中大学英语六级（CET-6）须达 **430 分或以上**，或雅思总分 **6.0（各单项不低于 5.5）**、托福网考 **80 分或以上**；\n"
                    "3. **报名批次**：第二期网申开放时间为 **2026.12.04 – 2027.04.30**，具体开放课程以当期网申系统及工学院官网公布为准。",
                    now - 86400 * 2.9, tag, 1, "🏛️ 学院 Staff 回复",
                ),
                (
                    "UM-SEED05", now - 86400 * 2.6, "", 1, 1, "master", "",
                    "雅思考位约在下个月底，现在能不能先交网申和 250 澳门元报名费占位，等雅思出分后再补传语言成绩？",
                    "answered",
                    "**不建议在完全无合格语言证明的情况下裸交！**\n"
                    "1. 按研究生院规定，申请人须在报名截止前提交符合课程要求的有效英语能力证明（IELTS ≥ 6.0 且小分 ≥ 5.5 / TOEFL ≥ 80 / CET-6 ≥ 430 等，具体以专业章程为准），缺失核心必传材料可能导致初审直接不受理；\n"
                    "2. **折中办法**：如果你手头**已经有达标的六级成绩（≥ 430）**且所报专业接受六级，可以先用六级成绩完成网申递交，后续考出更高雅思后再补充更新；若目前没有任何达标语言成绩，请先在系统内保存草稿，出分后在截止期前正式提交。",
                    now - 86400 * 2.3, tag, 1, "🎓 校园大使解答",
                ),
                (
                    "UM-SEED06", now - 86400 * 2.0, "", 1, 1, "master", "",
                    "填完推荐人信息好几天了，老师一直说没收到澳大的推荐信链接邮件怎么办？业界主管没有 edu 邮箱可以用企业邮箱或 163/QQ 邮箱吗？",
                    "answered",
                    "请按以下三步排查：\n"
                    "1. **确认是否已完成缴费提交**：只有当你本人点击最终提交**并成功缴付报名费**生成正式申请编号后，系统才会自动向推荐人发信（仅保存草稿不会发信）；\n"
                    "2. **垃圾箱拦截与重发**：高校邮箱常把系统自动邮件归入“垃圾邮件/广告邮件”，请提醒老师查看；你也可重新登录网申系统的 `Referee Information` 页面核对邮箱拼写并点击重发通知；\n"
                    "3. **邮箱类型**：优先推荐使用高校 `.edu` 邮箱或单位官方企业邮箱；如确无机构邮箱，普通个人邮箱在系统技术层面也可接收，建议在推荐表内附上清晰单位落款与联系方式。",
                    now - 86400 * 1.7, tag, 1, "🎓 校园大使解答",
                ),
                (
                    "UM-SEED07", now - 86400 * 1.4, "深圳应届同学", 0, 1, "master", "FIC",
                    "网申信息学院人工智能、微电子等专业时，看到有关“澳琴国际教育（大学）城第一期办学点”的选项，横琴办学点和澳门主校区毕业证一样吗？住宿怎么安排？",
                    "answered",
                    "1. **学位证完全一致**：无论就读主校区班还是“横琴合作区办学点（日间）+ 主校区”班，均由澳门大学统一培养并授予完全相同的**澳门大学硕士学位证书**，留服认证没有任何区别；\n"
                    "2. **上课与住宿安排**：主校区硕士多为晚间授课且校内研究生宿舍（PGH）硕士床位较紧张；而被安排在澳琴国际教育（大学）城一期办学点上课及科研的学生，主要为日间教学科研，且**可按学校指引申请横琴合作区宿舍住宿**。",
                    now - 86400 * 1.1, tag, 1, "🏛️ 学院 Staff 回复",
                ),
                (
                    "UM-SEED08", now - 86400 * 0.9, "研三申博同学", 0, 1, "phd", "FIC",
                    "申请 2027/2028 秋季信息学院（FIC）或工学院（FEG）博士（PhD）必须提前联系博导套磁吗？澳大博士生奖学金（UMPS）和助学金需要单独填表申请吗？",
                    "answered",
                    "1. **建议提前联系意向导师**：与授课型硕士不同，哲学博士（PhD）看重研究方向匹配度与课题组名额。建议先在信息学院（FIC）或工学院（FEG）官网查阅博导论文方向，附上英文 CV、成绩单与 Research Proposal 邮件联系意向导师，再进系统填报；\n"
                    "2. **奖助学金时间节点**：申请“澳大博士生奖学金（UM PhD Scholarship, UMPS，最高每月约 MOP 20,000）”或“澳大博士生助学金（UM PhD Assistantship，起步每月约 MOP 12,500–14,000）”须在 **2026.08.03 – 2027.01.08** 资助窗口期内在网申系统内同步勾选提交。",
                    now - 86400 * 0.6, tag, 1, "🎓 校园大使解答",
                ),
                # ---- 3 条真实高频待答问题（聚焦 FIC / FEG 与全校通用网申） ----
                (
                    "UM-SEED09", now - 3600 * 9, "集成电路本科同学", 0, 1, "master", "FIC",
                    "报读信息学院（FIC）招生的“微电子学”时，网申列表里同时有 2 年制理学硕士（MSc）和 3 年制哲学硕士（MPhil），两者毕业要求和培养侧重有什么区别？",
                    "pending", "", None, tag, 1, "🎓 校园大使解答",
                ),
                (
                    "UM-SEED10", now - 3600 * 6, "27届大四在读", 0, 1, "master", "",
                    "大四上学期只有前 6 个学期的成绩单和在读证明，学信网材料是传《教育部学籍在线验证报告》吗？默认有效期只有半年，怎么确认大于 3 个月？",
                    "pending", "", None, tag, 1, "🎓 校园大使解答",
                ),
                (
                    "UM-SEED11", now - 3600 * 3, "", 1, 1, "master", "FEG",
                    "收到信息学院（FIC）或工学院（FEG）的线上英文面试通知一般会提前几天发邮件？面试大概多长时间，主要问简历项目经历还是专业基础？",
                    "pending", "", None, tag, 1, "🎓 校园大使解答",
                ),
            ]
            self.conn.executemany(
                "INSERT INTO message_board (lookup_code, created_at, nickname, is_anonymous, allow_public, degree, "
                "faculty, question, status, answer, answered_at, batch_label, is_published, responder_title) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                samples,
            )
            self.conn.commit()

    # -------------------- 院系官网与联系方式数据库 --------------------
    def sync_faculty_contacts(self, rows: List[Dict[str, Any]]) -> int:
        """将 faculties.yaml 中的 17 个官方单位同步写入 SQLite（保留管理员手动修改过的 is_custom=1 记录）。"""
        now = time.time()
        count = 0
        with self.lock:
            for r in rows:
                uid = str(r.get("unit_id", "")).strip().upper()
                if not uid:
                    continue
                existing = self.conn.execute(
                    "SELECT is_custom FROM faculty_contacts WHERE unit_id=?", (uid,)
                ).fetchone()
                if existing and existing["is_custom"] == 1:
                    continue
                self.conn.execute(
                    """
                    INSERT INTO faculty_contacts
                        (unit_id, sort_order, category, name_zh, name_en, website, programmes_url, email, phone, address, legacy_note, is_custom, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,0,?)
                    ON CONFLICT(unit_id) DO UPDATE SET
                        sort_order=excluded.sort_order,
                        category=excluded.category,
                        name_zh=excluded.name_zh,
                        name_en=excluded.name_en,
                        website=excluded.website,
                        programmes_url=excluded.programmes_url,
                        email=excluded.email,
                        phone=excluded.phone,
                        address=excluded.address,
                        legacy_note=excluded.legacy_note,
                        updated_at=excluded.updated_at
                    """,
                    (
                        uid,
                        int(r.get("sort_order", 100)),
                        r.get("category", ""),
                        r.get("name_zh", ""),
                        r.get("name_en", ""),
                        r.get("website", ""),
                        r.get("programmes_url", ""),
                        r.get("email", ""),
                        r.get("phone", ""),
                        r.get("address", ""),
                        r.get("legacy_note", ""),
                        now,
                    ),
                )
                count += 1
            self.conn.commit()
        return count

    def list_faculty_contacts(self, q: str = "", category: str = "") -> List[Dict[str, Any]]:
        kw = (q or "").strip().lower()
        cat = (category or "").strip()
        sql = (
            "SELECT unit_id, sort_order, category, name_zh, name_en, website, programmes_url, email, phone, address, "
            "legacy_note, is_custom, datetime(updated_at,'unixepoch','+8 hours') AS updated_time "
            "FROM faculty_contacts WHERE 1=1 "
        )
        params: List[Any] = []
        if cat:
            sql += "AND category=? "
            params.append(cat)
        if kw:
            like = f"%{kw}%"
            sql += (
                "AND (LOWER(unit_id) LIKE ? OR LOWER(name_zh) LIKE ? OR LOWER(name_en) LIKE ? "
                "OR LOWER(email) LIKE ? OR LOWER(legacy_note) LIKE ? OR LOWER(address) LIKE ?) "
            )
            params.extend([like] * 6)
        sql += "ORDER BY sort_order ASC, unit_id ASC"
        return [dict(r) for r in self.conn.execute(sql, tuple(params)).fetchall()]

    def update_faculty_contact(
        self,
        unit_id: str,
        *,
        website: str,
        programmes_url: str = "",
        email: str = "",
        phone: str = "",
        address: str = "",
    ) -> Dict[str, Any]:
        uid = unit_id.strip().upper()
        with self.lock:
            row = self.conn.execute("SELECT unit_id FROM faculty_contacts WHERE unit_id=?", (uid,)).fetchone()
            if not row:
                raise ValueError(f"未找到单位 {uid}")
            self.conn.execute(
                """
                UPDATE faculty_contacts
                SET website=?, programmes_url=?, email=?, phone=?, address=?, is_custom=1, updated_at=?
                WHERE unit_id=?
                """,
                (website.strip(), programmes_url.strip(), email.strip(), phone.strip(), address.strip(), time.time(), uid),
            )
            self.conn.commit()
            return {"ok": True, "unit_id": uid}

    # -------------------- 大模型月度预算统计与硬熔断（按东八区自然月清零） --------------------
    @staticmethod
    def _today_key() -> str:
        tz8 = timezone(timedelta(hours=8))
        return datetime.now(tz8).strftime("%Y-%m-%d")

    @staticmethod
    def _month_key() -> str:
        tz8 = timezone(timedelta(hours=8))
        return datetime.now(tz8).strftime("%Y-%m")

    def month_llm_usage(self) -> Dict[str, Any]:
        ym = self._month_key()
        row = self.conn.execute(
            "SELECT COALESCE(SUM(calls),0) AS calls, COALESCE(SUM(prompt_tokens),0) AS p, "
            "COALESCE(SUM(completion_tokens),0) AS c, COALESCE(SUM(cost_cny),0.0) AS cost "
            "FROM llm_daily_usage WHERE day_key LIKE ?",
            (f"{ym}-%",),
        ).fetchone()
        return {
            "month": ym,
            "calls": int(row["calls"]),
            "prompt_tokens": int(row["p"]),
            "completion_tokens": int(row["c"]),
            "cost_cny": round(float(row["cost"]), 4),
        }

    def can_use_llm(self, monthly_budget_cny: float) -> bool:
        if monthly_budget_cny <= 0:
            return False
        return self.month_llm_usage()["cost_cny"] < monthly_budget_cny

    def record_llm_usage(
        self,
        *,
        prompt_tokens: int,
        completion_tokens: int,
        cache_hit_tokens: int = 0,
        input_price_per_1m: float = 2.0,
        output_price_per_1m: float = 8.0,
    ) -> float:
        p_tok = max(int(prompt_tokens), 0)
        c_tok = max(int(completion_tokens), 0)
        hit_tok = min(max(int(cache_hit_tokens), 0), p_tok)
        miss_tok = p_tok - hit_tok
        # 缓存命中按 0.2 元/百万保守计，未命中与输出按峰值单价保守计，确保绝不超支
        cost = (miss_tok * input_price_per_1m + hit_tok * 0.2 + c_tok * output_price_per_1m) / 1_000_000.0
        # 若第三方接口未返回 usage，按单次保底 ¥0.004 计入防漏记
        if p_tok == 0 and c_tok == 0:
            cost = 0.004
        day = self._today_key()
        with self.lock:
            self.conn.execute(
                """
                INSERT INTO llm_daily_usage (day_key, calls, prompt_tokens, completion_tokens, cost_cny)
                VALUES (?, 1, ?, ?, ?)
                ON CONFLICT(day_key) DO UPDATE SET
                    calls = calls + 1,
                    prompt_tokens = prompt_tokens + excluded.prompt_tokens,
                    completion_tokens = completion_tokens + excluded.completion_tokens,
                    cost_cny = cost_cny + excluded.cost_cny
                """,
                (day, p_tok, c_tok, cost),
            )
            self.conn.commit()
        return cost

    # -------------------- 问答日志与统计 --------------------
    def log_qa(self, *, channel: str, session_id: str, question: str, answer: str, mode: str,
               top_score: float, faq_id: Optional[str], sources: List[Dict], latency_ms: int) -> int:
        with self.lock:
            cur = self.conn.execute(
                "INSERT INTO qa_log (ts, channel, session_id, question, answer, mode, top_score, faq_id, sources, latency_ms)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (time.time(), channel, hash_id(session_id), question, answer, mode, round(top_score, 4), faq_id,
                 json.dumps(sources, ensure_ascii=False), latency_ms),
            )
            self.conn.commit()
            return int(cur.lastrowid)

    def add_feedback(self, qa_id: int, rating: int, comment: str = "") -> None:
        with self.lock:
            self.conn.execute("INSERT INTO feedback (ts, qa_id, rating, comment) VALUES (?,?,?,?)",
                              (time.time(), qa_id, 1 if rating > 0 else -1, comment[:500]))
            self.conn.commit()

    def stats(self, days: int = 7) -> Dict[str, Any]:
        since = time.time() - days * 86400
        c = self.conn
        total = c.execute("SELECT COUNT(*) FROM qa_log WHERE ts>=?", (since,)).fetchone()[0]
        by_mode = dict(c.execute("SELECT mode, COUNT(*) FROM qa_log WHERE ts>=? GROUP BY mode", (since,)).fetchall())
        by_ch = dict(c.execute("SELECT channel, COUNT(*) FROM qa_log WHERE ts>=? GROUP BY channel", (since,)).fetchall())
        avg_ms = c.execute("SELECT AVG(latency_ms) FROM qa_log WHERE ts>=?", (since,)).fetchone()[0] or 0
        fb = dict(c.execute("SELECT rating, COUNT(*) FROM feedback WHERE ts>=? GROUP BY rating", (since,)).fetchall())
        top_faq = c.execute(
            "SELECT faq_id, COUNT(*) n FROM qa_log WHERE ts>=? AND faq_id IS NOT NULL "
            "GROUP BY faq_id ORDER BY n DESC LIMIT 10", (since,)
        ).fetchall()
        mb_pending = c.execute("SELECT COUNT(*) FROM message_board WHERE status='pending'").fetchone()[0]
        contacts_total = c.execute("SELECT COUNT(*) FROM faculty_contacts").fetchone()[0]
        up, down = fb.get(1, 0), fb.get(-1, 0)
        resolved = by_mode.get("faq", 0) + by_mode.get("rag", 0) + by_mode.get("extractive", 0)
        fb_cnt = by_mode.get("fallback", 0)
        sat = round(up / (up + down), 4) if (up + down) else None
        return {
            "window_days": days,
            "total": total,
            "total_questions": total,
            "auto_resolve_rate": round(resolved / total, 4) if total else None,
            "fallback_rate": round(fb_cnt / total, 4) if total else 0.0,
            "by_mode": by_mode,
            "by_channel": by_ch,
            "avg_latency_ms": round(avg_ms),
            "thumb_up": up,
            "thumb_down": down,
            "satisfaction": sat,
            "feedback": {"up": up, "down": down, "satisfaction": sat},
            "top_faq": [{"faq_id": r[0], "count": r[1], "n": r[1]} for r in top_faq],
            "board_pending": mb_pending,
            "contacts_total": contacts_total,
            "llm_month": self.month_llm_usage(),
        }

    def unanswered(self, limit: int = 100) -> List[Dict]:
        rows = self.conn.execute(
            """
            SELECT q.id, datetime(q.ts,'unixepoch','localtime') AS time, q.channel,
                   q.question, q.mode, q.top_score, f.rating, f.comment
            FROM qa_log q
            LEFT JOIN feedback f ON f.qa_id = q.id
            WHERE q.mode = 'fallback' OR f.rating = -1
            ORDER BY q.ts DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    # -------------------- 留言板 --------------------
    @staticmethod
    def _public_author(row: sqlite3.Row) -> str:
        if row["is_anonymous"] or not (row["nickname"] or "").strip():
            return "匿名同学"
        return row["nickname"].strip()

    def create_board_post(
        self,
        *,
        question: str,
        nickname: str = "",
        is_anonymous: bool = True,
        allow_public: bool = True,
        degree: str = "master",
        faculty: str = "",
    ) -> Dict[str, Any]:
        q = question.strip()
        if len(q) < 2:
            raise ValueError("留言内容请至少输入 2 个字")
        anon = 1 if is_anonymous else 0
        pub = 1 if allow_public else 0
        nick = "" if anon else nickname.strip()[:30]
        deg = degree if degree in ("master", "phd", "all") else "master"
        fac = faculty.strip().upper()[:16]
        now = time.time()
        with self.lock:
            dup = self.conn.execute(
                "SELECT lookup_code FROM message_board WHERE question=? AND created_at>?",
                (q, now - 3600),
            ).fetchone()
            if dup:
                raise ValueError(f"你近期已提交过相同问题（查询码：{dup['lookup_code']}），请勿重复提交")
            code = _gen_code()
            while self.conn.execute("SELECT 1 FROM message_board WHERE lookup_code=?", (code,)).fetchone():
                code = _gen_code()
            cur = self.conn.execute(
                "INSERT INTO message_board (lookup_code, created_at, nickname, is_anonymous, allow_public, degree, faculty, question)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (code, now, nick, anon, pub, deg, fac, q),
            )
            self.conn.commit()
            return {
                "id": int(cur.lastrowid),
                "lookup_code": code,
                "is_anonymous": bool(anon),
                "allow_public": bool(pub),
                "status": "pending",
            }

    def list_public_board(
        self, faculty: str = "", status: str = "all", limit: int = 50, allowed_faculties: Optional[set] = None
    ) -> Dict[str, Any]:
        fac = (faculty or "").strip().upper()
        base_where = "WHERE allow_public=1 AND is_published=1 AND status IN ('answered','pending') "
        params: List[Any] = []
        if allowed_faculties is not None:
            clean_allowed = sorted(str(x).strip().upper() for x in allowed_faculties if str(x).strip())
            if clean_allowed:
                ph = ",".join("?" for _ in clean_allowed)
                base_where += f"AND (faculty='' OR UPPER(faculty) IN ({ph})) "
                params.extend(clean_allowed)
        if fac:
            base_where += "AND (faculty=? OR faculty='') "
            params.append(fac)

        counts = dict(
            self.conn.execute(
                f"SELECT status, COUNT(*) FROM message_board {base_where} GROUP BY status",
                tuple(params),
            ).fetchall()
        )
        sql = (
            "SELECT id, datetime(created_at,'unixepoch','+8 hours') AS created_time, "
            "datetime(answered_at,'unixepoch','+8 hours') AS answered_time, "
            "nickname, is_anonymous, degree, faculty, question, status, answer, batch_label, responder_title "
            f"FROM message_board {base_where} "
        )
        q_params = list(params)
        if status in ("answered", "pending"):
            sql += "AND status=? "
            q_params.append(status)
        sql += "ORDER BY CASE WHEN status='answered' THEN 0 ELSE 1 END, COALESCE(answered_at, created_at) DESC LIMIT ?"
        q_params.append(limit)
        rows = self.conn.execute(sql, tuple(q_params)).fetchall()
        items = [
            {
                "id": r["id"],
                "author": self._public_author(r),
                "is_anonymous": bool(r["is_anonymous"]),
                "degree": r["degree"],
                "faculty": r["faculty"],
                "question": r["question"],
                "status": r["status"],
                "answer": r["answer"] or "",
                "created_time": r["created_time"],
                "answered_time": r["answered_time"] or "",
                "batch_label": (r["batch_label"] or "").split("·")[0].strip() or "精选答疑",
                "responder_title": r["responder_title"] or "🎓 校园大使解答",
            }
            for r in rows
        ]
        ans_n = counts.get("answered", 0)
        pend_n = counts.get("pending", 0)
        return {
            "counts": {"all": ans_n + pend_n, "answered": ans_n, "pending": pend_n},
            "items": items,
        }

    def lookup_board_posts(self, codes: List[str]) -> List[Dict[str, Any]]:
        clean = [c.strip().upper() for c in codes if c and c.strip()][:20]
        if not clean:
            return []
        placeholders = ",".join("?" for _ in clean)
        rows = self.conn.execute(
            f"SELECT id, lookup_code, datetime(created_at,'unixepoch','+8 hours') AS created_time, "
            f"datetime(answered_at,'unixepoch','+8 hours') AS answered_time, "
            f"nickname, is_anonymous, allow_public, degree, faculty, question, status, answer, batch_label, is_published, responder_title "
            f"FROM message_board WHERE lookup_code IN ({placeholders}) ORDER BY created_at DESC",
            tuple(clean),
        ).fetchall()
        return [
            {
                "id": r["id"],
                "lookup_code": r["lookup_code"],
                "author": self._public_author(r),
                "allow_public": bool(r["allow_public"]),
                "degree": r["degree"],
                "faculty": r["faculty"],
                "question": r["question"],
                "status": r["status"],
                "answer": r["answer"] or "",
                "created_time": r["created_time"],
                "answered_time": r["answered_time"] or "",
                "batch_label": (r["batch_label"] or "").split("·")[0].strip(),
                "is_published": bool(r["is_published"]),
                "responder_title": r["responder_title"] or "🎓 校园大使解答",
            }
            for r in rows
        ]

    def admin_list_board(self, status: str = "all", limit: int = 100, allowed_faculties: Optional[set] = None) -> Dict[str, Any]:
        fac_clause = ""
        fac_params: List[Any] = []
        if allowed_faculties is not None:
            clean_allowed = sorted(str(x).strip().upper() for x in allowed_faculties if str(x).strip())
            if clean_allowed:
                ph = ",".join("?" for _ in clean_allowed)
                fac_clause = f"AND (faculty='' OR UPPER(faculty) IN ({ph})) "
                fac_params.extend(clean_allowed)

        pending_count = self.conn.execute(
            f"SELECT COUNT(*) FROM message_board WHERE status='pending' {fac_clause}",
            tuple(fac_params),
        ).fetchone()[0]
        sql = (
            "SELECT id, lookup_code, datetime(created_at,'unixepoch','+8 hours') AS created_time, "
            "datetime(answered_at,'unixepoch','+8 hours') AS answered_time, "
            "nickname, is_anonymous, allow_public, degree, faculty, question, status, answer, batch_label, is_published, "
            "replied_by, responder_title "
            "FROM message_board WHERE 1=1 " + fac_clause
        )
        params: List[Any] = list(fac_params)
        if status in ("pending", "answered", "hidden"):
            sql += "AND status=? "
            params.append(status)
        sql += (
            "ORDER BY CASE WHEN status='pending' AND lookup_code NOT LIKE 'UM-SEED%' THEN 0 "
            "WHEN status='pending' THEN 1 ELSE 2 END, created_at DESC LIMIT ?"
        )
        params.append(limit)
        rows = [dict(r) for r in self.conn.execute(sql, tuple(params)).fetchall()]
        for r in rows:
            r["author_display"] = "匿名同学" if r["is_anonymous"] or not r["nickname"] else r["nickname"]
        return {"pending_count": pending_count, "default_batch": current_batch_label(), "items": rows}

    def admin_reply_board(
        self,
        post_id: int,
        *,
        answer: str,
        publish: bool = True,
        batch_label: str = "",
        hide: bool = False,
        replied_by: str = "",
        responder_title: str = "🎓 校园大使解答",
    ) -> Dict[str, Any]:
        with self.lock:
            row = self.conn.execute("SELECT allow_public FROM message_board WHERE id=?", (post_id,)).fetchone()
            if not row:
                raise ValueError("留言不存在")
            if hide:
                self.conn.execute("UPDATE message_board SET status='hidden', is_published=0 WHERE id=?", (post_id,))
                self.conn.commit()
                return {"ok": True, "status": "hidden", "is_published": False}
            ans = answer.strip()
            if not ans:
                raise ValueError("回复内容不能为空")
            pub_flag = 1 if (publish and row["allow_public"] == 1) else 0
            batch = (batch_label or current_batch_label()).strip()[:40]
            resp_title = (responder_title or "🎓 校园大使解答").strip()[:40]
            self.conn.execute(
                "UPDATE message_board SET answer=?, status='answered', answered_at=?, batch_label=?, is_published=?, "
                "replied_by=?, responder_title=? WHERE id=?",
                (ans, time.time(), batch, pub_flag, replied_by[:40], resp_title, post_id),
            )
            self.conn.commit()
            return {"ok": True, "status": "answered", "is_published": bool(pub_flag), "responder_title": resp_title}

    # -------------------- 多角色答疑工作台账号体系（PBKDF2 哈希存储） --------------------
    def sync_staff_accounts(
        self,
        *,
        amb_user: str,
        amb_pass: str,
        coord_user: str,
        coord_pass: str,
        coord_extra_aliases: str = "",
    ) -> None:
        now = time.time()
        base_coord_aliases = ["faculty_staff", "staff"]
        if coord_extra_aliases:
            base_coord_aliases.extend(
                a.strip() for a in coord_extra_aliases.split(",") if a.strip()
            )
        coord_alias_str = ",".join(dict.fromkeys(base_coord_aliases))
        presets = [
            {
                "username": amb_user.strip(),
                "aliases": "ambassador,admin,校园大使",
                "display_name": "校园大使（主管理）",
                "role": "admin",
                "badge_label": "🎓 校园大使解答",
                "password": amb_pass.strip(),
            },
            {
                "username": coord_user.strip(),
                "aliases": coord_alias_str,
                "display_name": "学院 Staff",
                "role": "coordinator",
                "badge_label": "🏛️ 学院 Staff 回复",
                "password": coord_pass.strip(),
            },
        ]
        keep_usernames = tuple(p["username"] for p in presets)
        with self.lock:
            self.conn.execute(
                f"DELETE FROM staff_accounts WHERE is_custom_pw=0 AND username NOT IN ({','.join('?' for _ in keep_usernames)})",
                keep_usernames,
            )
            for p in presets:
                existing = self.conn.execute(
                    "SELECT is_custom_pw FROM staff_accounts WHERE username=?", (p["username"],)
                ).fetchone()
                if existing and existing["is_custom_pw"] == 1:
                    self.conn.execute(
                        "UPDATE staff_accounts SET aliases=?, display_name=?, role=?, badge_label=? WHERE username=?",
                        (p["aliases"], p["display_name"], p["role"], p["badge_label"], p["username"]),
                    )
                else:
                    salt = secrets.token_hex(12)
                    self.conn.execute(
                        """
                        INSERT INTO staff_accounts
                            (username, aliases, display_name, role, badge_label, pw_salt, pw_hash, is_custom_pw, updated_at)
                        VALUES (?,?,?,?,?,?,?,0,?)
                        ON CONFLICT(username) DO UPDATE SET
                            aliases=excluded.aliases,
                            display_name=excluded.display_name,
                            role=excluded.role,
                            badge_label=excluded.badge_label,
                            pw_salt=excluded.pw_salt,
                            pw_hash=excluded.pw_hash,
                            updated_at=excluded.updated_at
                        """,
                        (
                            p["username"], p["aliases"], p["display_name"], p["role"], p["badge_label"],
                            salt, _hash_pw(p["password"], salt), now,
                        ),
                    )
            self.conn.commit()

    def authenticate_staff(self, login_id: str, password: str) -> Optional[Dict[str, Any]]:
        ident = (login_id or "").strip().lower()
        if not ident or not password:
            return None
        rows = self.conn.execute("SELECT * FROM staff_accounts").fetchall()
        for r in rows:
            aliases = {a.strip().lower() for a in (r["aliases"] or "").split(",") if a.strip()}
            aliases.add(r["username"].strip().lower())
            if ident in aliases:
                cand = _hash_pw(password.strip(), r["pw_salt"])
                if hmac.compare_digest(cand, r["pw_hash"]):
                    return {
                        "username": r["username"],
                        "display_name": r["display_name"],
                        "role": r["role"],
                        "badge_label": r["badge_label"],
                    }
        return None

    def get_staff_account(self, username: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT username, display_name, role, badge_label FROM staff_accounts WHERE username=?",
            ((username or "").strip(),),
        ).fetchone()
        return dict(row) if row else None

    def update_staff_password(self, username: str, new_password: str) -> None:
        pw = (new_password or "").strip()
        if len(pw) < 6:
            raise ValueError("新密码长度不能少于 6 位")
        with self.lock:
            row = self.conn.execute("SELECT 1 FROM staff_accounts WHERE username=?", (username,)).fetchone()
            if not row:
                raise ValueError("账号不存在")
            salt = secrets.token_hex(12)
            self.conn.execute(
                "UPDATE staff_accounts SET pw_salt=?, pw_hash=?, is_custom_pw=1, updated_at=? WHERE username=?",
                (salt, _hash_pw(pw, salt), time.time(), username),
            )
            self.conn.commit()

    def list_staff_accounts(self) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT username, aliases, display_name, role, badge_label, is_custom_pw, "
            "datetime(updated_at,'unixepoch','+8 hours') AS updated_time FROM staff_accounts ORDER BY role ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    # -------------------- 双层知识库目录（Tier 1 官网政策 + Tier 2 实操指引） --------------------
    def sync_knowledge_catalog(self, rows: List[Dict[str, Any]]) -> int:
        now = time.time()
        with self.lock:
            self.conn.execute("UPDATE knowledge_entries SET is_active=0")
            count = 0
            for r in rows:
                eid = str(r.get("entry_id", "")).strip()
                if not eid:
                    continue
                self.conn.execute(
                    """
                    INSERT INTO knowledge_entries
                        (entry_id, source_tier, academic_year, category, degree, faculties, title, keywords, content, source_url, image, is_active, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,1,?)
                    ON CONFLICT(entry_id) DO UPDATE SET
                        source_tier=excluded.source_tier,
                        academic_year=excluded.academic_year,
                        category=excluded.category,
                        degree=excluded.degree,
                        faculties=excluded.faculties,
                        title=excluded.title,
                        keywords=excluded.keywords,
                        content=excluded.content,
                        source_url=excluded.source_url,
                        image=excluded.image,
                        is_active=1,
                        updated_at=excluded.updated_at
                    """,
                    (
                        eid,
                        r.get("source_tier", "official"),
                        r.get("academic_year", "2027/2028"),
                        r.get("category", "general"),
                        r.get("degree", "all"),
                        r.get("faculties", ""),
                        r.get("title", ""),
                        r.get("keywords", ""),
                        r.get("content", ""),
                        r.get("source_url", ""),
                        r.get("image", ""),
                        now,
                    ),
                )
                count += 1
            self.conn.commit()
        return count

    def search_knowledge_catalog(self, q: str = "", tier: str = "", limit: int = 30) -> List[Dict[str, Any]]:
        sql = (
            "SELECT entry_id, source_tier, academic_year, category, degree, faculties, title, keywords, source_url, image "
            "FROM knowledge_entries WHERE is_active=1 "
        )
        params: List[Any] = []
        if tier in ("official", "guide"):
            sql += "AND source_tier=? "
            params.append(tier)
        if q.strip():
            kw = f"%{q.strip()}%"
            sql += "AND (title LIKE ? OR keywords LIKE ? OR content LIKE ?) "
            params.extend([kw, kw, kw])
        sql += "ORDER BY CASE WHEN source_tier='official' THEN 0 ELSE 1 END, entry_id ASC LIMIT ?"
        params.append(min(max(limit, 1), 100))
        return [dict(r) for r in self.conn.execute(sql, tuple(params)).fetchall()]

    def knowledge_catalog_stats(self) -> Dict[str, int]:
        rows = self.conn.execute(
            "SELECT source_tier, COUNT(*) AS cnt FROM knowledge_entries WHERE is_active=1 GROUP BY source_tier"
        ).fetchall()
        by_tier = {r["source_tier"]: int(r["cnt"]) for r in rows}
        snaps = self.conn.execute("SELECT COUNT(*) FROM official_sync_snapshots").fetchone()[0]
        return {
            "total": sum(by_tier.values()),
            "official": by_tier.get("official", 0),
            "guide": by_tier.get("guide", 0),
            "snapshots": int(snaps),
        }

    def get_official_snapshot(self, page_key: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM official_sync_snapshots WHERE page_key=?", (page_key,)
        ).fetchone()
        return dict(row) if row else None

    def upsert_official_snapshot(
        self, *, page_key: str, title: str, url: str, content_hash: str, extracted_text: str, status: str = "ok"
    ) -> None:
        with self.lock:
            self.conn.execute(
                """
                INSERT INTO official_sync_snapshots (page_key, title, url, content_hash, extracted_text, status, checked_at)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(page_key) DO UPDATE SET
                    title=excluded.title,
                    url=excluded.url,
                    content_hash=excluded.content_hash,
                    extracted_text=excluded.extracted_text,
                    status=excluded.status,
                    checked_at=excluded.checked_at
                """,
                (page_key, title, url, content_hash, extracted_text, status, time.time()),
            )
            self.conn.commit()

    # -------------------- 零代码可视化编辑覆盖层与历史版本一键撤回 --------------------
    def _record_cms_revision(
        self, *, actor: str, target_type: str, target_key: str, summary: str, prev_obj: Optional[Dict[str, Any]]
    ) -> int:
        prev_s = json.dumps(prev_obj, ensure_ascii=False) if prev_obj is not None else None
        cur = self.conn.execute(
            "INSERT INTO cms_revisions (created_at, actor, target_type, target_key, summary, prev_json, is_reverted) "
            "VALUES (?,?,?,?,?,?,0)",
            (time.time(), actor[:40], target_type, target_key, summary[:160], prev_s),
        )
        # 保留最近 120 条版本快照，避免长期膨胀
        self.conn.execute(
            "DELETE FROM cms_revisions WHERE id NOT IN (SELECT id FROM cms_revisions ORDER BY id DESC LIMIT 120)"
        )
        return int(cur.lastrowid)

    def get_all_ui_configs(self) -> Dict[str, Any]:
        rows = self.conn.execute("SELECT config_key, value_json FROM site_ui_config").fetchall()
        out: Dict[str, Any] = {}
        for r in rows:
            try:
                out[r["config_key"]] = json.loads(r["value_json"])
            except ValueError:
                continue
        return out

    def set_ui_config(self, config_key: str, value: Any, *, actor: str, summary: str) -> int:
        key = config_key.strip()[:80]
        if not key:
            raise ValueError("配置项 key 不能为空")
        val_s = json.dumps(value, ensure_ascii=False)
        with self.lock:
            old = self.conn.execute("SELECT value_json, updated_by FROM site_ui_config WHERE config_key=?", (key,)).fetchone()
            prev_obj = {"value_json": old["value_json"], "updated_by": old["updated_by"]} if old else None
            rev_id = self._record_cms_revision(
                actor=actor, target_type="ui", target_key=key, summary=summary, prev_obj=prev_obj
            )
            self.conn.execute(
                """
                INSERT INTO site_ui_config (config_key, value_json, updated_by, updated_at)
                VALUES (?,?,?,?)
                ON CONFLICT(config_key) DO UPDATE SET
                    value_json=excluded.value_json,
                    updated_by=excluded.updated_by,
                    updated_at=excluded.updated_at
                """,
                (key, val_s, actor[:40], time.time()),
            )
            self.conn.commit()
            return rev_id

    def reset_ui_config(self, config_key: str, *, actor: str, summary: str) -> bool:
        key = config_key.strip()[:80]
        with self.lock:
            old = self.conn.execute("SELECT value_json, updated_by FROM site_ui_config WHERE config_key=?", (key,)).fetchone()
            if not old:
                return False
            prev_obj = {"value_json": old["value_json"], "updated_by": old["updated_by"]}
            self._record_cms_revision(
                actor=actor, target_type="ui", target_key=key, summary=summary, prev_obj=prev_obj
            )
            self.conn.execute("DELETE FROM site_ui_config WHERE config_key=?", (key,))
            self.conn.commit()
            return True

    def list_faq_overrides(self) -> Dict[str, Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT faq_id, is_deleted, is_custom, data_json, updated_by, updated_at FROM kb_faq_overrides"
        ).fetchall()
        out: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            try:
                data = json.loads(r["data_json"])
            except ValueError:
                data = {}
            out[r["faq_id"]] = {
                "faq_id": r["faq_id"],
                "is_deleted": bool(r["is_deleted"]),
                "is_custom": bool(r["is_custom"]),
                "data": data,
                "updated_by": r["updated_by"],
                "updated_at": r["updated_at"],
            }
        return out

    def save_faq_override(
        self,
        faq_id: str,
        data: Dict[str, Any],
        *,
        is_custom: bool = False,
        is_deleted: bool = False,
        actor: str,
        summary: str,
    ) -> int:
        fid = faq_id.strip()[:80]
        if not fid:
            raise ValueError("问答 ID 不能为空")
        data_s = json.dumps(data, ensure_ascii=False)
        with self.lock:
            old = self.conn.execute(
                "SELECT is_deleted, is_custom, data_json, updated_by FROM kb_faq_overrides WHERE faq_id=?", (fid,)
            ).fetchone()
            prev_obj = dict(old) if old else None
            rev_id = self._record_cms_revision(
                actor=actor, target_type="faq", target_key=fid, summary=summary, prev_obj=prev_obj
            )
            self.conn.execute(
                """
                INSERT INTO kb_faq_overrides (faq_id, is_deleted, is_custom, data_json, updated_by, updated_at)
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(faq_id) DO UPDATE SET
                    is_deleted=excluded.is_deleted,
                    is_custom=excluded.is_custom,
                    data_json=excluded.data_json,
                    updated_by=excluded.updated_by,
                    updated_at=excluded.updated_at
                """,
                (fid, 1 if is_deleted else 0, 1 if is_custom else 0, data_s, actor[:40], time.time()),
            )
            self.conn.commit()
            return rev_id

    def reset_faq_override(self, faq_id: str, *, actor: str, summary: str) -> bool:
        fid = faq_id.strip()[:80]
        with self.lock:
            old = self.conn.execute(
                "SELECT is_deleted, is_custom, data_json, updated_by FROM kb_faq_overrides WHERE faq_id=?", (fid,)
            ).fetchone()
            if not old:
                return False
            self._record_cms_revision(
                actor=actor, target_type="faq", target_key=fid, summary=summary, prev_obj=dict(old)
            )
            self.conn.execute("DELETE FROM kb_faq_overrides WHERE faq_id=?", (fid,))
            self.conn.commit()
            return True

    def list_programme_overrides(self) -> Dict[str, Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT prog_key, unit_id, degree, prog_kind, is_deleted, is_custom, data_json, updated_by, updated_at "
            "FROM kb_programme_overrides"
        ).fetchall()
        out: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            try:
                data = json.loads(r["data_json"])
            except ValueError:
                data = {}
            out[r["prog_key"]] = {
                "prog_key": r["prog_key"],
                "unit_id": r["unit_id"],
                "degree": r["degree"],
                "prog_kind": r["prog_kind"],
                "is_deleted": bool(r["is_deleted"]),
                "is_custom": bool(r["is_custom"]),
                "data": data,
                "updated_by": r["updated_by"],
                "updated_at": r["updated_at"],
            }
        return out

    def save_programme_override(
        self,
        prog_key: str,
        *,
        unit_id: str,
        degree: str,
        prog_kind: str,
        data: Dict[str, Any],
        is_custom: bool = False,
        is_deleted: bool = False,
        actor: str,
        summary: str,
    ) -> int:
        pk = prog_key.strip()[:120]
        if not pk:
            raise ValueError("专业标识不能为空")
        data_s = json.dumps(data, ensure_ascii=False)
        with self.lock:
            old = self.conn.execute(
                "SELECT unit_id, degree, prog_kind, is_deleted, is_custom, data_json, updated_by "
                "FROM kb_programme_overrides WHERE prog_key=?",
                (pk,),
            ).fetchone()
            prev_obj = dict(old) if old else None
            rev_id = self._record_cms_revision(
                actor=actor, target_type="programme", target_key=pk, summary=summary, prev_obj=prev_obj
            )
            self.conn.execute(
                """
                INSERT INTO kb_programme_overrides
                    (prog_key, unit_id, degree, prog_kind, is_deleted, is_custom, data_json, updated_by, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(prog_key) DO UPDATE SET
                    unit_id=excluded.unit_id,
                    degree=excluded.degree,
                    prog_kind=excluded.prog_kind,
                    is_deleted=excluded.is_deleted,
                    is_custom=excluded.is_custom,
                    data_json=excluded.data_json,
                    updated_by=excluded.updated_by,
                    updated_at=excluded.updated_at
                """,
                (pk, unit_id.upper(), degree, prog_kind, 1 if is_deleted else 0, 1 if is_custom else 0, data_s, actor[:40], time.time()),
            )
            self.conn.commit()
            return rev_id

    def reset_programme_override(self, prog_key: str, *, actor: str, summary: str) -> bool:
        pk = prog_key.strip()[:120]
        with self.lock:
            old = self.conn.execute(
                "SELECT unit_id, degree, prog_kind, is_deleted, is_custom, data_json, updated_by "
                "FROM kb_programme_overrides WHERE prog_key=?",
                (pk,),
            ).fetchone()
            if not old:
                return False
            self._record_cms_revision(
                actor=actor, target_type="programme", target_key=pk, summary=summary, prev_obj=dict(old)
            )
            self.conn.execute("DELETE FROM kb_programme_overrides WHERE prog_key=?", (pk,))
            self.conn.commit()
            return True

    def get_kb_overrides(self) -> Dict[str, Any]:
        ui_all = self.get_all_ui_configs()
        custom_contacts = {
            r["unit_id"]: r for r in self.list_faculty_contacts() if r.get("is_custom")
        }
        return {
            "faqs": self.list_faq_overrides(),
            "programmes": self.list_programme_overrides(),
            "timelines": ui_all.get("timelines"),
            "contacts": custom_contacts,
        }

    def list_cms_revisions(self, limit: int = 40) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT id, datetime(created_at,'unixepoch','+8 hours') AS created_time, "
            "actor, target_type, target_key, summary, is_reverted "
            "FROM cms_revisions ORDER BY id DESC LIMIT ?",
            (min(max(limit, 1), 100),),
        ).fetchall()
        return [
            {
                "id": r["id"],
                "created_time": r["created_time"],
                "actor": r["actor"],
                "target_type": r["target_type"],
                "target_key": r["target_key"],
                "summary": r["summary"],
                "is_reverted": bool(r["is_reverted"]),
            }
            for r in rows
        ]

    def revert_cms_revision(self, rev_id: int, *, actor: str) -> Dict[str, Any]:
        with self.lock:
            row = self.conn.execute("SELECT * FROM cms_revisions WHERE id=?", (rev_id,)).fetchone()
            if not row:
                raise ValueError("历史记录不存在")
            if row["is_reverted"]:
                raise ValueError("该条修改已经撤回过了")
            ttype = row["target_type"]
            tkey = row["target_key"]
            prev = json.loads(row["prev_json"]) if row["prev_json"] else None
            now = time.time()

            if ttype == "ui":
                if prev is None:
                    self.conn.execute("DELETE FROM site_ui_config WHERE config_key=?", (tkey,))
                else:
                    self.conn.execute(
                        """
                        INSERT INTO site_ui_config (config_key, value_json, updated_by, updated_at)
                        VALUES (?,?,?,?)
                        ON CONFLICT(config_key) DO UPDATE SET
                            value_json=excluded.value_json, updated_by=excluded.updated_by, updated_at=excluded.updated_at
                        """,
                        (tkey, prev["value_json"], actor[:40], now),
                    )
            elif ttype == "faq":
                if prev is None:
                    self.conn.execute("DELETE FROM kb_faq_overrides WHERE faq_id=?", (tkey,))
                else:
                    self.conn.execute(
                        """
                        INSERT INTO kb_faq_overrides (faq_id, is_deleted, is_custom, data_json, updated_by, updated_at)
                        VALUES (?,?,?,?,?,?)
                        ON CONFLICT(faq_id) DO UPDATE SET
                            is_deleted=excluded.is_deleted, is_custom=excluded.is_custom,
                            data_json=excluded.data_json, updated_by=excluded.updated_by, updated_at=excluded.updated_at
                        """,
                        (tkey, int(prev["is_deleted"]), int(prev["is_custom"]), prev["data_json"], actor[:40], now),
                    )
            elif ttype == "programme":
                if prev is None:
                    self.conn.execute("DELETE FROM kb_programme_overrides WHERE prog_key=?", (tkey,))
                else:
                    self.conn.execute(
                        """
                        INSERT INTO kb_programme_overrides
                            (prog_key, unit_id, degree, prog_kind, is_deleted, is_custom, data_json, updated_by, updated_at)
                        VALUES (?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(prog_key) DO UPDATE SET
                            unit_id=excluded.unit_id, degree=excluded.degree, prog_kind=excluded.prog_kind,
                            is_deleted=excluded.is_deleted, is_custom=excluded.is_custom,
                            data_json=excluded.data_json, updated_by=excluded.updated_by, updated_at=excluded.updated_at
                        """,
                        (
                            tkey, prev["unit_id"], prev["degree"], prev["prog_kind"],
                            int(prev["is_deleted"]), int(prev["is_custom"]), prev["data_json"], actor[:40], now,
                        ),
                    )
            self.conn.execute("UPDATE cms_revisions SET is_reverted=1 WHERE id=?", (rev_id,))
            self.conn.commit()
            return {"ok": True, "target_type": ttype, "target_key": tkey, "summary": row["summary"]}
