from __future__ import annotations

import copy
import io
import json
import logging
import time
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import httpx
from PIL import Image, ImageOps
from psd_tools import PSDImage

from app.config import PROJECT_ROOT, settings
from app.services.result_store import cleanup_remote_resources, put_cleanup_data

logger = logging.getLogger(__name__)


class ComfyError(Exception):
    pass


class ComfyQueueFullError(ComfyError):
    pass


class ComfyQueueTimeoutError(ComfyError):
    pass


@dataclass
class ExtractedPsdLayer:
    index: int
    z_index: int
    name: str
    filename: str
    png_bytes: bytes
    x: int
    y: int
    width: int
    height: int
    bbox: dict[str, int]
    empty: bool
    visible: bool
    opacity: int


async def check_comfy_queue_available() -> None:
    """在执行图片读取和上传前，快速探测底层 llm_queue 是否已满。"""
    base_url = (settings.comfyui_base_url or "").rstrip("/")
    if not base_url:
        return
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            resp = await client.get(f"{base_url}/queue/status")
    except httpx.HTTPError:
        return

    _raise_for_queue_full(resp)
    if resp.status_code == 200:
        try:
            payload = resp.json()
        except Exception:
            return
        if isinstance(payload, dict) and payload.get("queueFull") is True:
            raise ComfyQueueFullError("队列已满，请等待")


SAVE_PSD_NODE_ID = "21"
SOURCE_PATH = "/api/see-through/convert"
_HISTORY_PROGRESS_LOG_INTERVAL = 30.0


def _elapsed_ms(started_at: float) -> float:
    return (time.monotonic() - started_at) * 1000


def _log_http_error(stage: str, url: str, exc: httpx.HTTPError, started_at: float, request_key: str) -> None:
    logger.warning(
        "[%s] ComfyUI HTTP 调用失败: stage=%s url=%s elapsed=%.1fms exc_type=%s exc=%r",
        request_key,
        stage,
        url,
        _elapsed_ms(started_at),
        type(exc).__name__,
        exc,
    )


def _load_workflow_template() -> dict[str, Any]:
    workflow_file = PROJECT_ROOT / settings.workflow_path
    if not workflow_file.is_file():
        raise ComfyError(f"工作流文件不存在: {workflow_file}")

    try:
        return json.loads(workflow_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ComfyError(f"工作流 JSON 格式错误: {exc}") from exc


def _inject_uploaded_image(workflow: dict[str, Any], uploaded_name: str) -> dict[str, Any]:
    node_id = settings.workflow_input_node_id
    field = settings.workflow_input_field

    nodes = workflow.get("nodes")
    if isinstance(nodes, list):
        for node in nodes:
            if str(node.get("id")) != node_id:
                continue
            widgets_values = node.get("widgets_values")
            if field == "image" and isinstance(widgets_values, list) and widgets_values:
                widgets_values[0] = uploaded_name
                return workflow
            inputs = node.get("inputs")
            if isinstance(inputs, dict):
                inputs[field] = uploaded_name
                return workflow
            raise ComfyError(f"节点 {node_id} 缺少可写入字段: {field}")
        raise ComfyError(f"工作流中未找到输入节点: {node_id}")

    node = workflow.get(node_id)
    if not isinstance(node, dict):
        raise ComfyError(f"工作流中未找到输入节点: {node_id}")

    inputs = node.get("inputs")
    if not isinstance(inputs, dict):
        raise ComfyError(f"节点 {node_id} 缺少 inputs 字段")

    inputs[field] = uploaded_name
    return workflow


def _inject_filename_prefix(
    workflow: dict[str, Any],
    filename_prefix: str,
    node_id: str = SAVE_PSD_NODE_ID,
) -> dict[str, Any]:
    node = workflow.get(node_id)
    if not isinstance(node, dict):
        return workflow

    inputs = node.get("inputs")
    if isinstance(inputs, dict):
        inputs["filename_prefix"] = filename_prefix
    return workflow


def _normalize_output_file(
    filename: str,
    subfolder: str = "",
    file_type: str = "output",
) -> dict[str, str]:
    raw_filename = str(filename or "").strip().replace("\\", "/")
    raw_subfolder = str(subfolder or "").strip().replace("\\", "/").strip("/")

    if raw_filename and not raw_subfolder and "/" in raw_filename:
        path = PurePosixPath(raw_filename)
        parent = str(path.parent)
        if parent and parent != ".":
            raw_filename = path.name
            raw_subfolder = parent

    return {
        "filename": raw_filename,
        "subfolder": raw_subfolder,
        "type": str(file_type or "output"),
    }


def _basename_matches_prefix(filename: str, filename_prefix: str) -> bool:
    basename = PurePosixPath(str(filename or "").replace("\\", "/")).name
    return basename.startswith(filename_prefix) and basename.endswith("_layers.json")


def _make_request_info_file(request_key: str) -> dict[str, str]:
    return _normalize_output_file(f"seethrough/requests/{request_key}/layers.json")


def _make_request_subfolder(request_key: str) -> str:
    return f"seethrough/requests/{request_key}"


def _extract_file_candidates(value: Any, out: list[dict[str, str]]) -> None:
    if isinstance(value, dict):
        if "filename" in value and isinstance(value["filename"], str):
            out.append(_normalize_output_file(
                value["filename"],
                str(value.get("subfolder", "")),
                str(value.get("type", "output")),
            ))
        for v in value.values():
            _extract_file_candidates(v, out)
    elif isinstance(value, str):
        lowered = value.lower()
        if lowered.endswith("_layers.json") or (lowered.endswith(".json") and "layer" in lowered):
            out.append(_normalize_output_file(value))
    elif isinstance(value, list):
        for item in value:
            _extract_file_candidates(item, out)


def _list_output_files(history_payload: dict[str, Any]) -> list[dict[str, str]]:
    candidates: list[dict[str, str]] = []
    _extract_file_candidates(history_payload, candidates)

    deduped = []
    seen = set()
    for item in candidates:
        key = (item["filename"], item["subfolder"], item["type"])
        if key not in seen:
            seen.add(key)
            deduped.append(item)

    return deduped


def _pick_layers_info_output(history_payload: dict[str, Any]) -> dict[str, str] | None:
    deduped = _list_output_files(history_payload)

    for item in deduped:
        filename = item["filename"].lower()
        if filename.endswith("_layers.json"):
            return item

    for item in deduped:
        if item["filename"].lower().endswith(".json") and "layer" in item["filename"].lower():
            return item

    return None


async def convert_image_to_psd(
    image_bytes: bytes,
    filename: str,
    content_type: str | None,
    request_id: str | None = None,
) -> tuple[bytes, str, str]:
    if not settings.comfyui_base_url:
        raise ComfyError("未配置 COMFYUI_BASE_URL")

    timeout = settings.comfyui_timeout
    base_url = settings.comfyui_base_url
    request_key = _make_request_prefix(filename)
    started_at = time.monotonic()
    logger.info(
        "[%s] 开始 SeeThrough 转换: filename=%s content_type=%s size=%s timeout=%ss comfyui=%s",
        request_key,
        filename,
        content_type,
        len(image_bytes),
        timeout,
        base_url,
    )

    upload_name = ""
    prompt_id = ""
    info_file: dict[str, str] = {}
    layer_info: dict[str, Any] = {}
    history_files: list[dict[str, str]] = []
    succeeded = False

    try:
        async with httpx.AsyncClient(timeout=timeout, headers=_llm_queue_headers(request_id)) as client:
            upload_name = await _upload_input_image(client, base_url, image_bytes, filename, content_type, request_key)
            logger.info("[%s] ComfyUI 上传完成: upload_name=%s", request_key, upload_name)
            prompt_id = await _enqueue_prompt(client, base_url, upload_name, request_key)
            logger.info("[%s] ComfyUI prompt 已提交: prompt_id=%s", request_key, prompt_id)
            history = await _wait_for_history(client, base_url, prompt_id, timeout)
            logger.info("[%s] ComfyUI history 已完成: prompt_id=%s", request_key, prompt_id)
            history_files = _list_output_files(history)
            try:
                info_file = await _wait_for_request_info_file(client, base_url, request_key, timeout=15)
            except ComfyError:
                logger.info("[%s] request layers.json 未直接可用，尝试从 history/legacy 输出定位", request_key)
                info_file = _pick_layers_info_output(history) or {}
                if not info_file:
                    info_file = await _wait_for_layers_info_file(client, base_url, request_key, timeout=15)
            logger.info("[%s] layers.json 已定位: %s", request_key, info_file)
            layer_info = await _download_json(client, base_url, info_file)
            _validate_layer_info_request(layer_info, request_key)
            psd_file = _get_psd_output_file(layer_info, info_file)
            logger.info("[%s] PSD 输出已定位: %s", request_key, psd_file)
            psd_bytes = await _download_file(client, base_url, psd_file)
            _validate_downloaded_psd(psd_bytes)
            output_name = _make_output_name(layer_info, filename)
            cleanup_targets = _collect_cleanup_targets(upload_name, info_file, layer_info, history_files)
            cleanup_token = put_cleanup_data(
                {
                    "prompt_id": prompt_id,
                    "uploaded_name": upload_name,
                    "info_filename": info_file.get("filename", ""),
                    "prefix": request_key,
                    "directories": _collect_cleanup_directories(request_key),
                    "files": cleanup_targets,
                }
            )
            logger.info(
                "[%s] SeeThrough 转换完成: output=%s output_size=%s elapsed=%.1fms",
                request_key,
                output_name,
                len(psd_bytes),
                _elapsed_ms(started_at),
            )
            succeeded = True
            return psd_bytes, output_name, cleanup_token
    finally:
        if not succeeded and (upload_name or prompt_id):
            logger.info("[%s] 任务未成功完成，触发 ComfyUI 远端资源兜底清理", request_key)
            try:
                await cleanup_remote_resources(
                    {
                        "prompt_id": prompt_id,
                        "uploaded_name": upload_name,
                        "info_filename": info_file.get("filename", ""),
                        "prefix": request_key,
                        "directories": _collect_cleanup_directories(request_key),
                        "files": _collect_cleanup_targets(upload_name, info_file, layer_info, history_files),
                    }
                )
            except Exception as exc:
                logger.warning("[%s] 失败任务兜底清理异常: error=%s", request_key, exc)


def _llm_queue_headers(request_id: str | None) -> dict[str, str]:
    headers = {
        "X-Llm-Queue-Source-Service": settings.service_name or "see_through",
        "X-Llm-Queue-Source-Path": SOURCE_PATH,
    }
    if request_id:
        headers["X-Request-ID"] = request_id
    return headers


async def _upload_input_image(
    client: httpx.AsyncClient,
    base_url: str,
    image_bytes: bytes,
    filename: str,
    content_type: str | None,
    request_key: str,
) -> str:
    upload_filename = _make_upload_filename(filename, request_key)
    upload_subfolder = _make_request_subfolder(request_key)
    files = {
        "image": (upload_filename, image_bytes, content_type or "application/octet-stream"),
    }
    data = {
        "type": "input",
        "subfolder": upload_subfolder,
        "overwrite": "false",
    }
    url = f"{base_url}/upload/image"
    started_at = time.monotonic()
    logger.info("[%s] 调用 ComfyUI: stage=upload_image url=%s filename=%s bytes=%s", request_key, url, upload_filename, len(image_bytes))
    try:
        resp = await client.post(url, files=files, data=data)
    except httpx.HTTPError as exc:
        _log_http_error("upload_image", url, exc, started_at, request_key)
        raise
    logger.info("[%s] ComfyUI 响应: stage=upload_image status=%s elapsed=%.1fms", request_key, resp.status_code, _elapsed_ms(started_at))
    _raise_for_queue_full(resp)
    resp.raise_for_status()

    payload = resp.json()
    if not isinstance(payload, dict) or not payload.get("name"):
        raise ComfyError(f"ComfyUI 上传返回异常: {payload}")

    returned_name = str(payload["name"])
    returned_subfolder = str(payload.get("subfolder") or upload_subfolder).strip().replace("\\", "/").strip("/")
    if returned_subfolder and "/" not in returned_name.replace("\\", "/"):
        return f"{returned_subfolder}/{returned_name}"
    return returned_name


async def _enqueue_prompt(
    client: httpx.AsyncClient,
    base_url: str,
    upload_name: str,
    filename_prefix: str,
) -> str:
    workflow = _load_workflow_template()
    workflow = _inject_uploaded_image(copy.deepcopy(workflow), upload_name)
    workflow = _inject_filename_prefix(workflow, filename_prefix)

    payload: dict[str, Any] = {"prompt": workflow}
    payload["client_id"] = _make_client_id(filename_prefix)

    url = f"{base_url}/prompt"
    started_at = time.monotonic()
    logger.info("[%s] 调用 ComfyUI: stage=enqueue_prompt url=%s client_id=%s", filename_prefix, url, payload["client_id"])
    try:
        resp = await client.post(
            url,
            json=payload,
            headers={
                "llm_queue_request": "1",
                "X-Llm-Queue-Source-Service": settings.service_name,
                "X-Llm-Queue-Source-Path": "/api/see-through/convert",
            },
        )
    except httpx.HTTPError as exc:
        _log_http_error("enqueue_prompt", url, exc, started_at, filename_prefix)
        raise
    logger.info("[%s] ComfyUI 响应: stage=enqueue_prompt status=%s elapsed=%.1fms", filename_prefix, resp.status_code, _elapsed_ms(started_at))
    _raise_for_queue_full(resp)
    if resp.status_code == 504:
        raise ComfyQueueTimeoutError("排队超时，请稍后重试")
    if resp.status_code == 502:
        try:
            err_body = resp.json()
        except Exception:
            err_body = resp.text
        raise ComfyError(f"ComfyUI 上游执行失败: {err_body}")
    resp.raise_for_status()

    data = resp.json()
    if not isinstance(data, dict):
        raise ComfyError(f"ComfyUI /prompt 返回异常: {data}")

    if "error" in data and data["error"]:
        raise ComfyError(f"ComfyUI 工作流校验失败: {data['error']}")

    prompt_id = data.get("prompt_id")
    if not prompt_id:
        raise ComfyError(f"ComfyUI 未返回 prompt_id: {data}")

    return str(prompt_id)


async def _wait_for_history(client: httpx.AsyncClient, base_url: str, prompt_id: str, timeout: int) -> dict[str, Any]:
    start = time.monotonic()
    last_progress_log = 0.0
    url = f"{base_url}/history/{prompt_id}"

    while True:
        elapsed = time.monotonic() - start
        if elapsed > timeout:
            raise ComfyError(f"等待 ComfyUI 执行超时（>{timeout}s）")

        request_started = time.monotonic()
        try:
            resp = await client.get(url)
        except httpx.HTTPError as exc:
            _log_http_error("wait_history", url, exc, request_started, prompt_id)
            raise
        _raise_for_queue_full(resp)
        resp.raise_for_status()

        data = resp.json()
        if isinstance(data, dict) and prompt_id in data and isinstance(data[prompt_id], dict):
            result = data[prompt_id]
            status = result.get("status", {})
            if isinstance(status, dict):
                status_str = status.get("status_str")
                if status_str == "error":
                    messages = status.get("messages") or []
                    raise ComfyError(f"ComfyUI 工作流执行失败: {messages}")
            return result

        if elapsed - last_progress_log >= _HISTORY_PROGRESS_LOG_INTERVAL:
            logger.info(
                "[%s] 等待 ComfyUI history: elapsed=%.1fs timeout=%ss status=%s",
                prompt_id,
                elapsed,
                timeout,
                resp.status_code,
            )
            last_progress_log = elapsed

        await asyncio_sleep(settings.comfyui_poll_interval)


async def _download_file(client: httpx.AsyncClient, base_url: str, output_file: dict[str, str]) -> bytes:
    normalized = _normalize_output_file(
        output_file["filename"],
        output_file.get("subfolder", ""),
        output_file.get("type", "output"),
    )
    params = {
        "filename": normalized["filename"],
        "subfolder": normalized["subfolder"],
        "type": normalized["type"],
    }
    url = f"{base_url}/view"
    started_at = time.monotonic()
    logger.info("[%s] 调用 ComfyUI: stage=download_file url=%s params=%s", normalized["filename"], url, params)
    try:
        resp = await client.get(url, params=params)
    except httpx.HTTPError as exc:
        _log_http_error("download_file", url, exc, started_at, normalized["filename"])
        raise
    logger.info(
        "[%s] ComfyUI 响应: stage=download_file status=%s bytes=%s elapsed=%.1fms",
        normalized["filename"],
        resp.status_code,
        len(resp.content or b""),
        _elapsed_ms(started_at),
    )
    _raise_for_queue_full(resp)
    resp.raise_for_status()
    if not resp.content:
        raise ComfyError("ComfyUI 返回空文件")
    return resp.content


async def _download_json(client: httpx.AsyncClient, base_url: str, output_file: dict[str, str]) -> dict[str, Any]:
    content = await _download_file(client, base_url, output_file)
    try:
        payload = json.loads(content.decode("utf-8"))
    except Exception as exc:
        raise ComfyError(f"layers.json 解析失败: {exc}") from exc
    if not isinstance(payload, dict):
        raise ComfyError("layers.json 内容格式非法")
    return payload


def _make_output_name(layer_info: dict[str, Any], original_filename: str) -> str:
    return f"{Path(original_filename).stem or 'seethrough'}.psd"


def _get_psd_output_file(layer_info: dict[str, Any], info_file: dict[str, str]) -> dict[str, str]:
    psd_filename = str(layer_info.get("psd_filename") or "").strip()
    if not psd_filename:
        raise ComfyError("layers.json 缺少 psd_filename，远程 ComfyUI 节点需要更新")
    normalized = _normalize_output_file(psd_filename)
    fallback_subfolder = info_file.get("subfolder", "")
    if normalized["subfolder"]:
        fallback_subfolder = normalized["subfolder"]
    return _normalize_output_file(normalized["filename"], fallback_subfolder, "output")


def _validate_downloaded_psd(psd_bytes: bytes) -> None:
    try:
        with io.BytesIO(psd_bytes) as fp:
            parsed = PSDImage.open(fp)
            actual_layers = len(parsed)
    except Exception as exc:
        raise ComfyError(f"ComfyUI 返回的 PSD 校验失败: {exc}") from exc

    if actual_layers <= 1:
        raise ComfyError(f"ComfyUI 返回的 PSD 未包含有效分层: layers={actual_layers}")


def extract_image_dimensions(image_bytes: bytes) -> tuple[int, int]:
    try:
        with Image.open(io.BytesIO(image_bytes)) as opened:
            img = ImageOps.exif_transpose(opened)
            width, height = img.size
    except Exception as exc:
        raise ValueError("无法解析图片文件，请上传有效的 png/jpg/webp/bmp 图片") from exc

    if width <= 0 or height <= 0:
        raise ValueError("图片尺寸非法")
    return int(width), int(height)


def _encode_rgba_png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _flatten_psd_leaf_layers(container) -> list[Any]:
    leaves: list[Any] = []
    for layer in container:
        if layer.is_group():
            leaves.extend(_flatten_psd_leaf_layers(layer))
        else:
            leaves.append(layer)
    return leaves


def extract_psd_layers(
    psd_bytes: bytes,
    original_width: int,
    original_height: int,
    *,
    restore_original_size: bool = True,
    trim: bool = True,
) -> tuple[list[ExtractedPsdLayer], int, int]:
    with io.BytesIO(psd_bytes) as fp:
        psd = PSDImage.open(fp)
        psd_width, psd_height = int(psd.width), int(psd.height)
        leaf_layers = _flatten_psd_leaf_layers(psd)

        extracted: list[ExtractedPsdLayer] = []
        canvas_width = original_width if restore_original_size else psd_width
        canvas_height = original_height if restore_original_size else psd_height

        for idx, layer in enumerate(leaf_layers):
            layer_name = str(getattr(layer, "name", "") or f"layer_{idx + 1}")
            visible = bool(getattr(layer, "visible", True))
            opacity = int(getattr(layer, "opacity", 255))

            full_canvas = Image.new("RGBA", (psd_width, psd_height), (0, 0, 0, 0))
            rendered = layer.composite()
            if rendered is None:
                rendered = layer.topil()
            if rendered is not None:
                rendered_rgba = rendered.convert("RGBA")
                full_canvas.paste(rendered_rgba, (int(layer.left), int(layer.top)))

            if restore_original_size and (psd_width, psd_height) != (original_width, original_height):
                full_canvas = full_canvas.resize((original_width, original_height), Image.Resampling.LANCZOS)

            canvas_width, canvas_height = int(full_canvas.width), int(full_canvas.height)
            alpha_bbox = full_canvas.getchannel("A").getbbox()

            if alpha_bbox is None:
                bbox = {"x": 0, "y": 0, "width": 0, "height": 0}
                empty = True
                if trim:
                    out_bytes = _encode_rgba_png(Image.new("RGBA", (1, 1), (0, 0, 0, 0)))
                    x, y, width, height = 0, 0, 1, 1
                else:
                    out_bytes = _encode_rgba_png(full_canvas)
                    x, y, width, height = 0, 0, canvas_width, canvas_height
            else:
                left, top, right, bottom = alpha_bbox
                bbox_w = int(right - left)
                bbox_h = int(bottom - top)
                bbox = {"x": int(left), "y": int(top), "width": bbox_w, "height": bbox_h}
                empty = False
                if trim:
                    out_bytes = _encode_rgba_png(full_canvas.crop(alpha_bbox))
                    x, y, width, height = int(left), int(top), bbox_w, bbox_h
                else:
                    out_bytes = _encode_rgba_png(full_canvas)
                    x, y, width, height = 0, 0, canvas_width, canvas_height

            extracted.append(
                ExtractedPsdLayer(
                    index=idx,
                    z_index=idx,
                    name=layer_name,
                    filename=f"layer_{idx + 1:02d}.png",
                    png_bytes=out_bytes,
                    x=x,
                    y=y,
                    width=width,
                    height=height,
                    bbox=bbox,
                    empty=empty,
                    visible=visible,
                    opacity=opacity,
                )
            )

    return extracted, canvas_width, canvas_height


def _make_request_prefix(original_filename: str) -> str:
    stem = Path(original_filename).stem or "seethrough"
    safe_stem = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in stem)[:40]
    return f"seethrough_{safe_stem}_{uuid.uuid4().hex}"


def _make_upload_filename(original_filename: str, request_key: str) -> str:
    suffix = Path(original_filename).suffix.lower()
    if not suffix or len(suffix) > 10 or any(ch not in ".abcdefghijklmnopqrstuvwxyz0123456789" for ch in suffix):
        suffix = ".png"
    return f"{request_key}{suffix}"


def _make_client_id(request_key: str) -> str:
    configured = str(settings.comfyui_client_id or "").strip()
    if configured:
        safe_configured = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in configured).strip("._")
        if safe_configured:
            return f"{safe_configured}_{request_key}"
    return request_key


def _validate_layer_info_request(layer_info: dict[str, Any], request_key: str) -> None:
    payload_key = str(layer_info.get("request_key") or layer_info.get("prefix") or "")
    if payload_key and payload_key != request_key:
        raise ComfyError(f"ComfyUI 返回了其他请求的 layers.json: expected={request_key}, actual={payload_key}")


def _collect_cleanup_targets(
    uploaded_name: str,
    info_file: dict[str, str],
    layer_info: dict[str, Any],
    history_files: list[dict[str, str]],
) -> list[dict[str, str]]:
    targets: list[dict[str, str]] = []

    def add_target(filename: str | None, file_type: str, subfolder: str = "") -> None:
        if not isinstance(filename, str) or not filename.strip():
            return
        entry = _normalize_output_file(filename.strip(), subfolder, file_type)
        if entry not in targets:
            targets.append(entry)

    add_target(uploaded_name, "input")
    add_target(info_file.get("filename"), info_file.get("type", "output"), info_file.get("subfolder", ""))
    add_target(layer_info.get("psd_filename"), "output")
    add_target(layer_info.get("depth_psd_filename"), "output")

    layers = layer_info.get("layers")
    if isinstance(layers, list):
        fallback_type = "output" if info_file.get("type") == "temp" else info_file.get("type", "output")
        fallback_subfolder = info_file.get("subfolder", "")
        for entry in layers:
            if not isinstance(entry, dict):
                continue
            add_target(entry.get("filename"), fallback_type, fallback_subfolder)
            add_target(entry.get("depth_filename"), fallback_type, fallback_subfolder)

    for item in history_files:
        if not isinstance(item, dict):
            continue
        add_target(
            item.get("filename"),
            str(item.get("type") or "output"),
            str(item.get("subfolder") or ""),
        )

    return targets


def _collect_cleanup_directories(request_key: str) -> list[dict[str, str]]:
    request_subfolder = _make_request_subfolder(request_key)
    return [
        {"type": "input", "subfolder": request_subfolder},
        {"type": "output", "subfolder": request_subfolder},
    ]


async def _wait_for_layers_info_file(
    client: httpx.AsyncClient,
    base_url: str,
    request_key: str,
    timeout: int = 15,
) -> dict[str, str]:
    start = time.monotonic()
    legacy_logs = [
        _normalize_output_file("seethrough_psd_info.log"),
        _normalize_output_file(f"seethrough/node_{SAVE_PSD_NODE_ID}/latest.log"),
    ]

    while True:
        if time.monotonic() - start > timeout:
            raise ComfyError("工作流执行完成，但未能定位 layers.json 输出文件")

        try:
            listed = await _list_output_directory_files(client, base_url)
            for name in listed:
                if _basename_matches_prefix(name, request_key):
                    return _normalize_output_file(name)
        except Exception as exc:
            logger.debug("[%s] 列出 ComfyUI output 目录失败: exc_type=%s exc=%r", request_key, type(exc).__name__, exc)
            pass

        for log_file in legacy_logs:
            try:
                content = await _download_file(client, base_url, log_file)
                info_filename = content.decode("utf-8").strip()
                if _basename_matches_prefix(info_filename, request_key):
                    return _normalize_output_file(info_filename)
            except Exception as exc:
                logger.debug(
                    "[%s] 读取 legacy layers 定位文件失败: file=%s exc_type=%s exc=%r",
                    request_key,
                    log_file,
                    type(exc).__name__,
                    exc,
                )
                continue

        await asyncio_sleep(0.5)


async def _wait_for_request_info_file(
    client: httpx.AsyncClient,
    base_url: str,
    request_key: str,
    timeout: int = 15,
) -> dict[str, str]:
    start = time.monotonic()
    info_file = _make_request_info_file(request_key)

    while True:
        if time.monotonic() - start > timeout:
            raise ComfyError(f"工作流执行完成，但未能获取 request_key={request_key} 的 layers.json")

        try:
            payload = await _download_json(client, base_url, info_file)
            if str(payload.get("request_key") or payload.get("prefix") or "") == request_key:
                return info_file
        except Exception as exc:
            logger.debug("[%s] request layers.json 暂不可用: file=%s exc_type=%s exc=%r", request_key, info_file, type(exc).__name__, exc)
            pass

        await asyncio_sleep(0.5)


async def asyncio_sleep(seconds: float) -> None:
    import asyncio

    await asyncio.sleep(seconds)


def _raise_for_queue_full(resp: httpx.Response) -> None:
    if resp.status_code != 429:
        return
    try:
        payload = resp.json()
    except Exception:
        payload = {}
    raw_message = ""
    if isinstance(payload, dict):
        raw_message = str(payload.get("message") or payload.get("error") or "").strip()
    if not raw_message or raw_message.lower() == "queue is full":
        raise ComfyQueueFullError("队列已满，请等待")
    raise ComfyQueueFullError(raw_message)


async def _list_output_directory_files(client: httpx.AsyncClient, base_url: str) -> list[str]:
    for path in ("/internal/files/output", "/api/internal/files/output"):
        url = f"{base_url}{path}"
        started_at = time.monotonic()
        try:
            resp = await client.get(url)
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, list):
                logger.debug("ComfyUI output 列表格式异常: url=%s payload_type=%s", url, type(payload).__name__)
                continue

            names: list[str] = []
            for item in payload:
                if not isinstance(item, str):
                    continue
                if item.endswith(" [output]"):
                    names.append(item[:-9])
                else:
                    names.append(item)
            logger.debug("ComfyUI output 列表读取完成: url=%s count=%s elapsed=%.1fms", url, len(names), _elapsed_ms(started_at))
            return names
        except Exception as exc:
            logger.debug("ComfyUI output 列表读取失败: url=%s exc_type=%s exc=%r", url, type(exc).__name__, exc)
            continue
    return []
