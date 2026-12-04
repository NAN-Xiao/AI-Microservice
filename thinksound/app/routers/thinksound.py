from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
import time
import uuid
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import APIRouter, BackgroundTasks, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse, Response

from app.config import settings
from app.models.response import ApiResult
from app.services.comfy_client import (
    ComfyError,
    ComfyQueueFullError,
    ComfyQueueTimeoutError,
    check_comfy_queue_available,
    generate_video_audio,
)
from app.services.prompt_generator import resolve_thinksound_prompts
from app.services.result_store import cleanup_by_token
from app.services.video_preprocess import VideoPreprocessError, preprocess_video
from app.utils.logger import log_request

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/thinksound", tags=["ThinkSound"])

MAX_VIDEO_SIZE = 200 * 1024 * 1024
ALLOWED_VIDEO_EXTENSIONS = {".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v"}
_comfy_semaphore: asyncio.Semaphore | None = None
_preprocess_semaphore: asyncio.Semaphore | None = None
_in_flight_requests = 0


def _api_error(status_code: int, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=ApiResult.error(status_code, message).model_dump(),
    )


def _get_comfy_semaphore() -> asyncio.Semaphore | None:
    global _comfy_semaphore
    if settings.comfyui_concurrency <= 0:
        return None
    if _comfy_semaphore is None:
        _comfy_semaphore = asyncio.Semaphore(settings.comfyui_concurrency)
    return _comfy_semaphore


def _get_preprocess_semaphore() -> asyncio.Semaphore | None:
    global _preprocess_semaphore
    if settings.video_preprocess_concurrency <= 0:
        return None
    if _preprocess_semaphore is None:
        _preprocess_semaphore = asyncio.Semaphore(settings.video_preprocess_concurrency)
    return _preprocess_semaphore


def _max_in_flight() -> int:
    if settings.comfyui_max_queue_size <= 0:
        return 0
    return max(0, settings.comfyui_concurrency) + settings.comfyui_max_queue_size


@asynccontextmanager
async def _request_admission(request_id: str, filename: str):
    global _in_flight_requests
    limit = _max_in_flight()
    if limit > 0 and _in_flight_requests >= limit:
        logger.warning(
            "[%s] 排队已满，拒绝新请求: in_flight=%d limit=%d file=%s",
            request_id,
            _in_flight_requests,
            limit,
            filename,
        )
        raise ComfyQueueFullError(f"排队已满（最多允许 {limit} 个在途任务），请稍后重试")

    _in_flight_requests += 1
    try:
        yield
    finally:
        _in_flight_requests = max(0, _in_flight_requests - 1)


@asynccontextmanager
async def _preprocess_slot(request_id: str, filename: str):
    semaphore = _get_preprocess_semaphore()
    if semaphore is None:
        yield
        return

    if semaphore.locked():
        logger.info("[%s] 视频预处理繁忙，等待空闲槽位: %s", request_id, filename)
    async with semaphore:
        yield


@asynccontextmanager
async def _comfy_slot(request_id: str, filename: str):
    semaphore = _get_comfy_semaphore()
    if semaphore is None:
        yield 0.0
        return

    wait_started = time.monotonic()
    if semaphore.locked():
        logger.info("[%s] ComfyUI 忙碌，当前请求进入排队: %s", request_id, filename)

    async with semaphore:
        queue_wait_ms = (time.monotonic() - wait_started) * 1000
        logger.info("[%s] 获得 ComfyUI 执行槽位，排队耗时 %.1fms: %s", request_id, queue_wait_ms, filename)
        yield queue_wait_ms


def _is_valid_video(video: UploadFile) -> bool:
    if video.content_type and video.content_type.startswith("video/"):
        return True
    suffix = Path(video.filename or "").suffix.lower()
    return suffix in ALLOWED_VIDEO_EXTENSIONS


@router.post("/video-audio")
async def video_audio_api(
    request: Request,
    background_tasks: BackgroundTasks,
    video: UploadFile = File(..., description="输入视频（mp4/mov/webm/mkv/avi，最长30秒）"),
    prompt: str = Form("", description="可选，音效描述提示词"),
    negative_prompt: str = Form("", description="可选，反向提示词（MMAudio 直接生效；ThinkSound 传给大模型作为避免生成的约束）"),
    caption: str = Form("", description="可选，高级模式：英文音效概述（ThinkSound 生效；MMAudio 在 prompt 为空时回退使用）"),
    cot_description: str = Form("", description="可选，高级模式：英文动作与声音细节（ThinkSound 生效；MMAudio 兼容接收）"),
    foley_by_shot: bool = Form(True, description="可选，是否开启自动分镜拟音（ThinkSound 生效；MMAudio 兼容接收）"),
    seed: int | None = Form(None, description="可选，随机种子（不传则使用工作流默认值）"),
):
    request_id = getattr(request.state, "request_id", uuid.uuid4().hex[:12])
    filename = video.filename or "input.mp4"

    if not _is_valid_video(video):
        log_request(
            request_id,
            {
                "mode": "thinksound_video_audio",
                "status": "failed",
                "filename": filename,
                "content_type": video.content_type,
                "error": f"仅支持视频文件，当前类型: {video.content_type}",
            },
        )
        return _api_error(400, f"仅支持视频文件，当前类型: {video.content_type}")

    if seed is not None and seed < 0:
        log_request(
            request_id,
            {
                "mode": "thinksound_video_audio",
                "status": "failed",
                "filename": filename,
                "content_type": video.content_type,
                "seed": seed,
                "error": "seed 不能为负数",
            },
        )
        return _api_error(400, "seed 不能为负数")

    try:
        async with _request_admission(request_id, filename):
            await check_comfy_queue_available()
            video_bytes = await video.read()
            if not video_bytes:
                log_request(
                    request_id,
                    {
                        "mode": "thinksound_video_audio",
                        "status": "failed",
                        "filename": filename,
                        "content_type": video.content_type,
                        "error": "视频内容为空",
                    },
                )
                return _api_error(400, "视频内容为空")

            if len(video_bytes) > MAX_VIDEO_SIZE:
                log_request(
                    request_id,
                    {
                        "mode": "thinksound_video_audio",
                        "status": "failed",
                        "filename": filename,
                        "content_type": video.content_type,
                        "size_bytes": len(video_bytes),
                        "error": f"视频过大，最大 {MAX_VIDEO_SIZE // (1024 * 1024)} MB",
                    },
                )
                return _api_error(400, f"视频过大，最大 {MAX_VIDEO_SIZE // (1024 * 1024)} MB")

            original_size = len(video_bytes)

            try:
                async with _preprocess_slot(request_id, filename):
                    prepared = await preprocess_video(video_bytes, filename)
            except VideoPreprocessError as exc:
                logger.warning("[%s] 视频预处理失败: %s", request_id, exc)
                log_request(
                    request_id,
                    {
                        "mode": "thinksound_video_audio",
                        "status": "failed",
                        "filename": filename,
                        "content_type": video.content_type,
                        "size_bytes": original_size,
                        "error": str(exc),
                    },
                )
                return _api_error(400, str(exc))
            finally:
                video_bytes = b""

            prompts = await resolve_thinksound_prompts(
                prepared.video_bytes,
                prepared.target_duration,
                prompt=prompt,
                negative_prompt=negative_prompt,
                caption=caption,
                cot_description=cot_description,
                foley_by_shot=foley_by_shot,
            )

            queue_wait_ms = 0.0

            try:
                async with _comfy_slot(request_id, filename) as queue_wait_ms:
                    output_bytes, output_name, cleanup_token = await generate_video_audio(
                        prepared.video_bytes,
                        prepared.filename,
                        "video/mp4",
                        caption=prompts.caption,
                        cot_description=prompts.cot_description,
                        foley_by_shot=prompts.foley_by_shot,
                        seed=seed,
                        target_duration=prepared.target_duration,
                    )
            except ComfyQueueFullError as exc:
                logger.warning("ThinkSound 队列已满: %s", exc)
                log_request(
                    request_id,
                    {
                        "mode": "thinksound_video_audio",
                        "status": "failed",
                        "filename": filename,
                        "content_type": video.content_type,
                        "size_bytes": original_size,
                        "processed_size_bytes": prepared.processed_size_bytes,
                        "original_duration": prepared.original_duration,
                        "target_duration": prepared.target_duration,
                        "queue_wait_ms": round(queue_wait_ms, 1),
                        "error": str(exc),
                    },
                )
                return _api_error(429, str(exc))
            except ComfyQueueTimeoutError as exc:
                logger.warning("ThinkSound 排队超时: %s", exc)
                log_request(
                    request_id,
                    {
                        "mode": "thinksound_video_audio",
                        "status": "failed",
                        "filename": filename,
                        "content_type": video.content_type,
                        "size_bytes": original_size,
                        "processed_size_bytes": prepared.processed_size_bytes,
                        "original_duration": prepared.original_duration,
                        "target_duration": prepared.target_duration,
                        "queue_wait_ms": round(queue_wait_ms, 1),
                        "error": str(exc),
                    },
                )
                return _api_error(504, str(exc))
            except ComfyError as exc:
                logger.warning("生成 ThinkSound 配音视频失败: %s", exc)
                log_request(
                    request_id,
                    {
                        "mode": "thinksound_video_audio",
                        "status": "failed",
                        "filename": filename,
                        "content_type": video.content_type,
                        "size_bytes": original_size,
                        "processed_size_bytes": prepared.processed_size_bytes,
                        "original_duration": prepared.original_duration,
                        "target_duration": prepared.target_duration,
                        "prompt_source": prompts.source,
                        "caption": prompts.caption,
                        "cot_description": prompts.cot_description,
                        "queue_wait_ms": round(queue_wait_ms, 1),
                        "error": str(exc),
                    },
                )
                return _api_error(502, str(exc))
            except httpx.HTTPError as exc:
                logger.warning("ComfyUI HTTP 错误: %s", exc)
                log_request(
                    request_id,
                    {
                        "mode": "thinksound_video_audio",
                        "status": "failed",
                        "filename": filename,
                        "content_type": video.content_type,
                        "size_bytes": original_size,
                        "processed_size_bytes": prepared.processed_size_bytes,
                        "original_duration": prepared.original_duration,
                        "target_duration": prepared.target_duration,
                        "queue_wait_ms": round(queue_wait_ms, 1),
                        "error": "network error",
                    },
                )
                return _api_error(502, "network error")
            except Exception:
                logger.exception("生成 ThinkSound 配音视频异常")
                log_request(
                    request_id,
                    {
                        "mode": "thinksound_video_audio",
                        "status": "failed",
                        "filename": filename,
                        "content_type": video.content_type,
                        "size_bytes": original_size,
                        "processed_size_bytes": prepared.processed_size_bytes,
                        "original_duration": prepared.original_duration,
                        "target_duration": prepared.target_duration,
                        "queue_wait_ms": round(queue_wait_ms, 1),
                        "error": "生成配音视频失败，请稍后重试",
                    },
                )
                return _api_error(500, "生成配音视频失败，请稍后重试")
    except ComfyQueueFullError as exc:
        log_request(
            request_id,
            {
                "mode": "thinksound_video_audio",
                "status": "failed",
                "filename": filename,
                "content_type": video.content_type,
                "error": str(exc),
            },
        )
        return _api_error(429, str(exc))

    safe_name = Path(output_name).name
    if not safe_name.lower().endswith(".mp4"):
        safe_name = f"{Path(filename).stem}_thinksound.mp4"
    encoded_name = quote(safe_name, safe="")
    fallback_name = safe_name if safe_name.isascii() else "thinksound.mp4"
    content_disposition = (
        f'attachment; filename="{fallback_name}"; '
        f"filename*=UTF-8''{encoded_name}"
    )

    log_request(
        request_id,
        {
            "mode": "thinksound_video_audio",
            "status": "completed",
            "filename": filename,
            "content_type": video.content_type,
            "user_prompt": prompt,
            "negative_prompt": negative_prompt,
            "prompt_source": prompts.source,
            "shot_count": prompts.shot_count,
            "foley_by_shot": prompts.foley_by_shot,
            "caption": prompts.caption,
            "cot_description": prompts.cot_description,
            "seed": seed,
            "size_bytes": original_size,
            "processed_size_bytes": prepared.processed_size_bytes,
            "original_duration": prepared.original_duration,
            "target_duration": prepared.target_duration,
            "processed_fps": prepared.fps,
            "queue_wait_ms": round(queue_wait_ms, 1),
            "output_name": safe_name,
            "output_size_bytes": len(output_bytes),
        },
    )

    background_tasks.add_task(cleanup_by_token, cleanup_token)

    encoded_caption = quote(prompts.caption[:1500], safe="")
    encoded_detail = quote(prompts.cot_description[:2500], safe="")
    return Response(
        content=output_bytes,
        media_type="video/mp4",
        headers={
            "Content-Disposition": content_disposition,
            "X-Audio-Engine": "thinksound",
            "X-Cleanup-Token": cleanup_token,
            "X-Original-Duration": str(prepared.original_duration or ""),
            "X-Processed-Duration": str(prepared.target_duration),
            "X-Processed-Size": str(prepared.processed_size_bytes),
            "X-Prompt-Source": prompts.source,
            "X-Shot-Count": str(prompts.shot_count),
            "X-Audio-Prompt": encoded_caption,
            "X-Audio-Detail": encoded_detail,
            "X-ThinkSound-Caption": encoded_caption,
            "X-ThinkSound-Detail": encoded_detail,
            "X-Content-Type-Options": "nosniff",
        },
    )
