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
    convert_image_to_psd,
    extract_image_dimensions,
    extract_psd_layers,
)
from app.services.result_store import cleanup_by_token
from app.utils.logger import log_request

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/see-through", tags=["See Through"])

MAX_IMAGE_SIZE = 30 * 1024 * 1024
ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
ALLOWED_OUTPUT_FORMATS = {"psd", "json"}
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


@router.post("/convert")
async def convert_to_psd(
    request: Request,
    background_tasks: BackgroundTasks,
    image: UploadFile = File(..., description="输入图片（png/jpg/webp/bmp）"),
    output_format: str = Form("psd", description="返回格式：psd（默认，返回多图层 PSD）或 json（返回带原图坐标的 PNG 图层数组）"),
    restore_original_size: bool = Form(True, description="json 模式下是否还原为原图尺寸（默认开启）"),
    trim: bool = Form(True, description="json 模式下是否按透明通道裁切并返回精确 x/y 坐标（默认开启）"),
):
    request_id = getattr(request.state, "request_id", uuid.uuid4().hex[:12])
    normalized_format = (output_format or "psd").strip().lower()
    filename = image.filename or "input.png"

    if not _is_valid_image(image):
        err = f"仅支持图片文件，当前类型: {image.content_type}"
        log_request(request_id, {
            "mode": "convert",
            "status": "failed",
            "filename": filename,
            "content_type": image.content_type,
            "error": err,
        })
        return _api_error(400, err)

    if normalized_format not in ALLOWED_OUTPUT_FORMATS:
        err = "output_format 仅支持 psd 或 json"
        log_request(request_id, {
            "mode": "convert",
            "status": "failed",
            "filename": filename,
            "content_type": image.content_type,
            "error": err,
        })
        return _api_error(400, err)

    try:
        async with _request_admission(request_id, filename):
            await check_comfy_queue_available()
            image_bytes = await image.read()
            if not image_bytes:
                log_request(request_id, {
                    "mode": "convert",
                    "status": "failed",
                    "filename": filename,
                    "content_type": image.content_type,
                    "error": "图片内容为空",
                })
                return _api_error(400, "图片内容为空")

            if len(image_bytes) > MAX_IMAGE_SIZE:
                err = f"图片过大，最大 {MAX_IMAGE_SIZE // (1024 * 1024)} MB"
                log_request(request_id, {
                    "mode": "convert",
                    "status": "failed",
                    "filename": filename,
                    "content_type": image.content_type,
                    "size_bytes": len(image_bytes),
                    "error": err,
                })
                return _api_error(400, err)

            original_size = len(image_bytes)
            try:
                original_width, original_height = extract_image_dimensions(image_bytes)
            except ValueError as exc:
                log_request(request_id, {
                    "mode": "convert",
                    "status": "failed",
                    "filename": filename,
                    "content_type": image.content_type,
                    "size_bytes": original_size,
                    "error": str(exc),
                })
                return _api_error(400, str(exc))

            queue_wait_ms = 0.0

            try:
                async with _comfy_slot(request_id, filename) as queue_wait_ms:
                    psd_bytes, psd_name, cleanup_token = await convert_image_to_psd(
                        image_bytes,
                        filename,
                        image.content_type,
                        request_id=request_id,
                    )
            except ComfyQueueFullError as exc:
                logger.warning("See Through 队列已满: %s", exc)
                log_request(request_id, {
                    "mode": "convert",
                    "status": "failed",
                    "filename": filename,
                    "content_type": image.content_type,
                    "size_bytes": original_size,
                    "queue_wait_ms": round(queue_wait_ms, 1),
                    "error": str(exc),
                })
                return _api_error(429, str(exc))
            except ComfyQueueTimeoutError as exc:
                logger.warning("See Through 排队超时: %s", exc)
                log_request(request_id, {
                    "mode": "convert",
                    "status": "failed",
                    "filename": filename,
                    "content_type": image.content_type,
                    "size_bytes": original_size,
                    "queue_wait_ms": round(queue_wait_ms, 1),
                    "error": str(exc),
                })
                return _api_error(504, str(exc))
            except ComfyError as exc:
                logger.warning("转换失败: %s", exc)
                log_request(request_id, {
                    "mode": "convert",
                    "status": "failed",
                    "filename": filename,
                    "content_type": image.content_type,
                    "size_bytes": original_size,
                    "queue_wait_ms": round(queue_wait_ms, 1),
                    "error": str(exc),
                })
                return _api_error(502, str(exc))
            except httpx.HTTPError as exc:
                request_url = getattr(getattr(exc, "request", None), "url", "")
                logger.warning(
                    "[%s] ComfyUI HTTP 错误: exc_type=%s url=%s exc=%r",
                    request_id,
                    type(exc).__name__,
                    request_url,
                    exc,
                )
                log_request(request_id, {
                    "mode": "convert",
                    "status": "failed",
                    "filename": filename,
                    "content_type": image.content_type,
                    "size_bytes": original_size,
                    "queue_wait_ms": round(queue_wait_ms, 1),
                    "error": "network error",
                    "error_type": type(exc).__name__,
                    "error_url": str(request_url),
                })
                return _api_error(502, "network error")
            except Exception:
                logger.exception("转换异常")
                log_request(request_id, {
                    "mode": "convert",
                    "status": "failed",
                    "filename": filename,
                    "content_type": image.content_type,
                    "size_bytes": original_size,
                    "queue_wait_ms": round(queue_wait_ms, 1),
                    "error": "转换失败，请稍后重试",
                })
                return _api_error(500, "转换失败，请稍后重试")
    except ComfyQueueFullError as exc:
        log_request(request_id, {
            "mode": "convert",
            "status": "failed",
            "filename": filename,
            "content_type": image.content_type,
            "error": str(exc),
        })
        return _api_error(429, str(exc))

    background_tasks.add_task(cleanup_by_token, cleanup_token)

    if normalized_format == "json":
        try:
            extracted_layers, canvas_width, canvas_height = extract_psd_layers(
                psd_bytes,
                original_width,
                original_height,
                restore_original_size=restore_original_size,
                trim=trim,
            )
        except Exception as exc:
            logger.exception("PSD 图层解析失败: %s", exc)
            return _api_error(500, "PSD 图层解析失败，请稍后重试")

        encoded_layers = [
            {
                "index": layer.index,
                "z_index": layer.z_index,
                "name": layer.name,
                "filename": layer.filename,
                "x": layer.x,
                "y": layer.y,
                "width": layer.width,
                "height": layer.height,
                "bbox": layer.bbox,
                "empty": layer.empty,
                "visible": layer.visible,
                "opacity": layer.opacity,
                "size_bytes": len(layer.png_bytes),
                "content_type": "image/png",
                "base64": base64.b64encode(layer.png_bytes).decode("ascii"),
            }
            for layer in extracted_layers
        ]

        log_request(request_id, {
            "mode": "convert",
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
            "layer_count": len(extracted_layers),
            "size_bytes": original_size,
            "queue_wait_ms": round(queue_wait_ms, 1),
        })

        return ApiResult.ok(
            {
                "filename": filename,
                "original_width": original_width,
                "original_height": original_height,
                "canvas_width": canvas_width,
                "canvas_height": canvas_height,
                "restore_original_size": restore_original_size,
                "trimmed": trim,
                "layer_count": len(extracted_layers),
                "cleanup_token": cleanup_token,
                "layers": encoded_layers,
            }
        )

    safe_name = Path(psd_name).name
    if not safe_name.lower().endswith(".psd"):
        safe_name = f"{Path(filename).stem}.psd"
    encoded_name = quote(safe_name, safe="")
    fallback_name = safe_name if safe_name.isascii() else "seethrough.psd"
    content_disposition = (
        f'attachment; filename="{fallback_name}"; '
        f"filename*=UTF-8''{encoded_name}"
    )

    log_request(request_id, {
        "mode": "convert",
        "status": "completed",
        "output_format": "psd",
        "filename": filename,
        "content_type": image.content_type,
        "size_bytes": original_size,
        "queue_wait_ms": round(queue_wait_ms, 1),
        "output_name": safe_name,
        "output_size_bytes": len(psd_bytes),
    })

    return Response(
        content=psd_bytes,
        media_type="image/vnd.adobe.photoshop",
        headers={
            "Content-Disposition": content_disposition,
            "X-Cleanup-Token": cleanup_token,
            "X-Content-Type-Options": "nosniff",
        },
    )
