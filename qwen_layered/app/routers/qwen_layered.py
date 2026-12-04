from __future__ import annotations

import asyncio
import base64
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
    extract_image_dimensions,
    generate_image_layers,
    pack_layers_zip,
    process_layer_images,
)
from app.services.result_store import cleanup_by_token
from app.utils.logger import log_request

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/qwen-layered", tags=["Qwen Layered"])

MAX_IMAGE_SIZE = 30 * 1024 * 1024
ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
ALLOWED_OUTPUT_FORMATS = {"zip", "json"}
_comfy_semaphore: asyncio.Semaphore | None = None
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


def _is_valid_image(image: UploadFile) -> bool:
    if image.content_type and image.content_type.startswith("image/"):
        return True
    suffix = Path(image.filename or "").suffix.lower()
    return suffix in ALLOWED_IMAGE_EXTENSIONS


def _validate_params(
    *,
    layers: int,
    largest_size: int,
    steps: int,
    cfg: float,
    seed: int | None,
    output_format: str,
) -> str | None:
    if not (1 <= layers <= 16):
        return "layers 必须在 1 到 16 之间"
    if not (256 <= largest_size <= 2048):
        return "largest_size 必须在 256 到 2048 之间"
    if not (1 <= steps <= 100):
        return "steps 必须在 1 到 100 之间"
    if not (0.0 <= cfg <= 20.0):
        return "cfg 必须在 0.0 到 20.0 之间"
    if seed is not None and seed < 0:
        return "seed 不能为负数"
    if output_format not in ALLOWED_OUTPUT_FORMATS:
        return "output_format 仅支持 zip 或 json"
    return None


@router.post("/image-layers")
async def image_layers_api(
    request: Request,
    background_tasks: BackgroundTasks,
    image: UploadFile = File(..., description="输入图片（png/jpg/webp/bmp）"),
    prompt: str = Form("", description="可选，整体画面描述提示词（包括被遮挡元素）"),
    negative_prompt: str = Form("", description="可选，反向提示词"),
    layers: int = Form(2, description="拆分层数（1-16，默认 2）"),
    largest_size: int = Form(640, description="输入图最大边缩放尺寸（256-2048，默认 640，高清可选 1024）"),
    steps: int = Form(20, description="采样步数（1-100，默认 20）"),
    cfg: float = Form(2.5, description="CFG 引导系数（0.0-20.0，默认 2.5）"),
    seed: int | None = Form(None, description="可选，随机种子（不传则随机生成）"),
    restore_original_size: bool = Form(True, description="是否将输出图层还原到原图尺寸（默认开启，直接按原图坐标拼回）"),
    trim: bool = Form(False, description="是否按透明通道裁切紧凑包围盒（默认关闭返回全画布对齐图层；开启后返回裁切图及精确 x/y/width/height）"),
    output_format: str = Form("json", description="返回格式：json（默认，返回带坐标的图片数组）或 zip（多层 PNG 压缩包）"),
):
    request_id = getattr(request.state, "request_id", uuid.uuid4().hex[:12])
    normalized_format = (output_format or "json").strip().lower()
    filename = image.filename or "input.png"

    if not _is_valid_image(image):
        err = f"仅支持图片文件，当前类型: {image.content_type}"
        log_request(
            request_id,
            {
                "mode": "image_layers",
                "status": "failed",
                "filename": filename,
                "content_type": image.content_type,
                "error": err,
            },
        )
        return _api_error(400, err)

    param_error = _validate_params(
        layers=layers,
        largest_size=largest_size,
        steps=steps,
        cfg=cfg,
        seed=seed,
        output_format=normalized_format,
    )
    if param_error:
        log_request(
            request_id,
            {
                "mode": "image_layers",
                "status": "failed",
                "filename": filename,
                "content_type": image.content_type,
                "error": param_error,
            },
        )
        return _api_error(400, param_error)

    try:
        async with _request_admission(request_id, filename):
            await check_comfy_queue_available()
            image_bytes = await image.read()
            if not image_bytes:
                log_request(
                    request_id,
                    {
                        "mode": "image_layers",
                        "status": "failed",
                        "filename": filename,
                        "content_type": image.content_type,
                        "error": "图片内容为空",
                    },
                )
                return _api_error(400, "图片内容为空")

            if len(image_bytes) > MAX_IMAGE_SIZE:
                err = f"图片过大，最大 {MAX_IMAGE_SIZE // (1024 * 1024)} MB"
                log_request(
                    request_id,
                    {
                        "mode": "image_layers",
                        "status": "failed",
                        "filename": filename,
                        "content_type": image.content_type,
                        "size_bytes": len(image_bytes),
                        "error": err,
                    },
                )
                return _api_error(400, err)

            original_size = len(image_bytes)
            try:
                original_width, original_height = extract_image_dimensions(image_bytes)
            except ValueError as exc:
                log_request(
                    request_id,
                    {
                        "mode": "image_layers",
                        "status": "failed",
                        "filename": filename,
                        "content_type": image.content_type,
                        "size_bytes": original_size,
                        "error": str(exc),
                    },
                )
                return _api_error(400, str(exc))

            queue_wait_ms = 0.0

            try:
                async with _comfy_slot(request_id, filename) as queue_wait_ms:
                    result = await generate_image_layers(
                        image_bytes,
                        filename,
                        image.content_type,
                        prompt=prompt,
                        negative_prompt=negative_prompt,
                        layers=layers,
                        largest_size=largest_size,
                        steps=steps,
                        cfg=cfg,
                        seed=seed,
                    )
            except ComfyQueueFullError as exc:
                logger.warning("Qwen Layered 队列已满: %s", exc)
                log_request(
                    request_id,
                    {
                        "mode": "image_layers",
                        "status": "failed",
                        "filename": filename,
                        "content_type": image.content_type,
                        "size_bytes": original_size,
                        "queue_wait_ms": round(queue_wait_ms, 1),
                        "error": str(exc),
                    },
                )
                return _api_error(429, str(exc))
            except ComfyQueueTimeoutError as exc:
                logger.warning("Qwen Layered 排队超时: %s", exc)
                log_request(
                    request_id,
                    {
                        "mode": "image_layers",
                        "status": "failed",
                        "filename": filename,
                        "content_type": image.content_type,
                        "size_bytes": original_size,
                        "queue_wait_ms": round(queue_wait_ms, 1),
                        "error": str(exc),
                    },
                )
                return _api_error(504, str(exc))
            except ComfyError as exc:
                logger.warning("图像分层失败: %s", exc)
                log_request(
                    request_id,
                    {
                        "mode": "image_layers",
                        "status": "failed",
                        "filename": filename,
                        "content_type": image.content_type,
                        "size_bytes": original_size,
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
                        "mode": "image_layers",
                        "status": "failed",
                        "filename": filename,
                        "content_type": image.content_type,
                        "size_bytes": original_size,
                        "queue_wait_ms": round(queue_wait_ms, 1),
                        "error": "network error",
                    },
                )
                return _api_error(502, "network error")
            except Exception:
                logger.exception("图像分层异常")
                log_request(
                    request_id,
                    {
                        "mode": "image_layers",
                        "status": "failed",
                        "filename": filename,
                        "content_type": image.content_type,
                        "size_bytes": original_size,
                        "queue_wait_ms": round(queue_wait_ms, 1),
                        "error": "图像分层失败，请稍后重试",
                    },
                )
                return _api_error(500, "图像分层失败，请稍后重试")
    except ComfyQueueFullError as exc:
        log_request(
            request_id,
            {
                "mode": "image_layers",
                "status": "failed",
                "filename": filename,
                "content_type": image.content_type,
                "error": str(exc),
            },
        )
        return _api_error(429, str(exc))

    processed_layers, canvas_width, canvas_height = process_layer_images(
        result.layers,
        original_width,
        original_height,
        restore_original_size=restore_original_size,
        trim=trim,
    )

    background_tasks.add_task(cleanup_by_token, result.cleanup_token)

    if normalized_format == "json":
        encoded_layers = [
            {
                "index": layer.index,
                "z_index": layer.z_index,
                "filename": layer.filename,
                "x": layer.x,
                "y": layer.y,
                "width": layer.width,
                "height": layer.height,
                "bbox": layer.bbox,
                "empty": layer.empty,
                "size_bytes": len(layer.png_bytes),
                "content_type": "image/png",
                "base64": base64.b64encode(layer.png_bytes).decode("ascii"),
            }
            for layer in processed_layers
        ]

        log_request(
            request_id,
            {
                "mode": "image_layers",
                "status": "completed",
                "output_format": "json",
                "filename": filename,
                "content_type": image.content_type,
                "original_width": original_width,
                "original_height": original_height,
                "canvas_width": canvas_width,
                "canvas_height": canvas_height,
                "restore_original_size": restore_original_size,
                "trimmed": trim,
                "prompt": prompt,
                "negative_prompt": negative_prompt,
                "layers_requested": layers,
                "layer_count": len(processed_layers),
                "largest_size": largest_size,
                "steps": steps,
                "cfg": cfg,
                "seed": result.seed,
                "size_bytes": original_size,
                "queue_wait_ms": round(queue_wait_ms, 1),
            },
        )

        return ApiResult.ok(
            {
                "filename": filename,
                "original_width": original_width,
                "original_height": original_height,
                "canvas_width": canvas_width,
                "canvas_height": canvas_height,
                "restore_original_size": restore_original_size,
                "trimmed": trim,
                "layer_count": len(processed_layers),
                "seed": result.seed,
                "steps": steps,
                "cfg": cfg,
                "largest_size": largest_size,
                "cleanup_token": result.cleanup_token,
                "layers": encoded_layers,
            }
        )

    zip_bytes = pack_layers_zip([layer.png_bytes for layer in processed_layers])
    safe_name = Path(result.output_name).name
    if not safe_name.lower().endswith(".zip"):
        safe_name = f"{Path(filename).stem}_layers.zip"
    encoded_name = quote(safe_name, safe="")
    fallback_name = safe_name if safe_name.isascii() else "qwen_layered.zip"
    content_disposition = (
        f'attachment; filename="{fallback_name}"; '
        f"filename*=UTF-8''{encoded_name}"
    )

    log_request(
        request_id,
        {
            "mode": "image_layers",
            "status": "completed",
            "output_format": "zip",
            "filename": filename,
            "content_type": image.content_type,
            "original_width": original_width,
            "original_height": original_height,
            "canvas_width": canvas_width,
            "canvas_height": canvas_height,
            "restore_original_size": restore_original_size,
            "trimmed": trim,
            "prompt": prompt,
            "negative_prompt": negative_prompt,
            "layers_requested": layers,
            "layer_count": len(processed_layers),
            "largest_size": largest_size,
            "steps": steps,
            "cfg": cfg,
            "seed": result.seed,
            "size_bytes": original_size,
            "queue_wait_ms": round(queue_wait_ms, 1),
            "output_name": safe_name,
            "output_size_bytes": len(zip_bytes),
        },
    )

    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": content_disposition,
            "X-Cleanup-Token": result.cleanup_token,
            "X-Canvas-Width": str(canvas_width),
            "X-Canvas-Height": str(canvas_height),
            "X-Layer-Count": str(len(processed_layers)),
            "X-Seed": str(result.seed),
            "X-Content-Type-Options": "nosniff",
        },
    )
