---
name: 视频号下载与归档
description: 当用户转发微信视频号分享链接（weixin.qq.com/sph/…），或输入 /sph、/视频号、/sph下载 时调用：把视频下载备份成 MP4，生成带逐字稿/AI总结/关键帧截图的完整笔记，并自动同步到 IMA「视频号收藏」知识库。v2.2.0 完整链路版。
---

用户发来微信视频号分享链接（如 `https://weixin.qq.com/sph/…`），或输入 `/sph`、`/视频号`、`/sph下载` 并附带链接时，按本流程处理并交付。

## 触发方式

- 直接转发视频号分享链接（配一句"存一下/下载/加入知识库"等），自动触发。
- 或输入 **`/sph`**（也可 `/视频号`、`/sph下载`）+ 分享链接，手动触发本技能。
- 一次可附多个链接，逐个处理：下载 → 转写总结 → 截图 → 生成笔记 → 同步 IMA，最后汇总结果。

v2 相比 v1 新增：完整笔记（转写 + AI 总结 + 关键帧截图）、指定存储目录、自动同步 IMA 知识库。

## 原理

一条命令跑完整链路：
1. 官方 `get_feed_info` 拿元数据；无直链时走公开解析拿视频直链（无需 Cookie）：
   BugPk 为主，返回 503 时自动切 aiys 备用源。
2. 下载 MP4 到指定文件夹（默认 `~/wps云盘/视频号下载/<sph_id>_<标题>/`）。
3. SiliconFlow `XingChenASR-V3.2`（免费）转写，`verbose_json` 拿到**逐句起止时间** → GLM-4-9B 生成摘要/PREP/分段。
4. ffmpeg 采样关键帧截图（cards 每 4 秒 / talk 每 20 秒）。
5. 图文对照成稿：按语音时间轴分段，每段「原文 + 该时段关键帧」，图片紧跟它所对应的内容；再创建 IMA 笔记 → 按 markdown 顺序分批写入正文与图片 → 加入「视频号收藏」知识库。

## 凭证（不写入脚本/产物，读环境变量或本地文件）

| 用途 | 环境变量 | 回退文件 |
|---|---|---|
| 转写+总结 | `SILICONFLOW_API_KEY` | `~/.workbuddy/skills/video-fetch-yjf/config/.secrets` 或 `~/.config/siliconflow/api_key` |
| IMA 同步 | `IMA_CLIENT_ID` / `IMA_API_KEY` | `~/.config/ima/client_id` / `~/.config/ima/api_key` |

无 SiliconFlow Key：降级为元数据笔记（不转写/总结）。无 IMA 凭证：跳过同步，本地产物照常生成。

**短视频 / 无语音视频的行为**（默认行为）

- **时长过短且有语音**：低于 `--min-duration`（默认 20 秒）的语音切片只下载，笔记入库只是噪音，
  结果里 `skipped: "too_short"`。判断放在 ASR 之后，因为无口播的卡片视频要靠视觉识别救回（见下）。
- **无口播（图文卡片 / 演示 / 卡点）**：转写 0 字时**不跳过**，改用视觉模型逐帧读画面：
  抽关键帧 → `Qwen3-VL-8B` 逐帧抄录画面文字 + 场景描述 → 当作伪转写照常走总结流程入库。
  笔记段落标题为「画面识别内容与关键帧」，并注明内容来自视觉识别而非语音转写。
  识别不出内容（纯音乐等）才 `skipped: "no_speech"`。
- 两种情况都**不把空文本丢给 LLM** —— 空输入会让模型自由发挥，编出与视频无关的摘要；
  即使有文本，LLM 返回「请提供内容」这类对话式答复也按无效丢弃。
- 需要强制生成（例如视觉识别也想跳过）：加 `--force-note`。
- 想放宽时长门槛：`--min-duration 0`（不限制）或调小阈值。

## 用法

```bash
# 完整链路（默认存 ~/wps云盘/视频号下载，cards 截图，同步 IMA）
python3 scripts/sph_download.py "https://weixin.qq.com/sph/xxxx"

# 指定输出目录
python3 scripts/sph_download.py "SHARE_URL" --out-dir "/path/to/视频"

# 口播类长视频用疏采样截图
python3 scripts/sph_download.py "SHARE_URL" --shots talk

# 只下载不同步
python3 scripts/sph_download.py "SHARE_URL" --no-sync

# v1 行为：只下载不生成笔记
python3 scripts/sph_download.py "SHARE_URL" --no-note

# 笔记图片改用相对路径引用（默认是 base64 内嵌，文件会大几 MB）
python3 scripts/sph_download.py "SHARE_URL" --no-embed-images

# 换 IMA 知识库
python3 scripts/sph_download.py "SHARE_URL" --ima-kb-id "ima_kb_xxxx"
```

## 参数

| 参数 | 说明 |
|---|---|
| `--out-dir` | 输出目录，默认 `~/wps云盘/视频号下载`，可用 `SPH_OUT_DIR` 环境变量设默认 |
| `--shots` | `cards`（默认，每4秒）/ `talk`（每20秒）/ `off`（不截图） |
| `--no-note` | 只下载，不生成笔记 |
| `--no-sync` | 不同步 IMA |
| `--no-embed-images` | 笔记图片用相对路径引用（默认 base64 内嵌，笔记自带图片、删截图目录也不失效） |
| `--max-shots` | 截图总帧数上限，默认 `40`；长视频按 `时长/上限` 自动拉大间隔 |
| `--min-duration` | 有语音且时长低于该秒数只下载，默认 `20`（`0` = 不限制；无口播视频不受限） |
| `--fast-asr` | 快速转写（SenseVoiceSmall，~6s），时间戳按比例估算；默认精确时间戳 |
| `--force-note` | 即使视频过短或无语音，也照常生成笔记并入库 |
| `--img-max-edge` | 内嵌图片长边像素上限，默认 `1000`（0 = 不缩放用原图） |
| `--ima-kb-id` | IMA 知识库 ID，默认 `ima_kb_OPRExUJV`（视频号收藏） |

## 依赖

- Python 3.9+、ffmpeg（或 `pip install imageio-ffmpeg`）；无 ffprobe 时自动回退用 ffmpeg 探测。
- 完整笔记需要 `pip install openai`（走 SiliconFlow OpenAI 兼容端点）。
- IMA 图片内联为脚本内置实现（本地图转 data URL 后按 markdown 顺序分批写入），**不依赖 `ima-skill`**；每批最多 5 张图，内置频率限制重试与纯文本降级。

## 产物

输出目录下按 `<sph_id>_<标题>/` 建子目录，含：
- `原视频.mp4`
- `笔记.md`（元数据 + 摘要 + PREP + 分段 + 截图 + 逐字稿；**不含「内容信息」段与原视频分享链接**）
- `元数据.json`（不含签名直链/token）
- `截图/frame_*.jpg`

标准输出为 JSON（含 `output_mp4`、`note_path`、`ima_sync` 等）。

## 原则

- 默认无需 Cookie；公开解析失败时如实说明，不要索要 Cookie。
- 不把 Cookie/token/签名直链写进脚本、文档、日志或产物。
- 笔记正文不沉淀原视频分享链接/平台元信息表：链接指向他人内容，留存在笔记里可能
  引发版权投诉或纠纷。开头保留「来源平台+作者+时长」和「日期」两行即可。
- 不编造下载/同步结果；失败项在 JSON 里标明。
- 一次多个链接逐个处理，单个失败继续下一个，最后汇总。
