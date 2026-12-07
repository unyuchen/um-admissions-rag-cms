"""集中配置：全部从环境变量 / .env 读取，便于不同环境部署。"""
import os
import secrets
from pathlib import Path
from typing import Optional, Set

try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv(path: Path) -> bool:  # type: ignore[misc]
        if not path.exists():
            return False
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip("'\""))
        return True

BASE_DIR = Path(__file__).resolve().parent.parent


def _f(name: str, default: float) -> float:
    return float(os.getenv(name, default))


_EPHEMERAL_SESSION_SECRET = secrets.token_hex(32)
_EPHEMERAL_AMB_PASS = secrets.token_urlsafe(14)
_EPHEMERAL_COORD_PASS = secrets.token_urlsafe(14)


class Settings:
    def __init__(self) -> None:
        self.reload()

    def reload(self) -> None:
        load_dotenv(BASE_DIR / ".env", override=True)
        self.llm_base_url = os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
        self.llm_api_key = os.getenv("LLM_API_KEY", "")
        self.llm_model = os.getenv("LLM_MODEL", "deepseek-chat")
        self.llm_timeout = _f("LLM_TIMEOUT", 30)
        self.monthly_llm_budget_cny = _f("MONTHLY_LLM_BUDGET_CNY", 20.0)
        self.llm_input_price_per_1m = _f("LLM_INPUT_PRICE_PER_1M", 2.0)
        self.llm_output_price_per_1m = _f("LLM_OUTPUT_PRICE_PER_1M", 8.0)

        self.embed_base_url = (os.getenv("EMBED_BASE_URL") or os.getenv("LLM_BASE_URL", "")).rstrip("/")
        self.embed_api_key = os.getenv("EMBED_API_KEY") or os.getenv("LLM_API_KEY", "")
        self.embed_model = os.getenv("EMBED_MODEL", "")

        self.kb_dir = Path(os.getenv("KB_DIR", BASE_DIR / "knowledge"))
        self.faq_direct_threshold = _f("FAQ_DIRECT_THRESHOLD", 0.45)
        self.faq_llm_fastpath_threshold = _f("FAQ_LLM_FASTPATH_THRESHOLD", 0.72)
        self.retrieval_min_score = _f("RETRIEVAL_MIN_SCORE", 4.5)
        self.top_k = int(os.getenv("TOP_K", 4))
        self.max_question_len = int(os.getenv("MAX_QUESTION_LEN", 300))

        self.site_mode = os.getenv("SITE_MODE", "community")
        self.active_units_raw = os.getenv("ACTIVE_PROGRAMME_UNITS", "FIC,FEG").strip()
        self.public_base_url = os.getenv("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")
        self.allowed_origins = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",")]
        self.rate_limit_per_min = int(os.getenv("RATE_LIMIT_PER_MIN", 20))
        raw_adm_tok = os.getenv("ADMIN_TOKEN", "").strip()
        self.admin_token = "" if raw_adm_tok in ("", "change-me", "change-me-to-strong-password") else raw_adm_tok
        self.admin_slug = os.getenv("ADMIN_SLUG", "um-desk").strip("/") or "um-desk"

        self.staff_ambassador_user = os.getenv("STAFF_AMBASSADOR_USER", "ambassador").strip() or "ambassador"
        raw_amb_pw = os.getenv("STAFF_AMBASSADOR_PASS", "").strip()
        self.staff_ambassador_pass = raw_amb_pw or _EPHEMERAL_AMB_PASS

        self.staff_coord_user = (
            os.getenv("STAFF_COORDINATOR_USER") or "faculty_staff"
        ).strip() or "faculty_staff"
        raw_coord_pw = (
            os.getenv("STAFF_COORDINATOR_PASS") or ""
        ).strip()
        self.staff_coord_pass = raw_coord_pw or _EPHEMERAL_COORD_PASS
        self.staff_coord_aliases = os.getenv("STAFF_COORDINATOR_ALIASES", "").strip()

        raw_sess = os.getenv("SESSION_SECRET", "").strip()
        self.session_secret = raw_sess if len(raw_sess) >= 16 else _EPHEMERAL_SESSION_SECRET
        self.db_path = os.getenv("DB_PATH", str(BASE_DIR / "data" / "qa.db"))
        self.human_contact = os.getenv("HUMAN_CONTACT", "校园大使答疑留言板")

        self.group_name = os.getenv("ADMISSION_GROUP_NAME", "信息学院（FIC）& 工学院（FEG）官方硕士招生咨询群")
        self.group_desc = os.getenv(
            "ADMISSION_GROUP_DESC",
            "扫描下方文档二维码即可获取最新入群二维码（群满自动更新）。",
        )
        self.group_url = os.getenv("ADMISSION_GROUP_URL", "")
        self.group_qr_fic = os.getenv("ADMISSION_GROUP_QR_FIC", "/static/images/group_qr_fic.png")
        self.group_qr_feg = os.getenv("ADMISSION_GROUP_QR_FEG", "/static/images/group_qr_feg.png")

        self.wechat_token = os.getenv("WECHAT_TOKEN", "")

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_api_key)

    @property
    def embed_enabled(self) -> bool:
        return bool(self.embed_model and self.embed_api_key)

    @property
    def active_unit_ids(self) -> Optional[Set[str]]:
        raw = (self.active_units_raw or "").strip()
        if not raw or raw.lower() in ("*", "all"):
            return None
        return {x.strip().upper() for x in raw.split(",") if x.strip()}


settings = Settings()
