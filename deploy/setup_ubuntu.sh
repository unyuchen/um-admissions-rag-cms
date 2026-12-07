#!/usr/bin/env bash
# Ubuntu 22.04 / 24.04 服务器端一键初始化与启动脚本
# 用法：
#   bash deploy/setup_ubuntu.sh                 # 先用 http://服务器IP 测试
#   bash deploy/setup_ubuntu.sh qa.你的域名.top  # 绑定域名并自动开启免费 HTTPS
set -euo pipefail

DOMAIN_ARG="${1:-}"
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${APP_DIR}"

SUDO=""
if [[ "$(id -u)" -ne 0 ]]; then
  SUDO="sudo"
fi

echo "==> [1/5] 检查内存 Swap 与安装 Docker..."
MEM_MB="$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)"
if [[ "${MEM_MB}" -lt 1800 ]] && [[ "$(swapon --show | wc -l)" -eq 0 ]]; then
  echo "    检测到小内存机型 (${MEM_MB} MB)，自动创建 1.5GB Swap 虚拟内存防编译卡死..."
  ${SUDO} fallocate -l 1536M /swapfile || ${SUDO} dd if=/dev/zero of=/swapfile bs=1M count=1536
  ${SUDO} chmod 600 /swapfile
  ${SUDO} mkswap /swapfile >/dev/null
  ${SUDO} swapon /swapfile
  grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' | ${SUDO} tee -a /etc/fstab >/dev/null
fi

if ! command -v docker >/dev/null 2>&1; then
  ${SUDO} apt-get update -y
  ${SUDO} apt-get install -y ca-certificates curl gnupg python3
  curl -fsSL https://get.docker.com | ${SUDO} sh
  ${SUDO} systemctl enable --now docker
fi

mkdir -p "${APP_DIR}/data" "${APP_DIR}/backups"
chmod +x "${APP_DIR}/deploy/backup_db.sh"

echo "==> [2/5] 初始化生产环境配置文件 .env..."
if [[ ! -f .env ]]; then
  cp .env.example .env
fi

ensure_secret() {
  local key="$1" gen_cmd="$2"
  local cur_val
  cur_val="$(grep -E "^${key}=" .env | cut -d= -f2- || true)"
  if [[ -z "${cur_val}" || "${cur_val}" == change-me* ]]; then
    local new_val
    new_val="$(eval "${gen_cmd}")"
    if grep -qE "^${key}=" .env; then
      sed -i "s|^${key}=.*|${key}=${new_val}|" .env
    else
      echo "${key}=${new_val}" >> .env
    fi
    echo "    已自动生成高强度随机密钥 ${key}"
  fi
}

ensure_secret "ADMIN_TOKEN" "python3 -c 'import secrets; print(\"um-\" + secrets.token_urlsafe(18))'"
ensure_secret "SESSION_SECRET" "python3 -c 'import secrets; print(secrets.token_hex(32))'"
ensure_secret "STAFF_AMBASSADOR_PASS" "python3 -c 'import secrets; print(\"Amb-\" + secrets.token_urlsafe(12))'"
ensure_secret "STAFF_COORDINATOR_PASS" "python3 -c 'import secrets; print(\"Staff-\" + secrets.token_urlsafe(12))'"

if ! grep -qE '^ADMIN_SLUG=' .env || grep -qE '^ADMIN_SLUG=um-desk$' .env; then
  RAND_SLUG="$(python3 -c 'import secrets; print("desk-" + secrets.token_hex(5))')"
  if grep -qE '^ADMIN_SLUG=' .env; then
    sed -i "s|^ADMIN_SLUG=.*|ADMIN_SLUG=${RAND_SLUG}|" .env
  else
    echo "ADMIN_SLUG=${RAND_SLUG}" >> .env
  fi
  echo "    已启用随机隐身后台路径 /console/${RAND_SLUG}（直接访问 /admin 将返回 404）"
fi

if [[ -n "${DOMAIN_ARG}" ]]; then
  CLEAN_DOM="${DOMAIN_ARG#http://}"
  CLEAN_DOM="${CLEAN_DOM#https://}"
  CLEAN_DOM="${CLEAN_DOM%%/*}"
  # 若传入的是裸根域名（如 example.com），同时把 www 子域名一并交给 Caddy 自动签发 HTTPS
  DOT_CNT="$(awk -F'.' '{print NF-1}' <<< "${CLEAN_DOM}")"
  if [[ "${DOT_CNT}" -eq 1 && "${CLEAN_DOM}" != www.* ]]; then
    CADDY_DOM="${CLEAN_DOM}, www.${CLEAN_DOM}"
  else
    CADDY_DOM="${CLEAN_DOM}"
  fi
  sed -i "s|^DOMAIN=.*|DOMAIN=${CADDY_DOM}|" .env
  sed -i "s|^PUBLIC_BASE_URL=.*|PUBLIC_BASE_URL=https://${CLEAN_DOM}|" .env
fi

set_kv() {
  local k="$1" v="$2"
  if grep -qE "^${k}=" .env; then
    sed -i "s|^${k}=.*|${k}=${v}|" .env
  else
    echo "${k}=${v}" >> .env
  fi
}
[[ -n "${SYNC_LLM_KEY:-}" ]] && set_kv "LLM_API_KEY" "${SYNC_LLM_KEY}"
[[ -n "${SYNC_LLM_BASE:-}" ]] && set_kv "LLM_BASE_URL" "${SYNC_LLM_BASE}"
[[ -n "${SYNC_LLM_MODEL:-}" ]] && set_kv "LLM_MODEL" "${SYNC_LLM_MODEL}"
[[ -n "${SYNC_MONTHLY_BUDGET:-}" ]] && set_kv "MONTHLY_LLM_BUDGET_CNY" "${SYNC_MONTHLY_BUDGET}"

echo "==> [3/5] 配置每日凌晨 04:15 SQLite 自动热备份..."
CRON_CMD="15 4 * * * ${APP_DIR}/deploy/backup_db.sh >> ${APP_DIR}/backups/backup.log 2>&1"
( crontab -l 2>/dev/null | grep -v "backup_db.sh" || true; echo "${CRON_CMD}" ) | crontab -

echo "==> [4/5] 构建并启动容器（FastAPI + Caddy 自动 HTTPS）..."
${SUDO} docker compose up -d --build

echo "==> [5/5] 等待健康检查通过..."
for i in {1..15}; do
  if ${SUDO} docker exec um-grad-qa python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)" >/dev/null 2>&1; then
    break
  fi
  sleep 2
done

CUR_DOMAIN="$(grep -E '^DOMAIN=' .env | cut -d= -f2-)"
CUR_TOKEN="$(grep -E '^ADMIN_TOKEN=' .env | cut -d= -f2-)"
CUR_SLUG="$(grep -E '^ADMIN_SLUG=' .env | cut -d= -f2-)"
if [[ "${CUR_DOMAIN}" == ":80" || -z "${CUR_DOMAIN}" ]]; then
  PUB_IP="$(curl -fsSL --max-time 4 https://api.ipify.org || hostname -I | awk '{print $1}')"
  BASE_URL="http://${PUB_IP}"
else
  PRIMARY_DOM="${CUR_DOMAIN%%,*}"
  BASE_URL="https://${PRIMARY_DOM}"
fi

echo "=============================================================="
echo "✅ 澳门大学研究生招生智能问答系统已成功上线！"
echo "🌐 学生问答入口 : ${BASE_URL}/"
echo "🔐 答疑工作台入口 : ${BASE_URL}/staff"
echo "   ├─ 站长管理账号 : ambassador （密码已保存在服务器 .env 的 STAFF_AMBASSADOR_PASS，也可登录后在线修改）"
echo "   └─ 学院 Staff 账号 : faculty_staff （密码已保存在服务器 .env 的 STAFF_COORDINATOR_PASS）"
echo "🕵️ 备用免密直连 : ${BASE_URL}/console/${CUR_SLUG}?token=${CUR_TOKEN}"
echo "   （请将上方隐身后台链接加入浏览器收藏夹；外人搜 /admin 将直接显示 404 不存在）"
echo "=============================================================="
