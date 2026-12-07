"""FastAPI 入口。运行：uvicorn app.main:app --reload"""
from __future__ import annotations

import base64
import json
import hashlib
import hmac
import logging
import re
import secrets
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import prompts
from .config import BASE_DIR, settings
from .qa import QAService, _S2T
from .retriever import KnowledgeBase
from .storage import Store
from .wechat import WeChatHandler, check_signature

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
WEB_DIR = BASE_DIR / "web"


class State:
    kb: KnowledgeBase
    store: Store
    qa: QAService
    wechat: WeChatHandler


state = State()


def _reload_kb_with_overrides() -> int:
    state.kb.load(overrides=state.store.get_kb_overrides())
    return state.store.sync_knowledge_catalog(state.kb.all_catalog_rows())


def _uploads_dir() -> Path:
    d = Path(settings.db_path).resolve().parent / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    return d


@asynccontextmanager
async def lifespan(app: FastAPI):
    _hits.clear()
    _board_hits.clear()
    _login_hits.clear()
    state.store = Store(settings.db_path)
    state.store.sync_staff_accounts(
        amb_user=settings.staff_ambassador_user,
        amb_pass=settings.staff_ambassador_pass,
        coord_user=settings.staff_coord_user,
        coord_pass=settings.staff_coord_pass,
        coord_extra_aliases=settings.staff_coord_aliases,
    )
    state.kb = KnowledgeBase(settings.kb_dir).load(overrides=state.store.get_kb_overrides())
    synced = state.store.sync_faculty_contacts(state.kb.all_contact_rows())
    state.kb.load(overrides=state.store.get_kb_overrides())
    cat_synced = state.store.sync_knowledge_catalog(state.kb.all_catalog_rows())
    state.qa = QAService(state.kb, state.store)
    state.wechat = WeChatHandler(state.qa)
    logging.info(
        "LLM: %s | 知识库目录: %d 条 | 院系通讯录库: %d 个单位",
        settings.llm_model if settings.llm_enabled else "未启用（纯检索模式）",
        cat_synced,
        synced,
    )
    yield


app = FastAPI(
    title="UM Graduate Admission QA",
    version="0.2.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
app.add_middleware(CORSMiddleware, allow_origins=settings.allowed_origins, allow_methods=["*"], allow_headers=["*"])


@app.middleware("http")
async def block_static_admin_html(request: Request, call_next):
    if request.url.path.lower().endswith("/admin.html"):
        return PlainTextResponse("Not Found", status_code=404)
    return await call_next(request)


app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

_hits: Dict[str, Deque[float]] = defaultdict(deque)
_board_hits: Dict[str, Deque[float]] = defaultdict(deque)
_login_hits: Dict[str, Deque[float]] = defaultdict(deque)


def _sign_staff_cookie(username: str) -> str:
    exp = int(time.time()) + 8 * 3600
    payload = f"{username}|{exp}"
    sig = hmac.new(settings.session_secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}|{sig}"


def _verify_staff_cookie(raw: Optional[str]) -> Optional[str]:
    if not raw or raw.count("|") != 2:
        return None
    username, exp_s, sig = raw.split("|", 2)
    try:
        if int(exp_s) < int(time.time()):
            return None
    except ValueError:
        return None
    payload = f"{username}|{exp_s}"
    expected = hmac.new(settings.session_secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return username if hmac.compare_digest(sig, expected) else None


def staff_login_rate_limit(request: Request) -> None:
    ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0].strip()
    now, dq = time.time(), _login_hits[ip]
    while dq and now - dq[0] > 600:
        dq.popleft()
    if len(dq) >= 8:
        raise HTTPException(429, "登录尝试过于频繁，请 10 分钟后再试")
    dq.append(now)


def rate_limit(request: Request) -> None:
    ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0].strip()
    now, dq = time.time(), _hits[ip]
    while dq and now - dq[0] > 60:
        dq.popleft()
    if len(dq) >= settings.rate_limit_per_min:
        raise HTTPException(429, "提问太频繁了，请稍后再试")
    dq.append(now)


def board_rate_limit(request: Request) -> None:
    ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0].strip()
    now, dq = time.time(), _board_hits[ip]
    while dq and now - dq[0] > 600:
        dq.popleft()
    if len(dq) >= 3:
        raise HTTPException(429, "留言提交过于频繁（每 10 分钟限提 3 条），请稍后再试")
    dq.append(now)


def _try_get_staff(
    x_admin_token: Optional[str] = None,
    token: Optional[str] = None,
    umqa_adm_ck: Optional[str] = None,
    umqa_staff_sess: Optional[str] = None,
) -> Optional[Dict[str, str]]:
    uname = _verify_staff_cookie(umqa_staff_sess)
    if uname:
        acc = state.store.get_staff_account(uname)
        if acc:
            return acc
    supplied = x_admin_token or token or umqa_adm_ck
    if settings.admin_token not in ("", "change-me") and supplied == settings.admin_token:
        return {
            "username": settings.staff_ambassador_user,
            "display_name": "校园大使（主管理）",
            "role": "admin",
            "badge_label": "🎓 校园大使解答",
        }
    return None


def get_current_staff(
    x_admin_token: Optional[str] = Header(None),
    token: Optional[str] = Query(None),
    umqa_adm_ck: Optional[str] = Cookie(None),
    umqa_staff_sess: Optional[str] = Cookie(None),
) -> Dict[str, str]:
    acc = _try_get_staff(x_admin_token, token, umqa_adm_ck, umqa_staff_sess)
    if acc:
        return acc
    raise HTTPException(401, "请先登录答疑工作台账号")


def require_admin(staff: Dict[str, str] = Depends(get_current_staff)) -> Dict[str, str]:
    if staff.get("role") != "admin":
        raise HTTPException(403, "当前学院 Staff 账号仅开放留言板管理权限")
    return staff


class Turn(BaseModel):
    role: str
    content: str


class AskRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=1000)
    session_id: str = ""
    channel: str = "web"
    lang: str = "zh-CN"
    degree: str = "master"
    faculty: str = ""
    programme: str = ""
    quick_pick: bool = False
    history: List[Turn] = []


class FeedbackRequest(BaseModel):
    qa_id: int
    rating: int = Field(..., description="1=有帮助, -1=没帮助")
    comment: str = ""


class BoardCreateRequest(BaseModel):
    question: str = Field(..., min_length=2, max_length=800)
    nickname: str = ""
    is_anonymous: bool = True
    allow_public: bool = True
    degree: str = "master"
    faculty: str = ""


class BoardReplyRequest(BaseModel):
    answer: str = ""
    publish: bool = True
    batch_label: str = ""
    hide: bool = False
    responder_title: str = ""


class StaffLoginRequest(BaseModel):
    username: str = ""
    password: str = ""


class StaffPasswordRequest(BaseModel):
    new_password: str = Field(..., min_length=6, max_length=80)
    target_username: str = ""


class ContactUpdateRequest(BaseModel):
    website: str = ""
    programmes_url: str = ""
    email: str = ""
    phone: str = ""
    address: str = ""


class CMSUIConfigRequest(BaseModel):
    config_key: str = Field(..., min_length=1, max_length=80)
    value: Any
    label: str = ""


class CMSFaqSaveRequest(BaseModel):
    faq_id: str = ""
    question: str = Field(..., min_length=2, max_length=300)
    answer: str = Field(..., min_length=2, max_length=6000)
    similar: List[str] = []
    degree: str = "all"
    faculties: List[str] = []
    source_tier: str = "guide"
    source: str = ""
    image: str = ""
    tags: List[str] = []
    is_deleted: bool = False


class CMSProgrammeSaveRequest(BaseModel):
    prog_key: str = ""
    unit_id: str = Field(..., min_length=2, max_length=20)
    degree: str = "master"
    prog_kind: str = "direct"
    name: str = Field(..., min_length=2, max_length=200)
    code: str = ""
    url: str = ""
    badge: str = ""
    note: str = ""
    keywords: List[str] = []
    is_deleted: bool = False


class CMSImageUploadRequest(BaseModel):
    filename: str = "upload.png"
    data_url: str = Field(..., min_length=20)


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(
        WEB_DIR / "chat.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/chat", include_in_schema=False)
async def chat_page():
    return FileResponse(
        WEB_DIR / "chat.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/share", include_in_schema=False)
async def share_kit_page():
    return FileResponse(
        WEB_DIR / "share.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/uploads/{filename}", include_in_schema=False)
async def uploaded_image(filename: str):
    if not re.fullmatch(r"[a-zA-Z0-9._-]+\.(png|jpg|jpeg|webp)", filename):
        raise HTTPException(404, "Not Found")
    fp = _uploads_dir() / filename
    if not fp.is_file():
        raise HTTPException(404, "Not Found")
    return FileResponse(fp, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/demo", include_in_schema=False)
async def demo_page():
    return FileResponse(WEB_DIR / "demo_site.html")


@app.get("/staff", include_in_schema=False)
async def staff_workbench_page():
    return FileResponse(
        WEB_DIR / "admin.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.post("/api/staff/login", dependencies=[Depends(staff_login_rate_limit)])
async def staff_login(req: StaffLoginRequest, response: Response):
    uname = req.username.strip()
    pw = req.password.strip()
    acc = state.store.authenticate_staff(uname, pw)
    if not acc and not uname and settings.admin_token not in ("", "change-me") and pw == settings.admin_token:
        acc = {
            "username": settings.staff_ambassador_user,
            "display_name": "校园大使（主管理）",
            "role": "admin",
            "badge_label": "🎓 校园大使解答",
        }
    if not acc:
        raise HTTPException(401, "账号或密码不正确")
    response.set_cookie(
        key="umqa_staff_sess",
        value=_sign_staff_cookie(acc["username"]),
        max_age=8 * 3600,
        httponly=True,
        samesite="lax",
    )
    return {"ok": True, "staff": acc}


@app.post("/api/staff/logout")
async def staff_logout(response: Response):
    response.delete_cookie("umqa_staff_sess")
    response.delete_cookie("umqa_adm_ck")
    return {"ok": True}


@app.get("/api/staff/me")
async def staff_me(staff: Dict[str, str] = Depends(get_current_staff)):
    out: Dict[str, object] = {"ok": True, "staff": staff}
    if staff.get("role") == "admin":
        out["accounts"] = state.store.list_staff_accounts()
    return out


@app.post("/api/staff/password")
async def staff_change_password(req: StaffPasswordRequest, staff: Dict[str, str] = Depends(get_current_staff)):
    target = req.target_username.strip() or staff["username"]
    if target != staff["username"] and staff.get("role") != "admin":
        raise HTTPException(403, "仅主管理员可重置他人密码")
    try:
        state.store.update_staff_password(target, req.new_password)
        return {"ok": True, "username": target}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/console/{slug}", include_in_schema=False)
async def stealth_admin_page(
    slug: str,
    token: Optional[str] = Query(None),
    umqa_adm_ck: Optional[str] = Cookie(None),
):
    # 双重隐身保护：路径暗号不符，或未携带有效口令/Cookie 时，一律返回 404 伪装成页面不存在
    if slug != settings.admin_slug or settings.admin_token in ("", "change-me"):
        raise HTTPException(404, "Not Found")
    if (token or umqa_adm_ck) != settings.admin_token:
        raise HTTPException(404, "Not Found")
    resp = FileResponse(WEB_DIR / "admin.html")
    if token == settings.admin_token:
        resp.set_cookie(
            key="umqa_adm_ck",
            value=settings.admin_token,
            max_age=30 * 86400,
            httponly=True,
            samesite="lax",
        )
    return resp


@app.get("/healthz")
async def healthz():
    return {
        "ok": True,
        "faq": len(state.kb.faqs),
        "chunks": len(state.kb.chunks),
        "units": len(state.kb.units),
        "llm": settings.llm_enabled,
        "llm_model": settings.llm_model if settings.llm_enabled else "",
        "site_mode": settings.site_mode,
    }


@app.post("/api/ask", dependencies=[Depends(rate_limit)])
async def ask(req: AskRequest):
    try:
        return await state.qa.ask(
            req.question,
            req.session_id,
            req.channel[:20],
            [t.model_dump() if hasattr(t, "model_dump") else t.dict() for t in req.history],
            lang=req.lang,
            degree=req.degree,
            faculty=req.faculty,
            programme=req.programme,
            quick_pick=req.quick_pick,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/ask/stream", dependencies=[Depends(rate_limit)])
async def ask_stream(req: AskRequest):
    hist = [t.model_dump() if hasattr(t, "model_dump") else t.dict() for t in req.history]

    async def event_gen():
        try:
            async for ev, payload in state.qa.ask_stream(
                req.question,
                req.session_id,
                req.channel[:20],
                hist,
                lang=req.lang,
                degree=req.degree,
                faculty=req.faculty,
                programme=req.programme,
                quick_pick=req.quick_pick,
            ):
                yield f"event: {ev}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        except ValueError as e:
            yield f"event: error\ndata: {json.dumps({'detail': str(e)}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


@app.post("/api/feedback")
async def feedback(req: FeedbackRequest):
    state.store.add_feedback(req.qa_id, req.rating, req.comment)
    return {"ok": True}


def _pick_localized_val(val_obj: Any, norm_lang: str) -> Any:
    if not isinstance(val_obj, dict):
        return val_obj
    if norm_lang in val_obj and val_obj[norm_lang] not in ("", None, []):
        return val_obj[norm_lang]
    zh_val = val_obj.get("zh-CN")
    if norm_lang == "zh-HK" and zh_val not in ("", None, []):
        if isinstance(zh_val, str):
            return zh_val.translate(_S2T)
        if isinstance(zh_val, list):
            return [str(x).translate(_S2T) for x in zh_val]
    return None


def _default_group_config() -> Dict[str, Any]:
    return {
        "name": settings.group_name,
        "desc": settings.group_desc,
        "url": settings.group_url,
        "note": "说明：本站目前重点收录信息学院（FIC）与工学院（FEG）官方硕士招生咨询群；报读其他学院或博士课程的同学，欢迎通过“留言板”或“院系官网与联系方式库”咨询。",
        "items": [
            {
                "id": "FIC",
                "units": ["FIC", "IAIBS", "ICI", "IME", "ISCT"],
                "title": "信息学院（FIC）硕士官方招生群",
                "badge": "学院官方招生群 · 实时群码",
                "scope": "含人工智能、计算机、金融科技、物联网、机器人、电商，以及实质由 FIC 招生的数据科学、微电子学硕士",
                "qr": settings.group_qr_fic,
            },
            {
                "id": "FEG",
                "units": ["FEG"],
                "title": "工学院（FEG）硕士官方招生群",
                "badge": "学院官方招生群 · 实时群码",
                "scope": "含电机及电脑工程、机电、土木、建造管理、海岸带安全、智慧海洋、智能电网、智能医学工程硕士",
                "qr": settings.group_qr_feg,
            },
        ],
    }


@app.get("/api/hot")
async def hot(
    lang: str = "zh-CN",
    edit: int = 0,
    umqa_staff_sess: Optional[str] = Cookie(None),
    umqa_adm_ck: Optional[str] = Cookie(None),
):
    norm_lang = prompts.normalize_lang(lang)
    ui_all = state.store.get_all_ui_configs()
    # 仅当从 /staff 工作台显式跳转进入编辑模式（?edit=1）时才校验编辑会话；普通 / 与 /chat 永远保持纯净学生视角
    editor_staff = (
        _try_get_staff(umqa_adm_ck=umqa_adm_ck, umqa_staff_sess=umqa_staff_sess)
        if edit == 1
        else None
    )

    welcome_ov = _pick_localized_val(ui_all.get("welcome"), norm_lang)
    if isinstance(welcome_ov, str) and welcome_ov.strip():
        welcome_msg = welcome_ov.strip()
    else:
        welcome_msg = prompts.WELCOME_I18N.get(norm_lang, prompts.WELCOME)
        if settings.site_mode != "official":
            welcome_msg += prompts.COMMUNITY_WELCOME_SUFFIX_I18N.get(norm_lang, "")

    hot_ov = _pick_localized_val(ui_all.get("hot_questions"), norm_lang)
    if isinstance(hot_ov, list) and any(str(x).strip() for x in hot_ov):
        questions = [str(x).strip() for x in hot_ov if str(x).strip()]
    else:
        questions = prompts.HOT_QUESTIONS_I18N.get(norm_lang, state.kb.hot_questions(6))

    grp = _default_group_config()
    grp_ov = ui_all.get("group_modal")
    if isinstance(grp_ov, dict):
        for k in ("name", "desc", "url", "note"):
            if k in grp_ov and grp_ov[k] is not None:
                grp[k] = str(grp_ov[k])
        if isinstance(grp_ov.get("items"), list) and grp_ov["items"]:
            ov_by_id = {str(it.get("id")): it for it in grp_ov["items"] if isinstance(it, dict)}
            for item in grp["items"]:
                patch = ov_by_id.get(item["id"])
                if patch:
                    for fk in ("title", "badge", "scope", "qr"):
                        if patch.get(fk):
                            item[fk] = str(patch[fk])

    i18n_overrides: Dict[str, str] = {}
    for cfg_k, cfg_v in ui_all.items():
        if cfg_k.startswith("i18n."):
            short_k = cfg_k[5:]
            picked = _pick_localized_val(cfg_v, norm_lang)
            if isinstance(picked, str) and picked != "":
                i18n_overrides[short_k] = picked

    resp: Dict[str, Any] = {
        "welcome": welcome_msg,
        "questions": questions,
        "llm_enabled": settings.llm_enabled and state.store.can_use_llm(settings.monthly_llm_budget_cny),
        "site_mode": settings.site_mode,
        "group": grp,
        "ui_overrides": i18n_overrides,
        "editor_staff": (
            {
                "username": editor_staff["username"],
                "display_name": editor_staff["display_name"],
                "role": editor_staff["role"],
            }
            if editor_staff
            else None
        ),
    }
    if editor_staff:
        resp["raw_ui_configs"] = ui_all
    return resp


@app.get("/api/faculties")
async def list_faculties(q: str = "", degree: str = "all"):
    return {
        "grs": state.kb.general_contacts.get("grs", {}),
        "timelines": state.kb.timelines,
        "units": state.kb.search_units(q, degree=degree),
    }


@app.get("/api/contacts")
async def list_contacts(q: str = "", category: str = ""):
    return {"items": state.store.list_faculty_contacts(q=q, category=category)}


@app.get("/api/catalog")
async def search_catalog(q: str = "", tier: str = "", limit: int = 30):
    return {
        "stats": state.store.knowledge_catalog_stats(),
        "items": state.store.search_knowledge_catalog(q=q, tier=tier, limit=limit),
    }


@app.get("/api/board")
async def public_board(faculty: str = "", status: str = "all", limit: int = 40):
    return state.store.list_public_board(
        faculty=faculty, status=status, limit=min(limit, 100), allowed_faculties=settings.active_unit_ids
    )


@app.post("/api/board", dependencies=[Depends(board_rate_limit)])
async def submit_board(req: BoardCreateRequest):
    try:
        return state.store.create_board_post(
            question=req.question,
            nickname=req.nickname,
            is_anonymous=req.is_anonymous,
            allow_public=req.allow_public,
            degree=req.degree,
            faculty=req.faculty,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/board/lookup")
async def lookup_board(codes: str = ""):
    code_list = [c for c in codes.split(",") if c.strip()]
    return {"items": state.store.lookup_board_posts(code_list)}


@app.get("/wechat", include_in_schema=False)
async def wechat_verify(signature: str, timestamp: str, nonce: str, echostr: str):
    if check_signature(settings.wechat_token, signature, timestamp, nonce):
        return PlainTextResponse(echostr)
    raise HTTPException(403, "signature mismatch")


@app.post("/wechat", include_in_schema=False)
async def wechat_message(request: Request, signature: str, timestamp: str, nonce: str):
    if not check_signature(settings.wechat_token, signature, timestamp, nonce):
        raise HTTPException(403, "signature mismatch")
    xml = await state.wechat.handle(await request.body())
    return Response(content=xml, media_type="application/xml")


@app.get("/admin/stats", dependencies=[Depends(require_admin)])
async def admin_stats(days: int = 7):
    data = state.store.stats(days)
    data["monthly_llm_budget_cny"] = settings.monthly_llm_budget_cny
    return data


@app.get("/admin/unanswered", dependencies=[Depends(require_admin)])
async def admin_unanswered(limit: int = 100):
    return state.store.unanswered(limit)


@app.post("/admin/reload", dependencies=[Depends(require_admin)])
async def admin_reload():
    settings.reload()
    synced = state.store.sync_faculty_contacts(state.kb.all_contact_rows())
    cat_synced = _reload_kb_with_overrides()
    return {
        "ok": True,
        "faq": len(state.kb.faqs),
        "chunks": len(state.kb.chunks),
        "catalog": cat_synced,
        "contacts": synced,
        "llm": settings.llm_enabled,
    }


@app.put("/admin/contacts/{unit_id}")
async def admin_update_contact(
    unit_id: str, req: ContactUpdateRequest, staff: Dict[str, str] = Depends(get_current_staff)
):
    try:
        updated = state.store.update_faculty_contact(
            unit_id,
            website=req.website,
            programmes_url=req.programmes_url,
            email=req.email,
            phone=req.phone,
            address=req.address,
        )
        _reload_kb_with_overrides()
        return updated
    except ValueError as e:
        raise HTTPException(404, str(e))


# ==================== 零代码双模可视化编辑 API（全体已登录工作台账号可用） ====================
@app.get("/api/cms/ui")
async def cms_get_ui(staff: Dict[str, str] = Depends(get_current_staff)):
    return {
        "configs": state.store.get_all_ui_configs(),
        "default_group": _default_group_config(),
        "default_timelines": state.kb.timelines,
    }


@app.put("/api/cms/ui")
async def cms_save_ui(req: CMSUIConfigRequest, staff: Dict[str, str] = Depends(get_current_staff)):
    key = req.config_key.strip()
    if isinstance(req.value, dict) and key.startswith("i18n."):
        zh = str(req.value.get("zh-CN") or "").strip()
        if not zh:
            raise HTTPException(400, "简体中文文案不能为空（如需恢复原始文案请点“恢复默认”）")
    actor = staff.get("display_name") or staff.get("username", "Staff")
    label = req.label.strip() or key
    rev_id = state.store.set_ui_config(key, req.value, actor=actor, summary=f"修改界面配置：{label}")
    if key == "timelines":
        _reload_kb_with_overrides()
    return {"ok": True, "revision_id": rev_id, "config_key": key}


@app.delete("/api/cms/ui/{config_key:path}")
async def cms_reset_ui(config_key: str, label: str = "", staff: Dict[str, str] = Depends(get_current_staff)):
    actor = staff.get("display_name") or staff.get("username", "Staff")
    restored = state.store.reset_ui_config(
        config_key, actor=actor, summary=f"恢复初始默认：{label or config_key}"
    )
    if config_key == "timelines":
        _reload_kb_with_overrides()
    return {"ok": True, "restored": restored}


@app.get("/api/cms/faqs")
async def cms_list_faqs(q: str = "", staff: Dict[str, str] = Depends(get_current_staff)):
    ov_map = state.store.list_faq_overrides()
    kw = q.strip().lower()
    items: List[Dict[str, Any]] = []

    for fid, ov in ov_map.items():
        if fid not in state.kb.base_faqs_map:
            d = ov.get("data") or {}
            status = "disabled" if ov.get("is_deleted") else "custom"
            items.append({
                "faq_id": fid,
                "status": status,
                "is_custom": True,
                "is_deleted": bool(ov.get("is_deleted")),
                "question": d.get("question", ""),
                "answer": d.get("answer", ""),
                "similar": d.get("similar") or [],
                "degree": d.get("degree", "all"),
                "faculties": d.get("faculties") or [],
                "source_tier": d.get("source_tier", "guide"),
                "source": d.get("source", ""),
                "image": d.get("image", ""),
                "tags": d.get("tags") or [],
                "updated_by": ov.get("updated_by", ""),
            })

    for base_it in state.kb.base_faqs_list:
        fid = base_it["id"]
        ov = ov_map.get(fid)
        merged = dict(base_it)
        status = "default"
        is_del = False
        upd_by = ""
        if ov:
            upd_by = ov.get("updated_by", "")
            if ov.get("is_deleted"):
                status = "disabled"
                is_del = True
            else:
                status = "modified"
            merged.update({k: v for k, v in (ov.get("data") or {}).items() if v is not None})
        has_step = bool(merged.get("step") or merged.get("image") or "网申实操" in (merged.get("tags") or []))
        tier = str(merged.get("source_tier") or ("guide" if has_step else "official"))
        items.append({
            "faq_id": fid,
            "status": status,
            "is_custom": False,
            "is_deleted": is_del,
            "question": str(merged.get("question", "")),
            "answer": str(merged.get("answer", "")).strip(),
            "similar": [str(s) for s in (merged.get("similar") or [])],
            "degree": str(merged.get("degree", "all")),
            "faculties": [str(f) for f in (merged.get("faculties") or [])],
            "source_tier": tier,
            "source": str(merged.get("source", "")),
            "image": str(merged.get("image", "")),
            "tags": [str(t) for t in (merged.get("tags") or [])],
            "updated_by": upd_by,
        })

    if kw:
        items = [
            it for it in items
            if kw in it["question"].lower()
            or kw in it["answer"].lower()
            or any(kw in s.lower() for s in it["similar"])
            or kw in it["faq_id"].lower()
        ]
    return {"total": len(items), "items": items}


@app.post("/api/cms/faqs")
async def cms_save_faq(req: CMSFaqSaveRequest, staff: Dict[str, str] = Depends(get_current_staff)):
    fid = req.faq_id.strip() or f"custom-{int(time.time())}-{secrets.token_hex(2)}"
    is_custom = fid not in state.kb.base_faqs_map
    data = {
        "question": req.question.strip(),
        "answer": req.answer.strip(),
        "similar": [s.strip() for s in req.similar if s and s.strip()],
        "degree": req.degree if req.degree in ("master", "phd", "all") else "all",
        "faculties": [f.strip().upper() for f in req.faculties if f and f.strip()],
        "source_tier": req.source_tier if req.source_tier in ("official", "guide") else "guide",
        "source": req.source.strip(),
        "image": req.image.strip(),
        "tags": [t.strip() for t in req.tags if t and t.strip()],
    }
    actor = staff.get("display_name") or staff.get("username", "Staff")
    action_lbl = "新增问答" if (is_custom and fid not in state.store.list_faq_overrides()) else ("停用问答" if req.is_deleted else "编辑问答")
    rev_id = state.store.save_faq_override(
        fid,
        data,
        is_custom=is_custom,
        is_deleted=req.is_deleted,
        actor=actor,
        summary=f"{action_lbl}：{data['question'][:36]}",
    )
    _reload_kb_with_overrides()
    return {"ok": True, "faq_id": fid, "revision_id": rev_id, "active_faqs": len(state.kb.faqs)}


@app.delete("/api/cms/faqs/{faq_id}")
async def cms_reset_faq(faq_id: str, staff: Dict[str, str] = Depends(get_current_staff)):
    actor = staff.get("display_name") or staff.get("username", "Staff")
    base = state.kb.base_faqs_map.get(faq_id)
    lbl = base["question"][:32] if base else faq_id
    restored = state.store.reset_faq_override(
        faq_id, actor=actor, summary=f"{'恢复默认问答' if base else '删除自定义问答'}：{lbl}"
    )
    _reload_kb_with_overrides()
    return {"ok": True, "restored": restored, "active_faqs": len(state.kb.faqs)}


@app.get("/api/cms/programmes")
async def cms_list_programmes(unit_id: str = "", staff: Dict[str, str] = Depends(get_current_staff)):
    ov_map = state.store.list_programme_overrides()
    active_units = settings.active_unit_ids or {"FIC", "FEG"}
    filter_uid = unit_id.strip().upper()
    items: List[Dict[str, Any]] = []

    for base_p in state.kb.base_programmes_catalog:
        uid = base_p["unit_id"].upper()
        if uid not in active_units or (filter_uid and uid != filter_uid):
            continue
        pk = base_p["prog_key"]
        ov = ov_map.get(pk)
        merged = dict(base_p)
        status = "default"
        is_del = False
        if ov:
            if ov.get("is_deleted"):
                status = "disabled"
                is_del = True
            else:
                status = "modified"
            merged.update({k: v for k, v in (ov.get("data") or {}).items() if v is not None})
        items.append({
            "prog_key": pk,
            "unit_id": uid,
            "degree": base_p["degree"],
            "prog_kind": base_p["kind"],
            "status": status,
            "is_custom": False,
            "is_deleted": is_del,
            "name": merged.get("name", ""),
            "code": merged.get("code", ""),
            "url": merged.get("url", ""),
            "badge": merged.get("badge", ""),
            "note": merged.get("note", ""),
            "keywords": merged.get("keywords") or [],
        })

    for pk, ov in ov_map.items():
        if not ov.get("is_custom"):
            continue
        uid = ov.get("unit_id", "").upper()
        if filter_uid and uid != filter_uid:
            continue
        d = ov.get("data") or {}
        items.append({
            "prog_key": pk,
            "unit_id": uid,
            "degree": ov.get("degree", "master"),
            "prog_kind": ov.get("prog_kind", "direct"),
            "status": "disabled" if ov.get("is_deleted") else "custom",
            "is_custom": True,
            "is_deleted": bool(ov.get("is_deleted")),
            "name": d.get("name", ""),
            "code": d.get("code", ""),
            "url": d.get("url", ""),
            "badge": d.get("badge", ""),
            "note": d.get("note", ""),
            "keywords": d.get("keywords") or [],
        })

    return {"total": len(items), "items": items}


@app.post("/api/cms/programmes")
async def cms_save_programme(req: CMSProgrammeSaveRequest, staff: Dict[str, str] = Depends(get_current_staff)):
    uid = req.unit_id.strip().upper()
    deg = req.degree if req.degree in ("master", "phd") else "master"
    pkind = req.prog_kind if req.prog_kind in ("direct", "joint") else "direct"
    base_keys = {p["prog_key"] for p in state.kb.base_programmes_catalog}
    pk = req.prog_key.strip() or f"{uid}|{deg}|{pkind}|custom_{int(time.time())}_{secrets.token_hex(2)}"
    is_custom = pk not in base_keys
    data = {
        "name": req.name.strip(),
        "code": req.code.strip(),
        "url": req.url.strip(),
        "badge": req.badge.strip(),
        "note": req.note.strip(),
        "keywords": [k.strip() for k in req.keywords if k and k.strip()],
    }
    actor = staff.get("display_name") or staff.get("username", "Staff")
    action_lbl = "新增专业" if is_custom else ("隐藏专业" if req.is_deleted else "编辑专业")
    rev_id = state.store.save_programme_override(
        pk,
        unit_id=uid,
        degree=deg,
        prog_kind=pkind,
        data=data,
        is_custom=is_custom,
        is_deleted=req.is_deleted,
        actor=actor,
        summary=f"{action_lbl}（{uid}）：{data['name'][:32]}",
    )
    _reload_kb_with_overrides()
    return {"ok": True, "prog_key": pk, "revision_id": rev_id}


@app.delete("/api/cms/programmes/{prog_key:path}")
async def cms_reset_programme(prog_key: str, staff: Dict[str, str] = Depends(get_current_staff)):
    actor = staff.get("display_name") or staff.get("username", "Staff")
    restored = state.store.reset_programme_override(
        prog_key, actor=actor, summary=f"恢复专业初始设置：{prog_key}"
    )
    _reload_kb_with_overrides()
    return {"ok": True, "restored": restored}


@app.post("/api/cms/upload")
async def cms_upload_image(req: CMSImageUploadRequest, staff: Dict[str, str] = Depends(get_current_staff)):
    raw_str = req.data_url.strip()
    if "," in raw_str and raw_str.startswith("data:"):
        raw_str = raw_str.split(",", 1)[1]
    try:
        img_bytes = base64.b64decode(raw_str, validate=True)
    except Exception:
        raise HTTPException(400, "图片编码格式无效")
    if len(img_bytes) > 5 * 1024 * 1024:
        raise HTTPException(400, "图片体积不能超过 5 MB")

    # 严格校验文件魔数（Magic Bytes）防伪造后缀
    if img_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        ext = "png"
    elif img_bytes.startswith(b"\xff\xd8\xff"):
        ext = "jpg"
    elif len(img_bytes) >= 12 and img_bytes[:4] == b"RIFF" and img_bytes[8:12] == b"WEBP":
        ext = "webp"
    else:
        raise HTTPException(400, "仅支持上传 PNG、JPG 或 WebP 格式图片")

    safe_name = f"cms_{int(time.time())}_{secrets.token_hex(4)}.{ext}"
    out_path = _uploads_dir() / safe_name
    out_path.write_bytes(img_bytes)
    return {"ok": True, "url": f"/uploads/{safe_name}", "size": len(img_bytes)}


@app.get("/api/cms/revisions")
async def cms_list_revisions(limit: int = 40, staff: Dict[str, str] = Depends(get_current_staff)):
    return {"items": state.store.list_cms_revisions(limit=limit)}


@app.post("/api/cms/revisions/{rev_id}/revert")
async def cms_revert_revision(rev_id: int, staff: Dict[str, str] = Depends(get_current_staff)):
    actor = staff.get("display_name") or staff.get("username", "Staff")
    try:
        res = state.store.revert_cms_revision(rev_id, actor=actor)
        _reload_kb_with_overrides()
        return res
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/admin/board")
async def admin_board(
    status: str = "all", limit: int = 100, staff: Dict[str, str] = Depends(get_current_staff)
):
    return state.store.admin_list_board(
        status=status, limit=min(limit, 200), allowed_faculties=settings.active_unit_ids
    )


@app.post("/admin/board/{post_id}/reply")
async def admin_board_reply(
    post_id: int, req: BoardReplyRequest, staff: Dict[str, str] = Depends(get_current_staff)
):
    try:
        badge = req.responder_title.strip() or staff.get("badge_label", "🎓 校园大使解答")
        return state.store.admin_reply_board(
            post_id,
            answer=req.answer,
            publish=req.publish,
            batch_label=req.batch_label,
            hide=req.hide,
            replied_by=staff.get("display_name", staff.get("username", "")),
            responder_title=badge,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
