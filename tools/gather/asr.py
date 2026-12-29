"""Zero-dependency ASR transcription module for gather.

Supports three benchmarked late-2026 providers:
- ``qwen`` (default): Alibaba DashScope ``qwen-audio-3.1-asr-flash`` (~¥0.070/hr,
  best CN+EN accuracy, parallel <=240s MP3 chunks, no OSS bucket needed).
- ``scribe``: ElevenLabs ``scribe_v3`` ($0.20/hr, free 4.5h/mo, best pure-EN,
  optional speaker diarization).
- ``gemini``: Google ``gemini-3.5-transcribe`` via Files API + Interactions API
  (~$0.333/hr, covered by Google AI Ultra $100/mo credit, attaches
  ``custom_vocabulary`` by default unless diarization is requested).
"""

from __future__ import annotations

import base64
import concurrent.futures
import http.client
import json
import mimetypes
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_PROVIDER = "qwen"
VALID_PROVIDERS = ("qwen", "scribe", "gemini")

FX_USD_CNY = 6.67

# DashScope Beijing region pricing for qwen-audio-3.1-asr-flash (RMB / 1M tokens)
_QWEN_IN_CNY_PER_M = 0.8
_QWEN_OUT_CNY_PER_M = 2.7
_QWEN_DEFAULT_URL = (
    "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"
)
_QWEN_MODEL = "qwen-audio-3.1-asr-flash"
_QWEN_CHUNK_SEC = 240
_QWEN_DEFAULT_WORKERS = 4

# ElevenLabs Scribe v3 ($0.20 / audio hour)
_SCRIBE_URL = "https://api.elevenlabs.io/v1/speech-to-text"
_SCRIBE_MODEL = "scribe_v3"
_SCRIBE_USD_PER_HR = 0.20
_SCRIBE_CHUNK_SEC = 1800

# Google Gemini 3.5 Transcribe ($2.00 in / $12.00 out per 1M tokens)
_GEMINI_UPLOAD_URL = (
    "https://generativelanguage.googleapis.com/upload/v1beta/files?uploadType=media"
)
_GEMINI_INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
_GEMINI_FILE_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
_GEMINI_MODEL = "gemini-3.5-transcribe"
_GEMINI_IN_USD_PER_M = 2.0
_GEMINI_OUT_USD_PER_M = 12.0
_GEMINI_CHUNK_SEC = 1500  # stay safely under 30m limit when diarization is enabled

PROVIDER_SPECS: dict[str, dict[str, str]] = {
    "qwen": {
        "model": _QWEN_MODEL,
        "env_var": "DASHSCOPE_API_KEY",
        "hint": "Export DASHSCOPE_API_KEY (Alibaba Cloud Bailian / DashScope)",
    },
    "scribe": {
        "model": _SCRIBE_MODEL,
        "env_var": "ELEVENLABS_API_KEY",
        "hint": "Export ELEVENLABS_API_KEY (ElevenLabs Free Tier includes 4.5h/mo)",
    },
    "gemini": {
        "model": _GEMINI_MODEL,
        "env_var": "GEMINI_API_KEY",
        "hint": "Export GEMINI_API_KEY (Google AI Studio; Ultra includes $100/mo credit)",
    },
}

# Built-in domain glossary for Gemini custom_vocabulary (prevents silent dropping
# of mixed English AI/Agent terms observed during empirical benchmarking).
DEFAULT_AI_VOCAB: tuple[str, ...] = (
    "Claude", "Claude Code", "Anthropic", "Opus", "Sonnet", "Codex", "OpenAI",
    "ChatGPT", "Gemini", "Antigravity", "Grok", "Qwen", "DeepSeek", "Kimi",
    "MiniMax", "Ollama", "GGUF", "vLLM", "MCP", "Model Context Protocol",
    "Agent", "Subagent", "Subagents", "Multi-Agent", "Agentic", "Agent Native",
    "Harness", "Skill", "Skills", "Hook", "Hooks", "RAG", "LLM", "Prompt",
    "System Prompt", "Context", "Context Window", "Memory", "Token", "Tokens",
    "BPE", "Transformer", "MoE", "LoRA", "Fine-tuning", "Embedding", "Rerank",
    "RLHF", "Benchmark", "Eval", "Terminal-Bench", "A2A", "ReAct", "Vibe Coding",
    "OpenClaw", "Cursor", "LangGraph", "Playwright", "Scrapling", "GitHub",
    "CLI", "API", "API call", "SDK", "JSON", "Markdown", "CLAUDE.md",
    "AGENTS.md", "SKILL.md", "Next.js", "Tailwind", "Shadcn UI", "DaVinci",
    "Fusion", "Sandbox", "Workflow", "Plugin", "Plugins", "Checkpoint",
)

_EMPTY_TRANSCRIPT_MARKERS = {
    "",
    "_no subtitles available._",
    "_no speech detected._",
}
_TRANSCRIPT_HEADING_RE = re.compile(
    r"(?m)^##\s+Transcript(?:\s*\([^)]*\))?\s*$"
)
_NEXT_H2_RE = re.compile(r"(?m)^##\s+")
_PLAY_URL_RE = re.compile(r"(?m)^\s*-\s*play_url:\s*(https?://\S+)\s*$")
_AWEME_ID_RE = re.compile(r"(?m)^\s*-\s*aweme_id:\s*([A-Za-z0-9_-]+)\s*$")
_TITLE_TERM_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9.+_-]{1,39}\b")
_DEFAULT_SILENCE_NOISE = "-30dB"
_DEFAULT_SILENCE_MIN_DUR = 0.35
_SILENCE_START_RE = re.compile(r"silence_start:\s*([0-9]+(?:\.[0-9]+)?)")
_SILENCE_END_RE = re.compile(
    r"silence_end:\s*([0-9]+(?:\.[0-9]+)?)(?:\s*\|\s*silence_duration:\s*([0-9]+(?:\.[0-9]+)?))?"
)
_STOP_TERMS = {
    "http", "https", "www", "com", "cn", "org", "net", "video", "status",
    "watch", "explore", "item", "field", "value", "title", "author", "url",
    "uploader", "views", "duration", "date", "audio", "description",
    "transcript", "comments", "available", "subtitles", "opencli", "the",
    "and", "for", "with", "that", "this", "from", "your", "into", "how",
}


class ASRError(RuntimeError):
    """Structured error raised during ASR calls."""

    def __init__(self, message: str, *, code: str = "ASR_ERROR", http_code: int = 0) -> None:
        super().__init__(message)
        self.code = code
        self.http_code = http_code


@dataclass
class ASRResult:
    """Outcome of transcribing a single audio file."""

    ok: bool
    provider: str
    model: str
    status: str  # ok | no_speech | skipped_has_subtitles | no_audio | failed
    text: str = ""
    duration_s: float = 0.0
    chunks: int = 0
    latency_ms: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_cny: float = 0.0
    cost_usd: float = 0.0
    error: str | None = None
    gaps: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_summary(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": self.ok,
            "provider": self.provider,
            "model": self.model,
            "status": self.status,
            "duration_s": round(self.duration_s, 1),
            "chunks": self.chunks,
            "latency_ms": self.latency_ms,
            "cost_cny": round(self.cost_cny, 5),
            "cost_usd": round(self.cost_usd, 6),
        }
        if self.input_tokens or self.output_tokens:
            payload["input_tokens"] = self.input_tokens
            payload["output_tokens"] = self.output_tokens
        if self.error:
            payload["error"] = self.error
        return payload


def provider_status() -> dict[str, dict[str, Any]]:
    """Report which ASR provider API keys are present (without exposing values)."""
    out: dict[str, dict[str, Any]] = {}
    for name, spec in PROVIDER_SPECS.items():
        env_var = spec["env_var"]
        out[name] = {
            "ready": bool(os.environ.get(env_var, "").strip()),
            "model": spec["model"],
            "env_var": env_var,
            "default": name == DEFAULT_PROVIDER,
            "hint": spec["hint"],
        }
    return out


def has_real_transcript(markdown: str) -> bool:
    """Return True if ``markdown`` already holds a non-placeholder ``## Transcript``."""
    match = _TRANSCRIPT_HEADING_RE.search(markdown)
    if not match:
        return False
    after = markdown[match.end():]
    next_h2 = _NEXT_H2_RE.search(after)
    section = after[: next_h2.start()] if next_h2 else after
    cleaned = section.strip().lower()
    return cleaned not in _EMPTY_TRANSCRIPT_MARKERS


def extract_douyin_play_url(markdown: str) -> tuple[str | None, str | None]:
    """Extract ``(play_url, aweme_id)`` from OpenCLI ``douyin detail`` Markdown."""
    m_url = _PLAY_URL_RE.search(markdown)
    if not m_url:
        return None, None
    m_id = _AWEME_ID_RE.search(markdown)
    return m_url.group(1).strip(), (m_id.group(1).strip() if m_id else None)


def extract_title_terms(markdown: str, limit: int = 80) -> list[str]:
    """Extract likely English technical terms from document header/preview."""
    head = markdown[:800]
    seen: set[str] = set()
    terms: list[str] = []
    for tok in _TITLE_TERM_RE.findall(head):
        low = tok.lower()
        if low in _STOP_TERMS or low in seen or tok.isdigit():
            continue
        seen.add(low)
        terms.append(tok)
        if len(terms) >= limit:
            break
    return terms


def _build_gemini_vocab(extra_terms: list[str] | None = None) -> list[str]:
    seen: set[str] = set()
    vocab: list[str] = []
    for item in list(DEFAULT_AI_VOCAB) + list(extra_terms or []):
        cleaned = item.strip()
        low = cleaned.lower()
        if not cleaned or low in seen:
            continue
        seen.add(low)
        vocab.append(cleaned)
        if len(vocab) >= 1000:
            break
    return vocab


def inject_audio_line(markdown: str, audio_path: str) -> str:
    """Insert ``- Audio: <audio_path>`` once if not already present."""
    if not audio_path or re.search(r"(?m)^\s*-\s*Audio:\s*", markdown):
        return markdown
    m_url = re.search(r"(?m)^(\s*)-\s*(?:URL|play_url):.*$", markdown)
    if m_url:
        indent = m_url.group(1)
        idx = m_url.end()
        return f"{markdown[:idx]}\n{indent}- Audio: {audio_path}{markdown[idx:]}"
    return f"{markdown.rstrip()}\n\n- Audio: {audio_path}\n"


def mark_audio_cleaned(markdown: str, audio_path: str) -> str:
    """Annotate an existing ``- Audio: <path>`` line after cleanup deletion."""
    if not audio_path:
        return markdown
    basename = Path(audio_path).name
    pattern = re.compile(
        rf"(?m)^(\s*-\s*Audio:\s*){re.escape(audio_path)}\s*$"
    )
    replaced, count = pattern.subn(rf"\1(cleaned: {basename})", markdown, count=1)
    if count:
        return replaced
    return re.sub(
        r"(?m)^(\s*-\s*Audio:\s*).*$",
        rf"\1(cleaned: {basename})",
        markdown,
        count=1,
    )


def inject_transcript(
    markdown: str,
    *,
    text: str,
    audio_path: str | None = None,
    model: str = _QWEN_MODEL,
    status: str = "ok",
) -> str:
    """Write ASR transcript into ``## Transcript`` (replacing placeholder if present)."""
    updated = inject_audio_line(markdown, audio_path) if audio_path else markdown
    body = text.strip() if text.strip() else (
        "_No speech detected._" if status == "no_speech" else "_No subtitles available._"
    )
    heading = f"## Transcript (ASR: {model})"

    match = _TRANSCRIPT_HEADING_RE.search(updated)
    if match:
        after = updated[match.end():]
        next_h2 = _NEXT_H2_RE.search(after)
        tail = "\n\n" + after[next_h2.start():].lstrip("\n") if next_h2 else ""
        prefix = updated[: match.start()].rstrip("\n")
        return f"{prefix}\n\n{heading}\n\n{body}{tail}".strip() + "\n"

    m_comments = re.search(r"(?m)^##\s+(?:Top\s+)?Comments\s*$", updated)
    if m_comments:
        prefix = updated[: m_comments.start()].rstrip("\n")
        tail = updated[m_comments.start():].lstrip("\n")
        return f"{prefix}\n\n{heading}\n\n{body}\n\n{tail}".strip() + "\n"

    return f"{updated.rstrip()}\n\n{heading}\n\n{body}\n"


def probe_duration_s(
    audio_path: Path,
    *,
    runner: Any = subprocess.run,
    which: Any = shutil.which,
) -> float:
    """Return audio duration in seconds using ffprobe (0.0 if unavailable)."""
    ffprobe = which("ffprobe")
    if not ffprobe:
        return 0.0
    try:
        proc = runner(
            [
                ffprobe,
                "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=nw=1:nk=1",
                str(audio_path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        raw = (proc.stdout or "").strip()
        return max(0.0, float(raw)) if proc.returncode == 0 and raw else 0.0
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0.0


def parse_silencedetect_stderr(stderr: str) -> list[tuple[float, float]]:
    """Parse FFmpeg ``silencedetect`` stderr into ``(start_s, end_s)`` intervals."""
    intervals: list[tuple[float, float]] = []
    cur_start: float | None = None
    for line in (stderr or "").splitlines():
        m_start = _SILENCE_START_RE.search(line)
        if m_start:
            cur_start = max(0.0, float(m_start.group(1)))
            continue
        m_end = _SILENCE_END_RE.search(line)
        if m_end:
            end_s = max(0.0, float(m_end.group(1)))
            if cur_start is not None:
                start_s = cur_start
            elif m_end.group(2) is not None:
                start_s = max(0.0, end_s - float(m_end.group(2)))
            else:
                start_s = end_s
            if end_s >= start_s:
                intervals.append((start_s, end_s))
            cur_start = None
    return intervals


def detect_silences(
    audio_path: Path,
    *,
    noise: str = _DEFAULT_SILENCE_NOISE,
    min_duration: float = _DEFAULT_SILENCE_MIN_DUR,
    probe_dir: Path | None = None,
    runner: Any = subprocess.run,
    which: Any = shutil.which,
) -> list[tuple[float, float]]:
    """Detect silent pause intervals in ``audio_path`` using FFmpeg ``silencedetect``."""
    ffmpeg = which("ffmpeg")
    if not ffmpeg:
        return []
    noise_spec = str(noise or _DEFAULT_SILENCE_NOISE).strip()
    if noise_spec and not noise_spec.lower().endswith("db"):
        try:
            float(noise_spec)
            noise_spec = f"{noise_spec}dB"
        except ValueError:
            pass
    dur_spec = max(0.05, float(min_duration))
    null_target = "-"
    if probe_dir is not None:
        probe_dir.mkdir(parents=True, exist_ok=True)
        null_target = str(probe_dir / "silence.null")
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostats",
        "-i", str(audio_path),
        "-vn",
        "-af", f"silencedetect=noise={noise_spec}:d={dur_spec:.2f}",
        "-f", "null",
        null_target,
    ]
    try:
        proc = runner(cmd, capture_output=True, text=True, timeout=180, check=False)
        if proc.returncode != 0:
            return []
        return parse_silencedetect_stderr(proc.stderr or "")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []


def compute_silence_split_points(
    duration_s: float,
    silences: list[tuple[float, float]],
    chunk_sec: int,
    *,
    search_window_sec: float | None = None,
) -> list[float]:
    """Choose chunk cut timestamps (<= ``chunk_sec`` apart) aligned to silence midpoints.

    Returns an empty list when the audio fits in a single chunk or when no silence
    interval falls inside any candidate cut window (signaling fixed-interval fallback).
    """
    limit = float(max(10, int(chunk_sec)))
    if duration_s <= limit or not silences:
        return []

    raw_window = min(45.0, limit * 0.25) if search_window_sec is None else float(search_window_sec)
    window = max(0.0, min(raw_window, limit - 10.0))

    cursor = 0.0
    splits: list[float] = []
    used_silence = False
    while duration_s - cursor > limit:
        hard_cut = cursor + limit
        window_lo = max(cursor + 10.0, hard_cut - window)
        best_score: float | None = None
        best_pt: float | None = None
        for start_s, end_s in silences:
            if end_s <= window_lo or start_s >= hard_cut:
                continue
            mid = (start_s + end_s) / 2.0
            if window_lo <= mid <= hard_cut:
                cand = mid
            else:
                cand = (max(start_s, window_lo) + min(end_s, hard_cut)) / 2.0
            sil_dur = max(0.0, end_s - start_s)
            score = min(sil_dur, 2.0) * 20.0 - (hard_cut - cand) * 0.25
            if best_score is None or score > best_score:
                best_score = score
                best_pt = cand

        if best_pt is not None:
            cut = round(best_pt, 3)
            used_silence = True
        else:
            cut = round(hard_cut, 3)

        if cut <= cursor + 1.0:
            cut = round(hard_cut, 3)
        if cut >= duration_s - 0.5:
            break
        splits.append(cut)
        cursor = cut

    return splits if used_silence else []


def split_to_mp3_chunks(
    audio_path: Path,
    tmp_dir: Path,
    *,
    chunk_sec: int,
    duration_s: float = 0.0,
    silence_split: bool = True,
    silence_noise: str = _DEFAULT_SILENCE_NOISE,
    silence_min_dur: float = _DEFAULT_SILENCE_MIN_DUR,
    silence_window_sec: float | None = None,
    runner: Any = subprocess.run,
    which: Any = shutil.which,
) -> list[Path]:
    """Transcode audio to 16 kHz mono 64 kbps MP3 chunks of at most ``chunk_sec``.

    When ``silence_split`` is enabled and ``duration_s > chunk_sec``, probes silence
    pauses with FFmpeg ``silencedetect`` and splits via ``-segment_times`` so words
    are not sliced across chunk boundaries, falling back to fixed ``-segment_time``.
    """
    ffmpeg = which("ffmpeg")
    if not ffmpeg:
        raise ASRError("ffmpeg executable not found on PATH", code="NOT_INSTALLED")

    safe_chunk_sec = max(10, int(chunk_sec))
    split_points: list[float] = []
    if silence_split and duration_s > safe_chunk_sec:
        probe_dir = tmp_dir / "_silence_probe"
        try:
            silences = detect_silences(
                audio_path,
                noise=silence_noise,
                min_duration=silence_min_dur,
                probe_dir=probe_dir,
                runner=runner,
                which=which,
            )
        finally:
            shutil.rmtree(probe_dir, ignore_errors=True)
        split_points = compute_silence_split_points(
            duration_s,
            silences,
            safe_chunk_sec,
            search_window_sec=silence_window_sec,
        )

    pattern = tmp_dir / "chunk_%04d.mp3"
    segment_args = (
        ["-segment_times", ",".join(f"{t:.3f}" for t in split_points)]
        if split_points
        else ["-segment_time", str(safe_chunk_sec)]
    )
    cmd = [
        ffmpeg,
        "-y",
        "-i", str(audio_path),
        "-vn",
        "-ar", "16000",
        "-ac", "1",
        "-c:a", "libmp3lame",
        "-b:a", "64k",
        "-f", "segment",
        *segment_args,
        "-reset_timestamps", "1",
        str(pattern),
    ]
    proc = runner(cmd, capture_output=True, text=True, timeout=300, check=False)
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or f"ffmpeg exited {proc.returncode}").strip()
        cause = " | ".join(msg.splitlines()[-3:])  # the first lines are ffmpeg's version banner
        raise ASRError(f"ffmpeg chunking failed: {cause[-400:]}", code="FFMPEG_ERROR")

    chunks = sorted(p for p in tmp_dir.glob("chunk_*.mp3") if p.stat().st_size > 0)
    if not chunks:
        raise ASRError("ffmpeg produced no MP3 audio chunks", code="EMPTY_AUDIO")
    return chunks


def _default_http_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: int = 180,
) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise ASRError(f"HTTP {exc.code}: {body[:500]}", code="HTTP_ERROR", http_code=exc.code) from exc
    except (urllib.error.URLError, ssl.SSLError, TimeoutError, http.client.HTTPException, OSError) as exc:
        raise ASRError(f"Network error: {exc}", code="NETWORK_ERROR") from exc


def _default_http_multipart(
    url: str,
    fields: dict[str, str],
    file_path: Path,
    headers: dict[str, str],
    timeout: int = 240,
) -> dict[str, Any]:
    boundary = f"----GatherASR{uuid.uuid4().hex}"
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8")
        for k, v in fields.items()
    ]
    mime = mimetypes.guess_type(file_path.name)[0] or "audio/mpeg"
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{file_path.name}"\r\n'
        f"Content-Type: {mime}\r\n\r\n".encode("utf-8")
        + file_path.read_bytes()
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    req = urllib.request.Request(
        url,
        data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise ASRError(f"HTTP {exc.code}: {body[:500]}", code="HTTP_ERROR", http_code=exc.code) from exc
    except (urllib.error.URLError, ssl.SSLError, TimeoutError, http.client.HTTPException, OSError) as exc:
        raise ASRError(f"Network error: {exc}", code="NETWORK_ERROR") from exc


def _join_chunks(texts: list[str]) -> tuple[str, list[str]]:
    """Join chunk transcripts and mark chunks without text, so that a gap cannot pass as continuous speech."""
    if not any(texts):
        return "", []
    silent = [i for i, text in enumerate(texts, start=1) if not text]
    parts = [text or f"[part {i} of {len(texts)}: no speech recognised]" for i, text in enumerate(texts, start=1)]
    return "\n\n".join(parts), [f"No speech recognised in audio part {i} of {len(texts)}" for i in silent]


def _transcribe_qwen_chunk(
    chunk: Path,
    *,
    api_key: str,
    endpoint: str,
    model: str,
    http_json: Any,
    timeout: int,
) -> tuple[str, int, int, bool]:
    """Return ``(text, input_tokens, output_tokens, had_speech)``."""
    data_uri = "data:audio/mp3;base64," + base64.b64encode(chunk.read_bytes()).decode("ascii")
    payload = {
        "model": model,
        "input": {"messages": [{"role": "user", "content": [{"audio": data_uri}]}]},
        "parameters": {"format": "mp3", "result_format": "message", "enable_itn": True},
    }
    headers = {"Authorization": f"Bearer {api_key}"}

    for attempt in range(3):
        try:
            res = http_json(endpoint, payload, headers, timeout)
            break
        except ASRError as exc:
            if exc.http_code == 400 and "ASR_RESPONSE_HAVE_NO_WORDS" in str(exc):
                return ("", 0, 0, False)
            if (exc.code == "NETWORK_ERROR" or exc.http_code in (429, 500, 502, 503, 504)) and attempt < 2:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise

    out = res.get("output") or {}
    inner = out.get("output") if isinstance(out.get("output"), dict) else out
    text = ""
    if isinstance(inner, dict):
        if isinstance(inner.get("sentences"), list):
            text = " ".join(str(s.get("text") or "") for s in inner["sentences"] if isinstance(s, dict))
        elif isinstance(inner.get("sentence"), dict):
            text = str(inner["sentence"].get("text") or "")
        elif isinstance(inner.get("choices"), list) and inner["choices"]:
            content = inner["choices"][0].get("message", {}).get("content", "")
            if isinstance(content, list):
                text = "".join(str(c.get("text") or "") for c in content if isinstance(c, dict))
            else:
                text = str(content)
        elif inner.get("choices") != [] or not res.get("usage"):  # billed but without choices means no speech
            raise ASRError(f"Unexpected reply from the ASR service: {str(res)[:200]}", code="BAD_REPLY")
    usage = res.get("usage") or {}
    in_tok = int(usage.get("input_tokens") or 0)
    out_tok = int(usage.get("output_tokens") or 0)
    cleaned = text.strip()
    return (cleaned, in_tok, out_tok, bool(cleaned))


def _format_scribe_diarized(res: dict[str, Any]) -> str:
    words = res.get("words")
    if not isinstance(words, list) or not words:
        return str(res.get("text") or "").strip()
    lines: list[str] = []
    cur_speaker: str | None = None
    buf: list[str] = []
    for item in words:
        if not isinstance(item, dict):
            continue
        tok = str(item.get("text") or "")
        if not tok:
            continue
        spk = str(item.get("speaker_id") or cur_speaker or "speaker_0")
        if cur_speaker is not None and spk != cur_speaker and buf:
            lines.append(f"[{cur_speaker}] {''.join(buf).strip()}")
            buf = []
        cur_speaker = spk
        buf.append(tok)
    if buf and cur_speaker is not None:
        lines.append(f"[{cur_speaker}] {''.join(buf).strip()}")
    return "\n".join(lines).strip() or str(res.get("text") or "").strip()


def _transcribe_scribe_chunk(
    chunk: Path,
    *,
    api_key: str,
    model: str,
    diarize: bool,
    http_multipart: Any,
    timeout: int,
) -> str:
    fields = {
        "model_id": model,
        "tag_audio_events": "false",
        "diarize": "true" if diarize else "false",
    }
    for attempt in range(3):
        try:
            res = http_multipart(_SCRIBE_URL, fields, chunk, {"xi-api-key": api_key}, timeout)
            break
        except ASRError as exc:
            if (exc.code == "NETWORK_ERROR" or exc.http_code in (429, 500, 502, 503, 504)) and attempt < 2:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise
    if not isinstance(res.get("text"), str):
        raise ASRError(f"Unexpected reply from the ASR service: {str(res)[:200]}", code="BAD_REPLY")
    if diarize:
        return _format_scribe_diarized(res)
    return res["text"].strip()


def _default_gemini_upload(chunk: Path, api_key: str, timeout: int = 120) -> tuple[str, str]:
    req = urllib.request.Request(
        _GEMINI_UPLOAD_URL,
        data=chunk.read_bytes(),
        headers={"Content-Type": "audio/mp3", "x-goog-api-key": api_key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            info = json.loads(resp.read().decode("utf-8", errors="replace")).get("file") or {}
            uri = str(info.get("uri") or "")
            name = str(info.get("name") or "")
            if not uri:
                raise ASRError("Gemini Files API response missing file.uri", code="UPLOAD_ERROR")
            return uri, name
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise ASRError(f"Gemini upload HTTP {exc.code}: {body[:400]}", code="UPLOAD_ERROR", http_code=exc.code) from exc
    except (urllib.error.URLError, ssl.SSLError, TimeoutError, http.client.HTTPException, OSError) as exc:
        raise ASRError(f"Gemini upload network error: {exc}", code="NETWORK_ERROR") from exc


def _default_gemini_delete(file_name: str, api_key: str) -> None:
    if not file_name:
        return
    try:
        req = urllib.request.Request(
            f"{_GEMINI_FILE_BASE_URL}/{file_name}",
            headers={"x-goog-api-key": api_key},
            method="DELETE",
        )
        urllib.request.urlopen(req, timeout=15).read()
    except Exception:
        pass


def _transcribe_gemini_chunk(
    chunk: Path,
    *,
    api_key: str,
    model: str,
    vocab: list[str],
    diarize: bool,
    http_json: Any,
    upload_fn: Any,
    delete_fn: Any,
    timeout: int,
) -> tuple[str, int, int]:
    for up_attempt in range(3):
        try:
            uri, fname = upload_fn(chunk, api_key, timeout)
            break
        except ASRError as exc:
            if (exc.code == "NETWORK_ERROR" or exc.http_code in (429, 500, 502, 503, 504)) and up_attempt < 2:
                time.sleep(2.0 * (up_attempt + 1))
                continue
            raise
    try:
        payload: dict[str, Any] = {
            "model": model,
            "input": [{"type": "audio", "uri": uri, "mime_type": "audio/mp3"}],
        }
        # Google API rejects combining custom_vocabulary with diarization.
        if diarize:
            payload["generation_config"] = {
                "transcription_config": {"mode": {"diarization_mode": "speaker"}}
            }
        elif vocab:
            payload["generation_config"] = {
                "transcription_config": {"custom_vocabulary": vocab}
            }

        for attempt in range(3):
            try:
                res = http_json(_GEMINI_INTERACTIONS_URL, payload, {"x-goog-api-key": api_key}, timeout)
                break
            except ASRError as exc:
                msg = str(exc)
                if exc.http_code == 429 and "per day" not in msg.lower() and attempt < 2:
                    m_wait = re.search(r"retry in (\d+(?:\.\d+)?)s", msg, re.I)
                    wait_s = min(65.0, float(m_wait.group(1)) + 2.0) if m_wait else 22.0
                    time.sleep(wait_s)
                    continue
                if (exc.code == "NETWORK_ERROR" or exc.http_code in (500, 502, 503, 504)) and attempt < 2:
                    time.sleep(4.0 * (attempt + 1))
                    continue
                raise

        steps, usage = res.get("steps"), res.get("usage") or {}
        no_speech = (  # then the steps are left out
            steps is None and usage and not usage.get("total_output_tokens") and res.get("status") in (None, "completed")
        )
        if res.get("error") or not (isinstance(steps, list) or no_speech):
            raise ASRError(f"Unexpected reply from the ASR service: {str(res)[:200]}", code="BAD_REPLY")
        parts = [
            str(item["text"])
            for step in steps or []
            if isinstance(step, dict)
            for item in (step.get("content") or [])
            if isinstance(item, dict) and item.get("text")
        ]
        in_tok = int(usage.get("total_input_tokens") or 0)
        out_tok = int(usage.get("total_output_tokens") or 0)
        return ("".join(parts).strip(), in_tok, out_tok)
    finally:
        delete_fn(fname, api_key)


def transcribe_file(
    audio_path: str | Path,
    *,
    provider: str = DEFAULT_PROVIDER,
    diarize: bool = False,
    title_terms: list[str] | None = None,
    cfg: dict[str, Any] | None = None,
    runner: Any = subprocess.run,
    which: Any = shutil.which,
    http_json: Any = _default_http_json,
    http_multipart: Any = _default_http_multipart,
    gemini_upload: Any = _default_gemini_upload,
    gemini_delete: Any = _default_gemini_delete,
) -> ASRResult:
    """Transcribe a local audio/video file using the selected ASR provider."""
    started_at = time.monotonic()
    prov = (provider or DEFAULT_PROVIDER).strip().lower()
    if prov not in PROVIDER_SPECS:
        return ASRResult(
            ok=False,
            provider=prov,
            model="",
            status="failed",
            error=f"Unsupported ASR provider '{prov}' (choose from {', '.join(VALID_PROVIDERS)})",
        )

    spec = PROVIDER_SPECS[prov]
    asr_cfg = cfg or {}
    model = str(asr_cfg.get(f"{prov}_model") or spec["model"])
    env_var = spec["env_var"]
    api_key = os.environ.get(env_var, "").strip()
    if not api_key:
        return ASRResult(
            ok=False,
            provider=prov,
            model=model,
            status="failed",
            latency_ms=int((time.monotonic() - started_at) * 1000),
            error=f"Missing {env_var}. {spec['hint']}",
        )

    src = Path(audio_path).expanduser()
    if not src.is_file():
        return ASRResult(
            ok=False,
            provider=prov,
            model=model,
            status="failed",
            latency_ms=int((time.monotonic() - started_at) * 1000),
            error=f"Audio file not found: {src}",
        )

    duration_s = probe_duration_s(src, runner=runner, which=which)
    length_note = [] if duration_s > 0 else ["The length of the audio is unknown (ffprobe failed)"]
    if length_note and prov == "scribe":
        length_note[0] += "; it is billed by length, so the cost shown is wrong"
    timeout = int(asr_cfg.get("timeout_sec", 180))
    silence_split = bool(asr_cfg.get("silence_split", True))
    silence_noise = str(asr_cfg.get("silence_noise_db") or _DEFAULT_SILENCE_NOISE)
    silence_min_dur = float(asr_cfg.get("silence_min_dur", _DEFAULT_SILENCE_MIN_DUR))
    raw_window = asr_cfg.get("silence_window_sec")
    silence_window_sec = float(raw_window) if raw_window is not None else None
    chunk_kwargs: dict[str, Any] = {
        "duration_s": duration_s,
        "silence_split": silence_split,
        "silence_noise": silence_noise,
        "silence_min_dur": silence_min_dur,
        "silence_window_sec": silence_window_sec,
        "runner": runner,
        "which": which,
    }

    try:
        with tempfile.TemporaryDirectory(prefix="gather_asr_") as tmpdir:
            tmp_path = Path(tmpdir)
            if prov == "qwen":
                chunk_sec = int(asr_cfg.get("qwen_chunk_sec", _QWEN_CHUNK_SEC))
                workers = max(1, int(asr_cfg.get("qwen_workers", _QWEN_DEFAULT_WORKERS)))
                endpoint = str(
                    os.environ.get("DASHSCOPE_ASR_URL")
                    or asr_cfg.get("qwen_endpoint")
                    or _QWEN_DEFAULT_URL
                )
                chunks = split_to_mp3_chunks(
                    src, tmp_path, chunk_sec=chunk_sec, **chunk_kwargs
                )

                def _one(ch: Path) -> tuple[str, int, int, bool]:
                    return _transcribe_qwen_chunk(
                        ch,
                        api_key=api_key,
                        endpoint=endpoint,
                        model=model,
                        http_json=http_json,
                        timeout=timeout,
                    )

                if len(chunks) == 1 or workers == 1:
                    chunk_outs = [_one(ch) for ch in chunks]
                else:
                    with concurrent.futures.ThreadPoolExecutor(
                        max_workers=min(workers, len(chunks))
                    ) as pool:
                        chunk_outs = list(pool.map(_one, chunks))

                joined, gaps = _join_chunks([t if ok_sp else "" for t, _, _, ok_sp in chunk_outs])
                in_tok = sum(i for _, i, _, _ in chunk_outs)
                out_tok = sum(o for _, _, o, _ in chunk_outs)
                cost_cny = (in_tok / 1e6) * _QWEN_IN_CNY_PER_M + (
                    out_tok / 1e6
                ) * _QWEN_OUT_CNY_PER_M
                cost_usd = cost_cny / FX_USD_CNY
                return ASRResult(
                    ok=True,
                    provider=prov,
                    model=model,
                    status="ok" if joined else "no_speech",
                    text=joined,
                    gaps=[*length_note, *gaps],
                    duration_s=duration_s,
                    chunks=len(chunks),
                    latency_ms=int((time.monotonic() - started_at) * 1000),
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    cost_cny=cost_cny,
                    cost_usd=cost_usd,
                )

            if prov == "scribe":
                chunk_sec = int(asr_cfg.get("scribe_chunk_sec", _SCRIBE_CHUNK_SEC))
                chunks = split_to_mp3_chunks(
                    src, tmp_path, chunk_sec=chunk_sec, **chunk_kwargs
                )
                texts = [
                    _transcribe_scribe_chunk(
                        ch,
                        api_key=api_key,
                        model=model,
                        diarize=diarize,
                        http_multipart=http_multipart,
                        timeout=timeout,
                    )
                    for ch in chunks
                ]
                joined, gaps = _join_chunks(texts)
                cost_usd = (duration_s / 3600.0) * _SCRIBE_USD_PER_HR
                return ASRResult(
                    ok=True,
                    provider=prov,
                    model=model,
                    status="ok" if joined else "no_speech",
                    text=joined,
                    gaps=[*length_note, *gaps],
                    duration_s=duration_s,
                    chunks=len(chunks),
                    latency_ms=int((time.monotonic() - started_at) * 1000),
                    cost_cny=cost_usd * FX_USD_CNY,
                    cost_usd=cost_usd,
                )

            # prov == "gemini"
            chunk_sec = int(asr_cfg.get("gemini_chunk_sec", _GEMINI_CHUNK_SEC))
            chunks = split_to_mp3_chunks(
                src, tmp_path, chunk_sec=chunk_sec, **chunk_kwargs
            )
            vocab = _build_gemini_vocab(title_terms)
            texts = []
            in_tok = 0
            out_tok = 0
            for ch in chunks:
                t, i_t, o_t = _transcribe_gemini_chunk(
                    ch,
                    api_key=api_key,
                    model=model,
                    vocab=vocab,
                    diarize=diarize,
                    http_json=http_json,
                    upload_fn=gemini_upload,
                    delete_fn=gemini_delete,
                    timeout=timeout,
                )
                texts.append(t)
                in_tok += i_t
                out_tok += o_t
            joined, gaps = _join_chunks(texts)
            cost_usd = (in_tok / 1e6) * _GEMINI_IN_USD_PER_M + (
                out_tok / 1e6
            ) * _GEMINI_OUT_USD_PER_M
            return ASRResult(
                ok=True,
                provider=prov,
                model=model,
                status="ok" if joined else "no_speech",
                text=joined,
                gaps=[*length_note, *gaps],
                duration_s=duration_s,
                chunks=len(chunks),
                latency_ms=int((time.monotonic() - started_at) * 1000),
                input_tokens=in_tok,
                output_tokens=out_tok,
                cost_cny=cost_usd * FX_USD_CNY,
                cost_usd=cost_usd,
            )
    except Exception as exc:
        return ASRResult(
            ok=False,
            provider=prov,
            model=model,
            status="failed",
            duration_s=duration_s,
            latency_ms=int((time.monotonic() - started_at) * 1000),
            error=str(exc),
        )
