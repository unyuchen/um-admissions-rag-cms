"""核心链路自动化测试：检索、同义词边界、API、运营看板接口、微信公众号回调与每周答疑留言板。"""
from __future__ import annotations

import hashlib
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.retriever import KnowledgeBase
from app.wechat import check_signature, parse_message


def _wx_sig(token: str, ts: str, nonce: str) -> str:
    return hashlib.sha1("".join(sorted([token, ts, nonce])).encode()).hexdigest()


def test_synonym_boundary_and_traditional_chinese():
    kb = KnowledgeBase(settings.kb_dir).load()
    norm = kb.normalize("https://grs.um.edu.mo/ document ps UM PhD")
    assert "https://" in norm
    assert "document" in norm
    assert "个人陈述" in norm
    assert "澳门大学" in norm
    assert "博士" in norm

    faq, score = kb.match_faq("澳門大學讀碩士學費幾多錢？")
    assert faq is not None and faq.id == "tuition-fee"
    assert score >= 0.45


def test_api_flow_and_admin(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "test.db"))
    monkeypatch.setattr(settings, "admin_token", "secret-test-token")
    monkeypatch.setattr(settings, "admin_slug", "secret-desk-99")
    monkeypatch.setattr(settings, "wechat_token", "wx-token-123")
    monkeypatch.setattr(settings, "llm_api_key", "")

    with TestClient(app) as client:
        assert client.get("/healthz").json()["ok"] is True
        root_res = client.get("/", follow_redirects=False)
        assert root_res.status_code == 200 and "og:image" in root_res.text
        assert client.get("/chat").status_code == 200
        assert client.get("/share").status_code == 200
        qr_res = client.get("/static/images/site_qr.png")
        assert qr_res.status_code == 200 and qr_res.headers["content-type"].startswith("image/png")
        assert client.get("/demo").status_code == 200
        # 隐身保护校验：直接搜 /admin、/static/admin.html、/docs 及未带口令访问加密路径均返回 404
        assert client.get("/admin").status_code == 404
        assert client.get("/static/admin.html").status_code == 404
        assert client.get("/docs").status_code == 404
        assert client.get("/console/secret-desk-99").status_code == 404
        adm_ok = client.get("/console/secret-desk-99?token=secret-test-token")
        assert adm_ok.status_code == 200 and "umqa_adm_ck" in adm_ok.cookies

        r0 = client.post("/api/ask", json={"question": "你好呀"}).json()
        assert r0["mode"] == "smalltalk"

        r1 = client.post("/api/ask", json={"question": "申请澳大硕士要准备哪些材料？"}).json()
        assert r1["mode"] in ("faq", "extractive")
        assert any("grs.um.edu.mo" in s["url"] for s in r1["sources"])

        r2 = client.post("/api/ask", json={"question": "内地新生录取后怎么办理逗留D签注和体检？"}).json()
        assert r2["mode"] in ("extractive", "rag")
        assert "逗留" in r2["answer"]

        r3 = client.post("/api/ask", json={"question": "明天澳门天气几度推荐猪扒包"}).json()
        assert r3["mode"] == "fallback"

        fb = client.post("/api/feedback", json={"qa_id": r1["qa_id"], "rating": -1, "comment": "日期想看今年的"})
        assert fb.status_code == 200

        headers = {"X-Admin-Token": "secret-test-token"}
        stats = client.get("/admin/stats", headers=headers).json()
        assert stats["total"] == 4
        assert stats["thumb_down"] == 1

        unans = client.get("/admin/unanswered", headers=headers).json()
        questions = [u["question"] for u in unans]
        assert "明天澳门天气几度推荐猪扒包" in questions
        assert "申请澳大硕士要准备哪些材料？" in questions

        ts, nonce = "1700000000", "abc123"
        sig = _wx_sig("wx-token-123", ts, nonce)
        assert check_signature("wx-token-123", sig, ts, nonce)
        echo = client.get("/wechat", params={"signature": sig, "timestamp": ts, "nonce": nonce, "echostr": "ok123"})
        assert echo.text == "ok123"

        xml_req = (
            "<xml><ToUserName><![CDATA[gh_um]]></ToUserName>"
            "<FromUserName><![CDATA[openid_student]]></FromUserName>"
            "<CreateTime>1700000001</CreateTime><MsgType><![CDATA[text]]></MsgType>"
            "<Content><![CDATA[澳大认不认英语六级？]]></Content><MsgId>99887766</MsgId></xml>"
        )
        wx_res = client.post(
            "/wechat", params={"signature": sig, "timestamp": ts, "nonce": nonce}, content=xml_req.encode("utf-8")
        )
        assert wx_res.status_code == 200
        parsed = parse_message(wx_res.content)
        assert "430" in parsed["Content"]

        # 每周集中答疑留言板：先审后发 & 私密锁定验证
        p_pub = client.post("/api/board", json={
            "question": "跨专业申数据科学需要提前学Python吗？",
            "is_anonymous": True, "allow_public": True, "degree": "master", "faculty": "FIC"
        }).json()
        code_pub = p_pub["lookup_code"]
        wall_before = client.get("/api/board").json()["items"]
        assert all(it["question"] != "跨专业申数据科学需要提前学Python吗？" for it in wall_before)

        client.post(f"/admin/board/{p_pub['id']}/reply", headers=headers, json={
            "answer": "建议提前掌握 Python 与基础统计，面试会加分！", "publish": True, "batch_label": "测试周答疑"
        })
        wall_after = client.get("/api/board").json()["items"]
        matched = [it for it in wall_after if it["question"] == "跨专业申数据科学需要提前学Python吗？"]
        assert len(matched) == 1 and matched[0]["author"] == "匿名同学"

        p_priv = client.post("/api/board", json={
            "question": "我本科挂过一门高数重修过了影响大吗？",
            "is_anonymous": False, "nickname": "小林", "allow_public": False, "degree": "master", "faculty": "FIC"
        }).json()
        client.post(f"/admin/board/{p_priv['id']}/reply", headers=headers, json={
            "answer": "重修及格且总均分达标即可正常审理。", "publish": True
        })
        wall_priv_check = client.get("/api/board").json()["items"]
        assert all("挂过一门高数" not in it["question"] for it in wall_priv_check)

        mine = client.get(f"/api/board/lookup?codes={p_priv['lookup_code']},{code_pub}").json()["items"]
        assert len(mine) == 2
        priv_item = next(x for x in mine if x["lookup_code"] == p_priv["lookup_code"])
        assert "重修及格" in priv_item["answer"] and priv_item["is_published"] is False

        # 默认仅开放 FIC（信息学院）与 FEG（工学院）的专业详情导航，隐藏其他学院专业但完整保留 17 单位联系方式
        fac_default = client.get("/api/faculties").json()
        assert [u["id"] for u in fac_default["units"]] == ["FIC", "FEG"]
        assert "master" in fac_default["timelines"] and "phd" in fac_default["timelines"]
        fic = fac_default["units"][0]
        assert len(fic["master_programmes"]) == 6
        assert len(fic["joint_master_programmes"]) == 3
        assert all(p["apply_unit"] == "FIC" for p in fic["joint_master_programmes"])
        ds_prog = next(p for p in fic["joint_master_programmes"] if "数据科学" in p["name"])
        assert ds_prog["url"] == "https://cds.iaibs.um.edu.mo/postgraduate-programme/"

        # 验证数据科学专属问答卡片包含 4 门基础课、8 大范畴、GPA 2.8/75 要求与正确 CDS 专页链接
        r_ds = client.post("/api/ask", json={"question": "介绍一下澳门大学数据科学硕士有哪些方向和GPA要求"}).json()
        assert "2.8" in r_ds["answer"] and "人工智能应用" in r_ds["answer"]
        assert any("cds.iaibs.um.edu.mo" in s["url"] for s in r_ds["sources"])

        # 搜索“数据科学”或“微电子”时，实质招生归口学院 FIC 正常命中；搜索其他学院专业在默认模式下隐藏
        fac_ds = client.get("/api/faculties?degree=master&q=数据科学").json()["units"]
        assert fac_ds and fac_ds[0]["id"] == "FIC"
        fac_ime = client.get("/api/faculties?degree=master&q=微电子").json()["units"]
        assert fac_ime and fac_ime[0]["id"] == "FIC"
        assert client.get("/api/faculties?degree=phd&q=DBA").json()["units"] == []

        # 咨询其他学院时，仅返回该院官方联系方式而不暴露具体专业列表
        r_other_fac = client.post("/api/ask", json={"question": "工商管理学院FBA怎么联系"}).json()
        assert r_other_fac["contact_card"]["unit"]["id"] == "FBA"
        assert "fba.um.edu.mo" in r_other_fac["contact_card"]["unit"]["website"]

        # 验证底层完整数据保留：开启 ACTIVE_PROGRAMME_UNITS=* 时可随时无损恢复全校 16 个学术单位
        monkeypatch.setattr(settings, "active_units_raw", "*")
        fac_all = client.get("/api/faculties").json()
        assert len(fac_all["units"]) == 16
        unit_map = {u["id"]: u for u in fac_all["units"]}
        assert {"FIC", "FEG", "FSC", "FMD", "FDS", "IAIBS", "ISCT", "ICI", "IME", "ICMS", "IAPME"}.issubset(unit_map)
        for partner_id in ("FAH", "FBA", "FMD", "FLL", "FSS", "FED"):
            jm = unit_map[partner_id]["joint_master_programmes"]
            assert any("数据科学" in p["name"] and p["apply_unit"] == "FIC" for p in jm)
        monkeypatch.setattr(settings, "active_units_raw", "FIC,FEG")

        # 验证全校 17 个官方单位官网与联系方式 SQLite 数据库及管理更新接口
        contacts = client.get("/api/contacts").json()["items"]
        assert len(contacts) == 17
        assert all(c["website"].startswith("https://") and c["email"] and c["phone"] for c in contacts)
        upd = client.put("/admin/contacts/FIC", headers=headers, json={
            "website": "https://fic.um.edu.mo/",
            "programmes_url": "https://fic.um.edu.mo/programmes/",
            "email": "fic.enquiry@um.edu.mo",
            "phone": "+853 8822 4963",
            "address": "澳门大学 E11 大楼 4040 室（已核验）",
        }).json()
        assert upd["ok"] is True
        fic_ct = client.get("/api/contacts?q=FIC").json()["items"][0]
        assert "已核验" in fic_ct["address"]

        # 验证留言板已预置高频已答与待答热问（部分回答）
        board_summary = client.get("/api/board").json()
        assert board_summary["counts"]["answered"] >= 8
        assert board_summary["counts"]["pending"] >= 3

        # 学费已标明“往年”参考口径，且支持传入具体 programme 上下文
        r_fee = client.post("/api/ask", json={
            "question": "澳门大学硕士学费多少钱", "degree": "master", "faculty": "FIC", "programme": "理学硕士学位（人工智能）"
        }).json()
        assert "往年" in r_fee["answer"] and "250" in r_fee["answer"]

        # 验证 FIC 与 FEG 官方硕士招生群二维码静态资源与配置接口可正常访问
        hot_data = client.get("/api/hot").json()
        grp_items = hot_data["group"]["items"]
        assert [g["id"] for g in grp_items] == ["FIC", "FEG"]
        for g in grp_items:
            qr_resp = client.get(g["qr"])
            assert qr_resp.status_code == 200 and qr_resp.headers["content-type"].startswith("image/png")

        # 验证每月 20 元硬上限预算熔断器：未超额时允许调用，当月累计满 20 元后立即自动熔断并降级为免费卡片直答
        monkeypatch.setattr(settings, "llm_api_key", "sk-mock-key")
        monkeypatch.setattr(settings, "monthly_llm_budget_cny", 20.0)
        assert client.get("/api/hot").json()["llm_enabled"] is True
        from app.main import state as app_state
        app_state.store.record_llm_usage(prompt_tokens=5_000_000, completion_tokens=1_500_000)  # 10.0 + 12.0 = ¥22.0 > ¥20.0
        assert app_state.store.can_use_llm(20.0) is False
        assert client.get("/api/hot").json()["llm_enabled"] is False
        r_after_cap = client.post("/api/ask", json={"question": "想问下推荐信的部分可以先不填，等提交了申请再补填吗"}).json()
        assert r_after_cap["mode"] in ("faq", "extractive")
        assert "推荐人" in r_after_cap["answer"]

        # 验证公益声明、网申红框实操图静态资源、SSE 流式接口与留言板防重复/防刷限流
        assert "校园大使纯公益网站" in client.get("/api/hot").json()["welcome"]
        for step_img in ("/static/images/guide/step_09_programme.png", "/static/images/guide/step_12_referee.png", "/static/images/guide/step_20_pay.png"):
            img_r = client.get(step_img)
            assert img_r.status_code == 200 and img_r.headers["content-type"].startswith("image/png")

        with client.stream("POST", "/api/ask/stream", json={"question": "2027/2028 学年硕士申请开放与截止时间是什么时候？"}) as sresp:
            assert sresp.status_code == 200
            raw_sse = "".join(sresp.iter_text())
            assert "event: delta" in raw_sse and "event: done" in raw_sse and "12 月 3 日" in raw_sse

        # 重复留言拦截（400）与每 10 分钟 3 条频率上限（第 4 条触发 429）
        dup_r = client.post("/api/board", json={"question": "跨专业申数据科学需要提前学Python吗？"})
        assert dup_r.status_code == 400
        r_limit_4 = client.post("/api/board", json={"question": "第四条不同内容的留言测试限流保护"})
        assert r_limit_4.status_code == 429

        # 验证双层 SQLite 知识目录（Tier 1 official 官网政策 + Tier 2 guide 实操指引）与检索接口
        cat = client.get("/api/catalog").json()
        assert cat["stats"]["official"] >= 10 and cat["stats"]["guide"] >= 10
        cat_fo = client.get("/api/catalog?q=e-Debit+Note&tier=official").json()["items"]
        assert any(it["entry_id"] == "official-fo-tuition-payment" for it in cat_fo)

        # 验证官网抓取条目命中（分期交学费）与未命中时的精准职能部门路由（FO / SRS）及主观选专业拒评
        monkeypatch.setattr(settings, "llm_api_key", "")
        r_installment = client.post("/api/ask", json={"question": "澳门大学硕士学费是一次性交还是按学期分期交？"}).json()
        assert "e-Debit Note" in r_installment["answer"] or "分学期" in r_installment["answer"]
        assert any(d["id"] == "FO" for d in r_installment["contact_card"]["departments"])

        r_miss_dorm = client.post("/api/ask", json={"question": "宿舍床垫尺寸多少厘米能不能养宠物猫"}).json()
        assert r_miss_dorm["mode"] == "fallback"
        assert any(d["id"] == "SRS" for d in r_miss_dorm["contact_card"]["departments"])

        r_subj = client.post("/api/ask", json={"question": "帮我选专业哪个专业更好找工作"}).json()
        assert r_subj["mode"] == "fallback" and "客观" in r_subj["answer"]

        # 验证官网抓取 HTML 清洗器与 SQLite 快照表读写
        from scripts.sync_um_official import extract_official_html
        title, cleaned, digest = extract_official_html(
            "<html><head><title>UM GRS</title><style>.x{}</style></head>"
            "<body><nav>Menu</nav><main><h1>Master Admissions 2027/2028</h1><p>Application fee MOP 250 non-refundable.</p></main></body></html>"
        )
        assert title == "UM GRS" and "MOP 250" in cleaned and "Menu" not in cleaned and len(digest) == 16
        app_state.store.upsert_official_snapshot(
            page_key="unit-test-grs", title=title, url="https://grs.um.edu.mo/", content_hash=digest, extracted_text=cleaned
        )
        assert app_state.store.get_official_snapshot("unit-test-grs")["content_hash"] == digest

        # 验证留言板已清理非 FIC/FEG 内容（仅保留 FIC、FEG 与通用 ''）
        public_items = client.get("/api/board").json()["items"]
        assert all(it["faculty"] in ("", "FIC", "FEG") for it in public_items)

        # 验证双角色工作台账号（校园大使 ambassador + 学院 Staff 账号）权限隔离与低辨识度署名
        assert client.get("/staff").status_code == 200
        coord_login = client.post("/api/staff/login", json={"username": "faculty_staff", "password": settings.staff_coord_pass})
        assert coord_login.status_code == 200 and coord_login.json()["staff"]["role"] == "coordinator"
        assert coord_login.json()["staff"]["display_name"] == "学院 Staff"
        # 学院 Staff 账号可读取与回复留言板，且默认自动附带“学院 Staff 回复”低辨识度署名，访问系统重载接口返回 403
        assert client.get("/admin/board").status_code == 200
        assert client.post("/admin/reload").status_code == 403
        rep_coord = client.post(f"/admin/board/{p_pub['id']}/reply", json={
            "answer": "数据科学硕士欢迎跨学科同学申请，建议提前熟悉 Python 基础语法。", "publish": True
        }).json()
        assert rep_coord["ok"] is True and "学院 Staff" in rep_coord["responder_title"]
        wall_coord = [x for x in client.get("/api/board").json()["items"] if x["id"] == p_pub["id"]][0]
        assert "学院 Staff" in wall_coord["responder_title"] and "主任" not in wall_coord["responder_title"]

        # 切换登录校园大使主管理账号 ambassador：拥有全量统计与密码管理权限
        amb_login = client.post("/api/staff/login", json={"username": "ambassador", "password": settings.staff_ambassador_pass})
        assert amb_login.status_code == 200 and amb_login.json()["staff"]["role"] == "admin"
        me_adm = client.get("/api/staff/me").json()
        assert len(me_adm["accounts"]) == 2
        assert client.get("/admin/stats").status_code == 200
        pw_chg = client.post("/api/staff/password", json={"new_password": "NewStrongPass2027!"}).json()
        assert pw_chg["ok"] is True
        client.post("/api/staff/logout")


def test_grounded_navigator_middle_ground(tmp_path: Path, monkeypatch):
    """验证方案 B（黄金中间态）：快捷气泡秒出 vs 手动打字走 DeepSeek、带条件选校放行核对门槛、多轮指代继承。"""
    from app import llm

    monkeypatch.setattr(settings, "db_path", str(tmp_path / "nav.db"))
    monkeypatch.setattr(settings, "llm_api_key", "sk-mock-deepseek-key")
    monkeypatch.setattr(settings, "monthly_llm_budget_cny", 20.0)

    captured_prompts = []

    async def fake_chat_with_usage(messages, temperature=0.2, max_tokens=800):
        captured_prompts.append(messages)
        return (
            "按官网规定，你的均分（80/100）与六级（450 ≥ 430）均已达到最低报名门槛 [1][2]。"
            "如需交流就读体验，欢迎在下方答疑留言板提问。",
            {"prompt_tokens": 620, "completion_tokens": 95, "cache_hit_tokens": 380},
        )

    monkeypatch.setattr(llm, "chat_with_usage", fake_chat_with_usage)

    with TestClient(app) as client:
        # 1) 点击预设快捷气泡（quick_pick=True）：0 成本秒出固定卡片，不调 DeepSeek
        r_quick = client.post("/api/ask", json={
            "question": "申请澳大硕士要准备哪些材料？",
            "quick_pick": True,
        }).json()
        assert r_quick["mode"] == "faq"
        assert len(captured_prompts) == 0

        # 2) 用户手动输入具体细节子问题（quick_pick=False）：不死板背诵整张卡，交由 DeepSeek 针对性裁剪
        r_typed = client.post("/api/ask", json={
            "question": "我是大四在读生还没拿到毕业证，网申系统怎么上传学历材料？",
            "quick_pick": False,
        }).json()
        assert r_typed["mode"] == "rag"
        assert len(captured_prompts) == 1
        assert "在读证明" in captured_prompts[-1][-1]["content"]

        # 3) 纯空泛算命（无任何具体条件与上下文）：0 成本柔性引导补充条件或去留言板，不浪费 Token
        r_bare = client.post("/api/ask", json={"question": "我能录上吗？"}).json()
        assert r_bare["mode"] == "fallback"
        assert "答疑留言板" in r_bare["answer"] and "官方最低报名门槛" in r_bare["answer"]
        assert len(captured_prompts) == 1

        # 4) 带具体分数与专业的选校对比提问：不被硬正则一刀切拦截，自动富集两专业与门槛资料送入 DeepSeek
        r_cmp = client.post("/api/ask", json={
            "question": "我本科软件工程，均分80，六级450，纠结报人工智能还是数据科学，哪个更稳一点？",
        }).json()
        assert r_cmp["mode"] == "rag"
        assert len(captured_prompts) == 2
        ctx_cmp = captured_prompts[-1][-1]["content"]
        assert "2.8/4.0" in ctx_cmp and "430" in ctx_cmp and "人工智能" in ctx_cmp

        # 5) 长句多轮追问指代承接（>14 字且不含专业名）：自动继承上一轮锁定的“数据科学”联合检索
        r_follow = client.post("/api/ask", json={
            "question": "那跨专业本科没有编程基础可以报吗？接受六级吗？",
            "history": [
                {"role": "user", "content": "数据科学硕士有哪些专精方向？"},
                {"role": "assistant", "content": "数据科学理学硕士共设 8 个专精方向……"},
            ],
        }).json()
        assert r_follow["mode"] == "rag"
        assert len(captured_prompts) == 3
        ctx_follow = captured_prompts[-1][-1]["content"]
        assert "数据科学" in ctx_follow and "430" in ctx_follow

        # 6) 完全无关或库外细节：仍由检索守门员直接拦截（0 Token 消耗），返回对应部门联系卡
        r_cat = client.post("/api/ask", json={"question": "宿舍床垫尺寸多少厘米能不能养宠物猫"}).json()
        assert r_cat["mode"] == "fallback"
        assert len(captured_prompts) == 3

        # 7) 新增“补交/修改错误材料发邮件处理机制”问答命中与上下文注入校验
        r_amend_quick = client.post("/api/ask", json={
            "question": "网申提交后材料传错了，发邮件给研究生院补交怎么处理？",
            "quick_pick": True,
        }).json()
        assert r_amend_quick["mode"] == "faq"
        assert "转发" in r_amend_quick["answer"] and "遗漏" in r_amend_quick["answer"]

        r_amend_typed = client.post("/api/ask", json={
            "question": "我昨天发现成绩单传错了发邮件给研究生院一直没回复，还要再发一次吗？",
            "quick_pick": False,
        }).json()
        assert r_amend_typed["mode"] == "rag"
        assert "转发" in captured_prompts[-1][-1]["content"] and "间隔一段时间" in captured_prompts[-1][-1]["content"]


def test_visual_zero_code_cms_and_undo(tmp_path: Path, monkeypatch):
    """验证零代码双模可视化编辑：权限隔离、界面文案指哪改哪与繁简联动、知识库/专业热更新、图片魔数校验与一键撤回。"""
    import base64

    monkeypatch.setattr(settings, "db_path", str(tmp_path / "cms.db"))
    monkeypatch.setattr(settings, "llm_api_key", "")

    with TestClient(app) as client:
        # 1) 未登录学生视角：/api/hot 不暴露编辑身份，直接调 /api/cms/* 一律返回 401
        hot_guest = client.get("/api/hot?lang=zh-CN").json()
        assert hot_guest["editor_staff"] is None
        assert client.put("/api/cms/ui", json={"config_key": "i18n.groupCard", "value": {"zh-CN": "x"}}).status_code == 401
        assert client.get("/api/cms/faqs").status_code == 401
        assert client.post("/api/cms/upload", json={"filename": "a.png", "data_url": "YWJj"}).status_code == 401

        # 2) 使用老师（学院 Staff）账号登录：普通 /api/hot 仍保持纯净学生视角，仅带 edit=1 时返回编辑会话
        lg = client.post("/api/staff/login", json={"username": "faculty_staff", "password": settings.staff_coord_pass})
        assert lg.status_code == 200
        assert client.get("/api/hot?lang=zh-CN").json()["editor_staff"] is None
        hot_staff = client.get("/api/hot?lang=zh-CN&edit=1").json()
        assert hot_staff["editor_staff"]["username"] == "faculty_staff"

        # 3) 模式 A：主页“指哪改哪”去掉招生群卡片的 ↗ 并修改留言板简介，验证简/繁体自动联动
        r_ui1 = client.put("/api/cms/ui", json={
            "config_key": "i18n.groupCard",
            "value": {"zh-CN": "💬 FIC / FEG 官方硕士招生群"},
            "label": "官方招生群卡片标题",
        }).json()
        r_ui2 = client.put("/api/cms/ui", json={
            "config_key": "i18n.boardDesc",
            "value": {"zh-CN": "两院申请问题精选 · 支持匿名提问"},
            "label": "答疑留言板副标题",
        }).json()
        assert r_ui1["ok"] and r_ui2["ok"]

        hot_cn = client.get("/api/hot?lang=zh-CN").json()
        assert hot_cn["ui_overrides"]["groupCard"] == "💬 FIC / FEG 官方硕士招生群"
        assert hot_cn["ui_overrides"]["boardDesc"] == "两院申请问题精选 · 支持匿名提问"
        hot_hk = client.get("/api/hot?lang=zh-HK").json()
        assert "碩士招生群" in hot_hk["ui_overrides"]["groupCard"]
        assert "匿名提問" in hot_hk["ui_overrides"]["boardDesc"]

        # 4) 图片上传魔数安全校验：伪造文本文件被 400 拦截，真实 1x1 PNG 上传成功并可访问
        fake_b64 = base64.b64encode(b"not-an-image-script").decode()
        assert client.post("/api/cms/upload", json={"filename": "bad.png", "data_url": fake_b64}).status_code == 400
        tiny_png = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xff\xff?"
            b"\x00\x05\xfe\x02\xfe\xdc\xccY\xe7\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        up_res = client.post("/api/cms/upload", json={
            "filename": "qr.png",
            "data_url": "data:image/png;base64," + base64.b64encode(tiny_png).decode(),
        })
        assert up_res.status_code == 200
        up_url = up_res.json()["url"]
        assert client.get(up_url).status_code == 200

        # 5) 模式 B：老师在图形后台新增一条自定义问答卡，0.1s 热更新后学生提问立即命中
        r_faq = client.post("/api/cms/faqs", json={
            "question": "信息学院新生迎新说明会一般在几月举行？",
            "answer": "信息科学及计算学院（FIC）研究生迎新说明会通常在每年 **8 月中下旬** 开学周举行。",
            "similar": ["FIC研究生迎新会什么时候开", "信息学院开学迎新说明会几月份"],
            "source_tier": "guide",
            "degree": "all",
            "faculties": ["FIC"],
            "source": "https://fic.um.edu.mo/",
        }).json()
        assert r_faq["ok"] is True
        ask_new = client.post("/api/ask", json={"question": "信息学院新生迎新说明会一般在几月举行？", "quick_pick": True}).json()
        assert "8 月中下旬" in ask_new["answer"]

        # 6) 模式 B：老师修改专业跳转链接与院系电话，前台导航接口即时同步
        progs = client.get("/api/cms/programmes?unit_id=FIC").json()["items"]
        assert len(progs) >= 3
        first_p = progs[0]
        client.post("/api/cms/programmes", json={
            "prog_key": first_p["prog_key"],
            "unit_id": "FIC",
            "degree": first_p["degree"],
            "prog_kind": first_p["prog_kind"],
            "name": first_p["name"],
            "code": first_p["code"],
            "url": "https://fic.um.edu.mo/custom-test-programme/",
        })
        fac_units = client.get("/api/faculties").json()["units"]
        fic_u = [u for u in fac_units if u["id"] == "FIC"][0]
        assert any(p.get("url") == "https://fic.um.edu.mo/custom-test-programme/" for p in fic_u["master_programmes"])

        ct_upd = client.put("/admin/contacts/FIC", json={
            "website": "https://fic.um.edu.mo/",
            "programmes_url": "https://fic.um.edu.mo/",
            "email": "fic.enquiry@um.edu.mo",
            "phone": "+853 8822 4963 / 9999",
            "address": "E11",
        })
        assert ct_upd.status_code == 200

        # 7) 一键撤回（Undo）：回滚界面文案与新增问答，验证立即恢复出厂状态
        revs = client.get("/api/cms/revisions").json()["items"]
        assert len(revs) >= 4
        rev_Revert1 = client.post(f"/api/cms/revisions/{r_ui1['revision_id']}/revert").json()
        assert rev_Revert1["ok"] is True
        hot_after_undo = client.get("/api/hot?lang=zh-CN").json()
        assert "groupCard" not in hot_after_undo["ui_overrides"]

        rev_RevertFaq = client.post(f"/api/cms/revisions/{r_faq['revision_id']}/revert").json()
        assert rev_RevertFaq["ok"] is True
