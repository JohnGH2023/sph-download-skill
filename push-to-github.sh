#!/usr/bin/env bash
# 一键把优化后的 sph-download-skill 推送到你自己的 GitHub（v2.0.0）。
# 用法：
#   1. 确保本机已登录 GitHub（gh auth login，或 git 配置了带 repo 权限的 token）
#   2. ./push-to-github.sh <你的GitHub用户名>
#   3. 例： ./push-to-github.sh yourname
set -euo pipefail

USERNAME="${1:-}"
if [ -z "$USERNAME" ]; then
  echo "用法: $0 <你的GitHub用户名>" >&2
  exit 1
fi

REPO_NAME="sph-download-skill"
REPO_URL="https://github.com/${USERNAME}/${REPO_NAME}.git"
cd "$(dirname "$0")"

echo "==> 目标仓库: $REPO_URL"

# 方案 A：用 gh CLI 创建仓库（推荐，自动处理凭证）
if command -v gh >/dev/null 2>&1; then
  echo "==> 检测到 gh CLI，用它创建仓库（如已存在会提示）"
  gh repo create "${USERNAME}/${REPO_NAME}" --public --source=. --remote=origin --push 2>/dev/null \
    || { echo "gh 创建失败（可能仓库已存在），尝试直接 push..."; \
         git remote remove origin 2>/dev/null || true; \
         git remote add origin "$REPO_URL"; \
         git push -u origin main; }
else
  echo "==> 未检测到 gh CLI，直接用 git remote + push（需要已配置凭证）"
  git remote remove origin 2>/dev/null || true
  git remote add origin "$REPO_URL"
  git push -u origin main
fi

echo "==> 推送版本标签 v2.0.0"
git push origin v2.0.0 || echo "标签推送失败，可稍后手动: git push origin v2.0.0"

echo "==> 完成！仓库地址: https://github.com/${USERNAME}/${REPO_NAME}"
