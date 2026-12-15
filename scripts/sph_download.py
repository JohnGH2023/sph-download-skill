#!/usr/bin/env python3
"""视频号下载 + 完整笔记 + IMA 同步 Skill (v2.1.0).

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
AIYS_API = "https://api.aiys.net/api/wxsph"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
REFERER = "https://channels.weixin.qq.com/"
DEFAULT_OUT_DIR = Path.home() / "wps云盘" / "视频号下载"
DEFAULT_IMA_KB_ID = "ima_kb_OPRExUJV"  # 视频号收藏
SF_BASE_URL = "https://api.siliconflow.cn/v1"
ASR_MODEL = "XingChenAGI/XingChenASR-V3.2"  # 免费且支持 verbose_json 逐句时间戳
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


def _choice_from_payload(payload: dict, source: str) -> dict:
    """把公开解析接口的 data 统一成内部结构 (url + candidates)."""
    data = payload.get("data") or {}
    url = data.get("url")
    if not url:
        raise DownloadError(f"{source} parser returned no video URL")
    # 主链优先(实测更稳), 备用链作为回退候选
    candidates = [{"url": url, "codec": (data.get("codec") or "unknown").lower(),
                   "size": data.get("size")}]
    for item in (data.get("video_backup") or []):
        if item.get("url"):
            candidates.append({"url": item["url"],
                               "codec": (item.get("codec") or "unknown").lower(),
                               "size": item.get("size")})
    author = data.get("author")
    return {"title": data.get("title") or data.get("desc") or "",
            "author": (author.get("name") if isinstance(author, dict) else "") or "",
            "url": candidates[0]["url"], "codec": candidates[0]["codec"],
            "size": candidates[0]["size"], "candidates": candidates, "source": source}


def bugpk_parse(share_url: str) -> dict:
    api = f"{BUGPK_API}?url={urllib.parse.quote(share_url, safe='')}"
    status, payload = _http_json(api, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}, timeout=60)
    if status >= 400 or not isinstance(payload, dict):
        raise DownloadError(f"BugPk parser failed: HTTP {status}")
    if payload.get("code") not in (200, "200", 0, "0"):
        raise DownloadError(f"BugPk parser rejected: {payload.get('msg') or payload}")
    return _choice_from_payload(payload, "bugpk")


def aiys_parse(share_url: str) -> dict:
    """备用解析源: BugPk 对部分视频号返回 503(兜底全挂) 时接管."""
    api = f"{AIYS_API}?url={urllib.parse.quote(share_url, safe='')}"
    status, payload = _http_json(api, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}, timeout=60)
    if status >= 400 or not isinstance(payload, dict):
        raise DownloadError(f"aiys parser failed: HTTP {status}")
    if payload.get("code") not in (200, "200", 0, "0"):
        raise DownloadError(f"aiys parser rejected: {payload.get('msg') or payload}")
    return _choice_from_payload(payload, "aiys")


def public_parse(share_url: str, rounds: int = 2) -> dict:
    """多源解析: 主源失败自动换备用源; 全挂时等 5s 整体重试(公开解析源常抽风)."""
    last_errors: List[str] = []
    for rnd in range(rounds):
        errors: List[str] = []
        for fn in (bugpk_parse, aiys_parse):
            try:
                res = fn(share_url)
                if errors or rnd:
                    log(f"解析成功 (第 {rnd + 1} 轮, 源={res.get('source')})")
                return res
            except Exception as exc:
                msg = str(exc)[:120]
                log(f"{fn.__name__} 失败: {msg}")
                errors.append(msg)
        last_errors = errors
        if rnd < rounds - 1:
            log(f"所有源失败, 5s 后整体重试 ({rnd + 1}/{rounds})...")
            time.sleep(5)
    raise DownloadError("所有解析源均失败 -> " + " | ".join(last_errors))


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
def shot_interval_for(mode: str, duration: float = 0, max_shots: int = 40) -> float:
    """按时长自适应采样间隔: 长视频自动拉疏, 保证总帧数不超过 max_shots.

    固定间隔在长视频上会失控 —— 16 分钟 x 4 秒 = 240 帧, 内嵌 base64 后笔记
    十几 MB, IMA 同步直接 500. 所以用「基础间隔」和「按时长均分」取较大值.
    """
    base = 4 if mode == "cards" else 20
    if duration and max_shots > 0:
        return max(base, duration / max_shots)
    return base


def extract_keyframes(video: Path, shots_dir: Path, mode: str = "cards",
                      duration: float = 0, max_shots: int = 40) -> List[Path]:
    """采样视频帧: cards=密采样(短视频卡片式), talk=疏采样(长视频口播式)."""
    shots_dir.mkdir(parents=True, exist_ok=True)
    interval = shot_interval_for(mode, duration, max_shots)
    # 过滤掉纯口播/低信息帧由调用方决定; 这里统一采样编号
    pat = str(shots_dir / "frame_%03d.jpg")
    subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", str(video),
                    "-vf", f"fps=1/{interval:.3f}", "-q:v", "3", pat, "-y"],
                   check=False, capture_output=True, text=True)
    return sorted(shots_dir.glob("frame_*.jpg"))


# --------------------------------------------------------------------------- 笔记生成
def _fmt_ts(sec: float) -> str:
    m, s = divmod(int(round(max(0.0, sec))), 60)
    return f"{m:02d}:{s:02d}"


def group_shots_by_segment(segments: List[dict], shots: List[Path],
                           interval: float, max_per: int = 3) -> Dict[int, List[Path]]:
    """把按固定间隔采样的截图归到它所属的语音段落, 每段最多 max_per 张.

    第 k 张截图的近似时间 = k*interval; 落在哪一段就归那一段,
    这样每张图都和它那一刻正在讲的内容绑在一起.
    """
    groups: Dict[int, List[Path]] = {i: [] for i in range(len(segments))}
    if not segments or not shots or interval <= 0:
        return groups
    for k, sp in enumerate(shots):
        t = k * interval
        idx = next((i for i, sg in enumerate(segments)
                    if sg["start"] <= t <= sg["end"]), None)
        if idx is None:
            idx = min(range(len(segments)),
                      key=lambda i: min(abs(t - segments[i]["start"]),
                                        abs(t - segments[i]["end"])))
        groups[idx].append(sp)
    for i, arr in list(groups.items()):
        if len(arr) > max_per:
            if max_per > 1:
                step = (len(arr) - 1) / (max_per - 1)
                groups[i] = [arr[round(j * step)] for j in range(max_per)]
            else:
                groups[i] = arr[:max_per]
    return groups


_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}


def _shrink_image(raw: bytes, max_edge: int) -> bytes:
    """按「长边不超过 max_edge」等比缩小图片, 失败或无需缩小时返回原始字节.

    Markdown 本身无法控制图片显示尺寸(HTML <img width> 在 IMA 里不被解析),
    所以只能真的缩小像素 —— 顺带把内嵌 base64 的体积也降下来.
    """
    if not max_edge or max_edge <= 0 or not raw:
        return raw
    try:
        import io
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as im:
            w, h = im.size
            long_edge = max(w, h)
            if long_edge <= max_edge:
                return raw
            scale = max_edge / long_edge
            out = im.convert("RGB").resize(
                (max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)
            buf = io.BytesIO()
            out.save(buf, format="JPEG", quality=85, optimize=True)
            return buf.getvalue()
    except Exception as exc:
        log(f"图片缩放不可用, 用原图: {exc}")
        return raw


def _scene_hashes(shots: List[Path]) -> List[str]:
    """预计算感知哈希, 用于场景去重(相邻画面几乎一样就跳过)."""
    from PIL import Image
    hashes = []
    for sp in shots:
        try:
            im = Image.open(sp).convert("L").resize((16, 16))
            px = list(im.getdata())
            avg = sum(px) / len(px)
            hashes.append("".join("1" if p > avg else "0" for p in px))
        except Exception:
            hashes.append("")
    return hashes


def _hash_dist(a: str, b: str) -> int:
    return sum(x != y for x, y in zip(a, b)) if a and b else 999


def _img_ref(sp: Path, shots_dir_name: str, embed: bool, max_edge: int = 1000) -> str:
    """生成 markdown 图片引用.

    embed=True  -> 图片按 max_edge 缩小后转 data:image base64 内嵌, 笔记自带图片.
    embed=False -> 相对路径引用, 笔记体积小, 但依赖本地截图文件(不缩放).
    """
    if embed:
        try:
            mime = _MIME.get(sp.suffix.lower(), "image/jpeg")
            b64 = base64.b64encode(_shrink_image(sp.read_bytes(), max_edge)).decode("ascii")
            return f"![](data:{mime};base64,{b64})"
        except Exception as exc:  # 读取失败则降级为路径引用, 不影响笔记生成
            log(f"图片内嵌失败, 回退相对路径: {sp.name} ({exc})")
    return f"![]({shots_dir_name}/{sp.name})"


def _looks_like_refusal(text: str) -> bool:
    """判断 LLM 输出是不是「请提供内容」这类对话式答复(而非真正的摘要)."""
    t = (text or "").strip()
    if not t:
        return True
    head = t[:60]
    bad = ("请提供", "无法进行总结", "无法总结", "内容缺失", "没有提供", "您需要总结", "抱歉")
    return any(b in head for b in bad)


VISUAL_MODEL = "Qwen/Qwen3-VL-8B-Instruct"
VISUAL_PROMPT = ("你是一个视频内容分析助手。看这张视频截图, 输出:\n"
                 "1) 画面中所有可见文字(逐字抄录, 保持原有分行; 没有文字就写「无文字」);\n"
                 "2) 一句话场景描述。\n只输出这两部分, 不要其他内容。")


FAST_ASR_MODEL = "FunAudioLLM/SenseVoiceSmall"


def estimate_segments(text: str, duration_sec: float) -> List[dict]:
    """无时间戳的转写结果按字数比例估算分段时间轴.

    口播视频语速较均匀, 按字符数比例分配时间, 图文对齐误差通常在几秒内.
    """
    import re as _re
    sents = [s.strip() for s in _re.split(r"(?<=[。！？；!?;])", text or "") if s.strip()]
    if not sents or duration_sec <= 0:
        return []
    weights = [max(len(s), 1) for s in sents]
    total = sum(weights)
    segs, t = [], 0.0
    for s, w in zip(sents, weights):
        span = duration_sec * w / total
        segs.append({"start": round(t, 2), "end": round(t + span, 2), "text": s})
        t += span
    return segs


def visual_transcript(frames: List[Path], client, duration_sec: float) -> tuple[str, List[dict]]:
    """无口播视频: 用视觉模型逐帧读取画面文字与场景, 生成伪转写.

    返回 (拼接文本, segments); frames 为空时返回 ("", []).
    每帧独立成段(start=end=帧时间点), 供截图按段对齐.
    """
    parts: List[str] = []
    segs: List[dict] = []
    if not frames:
        return "", []
    n = len(frames)
    for i, sp in enumerate(frames):
        t = (i + 0.5) * (duration_sec / n) if duration_sec else i * 4
        try:
            b64 = base64.b64encode(sp.read_bytes()).decode("ascii")
            r = client.chat.completions.create(
                model=os.environ.get("VISUAL_MODEL", VISUAL_MODEL),
                messages=[{"role": "system", "content": VISUAL_PROMPT},
                          {"role": "user", "content": [
                              {"type": "text",
                               "text": f"请分析这张视频截图(第 {i + 1}/{n} 张, 约 {t:.0f} 秒处)。"},
                              {"type": "image_url",
                               "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}]}],
                max_tokens=500, temperature=0.2)
            txt = (r.choices[0].message.content or "").strip()
            if _looks_like_refusal(txt):
                txt = ""
        except Exception as e:
            log(f"视觉识别失败(帧 {i + 1}/{n}): {e}")
            txt = ""
        if txt:
            parts.append(f"[{format_duration(t)}] {txt}")
            segs.append({"start": float(t), "end": float(t), "text": txt})
        time.sleep(0.3)
    return "\n\n".join(parts), segs


def build_note(meta: dict, transcript: str, summary: Optional[dict], shots: List[Path],
               shots_dir_name: str = "截图", segments: Optional[List[dict]] = None,
               shot_interval: float = 0, embed_images: bool = True,
               img_max_edge: int = 1000) -> str:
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

    if not transcript and not summary:
        add("> 本视频没有语音内容（可能是图文卡片或纯音乐），因此未生成转写与摘要，仅保留关键帧截图。")
        add()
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
    seg_shots = group_shots_by_segment(segments or [], shots, shot_interval) if segments else {}
    if segments:
        # 图文对照: 逐句对齐 + 场景聚类取首末帧
        # 先把帧按场景聚类(感知哈希距离 < 阈值 = 同一场景),
        # 每个场景取首帧(场景开始) + 末帧(切换前信息最全), 单帧场景只取一张
        add("---")
        add()
        src = "画面识别内容" if meta.get("transcript_source") == "visual" else "逐字稿"
        add(sec(f"{src}与关键帧（图文对照）"))
        add()
        SCENE_THRESH = 24
        shot_hashes = _scene_hashes(shots) if shots else []
        # 按场景聚类: 相邻帧哈希距离 >= 阈值视为新场景
        # 阈值自适应: 口播视频人物微动就导致相邻帧哈希距离偏大,
        # 用相邻帧距离的中位数 x1.5 (下限 24), 避免"每帧一个新场景"使去重失效
        scene_groups: List[List[int]] = []  # 每组是帧索引列表
        if shot_hashes:
            dists = sorted(_hash_dist(shot_hashes[k], shot_hashes[k - 1])
                           for k in range(1, len(shots)))
            med = dists[len(dists) // 2] if dists else 0.0
            SCENE_THRESH = max(SCENE_THRESH, med * 1.5)
            cur_group = [0]
            for k in range(1, len(shots)):
                if _hash_dist(shot_hashes[k], shot_hashes[k - 1]) >= SCENE_THRESH:
                    scene_groups.append(cur_group)
                    cur_group = [k]
                else:
                    cur_group.append(k)
            if cur_group:
                scene_groups.append(cur_group)
        # 每个场景取首帧(场景开始) + 末帧(切换前信息最全), 单帧场景只取一张
        scene_key_frames: Dict[int, List[Path]] = {}  # 场景序号 -> [首帧, 末帧]
        scene_times: List[tuple] = []  # 场景序号 -> (起始时间, 结束时间)
        for gi, grp in enumerate(scene_groups):
            first, last = grp[0], grp[-1]
            scene_key_frames[gi] = [shots[first]] if first == last else [shots[first], shots[last]]
            scene_times.append((first * shot_interval, (last + 1) * shot_interval)
                               if shot_interval > 0 else (0.0, 0.0))
        # 句子时间轴: 先按标点切句并累计全局时间
        sentences: List[tuple] = []  # (句子, 起始时间, 结束时间)
        for seg in segments:
            sents = [s.strip() for s in re.split(r"(?<=[。！？；!?;])", seg["text"]) if s.strip()]
            if not sents:
                sents = [seg["text"]]
            dur = seg["end"] - seg["start"]
            weights = [max(len(s), 1) for s in sents]
            total_w = sum(weights) or 1
            t = seg["start"]
            for sent, w in zip(sents, weights):
                span = dur * w / total_w
                sentences.append((sent, t, t + span))
                t += span
        # 图片按场景时间轴发射: 场景起始时间落在哪句的时间区间内,
        # 就在该句之后插图 —— 不依赖句子边界, 超长句(无标点一逗到底)
        # 内部发生画面切换时关键帧也不会被吞掉
        emitted: set = set()
        for text, ts, te in sentences:
            add(text)
            add()
            for gi, (t0, _t1) in enumerate(scene_times):
                if gi not in emitted and ts <= t0 < te:
                    for sp in scene_key_frames[gi]:
                        add(_img_ref(sp, shots_dir_name, embed_images, img_max_edge))
                        add()
                    emitted.add(gi)
        # 兜底: 落在最后一句之后的场景(如片尾画面)也输出
        for gi, (_t0, _t1) in enumerate(scene_times):
            if gi not in emitted:
                for sp in scene_key_frames[gi]:
                    add(_img_ref(sp, shots_dir_name, embed_images, img_max_edge))
                    add()
        if meta.get("transcript_source") == "visual":
            add("> 注：内容来自视觉模型逐帧识别的画面文字与场景（非语音转写），图片与该段文字一一对应。")
        else:
            add("> 注：图片按场景时间轴对齐：每个场景取首帧（画面切入）与末帧（切换前信息最全），落在哪句的时间区间内就配在哪句之后。ASR 对专名/口语可能有识别误差，可忽略。")
        add()
    else:
        # 降级(无逐句时间戳): 关键帧单列 + 逐字稿
        if shots:
            add("---")
            add()
            add(sec("关键帧截图"))
            add()
            for i, sp in enumerate(shots, 1):
                t = int((i - 1) * (shot_interval or 0))
                add(f"> 帧 {i}（约 {t}s）：")
                add()
                add(_img_ref(sp, shots_dir_name, embed_images, img_max_edge))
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
    # 不输出「内容信息」段: 原视频分享链接属于他人内容, 留存在笔记里可能带来
    # 版权/投诉风险. 平台、作者、时长已在开头两行元信息中体现, 无需重复.
    return "\n".join(lines)


# --------------------------------------------------------------------------- IMA 同步
def ima_api_call(api_path: str, body: dict, cid: str, key: str) -> dict:
    """直接调用 IMA OpenAPI (不依赖 ima-skill 安装)."""
    version = "2.1.0"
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
        if src.startswith(("data:image/", "http://", "https://")):
            # 笔记图片已是 base64 内嵌 / 公网 URL, 原样交给 IMA, 不重复编码
            segs.append((True, m.group(0)))
            n_img += 1
        else:
            p = Path(path_map.get(Path(src).name, src))
            if p.is_file():
                mime = _MIME.get(p.suffix.lower(), "image/jpeg")
                b64 = base64.b64encode(p.read_bytes()).decode("ascii")
                segs.append((True, f"![{m.group(1)}](data:{mime};base64,{b64})"))
                n_img += 1
            else:
                segs.append((False, m.group(0)))
        last = m.end()
    if last < len(body):
        segs.append((False, body[last:]))

    batches: List[List[tuple]] = []
    cur: List[tuple] = []
    cnt, cur_bytes = 0, 0
    # 单批上限: 图 5 张 / 280KB. IMA 的 Markdown2Json 对接近 400KB 的批次会解析
    # 失败(整批文字+图一起丢), 留足余量比压到极限更可靠.
    LIMIT_IMGS, LIMIT_BYTES = 5, 280 * 1024
    for seg in segs:
        is_img, t = seg
        tb = len(t.encode())
        # 放图片前先查容量: 图片大小差异大, 只限张数可能让单批过大被 IMA 拒收
        if is_img and cur and (cnt >= LIMIT_IMGS or cur_bytes + tb >= LIMIT_BYTES):
            batches.append(cur)
            cur, cnt, cur_bytes = [], 0, 0
        cur.append(seg)
        cur_bytes += tb
        if is_img:
            cnt += 1
            if cnt >= LIMIT_IMGS:
                batches.append(cur)
                cur, cnt, cur_bytes = [], 0, 0
    if cur and "".join(t for _, t in cur).strip():
        batches.append(cur)

    # 3. 逐批追加: 一批里文字与图片交错, IMA 按 markdown 顺序生成
    #    文字节点 + cloud_image 图片节点, 图片因此内联在「帧 N」之后.
    def push(part: List[tuple], label: str) -> int:
        """追加一段内容, 返回成功写入的图片数.

        限流 -> 退避重试; 解析失败 -> 对半拆小重试(append 是按序拼接, 拆开后
        顺序不变), 避免一个坏批次把这批文字和图片整体丢掉.
        """
        batch = "".join(t for _, t in part)
        if not batch.strip():
            return 0
        for attempt in range(5):
            rr = ima_api_call("openapi/note/v1/append_doc",
                              {"note_id": note_id, "content_format": 1, "content": batch},
                              cid, key)
            if rr.get("code") == 0:
                return batch.count("data:image/")
            msg = str(rr.get("msg", ""))
            if any(k in msg for k in ("频率", "超限")) or "rate" in msg.lower():
                wait = 3 * (attempt + 1)
                log(f"IMA 限流, {wait}s 后重试 (批 {label})")
                time.sleep(wait)
                continue
            log(f"追加失败 (批 {label}): {msg}")
            break
        if len(part) > 1:
            mid = len(part) // 2
            log(f"批 {label} 拆半重试")
            return push(part[:mid], f"{label}a") + push(part[mid:], f"{label}b")
        log(f"批 {label} 仍失败, 跳过该段")
        return 0

    images_ok, ok_batches, failed = 0, 0, 0
    for bi, part in enumerate(batches, 1):
        got = push(part, f"{bi}/{len(batches)}")
        if got or "".join(t for _, t in part).strip():
            ok_batches += 1
        else:
            failed += 1
        images_ok += got
        time.sleep(0.2)  # 批间限速, IMA 限流靠 push 内退避重试兜底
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
    parser.add_argument("--min-duration", type=int,
                        default=int(os.environ.get("SPH_MIN_DURATION", "20")),
                        help="有语音且时长低于该秒数时只下载原视频, 不生成笔记/不入库 "
                             "(默认 20, 0=不限制; 无口播的视频不受此限, 走视觉识别)")
    parser.add_argument("--fast-asr", action="store_true",
                        help="快速转写: SenseVoiceSmall (~6s vs ~38s), 时间戳按字数比例估算, "
                             "图文对齐精度略降; 默认用 XingChenASR-V3.2 拿精确时间戳")
    parser.add_argument("--force-note", action="store_true",
                        help="即使视频过短或无语音, 也照常生成笔记并入库")
    parser.add_argument("--shots", choices=["cards", "talk", "off"], default="cards",
                        help="截图采样模式: cards=卡片视频密采样, talk=口播视频疏采样, off=不截图")
    parser.add_argument("--ima-kb-id", default=os.environ.get("IMA_KB_ID", DEFAULT_IMA_KB_ID),
                        help=f"IMA 知识库 ID (默认 {DEFAULT_IMA_KB_ID}=视频号收藏)")
    parser.add_argument("--no-embed-images", action="store_true",
                        help="笔记图片改用相对路径引用 (~/…/截图/frame_N.jpg), 默认是 base64 内嵌")
    parser.add_argument("--max-shots", type=int, default=int(os.environ.get("SPH_MAX_SHOTS", "40")),
                        help="截图总帧数上限 (默认 40): 长视频自动拉大间隔, 避免笔记过大")
    parser.add_argument("--img-max-edge", type=int,
                        default=int(os.environ.get("SPH_IMG_MAX_EDGE", "1000")),
                        help="内嵌图片的长边像素上限 (默认 1000, 0=不缩放用原图)")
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
        log("检测到抖音链接, 用公开解析 (BugPk 优先, 备用源兜底)")
    chosen = None
    if payload:
        urls = video_urls_from_official(payload)
        if urls:
            chosen = dict(urls[0], title=official_meta.get("title", ""), author=official_meta.get("author", ""), size=None)
    if not chosen:
        if not douyin:
            log("official feed 无可播直链, 回退公开解析")
        chosen = public_parse(share_url)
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
                fresh = public_parse(share_url)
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

    _dur = probe["duration_sec"] or 0
    key = get_siliconflow_key()
    # 无 Key: 既不能 ASR 也不能视觉识别, 过短视频直接只下载(有 Key 的交给下面的流程判)
    if not key and not args.force_note and args.min_duration and _dur < args.min_duration:
        log(f"时长 {_dur:.0f}s 短于 {args.min_duration}s, 只下载: 跳过转写/截图/笔记/入库")
        result["skipped"] = "too_short"
        result["skip_reason"] = (f"视频仅 {_dur:.0f} 秒, 低于 --min-duration {args.min_duration} 秒, "
                                 f"已保留原视频但不生成笔记、不入知识库")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    # 3) 完整笔记
    if not args.no_note:
        transcript, summary, shots, segments = "", None, [], []
        if key:
            try:
                # 提取音频
                wav = work / "音频.wav"
                subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", str(mp4),
                                "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav), "-y"], check=True)
                # ASR: verbose_json 拿逐句时间戳, 用于把截图对齐到对应内容
                import_openai = __import__("openai").OpenAI
                base = os.environ.get("SILICONFLOW_BASE_URL", SF_BASE_URL)
                client = import_openai(api_key=key, base_url=base)
                if args.fast_asr:
                    # 快速模式: SenseVoiceSmall (~6s vs 38s), 无时间戳按字数比例估算
                    log("转写中 (SenseVoiceSmall 快速模式, 时间戳按比例估算)...")
                    with open(wav, "rb") as f:
                        resp = client.audio.transcriptions.create(
                            model=FAST_ASR_MODEL, file=f, response_format="verbose_json")
                    transcript = (getattr(resp, "text", "") or "").strip()
                    segments = estimate_segments(transcript, probe["duration_sec"] or 0)
                    log(f"转写完成(快速): {len(transcript)} 字, {len(segments)} 段(比例估算)")
                else:
                    log("转写中 (XingChenASR-V3.2, 含时间戳)...")
                    with open(wav, "rb") as f:
                        resp = client.audio.transcriptions.create(
                            model=os.environ.get("ASR_MODEL", ASR_MODEL), file=f,
                            response_format="verbose_json")
                    transcript = (getattr(resp, "text", "") or "").strip()
                    for sg in (getattr(resp, "segments", None) or []):
                        if isinstance(sg, dict):
                            st, en, tx = sg.get("start"), sg.get("end"), sg.get("text")
                        else:
                            st, en, tx = getattr(sg, "start", None), getattr(sg, "end", None), getattr(sg, "text", "")
                        tx = (tx or "").strip()
                        if tx and st is not None and en is not None:
                            segments.append({"start": float(st), "end": float(en), "text": tx})
                    log(f"转写完成: {len(transcript)} 字, {len(segments)} 段带时间戳")
                if not transcript and not args.force_note:
                    # 无口播视频(纯图文卡片/演示/卡点): 用视觉模型逐帧读取画面文字与场景,
                    # 把识别结果当伪转写, 仍走总结流程; 识别不出内容才按无语音跳过
                    log("无语音, 尝试用视觉模型逐帧读取画面内容...")
                    try:
                        vframes = (extract_keyframes(mp4, work / "截图", mode=args.shots,
                                                      duration=meta.get("duration_sec") or 0,
                                                      max_shots=args.max_shots)
                                   if args.shots != "off" else [])
                        vtext, vsegs = visual_transcript(vframes, client,
                                                         probe["duration_sec"] or 0)
                        if vtext:
                            transcript, segments, shots = vtext, vsegs, vframes
                            meta["transcript_source"] = "visual"
                            log(f"视觉识别完成: {len(vtext)} 字, {len(vsegs)} 段")
                        else:
                            log("视觉识别也没有读到内容, 按无语音处理")
                    except Exception as e:
                        log(f"视觉识别失败: {e}, 按无语音处理")
                if not transcript:
                    log("转写为空(视频无语音), 跳过 AI 总结, 不生成摘要以免模型编造")
                    summary = None
                else:
                    # 有语音但时长过短: 只下载(过短的语音切片做笔记没有价值;
                    # 无口播的卡片视频靠视觉识别救回, 其内容来自画面, 不受此限)
                    if (meta.get("transcript_source") != "visual"
                            and not args.force_note and args.min_duration and _dur < args.min_duration):
                        log(f"时长 {_dur:.0f}s 短于 {args.min_duration}s, 只下载: 跳过总结/截图/笔记/入库")
                        result["skipped"] = "too_short"
                        result["skip_reason"] = (f"视频仅 {_dur:.0f} 秒, 低于 --min-duration {args.min_duration} 秒, "
                                                 f"已保留原视频但不生成笔记、不入知识库")
                        print(json.dumps(result, ensure_ascii=False, indent=2))
                        return 0
                    log("AI 总结中 (GLM-4-9B, 3 路并行)...")
                    summary = {}
                    prompts = [("summary", PROMPT_SUMMARY, 600), ("prep", PROMPT_PREP, 1200),
                               ("segmented", PROMPT_SEGMENT, 2000)]

                    def _gen(field, prompt, max_tok):
                        r = client.chat.completions.create(
                            model=os.environ.get("LLM_MODEL", LLM_MODEL),
                            messages=[{"role": "system", "content": prompt},
                                      {"role": "user", "content": transcript[:6000]}],
                            max_tokens=max_tok, temperature=0.3)
                        val = (r.choices[0].message.content or "").strip()
                        # 模型偶尔不按要求输出, 而是回「请提供文本」这类对话式答复; 视为无效
                        return field, ("" if _looks_like_refusal(val) else val)

                    # 三次调用互不依赖 -> 并发发起, 省掉两次串行往返 (~13s)
                    from concurrent.futures import ThreadPoolExecutor
                    with ThreadPoolExecutor(max_workers=3) as ex:
                        for field, val in ex.map(_gen, [p[0] for p in prompts],
                                                [p[1] for p in prompts],
                                                [p[2] for p in prompts]):
                            summary[field] = val
                    if not any(summary.values()):
                        log("LLM 未产出有效摘要, 按无摘要处理")
                        summary = None
                try:
                    wav.unlink()
                except Exception:
                    pass
            except Exception as e:
                log(f"转写/总结失败, 降级为元数据笔记: {e}")
                summary = None
        else:
            log("未检测到 SILICONFLOW_API_KEY, 只生成元数据笔记")
        # 无语音且视觉识别也没读到内容: 只保留原视频
        if key and not transcript and not args.force_note:
            log("无语音且视觉识别无内容, 只下载: 跳过笔记/入库")
            try:
                (work / "音频.wav").unlink()
            except Exception:
                pass
            result["skipped"] = "no_speech"
            result["skip_reason"] = "视频没有语音内容, 视觉识别也未读到画面文字, 已保留原视频但不生成笔记、不入知识库"
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        # 截图
        # 截图: 间隔按时长自适应, 长视频自动拉疏(否则帧数爆表导致笔记过大)
        shot_iv = shot_interval_for(args.shots, meta.get("duration_sec") or 0, args.max_shots)
        if args.shots != "off" and not shots:  # 视觉分支已抽过帧则不重复
            log(f"采样关键帧 ({args.shots} 模式, 约 {shot_iv:.1f}s 一帧)...")
            try:
                shots = extract_keyframes(mp4, work / "截图", mode=args.shots,
                                          duration=meta.get("duration_sec") or 0,
                                          max_shots=args.max_shots)
            except Exception as e:
                log(f"截图失败: {e}")
                shots = []
        if segments:
            # 保存逐句时间轴: 之后调整配图密度/重新排版无需再跑一遍 ASR
            meta["segments"] = segments
            (work / "元数据.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        note_md = build_note(meta, transcript, summary, shots, segments=segments,
                             shot_interval=shot_iv,
                             embed_images=not args.no_embed_images,
                             img_max_edge=args.img_max_edge)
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

