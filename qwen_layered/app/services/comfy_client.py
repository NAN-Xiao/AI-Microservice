from __future__ import annotations

import asyncio
import copy
import io
import json
import logging
import secrets
import struct
import time
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import httpx
from PIL import Image, ImageOps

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
class LayeredImageResult:
    layers: list[bytes]
    output_name: str
    cleanup_token: str
    seed: int


@dataclass
class ProcessedLayer:
    index: int
    z_index: int
    filename: str
    png_bytes: bytes
    x: int
    y: int
    width: int
    height: int
    bbox: dict[str, int]
    empty: bool


async def check_comfy_queue_available() -> None:
    """在执行文件上传前，快速探测底层 llm_queue 是否已满。"""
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


def _load_workflow_template() -> dict[str, Any]:
    workflow_file = PROJECT_ROOT / settings.workflow_path
    if not workflow_file.is_file():
        raise ComfyError(f"工作流文件不存在: {workflow_file}")

    try:
        return json.loads(workflow_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ComfyError(f"工作流 JSON 格式错误: {exc}") from exc


def _get_node_inputs(workflow: dict[str, Any], node_id: str, label: str) -> dict[str, Any]:
    node = workflow.get(node_id)
    if not isinstance(node, dict):
        raise ComfyError(f"工作流中未找到{label}节点: {node_id}")

    inputs = node.get("inputs")
    if not isinstance(inputs, dict):
        raise ComfyError(f"节点 {node_id} 缺少 inputs 字段")

    return inputs


def _inject_uploaded_image(workflow: dict[str, Any], uploaded_name: str) -> dict[str, Any]:
    inputs = _get_node_inputs(workflow, settings.workflow_input_node_id, "输入")
    inputs[settings.workflow_input_field] = uploaded_name
    return workflow


def _inject_workflow_params(
    workflow: dict[str, Any],
    *,
    prompt: str = "",
    negative_prompt: str = "",
    layers: int = 2,
    largest_size: int = 640,
    steps: int = 20,
    cfg: float = 2.5,
    seed: int | None = None,
) -> tuple[dict[str, Any], int]:
    scale_inputs = _get_node_inputs(workflow, settings.workflow_scale_node_id, "缩放")
    scale_inputs["largest_size"] = int(largest_size)

    positive_inputs = _get_node_inputs(workflow, settings.workflow_positive_node_id, "正向提示词")
    positive_inputs["text"] = str(prompt or "")

    negative_inputs = _get_node_inputs(workflow, settings.workflow_negative_node_id, "反向提示词")
    negative_inputs["text"] = str(negative_prompt or "")

    latent_inputs = _get_node_inputs(workflow, settings.workflow_latent_node_id, "潜空间图层")
    latent_inputs["layers"] = int(layers)

    sampler_inputs = _get_node_inputs(workflow, settings.workflow_sampler_node_id, "采样")
    effective_seed = int(seed) if seed is not None else secrets.randbelow(2**50)
    sampler_inputs["seed"] = effective_seed
    sampler_inputs["steps"] = int(steps)
    sampler_inputs["cfg"] = float(cfg)

    return workflow, effective_seed


def _inject_filename_prefix(workflow: dict[str, Any], filename_prefix: str) -> dict[str, Any]:
    inputs = _get_node_inputs(workflow, settings.workflow_save_node_id, "保存")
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


def _extract_file_candidates(value: Any, out: list[dict[str, str]]) -> None:
    if isinstance(value, dict):
        if "filename" in value and isinstance(value["filename"], str):
            subfolder = str(value.get("subfolder", ""))
            file_type = str(value.get("type", "output"))
            out.append(_normalize_output_file(value["filename"], subfolder, file_type))
        for v in value.values():
            _extract_file_candidates(v, out)
    elif isinstance(value, list):
        for item in value:
            _extract_file_candidates(item, out)


def _list_output_files(history_payload: dict[str, Any]) -> list[dict[str, str]]:
    candidates: list[dict[str, str]] = []
    _extract_file_candidates(history_payload, candidates)

    deduped: list[dict[str, str]] = []
    seen = set()
    for item in candidates:
        key = (item["filename"], item["subfolder"], item["type"])
        if key not in seen:
            seen.add(key)
            deduped.append(item)

    return deduped


def _pick_saved_images(history_payload: dict[str, Any], request_key: str) -> list[dict[str, str]]:
    outputs = history_payload.get("outputs")
    if isinstance(outputs, dict):
        save_node = outputs.get(settings.workflow_save_node_id)
        if isinstance(save_node, dict) and isinstance(save_node.get("images"), list):
            direct_images: list[dict[str, str]] = []
            for raw_item in save_node["images"]:
                if not isinstance(raw_item, dict) or not isinstance(raw_item.get("filename"), str):
                    continue
                normalized = _normalize_output_file(
                    raw_item["filename"],
                    str(raw_item.get("subfolder", "")),
                    str(raw_item.get("type", "output")),
                )
                if normalized["type"] == "output" and normalized["filename"].lower().endswith(".png"):
                    direct_images.append(normalized)
            if direct_images:
                return direct_images

    files = _list_output_files(history_payload)
    request_subfolder = _make_request_subfolder(request_key)

    matched_subfolder = sorted(
        (
            item
            for item in files
            if item["type"] == "output"
            and item["subfolder"].strip("/") == request_subfolder
            and item["filename"].lower().endswith(".png")
        ),
        key=lambda item: item["filename"],
    )
    if matched_subfolder:
        return matched_subfolder

    matched_key = [
        item
        for item in files
        if request_key in f"{item['subfolder'].strip('/')}/{item['filename']}".strip("/")
        and item["filename"].lower().endswith(".png")
    ]
    if matched_key:
        return matched_key

    any_output = [
        item for item in files if item["type"] == "output" and item["filename"].lower().endswith(".png")
    ]
    if any_output:
        return any_output

    raise ComfyError(f"工作流执行完成，但未找到 request_key={request_key} 的 PNG 输出")


def _validate_png(content: bytes) -> None:
    if len(content) < 24 or not content.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ComfyError("ComfyUI 返回内容不是有效的 PNG 图片文件")


def extract_png_dimensions(content: bytes) -> tuple[int, int]:
    _validate_png(content)
    if content[12:16] != b"IHDR":
        raise ComfyError("PNG 缺少 IHDR 头信息")
    width, height = struct.unpack(">II", content[16:24])
    return int(width), int(height)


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


def process_layer_images(
    layer_images: list[bytes],
    original_width: int,
    original_height: int,
    *,
    restore_original_size: bool = True,
    trim: bool = False,
) -> tuple[list[ProcessedLayer], int, int]:
    processed: list[ProcessedLayer] = []
    canvas_width = original_width
    canvas_height = original_height

    for idx, raw_bytes in enumerate(layer_images):
        with Image.open(io.BytesIO(raw_bytes)) as opened:
            rgba = opened.convert("RGBA")
            resized = False
            if restore_original_size and (rgba.width, rgba.height) != (original_width, original_height):
                rgba = rgba.resize((original_width, original_height), Image.Resampling.LANCZOS)
                resized = True

            canvas_width, canvas_height = int(rgba.width), int(rgba.height)
            alpha_bbox = rgba.getchannel("A").getbbox()

            if alpha_bbox is None:
                bbox = {"x": 0, "y": 0, "width": 0, "height": 0}
                empty = True
                if trim:
                    transparent_px = Image.new("RGBA", (1, 1), (0, 0, 0, 0))
                    out_bytes = _encode_rgba_png(transparent_px)
                    x, y, width, height = 0, 0, 1, 1
                else:
                    out_bytes = _encode_rgba_png(rgba) if resized else raw_bytes
                    x, y, width, height = 0, 0, canvas_width, canvas_height
            else:
                left, top, right, bottom = alpha_bbox
                bbox_w = int(right - left)
                bbox_h = int(bottom - top)
                bbox = {"x": int(left), "y": int(top), "width": bbox_w, "height": bbox_h}
                empty = False
                if trim:
                    cropped = rgba.crop(alpha_bbox)
                    out_bytes = _encode_rgba_png(cropped)
                    x, y, width, height = int(left), int(top), bbox_w, bbox_h
                else:
                    out_bytes = _encode_rgba_png(rgba) if resized else raw_bytes
                    x, y, width, height = 0, 0, canvas_width, canvas_height

        processed.append(
            ProcessedLayer(
                index=idx,
                z_index=idx,
                filename=f"layer_{idx + 1:02d}.png",
                png_bytes=out_bytes,
                x=x,
                y=y,
                width=width,
                height=height,
                bbox=bbox,
                empty=empty,
            )
        )

    return processed, canvas_width, canvas_height


def pack_layers_zip(layer_images: list[bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_STORED) as zf:
        for idx, layer_bytes in enumerate(layer_images, start=1):
            zf.writestr(f"layer_{idx:02d}.png", layer_bytes)
    return buf.getvalue()


async def generate_image_layers(
    image_bytes: bytes,
    filename: str,
    content_type: str | None,
    *,
    prompt: str = "",
    negative_prompt: str = "",
    layers: int = 2,
    largest_size: int = 640,
    steps: int = 20,
    cfg: float = 2.5,
    seed: int | None = None,
) -> LayeredImageResult:
    if not settings.comfyui_base_url:
        raise ComfyError("未配置 COMFYUI_BASE_URL")

    timeout = settings.comfyui_timeout
    base_url = settings.comfyui_base_url
    request_key = _make_request_key(filename)

    upload_name = ""
    prompt_id = ""
    history: dict[str, Any] = {}
    output_files: list[dict[str, str]] = []
    succeeded = False

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            upload_name = await _upload_input_image(client, base_url, image_bytes, filename, content_type, request_key)
            prompt_id, effective_seed = await _enqueue_prompt(
                client,
                base_url,
                upload_name,
                request_key,
                prompt=prompt,
                negative_prompt=negative_prompt,
                layers=layers,
                largest_size=largest_size,
                steps=steps,
                cfg=cfg,
                seed=seed,
            )
            history = await _wait_for_history(client, base_url, prompt_id, timeout)
            output_files = _pick_saved_images(history, request_key)

            layer_bytes_list: list[bytes] = []
            for item in output_files:
                content = await _download_file(client, base_url, item)
                _validate_png(content)
                layer_bytes_list.append(content)

            output_name = _make_output_name(filename)
            cleanup_token = put_cleanup_data(
                {
                    "prompt_id": prompt_id,
                    "uploaded_name": upload_name,
                    "prefix": request_key,
                    "directories": _collect_cleanup_directories(request_key),
                    "files": _collect_cleanup_targets(upload_name, output_files, history),
                }
            )
            succeeded = True
            return LayeredImageResult(
                layers=layer_bytes_list,
                output_name=output_name,
                cleanup_token=cleanup_token,
                seed=effective_seed,
            )
    finally:
        if not succeeded and (upload_name or prompt_id):
            logger.info("任务未成功完成，触发 ComfyUI 远端资源兜底清理: request_key=%s", request_key)
            try:
                await cleanup_remote_resources(
                    {
                        "prompt_id": prompt_id,
                        "uploaded_name": upload_name,
                        "prefix": request_key,
                        "directories": _collect_cleanup_directories(request_key),
                        "files": _collect_cleanup_targets(upload_name, output_files, history),
                    }
                )
            except Exception as exc:
                logger.warning("失败任务兜底清理异常: request_key=%s error=%s", request_key, exc)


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
    resp = await client.post(f"{base_url}/upload/image", files=files, data=data)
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
    request_key: str,
    *,
    prompt: str = "",
    negative_prompt: str = "",
    layers: int = 2,
    largest_size: int = 640,
    steps: int = 20,
    cfg: float = 2.5,
    seed: int | None = None,
) -> tuple[str, int]:
    workflow = _load_workflow_template()
    workflow = _inject_uploaded_image(copy.deepcopy(workflow), upload_name)
    workflow, effective_seed = _inject_workflow_params(
        workflow,
        prompt=prompt,
        negative_prompt=negative_prompt,
        layers=layers,
        largest_size=largest_size,
        steps=steps,
        cfg=cfg,
        seed=seed,
    )
    workflow = _inject_filename_prefix(
        workflow,
        f"{_make_request_subfolder(request_key)}/result",
    )

    payload: dict[str, Any] = {
        "prompt": workflow,
        "client_id": _make_client_id(request_key),
    }

    resp = await client.post(
        f"{base_url}/prompt",
        json=payload,
        headers={
            "llm_queue_request": "1",
            "X-Llm-Queue-Source-Service": settings.service_name,
            "X-Llm-Queue-Source-Path": "/api/qwen-layered/image-layers",
        },
    )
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

    return str(prompt_id), effective_seed


async def _wait_for_history(client: httpx.AsyncClient, base_url: str, prompt_id: str, timeout: int) -> dict[str, Any]:
    start = time.monotonic()

    while True:
        elapsed = time.monotonic() - start
        if elapsed > timeout:
            raise ComfyError(f"等待 ComfyUI 执行超时（>{timeout}s）")

        resp = await client.get(f"{base_url}/history/{prompt_id}")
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

        await asyncio.sleep(settings.comfyui_poll_interval)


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
    resp = await client.get(f"{base_url}/view", params=params)
    _raise_for_queue_full(resp)
    resp.raise_for_status()
    if not resp.content:
        raise ComfyError("ComfyUI 返回空文件")
    return resp.content


def _make_output_name(original_filename: str) -> str:
    stem = Path(original_filename).stem or "qwen_layered"
    return f"{stem}_layers.zip"


def _make_request_key(original_filename: str) -> str:
    stem = Path(original_filename).stem or "qwen_layered"
    safe_stem = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in stem)[:40]
    return f"qwen_layered_{safe_stem}_{uuid.uuid4().hex}"


def _make_upload_filename(original_filename: str, request_key: str) -> str:
    suffix = Path(original_filename).suffix.lower()
    if not suffix or len(suffix) > 10 or any(ch not in ".abcdefghijklmnopqrstuvwxyz0123456789" for ch in suffix):
        suffix = ".png"
    return f"{request_key}{suffix}"


def _make_request_subfolder(request_key: str) -> str:
    return f"qwen_layered/requests/{request_key}"


def _make_client_id(request_key: str) -> str:
    configured = str(settings.comfyui_client_id or "").strip()
    if configured:
        safe_configured = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in configured).strip("._")
        if safe_configured:
            return f"{safe_configured}_{request_key}"
    return request_key


def _collect_cleanup_targets(
    uploaded_name: str,
    output_files: list[dict[str, str]],
    history_payload: dict[str, Any],
) -> list[dict[str, str]]:
    targets: list[dict[str, str]] = []

    def add_target(filename: str | None, file_type: str, subfolder: str = "") -> None:
        if not isinstance(filename, str) or not filename.strip():
            return
        entry = _normalize_output_file(filename.strip(), subfolder, file_type)
        if entry not in targets:
            targets.append(entry)

    add_target(uploaded_name, "input")
    for output_file in output_files:
        add_target(
            output_file.get("filename"),
            output_file.get("type", "output"),
            output_file.get("subfolder", ""),
        )

    for item in _list_output_files(history_payload):
        add_target(item.get("filename"), str(item.get("type") or "output"), str(item.get("subfolder") or ""))

    return targets


def _collect_cleanup_directories(request_key: str) -> list[dict[str, str]]:
    request_subfolder = _make_request_subfolder(request_key)
    return [
        {"type": "input", "subfolder": request_subfolder},
        {"type": "output", "subfolder": request_subfolder},
    ]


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
