#!/usr/bin/env bash
# 一键把优化后的 sph-download-skill 推送到你自己的 GitHub（版本号见 VERSION）。
# 不依赖 gh CLI，也不依赖 WorkBuddy 的 GitHub 集成权限——用你自己的 PAT。
#
# 用法：
#   ./push-to-github.sh <你的GitHub用户名>
#   脚本会提示你粘贴个人访问令牌（PAT，需勾选 repo 权限），输入不回显。
#
# 例：./push-to-github.sh JohnGH2023
set -euo pipefail

USERNAME="${1:-}"
if [ -z "$USERNAME" ]; then
  echo "用法: $0 <你的GitHub用户名>" >&2
  exit 1
fi

REPO_NAME="sph-download-skill"
VERSION="2.1.0"   # 发版时只改这一处: 仓库描述和标签都用它
REPO_URL="https://github.com/${USERNAME}/${REPO_NAME}.git"
cd "$(dirname "$0")"

echo "==> 目标仓库: $REPO_URL"
echo "==> 请粘贴个人访问令牌（PAT，需 repo 权限；输入不会显示在屏幕上）:"
read -r -s TOKEN
echo
if [ -z "$TOKEN" ]; then
  echo "令牌为空，已取消。" >&2
  exit 1
fi

# 用 PAT 调 GitHub API 创建仓库（已存在会返回 422，忽略即可）
echo "==> 确保远程仓库存在..."
HTTP_CODE=$(curl -s -o /tmp/gh_create_repo_resp.json -w "%{http_code}" \
  -X POST \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "Accept: application/vnd.github+json" \
  -H "X-GitHub-Api-Version: 2022-11-28" \
  https://api.github.com/user/repos \
  -d "{\"name\":\"${REPO_NAME}\",\"private\":false,\"description\":\"视频号下载+转写+总结+截图+IMA同步 Skill (v${VERSION})\"}")
if [ "$HTTP_CODE" = "201" ]; then
  echo "==> 仓库创建成功"
elif [ "$HTTP_CODE" = "422" ]; then
  echo "==> 仓库已存在，继续推送"
else
  echo "==> 创建仓库返回 HTTP ${HTTP_CODE}，响应："
  cat /tmp/gh_create_repo_resp.json
  echo
  echo "请检查令牌是否勾选了 repo 权限。" >&2
  exit 1
fi

# 用带令牌的 URL 推送，推送后立即还原为干净 URL（令牌不落盘）
echo "==> 推送 main 分支..."
git remote remove origin 2>/dev/null || true
git remote add origin "https://${TOKEN}@github.com/${USERNAME}/${REPO_NAME}.git"
git push -u origin main
echo "==> 推送标签 v${VERSION}..."
git push origin "v${VERSION}" || echo "标签推送失败，可稍后手动: git push origin v${VERSION}"

# 还原 remote URL，清除令牌痕迹
git remote set-url origin "$REPO_URL"
rm -f /tmp/gh_create_repo_resp.json

echo "==> 完成！仓库地址: https://github.com/${USERNAME}/${REPO_NAME}"
