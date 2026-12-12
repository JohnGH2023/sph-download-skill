#!/usr/bin/env python3
"""视频号下载 + 完整笔记 + IMA 同步 Skill (v2.0.0).

把微信视频号分享链接 (https://weixin.qq.com/sph/...) 处理成:
  1. 本地 MP4 (BugPk 公开解析, 默认无需 Cookie)
  2. 完整 Markdown 笔记 (元数据 + ASR 逐字稿 + AI 总结 + 关键帧截图)
  3. 可选: 自动同步笔记到 IMA「视频号收藏」知识库

设计原则:
  - 凭证全部走环境变量 / 本地凭证文件, 不硬编码, 不写入产物.
  - 优雅降级: 没有 SiliconFlow Key 时只出元数据笔记; 没有 IMA 凭证时跳过同步.
  - 敏感信息 (Cookie / token / 签名直链) 不写入脚本/文档/日志/产物.

环境变量:
  SILICONFLOW_API_KEY   SiliconFlow Key (转写 + 总结共用). 也接受从
                        ~/.workbuddy/skills/video-fetch-yjf/config/.secrets 读取
  IMA_CLIENT_ID / IMA_API_KEY   IMA OpenAPI 凭证. 也接受从 ~/.config/ima/ 读取
  SPH_OUT_DIR           视频默认存储目录 (默认 ~/wps云盘/视频号下载)
  IMA_KB_ID             目标知识库 ID (默认 ima_kb_OPRExUJV = 视频号收藏)
  SILICONFLOW_BASE_URL  OpenAI 兼容端点 (默认 https://api.siliconflow.cn/v1)
  ASR_MODEL / LLM_MODEL 模型名 (默认 SenseVoiceSmall / GLM-4-9B-0414)
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional

OFFICIAL_FEED_API = "https://channels.weixin.qq.com/finder-preview/api/feed/get_feed_info"
BUGPK_API = "https://api.bugpk.com/api/short_videos"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
REFERER = "https://channels.weixin.qq.com/"
DEFAULT_OUT_DIR = Path.home() / "wps云盘" / "视频号下载"
DEFAULT_IMA_KB_ID = "ima_kb_OPRExUJV"  # 视频号收藏
SF_BASE_URL = "https://api.siliconflow.cn/v1"
ASR_MODEL = "FunAudioLLM/SenseVoiceSmall"
LLM_MODEL = "THUDM/GLM-4-9B-0414"
IMA_SKILL_DIR = Path.home() / ".workbuddy" / "skills" / "ima-skill"


class DownloadError(RuntimeError):
    pass


def log(msg: str) -> None:
    print(f"[sph] {msg}", file=sys.stderr)


# --------------------------------------------------------------------------- 凭证
def load_secret(env_name: str, *file_paths: Path) -> str:
    """优先读环境变量, 再读本地凭证文件. 不打印、不落盘."""
    val = os.environ.get(env_name, "").strip()
    if val:
        return val
    for p in file_paths:
        try:
            if not p.is_file():
                continue
            txt = p.read_text(encoding="utf-8").strip()
            # 1) 先找明确的 KEY=value 行 (.env / .secrets 风格)
            for line in txt.splitlines():
                if line.strip().startswith(env_name + "="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
            # 2) 单行纯值文件 (key 本身可能含 '='), 直接返回整行
            if len(txt.splitlines()) == 1 and txt and not txt.startswith(("{", "#")):
                return txt
        except Exception:
            pass
    return ""


def get_siliconflow_key() -> str:
    return load_secret(
        "SILICONFLOW_API_KEY",
        Path.home() / ".workbuddy/skills/video-fetch-yjf/config/.secrets",
        Path.home() / ".config/siliconflow/api_key",
    )


def get_ima_credentials() -> tuple[str, str]:
    cid = load_secret("IMA_CLIENT_ID", Path.home() / ".config/ima/client_id")
    key = load_secret("IMA_API_KEY", Path.home() / ".config/ima/api_key")
    return cid, key


# --------------------------------------------------------------------------- HTTP
def _http_json(url: str, *, data: bytes = None, headers: dict, timeout: int = 40) -> tuple[int, dict | str]:
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw, status = resp.read(), resp.status
    except urllib.error.HTTPError as exc:
        raw, status = exc.read(), exc.code
    text = raw.decode("utf-8", errors="replace")
    try:
        return status, json.loads(text)
    except json.JSONDecodeError:
        return status, text


# --------------------------------------------------------------------------- 下载核心
def extract_sph_id(url: str) -> str:
    """生成稳定的本地标识: 视频号用 sph id, 抖音用短链 code, 其它用 URL 短 hash."""
    import hashlib
    m = re.search(r"/sph/([A-Za-z0-9_-]+)", url)
    if m:
        return m.group(1)
    m = re.search(r"(?:v\.douyin\.com|douyin\.com)/([A-Za-z0-9_-]+)", url)
    if m:
        return "dy_" + m.group(1)
    return "vid_" + hashlib.md5(url.encode()).hexdigest()[:10]


def is_douyin(url: str) -> bool:
    return "douyin.com" in url.lower()


def sanitize_filename(name: str, fallback: str, max_len: int = 60) -> str:
    name = (name or "").strip() or fallback
    name = re.sub(r'[\\/:*?"<>|\n\r\t]', "_", name)
    name = re.sub(r"\s+", " ", name).strip(" ._")
    return name[:max_len] or fallback


def official_feed(sph_id: str) -> dict:
    body = json.dumps({"baseReq": {"generalToken": ""}, "shortUri": sph_id}, ensure_ascii=False).encode()
    status, payload = _http_json(
        OFFICIAL_FEED_API, data=body,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT,
                 "Origin": "https://channels.weixin.qq.com",
                 "Referer": f"https://channels.weixin.qq.com/finder-preview/pages/sph?id={sph_id}"},
    )
    if status >= 400 or not isinstance(payload, dict):
        raise DownloadError(f"official get_feed_info failed: HTTP {status}")
    return payload


def video_urls_from_official(payload: dict) -> List[dict]:
    feed = ((payload or {}).get("data") or {}).get("feedInfo") or {}
    out = []
    for key, codec in (("h264VideoInfo", "h264"), ("h265VideoInfo", "h265"), ("videoUrl", "unknown")):
        url = feed.get(key) if key == "videoUrl" else (feed.get(key) or {}).get("videoUrl")
        if url:
            out.append({"url": url, "codec": codec, "source": "official"})
    return out


def metadata_from_official(payload: dict) -> dict:
    data = (payload or {}).get("data") or {}
    feed, author, err = data.get("feedInfo") or {}, data.get("authorInfo") or {}, data.get("errMsg") or {}
    return {"title": feed.get("description") or "", "author": author.get("nickname") or "",
            "cover_url": feed.get("coverUrl") or "", "err_title": err.get("title") or "",
            "has_video_url": bool(video_urls_from_official(payload))}


def bugpk_parse(share_url: str) -> dict:
    api = f"{BUGPK_API}?url={urllib.parse.quote(share_url, safe='')}"
    status, payload = _http_json(api, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}, timeout=60)
    if status >= 400 or not isinstance(payload, dict):
        raise DownloadError(f"BugPk parser failed: HTTP {status}")
    if payload.get("code") not in (200, "200", 0, "0"):
        raise DownloadError(f"BugPk parser rejected: {payload.get('msg') or payload}")
    data = payload.get("data") or {}
    url = data.get("url")
    if not url:
        raise DownloadError("BugPk parser returned no video URL")
    # 主链优先(实测更稳), 备用链作为回退候选
    candidates = [{"url": url, "codec": "unknown", "size": data.get("size")}]
    for item in (data.get("video_backup") or []):
        if item.get("url"):
            candidates.append({"url": item["url"],
                               "codec": (item.get("codec") or "unknown").lower(),
                               "size": item.get("size")})
    preferred = candidates[0]
    return {"title": data.get("title") or data.get("desc") or "",
            "author": ((data.get("author") or {}).get("name") if isinstance(data.get("author"), dict) else "") or "",
            "url": preferred["url"], "codec": preferred["codec"], "size": preferred["size"],
            "candidates": candidates, "source": "bugpk"}


def download_file(url: str, dest: Path, expected_size: Optional[int] = None) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    referer = "https://www.douyin.com/" if "douyinvod.com" in url or "douyin.com" in url else REFERER
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Referer": referer, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=240) as resp:
        ctype = resp.headers.get("Content-Type", "")
        if "text/html" in ctype.lower():
            raise DownloadError(f"download returned HTML (Content-Type={ctype})")
        data = resp.read()
    if len(data) < 1024:
        raise DownloadError(f"downloaded file too small: {len(data)} bytes")
    head = data[:32].lstrip()
    if head.startswith((b"<", b"{", b"<!DOCTYPE")):
        raise DownloadError("downloaded body is not a media file")
    dest.write_bytes(data)
    return len(data)


# --------------------------------------------------------------------------- ffmpeg 探测 (无 ffprobe 时回退)
def _find_binary(name: str) -> Optional[str]:
    p = shutil.which(name)
    if p:
        return p
    if name == "ffmpeg":
        try:
            import imageio_ffmpeg
            return imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            return None
    return None


def ffmpeg_bin() -> str:
    ff = _find_binary("ffmpeg")
    if not ff:
        raise DownloadError("ffmpeg not found; install ffmpeg or `pip install imageio-ffmpeg`")
    return ff


def probe_video(path: Path) -> dict:
    ffprobe = _find_binary("ffprobe")
    if ffprobe:
        cmd = [ffprobe, "-v", "error", "-show_entries", "format=duration,size",
               "-show_entries", "stream=codec_name,codec_type,width,height", "-of", "json", str(path)]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            info = json.loads(proc.stdout or "{}")
            fmt = info.get("format") or {}
            streams = info.get("streams") or []
            vs = [s for s in streams if s.get("codec_type") == "video"]
            au = [s for s in streams if s.get("codec_type") == "audio"]
            if vs and float(fmt.get("duration") or 0) > 0:
                return {"duration_sec": float(fmt["duration"]), "size_bytes": int(fmt.get("size") or path.stat().st_size),
                        "video_codec": vs[0].get("codec_name"), "width": vs[0].get("width"), "height": vs[0].get("height"),
                        "audio_codec": au[0].get("codec_name") if au else None}
    proc = subprocess.run([ffmpeg_bin(), "-hide_banner", "-i", str(path)], capture_output=True, text=True, check=False)
    text = (proc.stderr or "") + (proc.stdout or "")
    if "Duration:" not in text or "Stream" not in text:
        raise DownloadError(f"probe failed; file may be encrypted or not playable: {text[-400:]}")
    dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    duration = (int(dur.group(1)) * 3600 + int(dur.group(2)) * 60 + float(dur.group(3))) if dur else 0
    vcodec = acodec = None
    width = height = None
    for line in text.splitlines():
        line = line.strip()
        if "Video:" in line and vcodec is None:
            vc = re.search(r"Video:\s*([a-zA-Z0-9_-]+)", line)
            vcodec = vc.group(1) if vc else None
            dim = re.search(r"(\d{2,5})x(\d{2,5})", line)
            if dim:
                width, height = int(dim.group(1)), int(dim.group(2))
        elif "Audio:" in line and acodec is None:
            ac = re.search(r"Audio:\s*([a-zA-Z0-9_-]+)", line)
            acodec = ac.group(1) if ac else None
    if not vcodec or duration <= 0:
        raise DownloadError("probe found no playable video stream or zero duration")
    return {"duration_sec": duration, "size_bytes": path.stat().st_size, "video_codec": vcodec,
            "width": width, "height": height, "audio_codec": acodec}


def format_duration(seconds: float) -> str:
    total = int(round(seconds))
    m, s = divmod(total, 60)
    h, m = divmod(m, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:d}:{s:02d}"


# --------------------------------------------------------------------------- 转写 / 总结 (SiliconFlow OpenAI 兼容端点)
def extract_audio(video: Path, wav: Path) -> None:
    cmd = [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", str(video),
           "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav), "-y"]
    subprocess.run(cmd, check=True, capture_output=True, text=True)


def transcribe_audio(wav: Path, key: str) -> str:
    """用 SiliconFlow SenseVoiceSmall 转写 (OpenAI 兼容 /audio/transcriptions)."""
    import urllib.request as _u
    boundary = "----sphformboundary"
    with open(wav, "rb") as f:
        audio = f.read()
    parts = []
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n{ASR_MODEL}\r\n".encode())
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"audio.wav\"\r\n"
                 f"Content-Type: audio/wav\r\n\r\n".encode() + audio + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    req = _u.Request(
        os.environ.get("SILICONFLOW_BASE_URL", SF_BASE_URL).rstrip("/") + "/audio/transcriptions",
        data=body,
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with _u.urlopen(req, timeout=300) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    return (result.get("text") or "").strip()


PROMPT_SUMMARY = "请用简洁的中文, 用2-3句话总结以下内容的核心要点。只输出总结正文, 不要标题。"
PROMPT_PREP = (
    "请用 PREP 结构分析以下内容: 先给出核心观点(Point), 再列2-3条论据(Reason + Example), "
    "最后重申结论(Point)。用 Markdown 输出, 只输出分析正文。"
)
PROMPT_SEGMENT = "请把以下内容按主题分成若干小节, 每节一个加粗小标题 + 2-3句概括。用 Markdown 输出, 保留关键数字和专名。"


def _call_llm(prompt: str, text: str, key: str, max_tokens: int = 1200) -> str:
    import urllib.request as _u
    body = json.dumps({
        "model": os.environ.get("LLM_MODEL", LLM_MODEL),
        "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": text[:12000]}],
        "max_tokens": max_tokens, "temperature": 0.3,
    }, ensure_ascii=False).encode("utf-8")
    req = _u.Request(
        os.environ.get("SILICONFLOW_BASE_URL", SF_BASE_URL).rstrip("/") + "/chat/completions",
        data=body,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    with _u.urlopen(req, timeout=180) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    return (result.get("choices") or [{}])[0].get("message", {}).get("content", "").strip()


def summarize_text(text: str, key: str) -> Dict[str, str]:
    return {
        "summary": _call_llm(PROMPT_SUMMARY, text, key, 600),
        "prep": _call_llm(PROMPT_PREP, text, key, 1500),
        "segmented": _call_llm(PROMPT_SEGMENT, text, key, 2000),
    }


# --------------------------------------------------------------------------- 关键帧截图
def extract_keyframes(video: Path, shots_dir: Path, mode: str = "cards") -> List[Path]:
    """采样视频帧: cards=每4秒(短视频卡片式), talk=每20秒(长视频口播式)."""
    shots_dir.mkdir(parents=True, exist_ok=True)
    interval = 4 if mode == "cards" else 20
    # 过滤掉纯口播/低信息帧由调用方决定; 这里统一采样编号
    pat = str(shots_dir / "frame_%03d.jpg")
    subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", str(video),
                    "-vf", f"fps=1/{interval}", "-q:v", "3", pat, "-y"],
                   check=False, capture_output=True, text=True)
    return sorted(shots_dir.glob("frame_*.jpg"))


# --------------------------------------------------------------------------- 笔记生成
def build_note(meta: dict, transcript: str, summary: Optional[dict], shots: List[Path],
               shots_dir_name: str = "截图") -> str:
    from datetime import datetime
    today = datetime.now().strftime("%Y-%m-%d")
    lines: List[str] = []
    def add(x: str = ""):
        lines.append(x)
    paras = [p.strip() for p in re.split(r"(?<=[。！？])", transcript) if p.strip()]

    full_title = (meta.get("title") or "视频号笔记").strip()
    short_title = full_title[:60]
    if len(full_title) > 60:
        # 在 60 字内找最后一个句读断开, 避免在词中间截断
        cut = max(short_title.rfind(c) for c in "。！？!?；;，,")
        if cut >= 20:
            short_title = short_title[:cut + 1]
        else:
            short_title = short_title.rstrip("，,。！？!? ；;") + "…"
    is_douyin = bool(meta.get("is_douyin"))
    prefix = "抖音号笔记｜" if is_douyin else "视频号笔记｜"
    add(f"# {prefix}{short_title}")
    add()
    platform = "抖音" if is_douyin else "微信视频号"
    add(f"> **来源**：{platform} · 作者 {meta.get('author','')} · 时长 {meta.get('duration','')}")
    add("> **处理**：sph-download-skill v2 · 下载(BugPk) → 转写(SenseVoiceSmall) → 总结(GLM-4-9B) → 关键帧截图")
    add(f"> **日期**：{today}")
    add()
    add("---")
    add()

    # 段落序号动态生成, 保证任何降级组合下都连续; 「内容信息」固定放最后
    cn = "一二三四五六七八九十"
    counter = [0]
    def sec(name: str) -> str:
        counter[0] += 1
        return f"## {cn[counter[0] - 1]}、{name}"

    if summary:
        add(sec("AI 一句话摘要"))
        add()
        add(summary.get("summary", ""))
        add()
        add(sec("PREP 结构化小结"))
        add()
        add(summary.get("prep", ""))
        add()
        add(sec("内容分段"))
        add()
        add(summary.get("segmented", ""))
        add()
    if shots:
        add("---")
        add()
        add(sec("关键帧截图"))
        add()
        for i, sp in enumerate(shots, 1):
            t = (i - 1) * (4 if "card" in str(sp.parent).lower() else 20)
            # 图片必须独立成段: IMA 的 Markdown 解析不支持行内 ![](), 会被静默丢弃
            add(f"> 帧 {i}（约 {t}s）：")
            add()
            add(f"![]({shots_dir_name}/{sp.name})")
            add()
    if transcript:
        add("---")
        add()
        add(sec("逐字稿（ASR 原始输出）"))
        add()
        for p in paras:
            add(p)
            add()
        add("> 注：ASR 对专名/口语可能有识别误差，`🎼` 为语气停顿误识别，可忽略。")
        add()
    # 内容信息移到末尾
    add("---")
    add()
    add(sec("内容信息"))
    add()
    add("| 项 | 值 |")
    add("|---|---|")
    add(f"| 来源平台 | {platform} |")
    add(f"| 作者 | {meta.get('author','')} |")
    add(f"| 时长 | {meta.get('duration','')} |")
    add(f"| 分辨率 | {meta.get('width')}x{meta.get('height')} |")
    add(f"| 文件大小 | {round(meta.get('size_bytes',0)/1024/1024,1)} MB |")
    add(f"| 分享链接 | {meta.get('share_url','')} |")
    if transcript:
        add(f"| 逐字稿字数 | {len(transcript)} 字 |")
    return "\n".join(lines)


# --------------------------------------------------------------------------- IMA 同步
def ima_api_call(api_path: str, body: dict, cid: str, key: str) -> dict:
    """直接调用 IMA OpenAPI (不依赖 ima-skill 安装)."""
    version = "2.0.0"
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"https://ima.qq.com/{api_path}", data=payload, method="POST",
        headers={"ima-openapi-clientid": cid, "ima-openapi-apikey": key,
                 "ima-openapi-ctx": f"skill_version={version}",
                 "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        return json.loads(resp.read().decode("utf-8"))


def sync_to_ima(note_md: str, title: str, kb_id: str, shots: List[Path]) -> dict:
    """创建 IMA 笔记 -> 按顺序内联图片写入正文 -> 加入知识库.

    IMA 的 Markdown 解析器会按文本顺序把 ![](图片) 转成 cloud_image 节点,
    因此把「完整笔记(含图片引用)」交给 note-images.cjs 分批 append, 图片就会
    内联显示在「帧 N（约 Xs）：」之后; 若只把图片列表追加到末尾, 正文只剩
    [图片] 占位, 图全堆在文末 —— 这是旧版的问题。
    """
    cid, key = get_ima_credentials()
    if not cid or not key:
        raise DownloadError("IMA 凭证缺失 (IMA_CLIENT_ID / IMA_API_KEY 或 ~/.config/ima/)")

    # 1. 建笔记: 只写标题行作种子, 正文随后按序追加(避免标题重复)
    lines = note_md.splitlines(keepends=True)
    seed = (lines[0].strip() or "# 视频号笔记") if lines else "# 视频号笔记"
    body = "".join(lines[1:])
    r = ima_api_call("openapi/note/v1/import_doc",
                     {"content_format": 1, "content": seed}, cid, key)
    if r.get("code") != 0:
        raise DownloadError(f"IMA import_doc failed: {r.get('msg')}")
    note_id = (r.get("data") or {}).get("note_id", "")
    if not note_id:
        raise DownloadError("IMA import_doc 未返回 note_id")
    log(f"IMA 笔记已创建: {note_id}")

    # 2. 按 markdown 顺序切片段, 图片就地转 data URL; 再按「每批最多 5 张图」
    #    聚合成少量批次 —— 逐图追加会触发 IMA append_doc 频率限制.
    path_map = {sp.name: str(sp.resolve()) for sp in shots}
    segs: List[tuple] = []
    last, n_img = 0, 0
    for m in re.finditer(r"!\[([^\]]*)\]\(([^)]+)\)", body):
        if m.start() > last:
            segs.append((False, body[last:m.start()]))
        src = m.group(2).strip()
        p = Path(path_map.get(Path(src).name, src))
        if p.is_file():
            b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            segs.append((True, f"![{m.group(1)}](data:image/jpeg;base64,{b64})"))
            n_img += 1
        else:
            segs.append((False, m.group(0)))
        last = m.end()
    if last < len(body):
        segs.append((False, body[last:]))

    batches: List[str] = []
    cur, cnt = "", 0
    for is_img, t in segs:
        cur += t
        if is_img:
            cnt += 1
            if cnt >= 5:
                batches.append(cur)
                cur, cnt = "", 0
    if cur.strip():
        batches.append(cur)

    # 3. 逐批追加: 一批里文字与图片交错, IMA 按 markdown 顺序生成
    #    文字节点 + cloud_image 图片节点, 图片因此内联在「帧 N」之后.
    images_ok, ok_batches, failed = 0, 0, 0
    for bi, batch in enumerate(batches, 1):
        ok = False
        for attempt in range(5):
            rr = ima_api_call("openapi/note/v1/append_doc",
                              {"note_id": note_id, "content_format": 1, "content": batch},
                              cid, key)
            if rr.get("code") == 0:
                images_ok += batch.count("data:image/jpeg;base64,")
                ok_batches += 1
                ok = True
                break
            msg = str(rr.get("msg", ""))
            if "频率" in msg or "超限" in msg or "rate" in msg.lower():
                wait = 3 * (attempt + 1)
                log(f"IMA 限流, {wait}s 后重试 (批 {bi}/{len(batches)})")
                time.sleep(wait)
                continue
            log(f"追加失败 (批 {bi}/{len(batches)}): {msg}")
            break
        if not ok:
            failed += 1
        time.sleep(0.5)
    log(f"正文写入完成: {len(batches)} 批, 内联图片 {images_ok}/{n_img}"
        + (f", 失败 {failed} 批" if failed else ""))

    if ok_batches == 0 and body.strip():
        # 极端降级: 全部批次失败时补纯文本正文, 保证文字不丢
        fallback = re.sub(r"!\[[^\]]*\]\([^)]*\)", "[图片]", body)
        fr = ima_api_call("openapi/note/v1/append_doc",
                          {"note_id": note_id, "content_format": 1, "content": fallback}, cid, key)
        if fr.get("code") != 0:
            log(f"降级追加失败: {fr.get('msg')}")

    # 4. 加入知识库 (media_type=11 笔记)
    r2 = ima_api_call("openapi/wiki/v1/add_knowledge",
                      {"media_type": 11, "title": title[:80],
                       "knowledge_base_id": kb_id,
                       "note_info": {"content_id": note_id}}, cid, key)
    if r2.get("code") != 0:
        raise DownloadError(f"IMA add_knowledge failed: {r2.get('msg')}")
    media_id = (r2.get("data") or {}).get("media_id", "")
    log(f"已加入知识库 {kb_id}: media_id={media_id}, 内联图片 {images_ok}/{len(shots)}")
    return {"note_id": note_id, "media_id": media_id, "images_synced": images_ok}


# --------------------------------------------------------------------------- 主流程
def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="视频号/抖音下载 + 完整笔记 + IMA 同步 (v2)")
    parser.add_argument("url", help="视频号 https://weixin.qq.com/sph/... 或抖音 https://v.douyin.com/... 分享链接")
    parser.add_argument("--out-dir", default=os.environ.get("SPH_OUT_DIR", str(DEFAULT_OUT_DIR)),
                        help="视频/笔记输出目录 (默认 ~/wps云盘/视频号下载)")
    parser.add_argument("--no-note", action="store_true", help="只下载, 不生成笔记 (v1 行为)")
    parser.add_argument("--no-sync", action="store_true", help="不同步到 IMA")
    parser.add_argument("--shots", choices=["cards", "talk", "off"], default="cards",
                        help="截图采样模式: cards=卡片视频密采样, talk=口播视频疏采样, off=不截图")
    parser.add_argument("--ima-kb-id", default=os.environ.get("IMA_KB_ID", DEFAULT_IMA_KB_ID),
                        help=f"IMA 知识库 ID (默认 {DEFAULT_IMA_KB_ID}=视频号收藏)")
    args = parser.parse_args(argv)

    share_url = args.url.strip()
    sph_id = extract_sph_id(share_url)
    douyin = is_douyin(share_url)
    out_dir = Path(args.out_dir).expanduser()

    # 1) 拿直链
    payload, official_meta = None, {}
    if not douyin:
        # 视频号: 先试官方接口, 无直链再回退 BugPk
        try:
            payload = official_feed(sph_id)
            official_meta = metadata_from_official(payload)
        except Exception as exc:
            log(f"official metadata unavailable: {exc}")
            payload, official_meta = None, {}
    else:
        log("检测到抖音链接, 直接用 BugPk 公开解析")
    chosen = None
    if payload:
        urls = video_urls_from_official(payload)
        if urls:
            chosen = dict(urls[0], title=official_meta.get("title", ""), author=official_meta.get("author", ""), size=None)
    if not chosen:
        if not douyin:
            log("official feed 无可播直链, 回退 BugPk 公开解析")
        chosen = bugpk_parse(share_url)
        chosen.setdefault("title", official_meta.get("title", ""))
        chosen.setdefault("author", official_meta.get("author", ""))

    title = chosen.get("title") or official_meta.get("title") or sph_id
    author = chosen.get("author") or official_meta.get("author") or ""
    safe = sanitize_filename(title, sph_id)
    # 2) 下载到指定目录
    work = out_dir / f"{sph_id}_{safe}"
    work.mkdir(parents=True, exist_ok=True)
    mp4 = work / "原视频.mp4"
    log(f"下载视频 -> {mp4}")
    # 下载: 遍历候选直链, 失败则换链; 抖音链可能时效失效, 整体重解析重试一次
    candidates = chosen.get("candidates") or [{"url": chosen["url"]}]
    nbytes = 0
    for attempt in range(2):
        for cand in candidates:
            try:
                nbytes = download_file(cand["url"], mp4)
                if nbytes:
                    break
            except Exception as exc:
                log(f"直链下载失败({cand.get('codec','?')}, 尝试{attempt+1}): {str(exc)[:100]}")
        if nbytes:
            break
        if douyin and attempt == 0:
            log("重新解析抖音短链, 换新直链重试...")
            try:
                fresh = bugpk_parse(share_url)
                candidates = fresh.get("candidates") or [{"url": fresh["url"]}]
                chosen.update(fresh)
            except Exception as exc:
                log(f"重新解析失败: {str(exc)[:100]}")
    if not nbytes:
        raise DownloadError("所有直链均下载失败")
    probe = probe_video(mp4)

    meta = {"share_url": share_url, "sph_id": sph_id, "title": title, "author": author,
            "is_douyin": douyin, "source": chosen.get("source"), "output_mp4": str(mp4.resolve()),
            "size_bytes": probe["size_bytes"], "duration_sec": probe["duration_sec"],
            "duration": format_duration(probe["duration_sec"]),
            "video_codec": probe["video_codec"], "audio_codec": probe["audio_codec"],
            "width": probe["width"], "height": probe["height"],
            "official_had_video_url": bool(official_meta.get("has_video_url"))}
    (work / "元数据.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    result = dict(meta)

    # 3) 完整笔记
    if not args.no_note:
        transcript, summary, shots = "", None, []
        key = get_siliconflow_key()
        if key:
            try:
                # 提取音频
                wav = work / "音频.wav"
                subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", str(mp4),
                                "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav), "-y"], check=True)
                # ASR
                log("转写中 (SenseVoiceSmall)...")
                import_openai = __import__("openai").OpenAI
                base = os.environ.get("SILICONFLOW_BASE_URL", SF_BASE_URL)
                client = import_openai(api_key=key, base_url=base)
                with open(wav, "rb") as f:
                    resp = client.audio.transcriptions.create(
                        model=os.environ.get("ASR_MODEL", ASR_MODEL), file=f)
                transcript = (getattr(resp, "text", "") or "").strip()
                log(f"转写完成: {len(transcript)} 字")
                # 总结
                log("AI 总结中 (GLM-4-9B)...")
                summary = {}
                prompts = [("summary", PROMPT_SUMMARY, 600), ("prep", PROMPT_PREP, 1200),
                           ("segmented", PROMPT_SEGMENT, 2000)]
                for field, prompt, max_tok in prompts:
                    r = client.chat.completions.create(
                        model=os.environ.get("LLM_MODEL", LLM_MODEL),
                        messages=[{"role": "system", "content": prompt},
                                  {"role": "user", "content": transcript[:6000]}],
                        max_tokens=max_tok, temperature=0.3)
                    summary[field] = (r.choices[0].message.content or "").strip()
                try:
                    wav.unlink()
                except Exception:
                    pass
            except Exception as e:
                log(f"转写/总结失败, 降级为元数据笔记: {e}")
                summary = None
        else:
            log("未检测到 SILICONFLOW_API_KEY, 只生成元数据笔记")
        # 截图
        if args.shots != "off":
            log(f"采样关键帧 ({args.shots} 模式)...")
            try:
                shots = extract_keyframes(mp4, work / "截图", mode=args.shots)
            except Exception as e:
                log(f"截图失败: {e}")
                shots = []
        note_md = build_note(meta, transcript, summary, shots)
        note_path = work / "笔记.md"
        note_path.write_text(note_md, encoding="utf-8")
        result["note_path"] = str(note_path.resolve())
        result["has_transcript"] = bool(transcript)
        result["has_summary"] = bool(summary)
        result["shots"] = len(shots) if args.shots != "off" else 0

        # 4) IMA 同步
        if not args.no_sync:
            try:
                ima_result = sync_to_ima(note_md, title, args.ima_kb_id, shots)
                result["ima_sync"] = ima_result
            except Exception as e:
                log(f"IMA 同步失败 (不影响本地产物): {e}")
                result["ima_sync"] = {"error": str(e)}

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except DownloadError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)

