"""
多模态分镜拟音提示词生成器：
1. 若调用方已同时传入 caption 与 cot_description，直接原样使用。
2. 否则使用与 ComfyUI ThinkSound 补丁一致的 25fps + 224x224 黑边填充硬切检测切分镜头，
   抽取各镜头关键帧并调用 qwen3.5-plus 生成严格对齐镜头数的英文 caption 与 cot_description。
3. 若 LLM 未配置或调用异常，自动降级为安全英文提示词。
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import re
import tempfile
from typing import Any

import httpx

from app.config import settings
from app.services.video_preprocess import _resolve_ffmpeg_exe

logger = logging.getLogger(__name__)

DEFAULT_CAPTION = "Natural sounds of the scene"
DEFAULT_COT_DESCRIPTION = (
    "Synchronize audible foreground sound effects with visible movements and impacts. "
    "Include continuous, subtle environmental ambience."
)

_THUMB_W = 24
_THUMB_H = 24
_THUMB_BYTES = _THUMB_W * _THUMB_H * 3
_MAX_SHOTS_FOR_SPLIT = 10
_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE | re.DOTALL)


@dataclass
class GeneratedPrompts:
    caption: str
    cot_description: str
    foley_by_shot: bool
    shot_count: int
    source: str  # "manual" | "llm" | "fallback"


def compute_shot_boundaries_from_rgb24(raw_rgb24: bytes, duration: float) -> list[int]:
    """复刻 wrapper-8188.patch 中 ThinkSoundSampler._shot_boundaries 的镜头切分逻辑。"""
    total_frames = len(raw_rgb24) // _THUMB_BYTES
    if total_frames <= 1 or duration <= 0:
        return [0, max(1, total_frames)]

    frames = [
        raw_rgb24[i * _THUMB_BYTES : (i + 1) * _THUMB_BYTES]
        for i in range(total_frames)
    ]

    def mean_abs_diff(a: bytes, b: bytes) -> float:
        return sum(abs(x - y) for x, y in zip(a, b)) / (_THUMB_BYTES * 255.0)

    indices: list[int] = []
    for idx in range(total_frames - 1):
        if mean_abs_diff(frames[idx + 1], frames[idx]) > 0.20:
            indices.append(idx + 1)

    min_frames = max(1, round(total_frames / duration))
    boundaries = [0]
    for frame in indices:
        if frame - boundaries[-1] >= min_frames and total_frames - frame >= min_frames:
            after = frames[min(frame + 1, total_frames - 1)]
            before_slice = frames[max(frame - 2, 0) : frame]
            if before_slice and min(mean_abs_diff(b, after) for b in before_slice) > 0.15:
                boundaries.append(frame)

    boundaries.append(total_frames)
    return boundaries


async def _extract_shots_and_keyframes(
    video_bytes: bytes,
    duration: float,
    detect_cuts: bool,
) -> tuple[list[tuple[float, float]], list[list[bytes]]]:
    """返回每个镜头的时间区间 [(start_s, end_s), ...] 以及每个镜头的 JPEG 关键帧字节列表。"""
    ffmpeg_exe = _resolve_ffmpeg_exe()
    safe_duration = max(1.0, float(duration))

    with tempfile.TemporaryDirectory(prefix="thinksound_shots_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        in_file = tmp_path / "video.mp4"
        in_file.write_bytes(video_bytes)

        shot_ranges: list[tuple[float, float]] = [(0.0, safe_duration)]

        if detect_cuts:
            vf = (
                "fps=25,"
                "scale=224:224:force_original_aspect_ratio=decrease:flags=area,"
                "pad=224:224:(ow-iw)/2:(oh-ih)/2:black,"
                f"scale={_THUMB_W}:{_THUMB_H}:flags=area"
            )
            proc = await asyncio.create_subprocess_exec(
                ffmpeg_exe,
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(in_file),
                "-vf",
                vf,
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "pipe:1",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            raw_rgb, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
            if proc.returncode == 0 and len(raw_rgb) >= _THUMB_BYTES * 2:
                bounds = compute_shot_boundaries_from_rgb24(raw_rgb, safe_duration)
                total_frames = bounds[-1]
                if 1 <= len(bounds) - 1 <= _MAX_SHOTS_FOR_SPLIT and total_frames > 0:
                    shot_ranges = [
                        (
                            round(safe_duration * s / total_frames, 2),
                            round(safe_duration * e / total_frames, 2),
                        )
                        for s, e in zip(bounds[:-1], bounds[1:])
                    ]

        shot_keyframes: list[list[bytes]] = []
        for shot_idx, (start_s, end_s) in enumerate(shot_ranges):
            span = max(0.1, end_s - start_s)
            ratios = (0.3, 0.75) if span >= 1.2 else (0.5,)
            frames_for_shot: list[bytes] = []
            for r_idx, ratio in enumerate(ratios):
                ts = min(max(0.0, start_s + span * ratio), max(0.0, safe_duration - 0.05))
                out_jpg = tmp_path / f"shot_{shot_idx}_{r_idx}.jpg"
                proc = await asyncio.create_subprocess_exec(
                    ffmpeg_exe,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-ss",
                    f"{ts:.2f}",
                    "-i",
                    str(in_file),
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale='min(480,iw)':-2",
                    "-q:v",
                    "5",
                    str(out_jpg),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                await asyncio.wait_for(proc.communicate(), timeout=15)
                if out_jpg.is_file() and out_jpg.stat().st_size > 0:
                    frames_for_shot.append(out_jpg.read_bytes())
            shot_keyframes.append(frames_for_shot)

        return shot_ranges, shot_keyframes


def _clean_single_paragraph(text: str) -> str:
    return " ".join(line.strip() for line in str(text or "").splitlines() if line.strip()).strip()


def _parse_llm_shots_json(raw_text: str) -> list[dict[str, str]]:
    cleaned = _JSON_FENCE_RE.sub("", str(raw_text or "").strip()).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    data = json.loads(cleaned)
    shots = data.get("shots") if isinstance(data, dict) else None
    if not isinstance(shots, list) or not shots:
        raise ValueError("LLM 返回 JSON 缺少 shots 数组")

    parsed: list[dict[str, str]] = []
    for item in shots:
        if not isinstance(item, dict):
            continue
        cap = _clean_single_paragraph(item.get("caption", ""))
        cot = _clean_single_paragraph(item.get("cot_description", ""))
        if cap and cot:
            parsed.append({"caption": cap, "cot_description": cot})
    if not parsed:
        raise ValueError("LLM 返回 shots 内容为空")
    return parsed


async def _call_vlm_for_foley_prompts(
    shot_ranges: list[tuple[float, float]],
    shot_keyframes: list[list[bytes]],
    user_hint: str,
) -> tuple[str, str]:
    shot_count = len(shot_ranges)
    system_prompt = (
        "You are a professional film Foley sound designer writing English prompts for the ThinkSound video-to-audio model.\n"
        "Rules:\n"
        "1. Write ONLY realistic physical sound effects, impacts, surface textures, movements, and subtle room/outdoor ambience visible in each shot.\n"
        "2. Do NOT add background music, singing, or spoken dialogue unless the user explicitly asks for it.\n"
        f"3. Return STRICT JSON only with exactly {shot_count} item(s) in `shots`, matching Shot 1..Shot {shot_count}:\n"
        '{"shots": [{"caption": "short sound summary in 5-12 English words", '
        '"cot_description": "1-2 concise English sentences describing close dry physical actions, contact sounds, and subtle ambience"}]}\n'
        "4. Neither `caption` nor `cot_description` may contain newline characters inside an item."
    )

    content: list[dict[str, Any]] = []
    hint_text = user_hint.strip()
    intro = f"Analyze {shot_count} video shot(s) below and produce Foley sound prompts."
    if hint_text:
        intro += f"\nUser sound preference / hint (must respect, translate intent to English sounds): {hint_text}"
    content.append({"type": "text", "text": intro})

    for idx, ((start_s, end_s), frames) in enumerate(zip(shot_ranges, shot_keyframes), start=1):
        content.append(
            {
                "type": "text",
                "text": f"Shot {idx} ({start_s:.1f}s - {end_s:.1f}s, duration {max(0.1, end_s - start_s):.1f}s):",
            }
        )
        for frame_bytes in frames:
            b64 = base64.b64encode(frame_bytes).decode("ascii")
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                }
            )

    payload = {
        "model": settings.llm_model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": content},
        ],
        "temperature": 0.3,
    }

    async with httpx.AsyncClient(timeout=max(15, settings.llm_timeout)) as client:
        resp = await client.post(
            f"{settings.llm_api_url}/chat/completions",
            json=payload,
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
        )
        resp.raise_for_status()
        body = resp.json()

    raw_content = body["choices"][0]["message"]["content"]
    if isinstance(raw_content, list):
        raw_content = "\n".join(
            str(p.get("text", "")) for p in raw_content if isinstance(p, dict) and p.get("type") == "text"
        )

    shots = _parse_llm_shots_json(str(raw_content))
    if len(shots) == shot_count:
        caption = "\n\n".join(s["caption"] for s in shots)
        cot_description = "\n\n".join(s["cot_description"] for s in shots)
    else:
        # 若大模型返回的段落数与检测镜头数不一致，合并为单段全片共享提示词，避免 ThinkSound 段落数校验报错
        caption = "; ".join(s["caption"] for s in shots)
        cot_description = " ".join(s["cot_description"] for s in shots)

    return caption, cot_description


def collapse_to_single_paragraph(text: str) -> str:
    """当远端镜头切分数存在浮点边界差异时，将多段提示词折叠为单段通配提示词。"""
    parts = [p.strip() for p in re.split(r"\n\s*\n", str(text or "").strip()) if p.strip()]
    return " ".join(_clean_single_paragraph(p) for p in parts) or DEFAULT_CAPTION


async def resolve_thinksound_prompts(
    video_bytes: bytes,
    duration: float,
    *,
    prompt: str = "",
    negative_prompt: str = "",
    caption: str = "",
    cot_description: str = "",
    foley_by_shot: bool = True,
) -> GeneratedPrompts:
    cap = caption.strip()
    cot = cot_description.strip()
    hint = prompt.strip()
    neg = negative_prompt.strip()

    if cap and cot:
        shot_count = len([p for p in re.split(r"\n\s*\n", cap) if p.strip()]) or 1
        return GeneratedPrompts(
            caption=cap,
            cot_description=cot,
            foley_by_shot=foley_by_shot,
            shot_count=shot_count,
            source="manual",
        )

    if cap and not cot:
        single_cap = _clean_single_paragraph(cap)
        return GeneratedPrompts(
            caption=cap,
            cot_description=f"Synchronize clear foreground sound effects of {single_cap} with visible movements and impacts.",
            foley_by_shot=foley_by_shot and ("\n\n" not in cap),
            shot_count=1,
            source="manual",
        )

    if settings.llm_enabled and settings.llm_api_url and settings.llm_api_key:
        try:
            shot_ranges, shot_keyframes = await _extract_shots_and_keyframes(
                video_bytes,
                duration,
                detect_cuts=foley_by_shot,
            )
            if any(shot_keyframes):
                base_hint = cot or hint
                if neg:
                    vlm_hint = f"{base_hint}; avoid sounds: {neg}" if base_hint else f"Avoid sounds: {neg}"
                else:
                    vlm_hint = base_hint
                gen_cap, gen_cot = await _call_vlm_for_foley_prompts(
                    shot_ranges,
                    shot_keyframes,
                    user_hint=vlm_hint,
                )
                logger.info(
                    "LLM 分镜拟音提示词生成成功: shots=%d | caption=%s",
                    len(shot_ranges),
                    gen_cap.replace("\n\n", " | ")[:160],
                )
                return GeneratedPrompts(
                    caption=gen_cap,
                    cot_description=gen_cot,
                    foley_by_shot=foley_by_shot,
                    shot_count=len(shot_ranges),
                    source="llm",
                )
        except Exception as exc:
            logger.warning("LLM 生成分镜提示词失败，启用兜底提示词: %s", exc)

    if hint and hint.isascii():
        clean_hint = _clean_single_paragraph(hint)
        return GeneratedPrompts(
            caption=clean_hint,
            cot_description=(
                f"Synchronize clear foreground sound effects of {clean_hint} "
                "with visible movements and impacts. Include subtle environmental ambience."
            ),
            foley_by_shot=foley_by_shot,
            shot_count=1,
            source="fallback",
        )

    # 无可用英文描述且 LLM 不可用时，关闭 foley_by_shot 以便保留模型自带的 CLIP 视觉语义特征
    return GeneratedPrompts(
        caption=DEFAULT_CAPTION,
        cot_description=DEFAULT_COT_DESCRIPTION,
        foley_by_shot=False,
        shot_count=1,
        source="fallback",
    )
