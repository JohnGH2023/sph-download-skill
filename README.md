# 视频号下载与归档 Skill (v2.0.0)

把微信视频号分享链接（`https://weixin.qq.com/sph/…`）一条命令变成：**本地 MP4 + 带逐字稿/AI总结/关键帧截图的完整笔记 + 自动同步到 IMA 知识库**。

基于 [lifenglei/sph-download-skill](https://github.com/lifenglei/sph-download-skill) 优化升级。

## 能力

- **下载**：官方接口 + BugPk 公开解析双路回退，默认无需微信 Cookie / 登录 / 抓包。
- **完整笔记**：SenseVoiceSmall 语音转写 → GLM-4-9B 摘要/PREP/分段 → ffmpeg 关键帧截图 → Markdown 笔记。
- **指定目录**：默认存 `~/wps云盘/视频号下载/`，`--out-dir` 可覆盖。
- **IMA 同步**：自动创建 IMA 笔记，关键帧图片**内联显示在对应「帧 N」位置**（不是堆在文末），再加入「视频号收藏」知识库。
- **优雅降级**：无 API Key 只出元数据笔记；无 IMA 凭证跳过同步；无 ffprobe 用 ffmpeg 替代。凭证不写进代码或产物。

## 快速开始

```bash
# 安装依赖
pip install openai imageio-ffmpeg

# 配置凭证（二选一：环境变量 或 本地文件）
export SILICONFLOW_API_KEY="sk-..."        # 转写+总结
export IMA_CLIENT_ID="..."                 # IMA 同步
export IMA_API_KEY="..."
# 或把凭证放到 ~/.config/ima/ 与 ~/.config/siliconflow/（详见 SKILL.md）

# 一条命令处理
python3 scripts/sph_download.py "https://weixin.qq.com/sph/AbDDO7T8jp"
```

## 参数

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--out-dir` | `~/wps云盘/视频号下载` | 输出目录（环境变量 `SPH_OUT_DIR`） |
| `--shots` | `cards` | `cards` 每4秒 / `talk` 每20秒 / `off` 不截图 |
| `--no-note` | 关 | 只下载（v1 行为） |
| `--no-sync` | 关 | 不同步 IMA |
| `--ima-kb-id` | `ima_kb_OPRExUJV` | 目标知识库（视频号收藏） |

## 输出

```
~/wps云盘/视频号下载/<sph_id>_<标题>/
├── 原视频.mp4
├── 笔记.md
├── 元数据.json
└── screenshot/
    └── frame_*.jpg
```

标准输出为 JSON，包含 `title` / `author` / `duration` / `output_mp4` / `note_path` / `ima_sync` 等。

## 目录结构

```
sph-download-skill/
├── SKILL.md               # AI 助手用法说明
├── README.md
├── .env.example           # 环境变量示例
└── scripts/
    └── sph_download.py    # 全流程单脚本
```

## 依赖

- Python 3.9+
- ffmpeg（含 ffprobe 更好；无 ffprobe 自动回退 ffmpeg）
- `pip install openai`（完整笔记需要）
- IMA 图片内联为脚本内置实现（data URL + 分批写入 + 限流重试），无需 ima-skill

## 隐私与安全

- 不含任何人的密钥、Cookie、登录态或视频文件。
- 凭证走环境变量/本地凭证文件，不写入脚本、日志或产物。
- `元数据.json` 不含签名 CDN 直链或 token。

## 许可

MIT
