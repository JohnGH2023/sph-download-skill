# v2.0.0 — 从「只下载」到「全链路归档」

这是 sph-download-skill 的重大升级版本。一条视频号分享链接，现在可以一次得到
**本地视频 + 完整笔记 + 知识库归档**，而不只是下载一个 MP4。

## ✨ 新增能力

- **双路下载**：官方 feed 接口 + BugPk 公开解析自动回退，默认无需微信 Cookie、登录或抓包。
- **完整笔记链路**：SenseVoiceSmall 语音转写 → GLM-4-9B 生成「一句话摘要 / PREP 结构化小结 / 内容分段」→ Markdown 笔记。
- **关键帧截图**：ffmpeg 按间隔采样，支持 `cards`（卡片视频，每 4 秒）与 `talk`（口播视频，每 20 秒）两种模式，截图按时间轴嵌入笔记。
- **指定存储目录**：默认保存到 `~/wps云盘/视频号下载/<sph_id>_<标题>/`，可用 `--out-dir` 覆盖。
- **IMA 知识库同步**：自动创建 IMA 笔记、追加截图、加入「视频号收藏」知识库（默认 `ima_kb_OPRExUJV`）。
- **优雅降级**：无 API Key 时只出元数据笔记；无 IMA 凭证时跳过同步；无 ffprobe 时用 ffmpeg 回退解析。

## 🔧 改进与修复

- ASR 改用 SiliconFlow 的 OpenAI 兼容 `/audio/transcriptions` 端点（原实现为空）。
- 总结模型切换为 `THUDM/GLM-4-9B-0414`，相比推理模型响应更快。
- 修复 IMA 图片追加：给 `note-images.cjs --file` 传含 `![]()` 的 Markdown 文本，而非图片路径本身。
- 修复凭证解析：API Key 内含 `=` 时不再被误判为 `key=value` 行。
- 修复 `build_note()` 中 `add()` 缺少默认参数导致的报错。

## 📦 安装

```bash
pip install openai imageio-ffmpeg
```

## 🚀 用法

```bash
# 默认：下载 + 完整笔记 + 截图 + IMA 同步
python3 scripts/sph_download.py "https://weixin.qq.com/sph/xxxxxxxx"

# 口播类长视频，指定输出目录
python3 scripts/sph_download.py "URL" --out-dir ~/Videos --shots talk

# 只下载、不同步
python3 scripts/sph_download.py "URL" --no-note --no-sync
```

输出目录结构：

```text
~/wps云盘/视频号下载/<sph_id>_<标题>/
├── 原视频.mp4
├── 元数据.json
├── 笔记.md
└── 截图/frame_*.jpg
```

## 🔑 凭证配置

凭证走环境变量或本地文件，**不会写入源码或产物**：

```bash
export SILICONFLOW_API_KEY="..."   # 转写 + 总结
export IMA_CLIENT_ID="..."         # IMA 同步
export IMA_API_KEY="..."
```

## 🙏 致谢

基于 [lifenglei/sph-download-skill](https://github.com/lifenglei/sph-download-skill) 优化升级。
