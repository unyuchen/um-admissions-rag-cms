# University of Macau Graduate Admissions Intelligent Q&A & Visual CMS

面向**澳门大学（University of Macau, UM）研究生招生信息查询与网申排障**的开源智能问答与零代码可视化内容管理系统，专精**信息科学及计算学院 FIC** 与**工学院 FEG** 的硕博项目导航。支持**响应式桌面 和 微信 H5 双端自适应**、**双平台群分享物料生成**以及**微信公众号 XML 被动回复接入**。

- 📐 系统架构设计说明：[docs/architecture.md](./docs/architecture.md)
- 🚀 Docker + Caddy 自动 HTTPS 部署指南：[docs/deploy_guide.md](./docs/deploy_guide.md)

---

## ✨ 核心架构亮点

1. **“结构化事实推理向导”混合 RAG 引擎，零臆测与温度的结合**
   - **双层权威知识底座**：将核验数据划分为 `[官网政策]`（Tier-1，支持通过 `scripts/sync_um_official.py` 对官网做 SHA-256 礼貌增量核验）与 `[网申指引]`（Tier-2，涵盖 22 步网申系统红框实操排障截图）；
   - **智能分流与多轮指代记忆**：预设快捷气泡点击走 `0ms` 零成本卡片直出；用户手动输入的具体提问经多轮主语指代消解与门槛/专业卡片自动富集后，由 DeepSeek 流式（SSE）执行**硬门槛对号入座**与**跨专业客观差异对比**，严守“只摆事实与对比、绝不主观预测录取概率”边界；
   - **检索守门员与职能部门精准路由**：本地知识库无匹配依据时直接由 Gatekeeper 零 Token 拦截，自动按问题主题（学费财务 FO / 研究生宿舍 SRS / 签证迎新 SAO / 各学院与研究生院 GRS）弹出官方联络卡与一键带入问题的答疑留言板。

2. **零代码双模可视化编辑系统（Zero-Code Visual CMS）**
   - **模式 A（前台“指哪改哪”内联编辑 + `390px` 手机仿真框）**：授权人员登录 `/staff` 后可在真实主页直接点选任意标题、按钮、副标、网申各期日程、热门问题气泡或上传替换群二维码，支持简体中文修改自动联动繁体转换及桌面端一键切换 `390px` 手机仿真预览；
   - **模式 B（图形化知识库与专业工作台）**：零 YAML/代码门槛增删改查 AI 问答条目、上传指引截图、调整学院专业跳转链接与全校 17 单位联系方式，保存后 `0.1 秒` 内存热重建 BM25/TF-IDF 索引；
   - **发版防覆盖与一键撤回（Undo）**：所有自定义改动与上传图片均持久化于隔离的 `data/` 目录（代码重部署不丢失），并内置 `cms_revisions` 版本审计栈支持任意一步一键回滚。

3. **纵深安全与成本防护（Security & Cost Guardrails）**
   - **零硬编码凭证**：所有 API Key、PBKDF2-HMAC-SHA256 账号密码与 HMAC-SHA256 会话签名密钥均通过环境变量注入或启动时密码学随机生成；
   - **三重防刷与预算熔断**：单 IP 滑动窗口限流 + 魔数（Magic Bytes）图片上传校验 + 按自然月精确计量 Token 费用并在触及 `MONTHLY_LLM_BUDGET_CNY` 时自动无感降级至免费检索模式。

---

## 🛠️ 本地快速启动

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp -n .env.example .env
# 在 .env 中按需配置 STAFF_AMBASSADOR_PASS、STAFF_COORDINATOR_PASS 及可选的 LLM_API_KEY

# 运行检索基准评测与自动化测试套件
python3 scripts/eval.py
pytest -q

# 启动本地开发服务
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

- **学生问答主页**：`http://127.0.0.1:8000/`
- **答疑与零代码可视化工作台**：`http://127.0.0.1:8000/staff`
- **双平台群分享海报与防风控话术中心**：`http://127.0.0.1:8000/share`
- **官网悬浮挂件嵌入演示**：`http://127.0.0.1:8000/demo`

---

## 📄 免责声明

本项目为面向学术交流与校园公益答疑的开源技术示范系统，所有招生简章、申请截止日期与录取标准均以澳门大学研究生院（GRS）及各学院官方网站最新公布为准。
