#!/usr/bin/env bash
# 在你的 Mac 本地运行：一键将本地代码打包推送到香港云服务器并启动/更新（保留线上数据库与 .env 不丢失！）
# 用法：
#   1) 还没买域名，先用服务器 IP 上线测试：
#      bash scripts/deploy_to_server.sh root@你的服务器IP
#   2) 买好域名并解析 A 记录到服务器 IP 后，一键开启自动 HTTPS：
#      bash scripts/deploy_to_server.sh root@你的服务器IP qa.你的域名.top
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "用法: bash scripts/deploy_to_server.sh <root@服务器IP> [你的域名]"
  echo "示例: bash scripts/deploy_to_server.sh root@43.132.xx.xx qa.um-advisor.top"
  exit 1
fi

REMOTE_HOST="$1"
DOMAIN_ARG="${2:-}"
REMOTE_DIR="/opt/um-grad-qa"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP_TAR="/tmp/um_grad_qa_release.tar.gz"

echo "==> [1/3] 正在打包本地项目文件（自动排除 .venv / .env / 本地测试数据库）..."
COPYFILE_DISABLE=1 tar -czf "${TMP_TAR}" -C "${ROOT_DIR}" \
  --exclude=".git" \
  --exclude=".venv" \
  --exclude="__pycache__" \
  --exclude=".pytest_cache" \
  --exclude=".env" \
  --exclude="data/*.db*" \
  --exclude="data/uploads" \
  --exclude="backups" \
  --exclude=".DS_Store" \
  .

SIZE_KB="$(du -k "${TMP_TAR}" | awk '{print $1}')"
echo "    打包完成（体积约 ${SIZE_KB} KB）"

SSH_OPTS=(-o StrictHostKeyChecking=accept-new -o ControlMaster=auto -o ControlPath=/tmp/umqa-ssh-%C -o ControlPersist=5m)

echo "==> [2/3] 正在连接云服务器 ${REMOTE_HOST}（请粘贴一次服务器密码并回车，屏幕不显示字符属正常现象）..."
ssh "${SSH_OPTS[@]}" "${REMOTE_HOST}" "sudo mkdir -p ${REMOTE_DIR} && sudo chown -R \$(whoami) ${REMOTE_DIR}"
scp "${SSH_OPTS[@]}" "${TMP_TAR}" "${REMOTE_HOST}:/tmp/um_grad_qa_release.tar.gz"
rm -f "${TMP_TAR}"

echo "==> [3/3] 正在远程解压并自动安装启动 Docker + Caddy 服务（首次约需 1-2 分钟）..."
LOCAL_ENV="${ROOT_DIR}/.env"
ENV_EXPORTS=""
if [[ -f "${LOCAL_ENV}" ]]; then
  L_KEY="$(grep -E '^LLM_API_KEY=' "${LOCAL_ENV}" | cut -d= -f2- || true)"
  L_BASE="$(grep -E '^LLM_BASE_URL=' "${LOCAL_ENV}" | cut -d= -f2- || true)"
  L_MOD="$(grep -E '^LLM_MODEL=' "${LOCAL_ENV}" | cut -d= -f2- || true)"
  L_BUD="$(grep -E '^MONTHLY_LLM_BUDGET_CNY=' "${LOCAL_ENV}" | cut -d= -f2- || true)"
  ENV_EXPORTS="SYNC_LLM_KEY='${L_KEY}' SYNC_LLM_BASE='${L_BASE}' SYNC_LLM_MODEL='${L_MOD}' SYNC_MONTHLY_BUDGET='${L_BUD}'"
fi
ssh "${SSH_OPTS[@]}" "${REMOTE_HOST}" "rm -rf ${REMOTE_DIR}/knowledge/docs && tar -xzf /tmp/um_grad_qa_release.tar.gz -C ${REMOTE_DIR} && rm -f /tmp/um_grad_qa_release.tar.gz && ${ENV_EXPORTS} bash ${REMOTE_DIR}/deploy/setup_ubuntu.sh '${DOMAIN_ARG}'"
