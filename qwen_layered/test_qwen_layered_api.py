import base64
import copy
import io
import struct
import zipfile
import zlib

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from app.config import settings
from app.main import app
from app.routers import qwen_layered as qwen_router
from app.services.comfy_client import (
    ComfyQueueFullError,
    ComfyQueueTimeoutError,
    LayeredImageResult,
    _inject_filename_prefix,
    _inject_uploaded_image,
    _inject_workflow_params,
    _load_workflow_template,
    _pick_saved_images,
)


def _make_png(width: int = 8, height: int = 6) -> bytes:
    """生成最小合法 PNG 字节流用于单元测试。"""

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    raw_scanlines = b"".join(b"\x00" + b"\x00\x00\x00\x00" * width for _ in range(height))
    idat = zlib.compress(raw_scanlines)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def _make_rgba_rect_png(width: int, height: int, box: tuple[int, int, int, int] | None, color: tuple[int, int, int, int]) -> bytes:
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    if box is not None:
        draw = ImageDraw.Draw(img)
        draw.rectangle([box[0], box[1], box[2] - 1, box[3] - 1], fill=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_workflow_injection_and_multi_layer_pick():
    wf = copy.deepcopy(_load_workflow_template())
    _inject_uploaded_image(wf, "qwen_layered/requests/req1/req1.png")
    wf, explicit_seed = _inject_workflow_params(
        wf,
        prompt="a girl on the beach",
        negative_prompt="blurry",
        layers=4,
        largest_size=1024,
        steps=30,
        cfg=3.5,
        seed=42,
    )
    _inject_filename_prefix(wf, "qwen_layered/requests/req1/result")

    assert explicit_seed == 42
    assert wf["74"]["inputs"]["image"] == "qwen_layered/requests/req1/req1.png"
    assert wf["82"]["inputs"]["largest_size"] == 1024
    assert wf["6"]["inputs"]["text"] == "a girl on the beach"
    assert wf["7"]["inputs"]["text"] == "blurry"
    assert wf["118"]["inputs"]["layers"] == 4
    assert wf["3"]["inputs"]["steps"] == 30
    assert wf["3"]["inputs"]["cfg"] == 3.5
    assert wf["3"]["inputs"]["seed"] == 42
    assert wf["60"]["inputs"]["filename_prefix"] == "qwen_layered/requests/req1/result"

    _, random_seed = _inject_workflow_params(copy.deepcopy(_load_workflow_template()), seed=None)
    assert isinstance(random_seed, int)
    assert random_seed >= 0

    history = {
        "outputs": {
            "60": {
                "images": [
                    {"filename": "result_00001_.png", "subfolder": "qwen_layered/requests/req1", "type": "output"},
                    {"filename": "result_00002_.png", "subfolder": "qwen_layered/requests/req1", "type": "output"},
                    {"filename": "result_00003_.png", "subfolder": "qwen_layered/requests/req1", "type": "output"},
                ]
            }
        }
    }
    picked = _pick_saved_images(history, "req1")
    assert [item["filename"] for item in picked] == [
        "result_00001_.png",
        "result_00002_.png",
        "result_00003_.png",
    ]


def test_precheck_queue_full_returns_429(monkeypatch):
    async def fake_precheck():
        raise ComfyQueueFullError("队列已满，请等待")

    monkeypatch.setattr("app.routers.qwen_layered.check_comfy_queue_available", fake_precheck)

    client = TestClient(app)
    resp = client.post(
        "/api/qwen-layered/image-layers",
        files={"image": ("input.png", _make_png(), "image/png")},
    )
    assert resp.status_code == 429
    assert resp.json() == {"code": 429, "message": "队列已满，请等待", "data": None}


def test_local_queue_disabled_delegates_to_llm_queue_and_504_422_carry_message(monkeypatch):
    assert settings.comfyui_max_queue_size == 0
    assert settings.comfyui_concurrency == 0

    client = TestClient(app)

    async def fake_precheck():
        return None

    async def fake_timeout(*args, **kwargs):
        raise ComfyQueueTimeoutError("排队超时，请稍后重试")

    monkeypatch.setattr("app.routers.qwen_layered.check_comfy_queue_available", fake_precheck)
    monkeypatch.setattr("app.routers.qwen_layered.generate_image_layers", fake_timeout)

    # 即使并发在途数很高（如 50），本地也不拦截，完全交给 llm_queue（此时模拟 llm_queue 返回 504 + message）
    monkeypatch.setattr(qwen_router, "_in_flight_requests", 50)
    resp_timeout = client.post(
        "/api/qwen-layered/image-layers",
        files={"image": ("input.png", _make_png(), "image/png")},
    )
    monkeypatch.setattr(qwen_router, "_in_flight_requests", 0)
    assert resp_timeout.status_code == 504
    assert resp_timeout.json() == {
        "code": 504,
        "message": "排队超时，请稍后重试",
        "data": None,
    }

    # 缺少必填字段返回 422 + message
    resp_422 = client.post("/api/qwen-layered/image-layers")
    assert resp_422.status_code == 422
    body_422 = resp_422.json()
    assert body_422["code"] == 422
    assert isinstance(body_422["message"], str) and len(body_422["message"]) > 0
    assert body_422["data"] is None


def test_runtime_queue_full_returns_429(monkeypatch):
    async def fake_precheck():
        return None

    async def fake_generate(*args, **kwargs):
        raise ComfyQueueFullError("队列已满，请等待")

    monkeypatch.setattr("app.routers.qwen_layered.check_comfy_queue_available", fake_precheck)
    monkeypatch.setattr("app.routers.qwen_layered.generate_image_layers", fake_generate)

    client = TestClient(app)
    resp = client.post(
        "/api/qwen-layered/image-layers",
        files={"image": ("input.png", _make_png(), "image/png")},
    )
    assert resp.status_code == 429
    assert resp.json() == {"code": 429, "message": "队列已满，请等待", "data": None}


def test_local_queue_disabled_delegates_to_llm_queue_and_504_422_carry_message(monkeypatch):
    assert settings.comfyui_max_queue_size == 0
    assert settings.comfyui_concurrency == 0

    client = TestClient(app)

    async def fake_precheck():
        return None

    async def fake_timeout(*args, **kwargs):
        raise ComfyQueueTimeoutError("排队超时，请稍后重试")

    monkeypatch.setattr("app.routers.qwen_layered.check_comfy_queue_available", fake_precheck)
    monkeypatch.setattr("app.routers.qwen_layered.generate_image_layers", fake_timeout)

    # 即使并发在途数很高（如 50），本地也不拦截，完全交给 llm_queue（此时模拟 llm_queue 返回 504 + message）
    monkeypatch.setattr(qwen_router, "_in_flight_requests", 50)
    resp_timeout = client.post(
        "/api/qwen-layered/image-layers",
        files={"image": ("input.png", _make_png(), "image/png")},
    )
    monkeypatch.setattr(qwen_router, "_in_flight_requests", 0)
    assert resp_timeout.status_code == 504
    assert resp_timeout.json() == {
        "code": 504,
        "message": "排队超时，请稍后重试",
        "data": None,
    }

    # 缺少必填字段返回 422 + message
    resp_422 = client.post("/api/qwen-layered/image-layers")
    assert resp_422.status_code == 422
    body_422 = resp_422.json()
    assert body_422["code"] == 422
    assert isinstance(body_422["message"], str) and len(body_422["message"]) > 0
    assert body_422["data"] is None


def test_validation_errors():
    client = TestClient(app)
    png = _make_png()

    resp = client.post(
        "/api/qwen-layered/image-layers",
        files={"image": ("note.txt", b"hello", "text/plain")},
    )
    assert resp.status_code == 400

    resp = client.post(
        "/api/qwen-layered/image-layers",
        files={"image": ("empty.png", b"", "image/png")},
    )
    assert resp.status_code == 400

    resp = client.post(
        "/api/qwen-layered/image-layers",
        files={"image": ("corrupt.png", b"not-a-real-image", "image/png")},
    )
    assert resp.status_code == 400

    for bad_data in (
        {"layers": "0"},
        {"layers": "17"},
        {"largest_size": "128"},
        {"steps": "0"},
        {"cfg": "25"},
        {"output_format": "psd"},
    ):
        resp = client.post(
            "/api/qwen-layered/image-layers",
            files={"image": ("input.png", png, "image/png")},
            data=bad_data,
        )
        assert resp.status_code == 400


def test_image_layers_default_json_restores_original_size(monkeypatch):
    captured = {}
    cleaned_tokens = []
    # 模拟模型返回 16x12，但原图是 32x24
    layer1 = _make_rgba_rect_png(16, 12, (0, 0, 16, 12), (20, 40, 60, 255))
    layer2 = _make_rgba_rect_png(16, 12, (2, 3, 6, 7), (255, 0, 0, 255))

    async def fake_precheck():
        return None

    async def fake_generate(*args, **kwargs):
        captured.update(kwargs)
        return LayeredImageResult(
            layers=[layer1, layer2],
            output_name="sample_layers.zip",
            cleanup_token="tok-default",
            seed=777,
        )

    async def fake_cleanup(token):
        cleaned_tokens.append(token)
        return True

    monkeypatch.setattr("app.routers.qwen_layered.check_comfy_queue_available", fake_precheck)
    monkeypatch.setattr("app.routers.qwen_layered.generate_image_layers", fake_generate)
    monkeypatch.setattr("app.routers.qwen_layered.cleanup_by_token", fake_cleanup)

    client = TestClient(app)
    resp = client.post(
        "/api/qwen-layered/image-layers",
        files={"image": ("sample.png", _make_png(32, 24), "image/png")},
        data={
            "prompt": "character portrait",
            "negative_prompt": "noise",
            "layers": "2",
            "largest_size": "1024",
            "steps": "25",
            "cfg": "3.0",
            "seed": "777",
        },
    )
    assert resp.status_code == 200
    assert captured == {
        "prompt": "character portrait",
        "negative_prompt": "noise",
        "layers": 2,
        "largest_size": 1024,
        "steps": 25,
        "cfg": 3.0,
        "seed": 777,
    }
    assert cleaned_tokens == ["tok-default"]

    body = resp.json()
    assert body["code"] == 200
    assert body["message"] == "success"
    data = body["data"]
    assert data["original_width"] == 32
    assert data["original_height"] == 24
    assert data["canvas_width"] == 32
    assert data["canvas_height"] == 24
    assert data["restore_original_size"] is True
    assert data["trimmed"] is False
    assert data["layer_count"] == 2

    l0, l1 = data["layers"]
    assert l0["index"] == 0
    assert l0["z_index"] == 0
    assert l0["x"] == 0 and l0["y"] == 0
    assert l0["width"] == 32 and l0["height"] == 24
    assert l0["empty"] is False
    assert l1["index"] == 1
    assert l1["z_index"] == 1
    assert l1["width"] == 32 and l1["height"] == 24
    assert l1["bbox"]["width"] > 0 and l1["bbox"]["height"] > 0

    with Image.open(io.BytesIO(base64.b64decode(l0["base64"]))) as img0:
        assert img0.size == (32, 24)

    # 关闭 restore_original_size 时保留模型输出尺寸 16x12
    resp_raw = client.post(
        "/api/qwen-layered/image-layers",
        files={"image": ("sample.png", _make_png(32, 24), "image/png")},
        data={"restore_original_size": "false"},
    )
    assert resp_raw.status_code == 200
    raw_data = resp_raw.json()["data"]
    assert raw_data["original_width"] == 32
    assert raw_data["original_height"] == 24
    assert raw_data["canvas_width"] == 16
    assert raw_data["canvas_height"] == 12
    assert raw_data["layers"][0]["width"] == 16
    assert raw_data["layers"][0]["height"] == 12


def test_image_layers_trim_and_recomposite_exact_pixels(monkeypatch):
    # 与原图同尺寸 20x18：底图层铺蓝，前景层仅在 (4, 6, 12, 14) 区域绘制红色，第3层全透明
    bg = _make_rgba_rect_png(20, 18, (0, 0, 20, 18), (0, 0, 255, 255))
    fg = _make_rgba_rect_png(20, 18, (4, 6, 12, 14), (255, 0, 0, 255))
    empty_layer = _make_rgba_rect_png(20, 18, None, (0, 0, 0, 0))

    async def fake_precheck():
        return None

    async def fake_generate(*args, **kwargs):
        return LayeredImageResult(
            layers=[bg, fg, empty_layer],
            output_name="scene_layers.zip",
            cleanup_token="tok-trim",
            seed=101,
        )

    async def fake_cleanup(token):
        return True

    monkeypatch.setattr("app.routers.qwen_layered.check_comfy_queue_available", fake_precheck)
    monkeypatch.setattr("app.routers.qwen_layered.generate_image_layers", fake_generate)
    monkeypatch.setattr("app.routers.qwen_layered.cleanup_by_token", fake_cleanup)

    client = TestClient(app)
    resp = client.post(
        "/api/qwen-layered/image-layers",
        files={"image": ("scene.png", _make_png(20, 18), "image/png")},
        data={"trim": "true"},
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["trimmed"] is True
    assert data["canvas_width"] == 20
    assert data["canvas_height"] == 18

    l0, l1, l2 = data["layers"]
    assert l0["x"] == 0 and l0["y"] == 0 and l0["width"] == 20 and l0["height"] == 18
    assert l1["x"] == 4 and l1["y"] == 6 and l1["width"] == 8 and l1["height"] == 8
    assert l1["bbox"] == {"x": 4, "y": 6, "width": 8, "height": 8}
    assert l1["empty"] is False
    assert l2["empty"] is True
    assert l2["width"] == 1 and l2["height"] == 1

    # 按 z_index 与 (x, y) 拼回画布并校验像素完全还原
    canvas = Image.new("RGBA", (data["canvas_width"], data["canvas_height"]), (0, 0, 0, 0))
    for layer in sorted(data["layers"], key=lambda item: item["z_index"]):
        patch = Image.open(io.BytesIO(base64.b64decode(layer["base64"]))).convert("RGBA")
        assert patch.size == (layer["width"], layer["height"])
        canvas.alpha_composite(patch, dest=(layer["x"], layer["y"]))

    assert canvas.getpixel((0, 0)) == (0, 0, 255, 255)
    assert canvas.getpixel((4, 6)) == (255, 0, 0, 255)
    assert canvas.getpixel((11, 13)) == (255, 0, 0, 255)
    assert canvas.getpixel((12, 14)) == (0, 0, 255, 255)


def test_image_layers_zip_chinese_filename_and_cleanup(monkeypatch):
    cleaned_tokens = []
    layer1 = _make_png(16, 12)
    layer2 = _make_png(16, 12)

    async def fake_precheck():
        return None

    async def fake_generate(*args, **kwargs):
        return LayeredImageResult(
            layers=[layer1, layer2],
            output_name="角色立绘_layers.zip",
            cleanup_token="tok-123",
            seed=999,
        )

    async def fake_cleanup(token):
        cleaned_tokens.append(token)
        return True

    monkeypatch.setattr("app.routers.qwen_layered.check_comfy_queue_available", fake_precheck)
    monkeypatch.setattr("app.routers.qwen_layered.generate_image_layers", fake_generate)
    monkeypatch.setattr("app.routers.qwen_layered.cleanup_by_token", fake_cleanup)

    client = TestClient(app)
    resp = client.post(
        "/api/qwen-layered/image-layers",
        files={"image": ("角色立绘.png", _make_png(32, 24), "image/png")},
        data={"output_format": "zip", "restore_original_size": "true"},
    )

    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    assert resp.headers["x-cleanup-token"] == "tok-123"
    assert resp.headers["x-canvas-width"] == "32"
    assert resp.headers["x-canvas-height"] == "24"
    assert resp.headers["x-layer-count"] == "2"
    assert resp.headers["x-seed"] == "999"
    assert resp.headers["content-disposition"] == (
        'attachment; filename="qwen_layered.zip"; '
        "filename*=UTF-8''%E8%A7%92%E8%89%B2%E7%AB%8B%E7%BB%98_layers.zip"
    )
    assert cleaned_tokens == ["tok-123"]

    with zipfile.ZipFile(io.BytesIO(resp.content), "r") as zf:
        assert zf.namelist() == ["layer_01.png", "layer_02.png"]
        with Image.open(io.BytesIO(zf.read("layer_01.png"))) as img1:
            assert img1.size == (32, 24)


def test_health_cleanup_and_ui_routes(monkeypatch):
    async def fake_cleanup(token):
        return token == "valid-tok"

    monkeypatch.setattr("app.routers.cleanup.cleanup_by_token", fake_cleanup)

    client = TestClient(app)
    assert client.get("/api/qwen-layered/health/live").status_code == 200
    health_resp = client.get("/api/qwen-layered/health")
    assert health_resp.status_code == 200
    assert health_resp.json()["data"]["service"] == "qwen_layered"

    assert client.post("/api/qwen-layered/cleanup", json={"token": "valid-tok"}).json()["data"] == {"cleaned": True}
    assert client.post("/api/qwen-layered/cleanup", json={"token": "missing"}).json()["data"] == {
        "cleaned": False,
        "reason": "not_found",
    }

    ui_resp = client.get("/api/qwen-layered/ui")
    assert ui_resp.status_code == 200
    assert "Qwen Layered" in ui_resp.text

    root_resp = client.get("/", follow_redirects=False)
    assert root_resp.status_code == 302
    assert root_resp.headers["location"] == "/api/qwen-layered/ui"
