import asyncio
import base64
import io

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from psd_tools import PSDImage
from psd_tools.api.layers import PixelLayer

from app.config import settings
from app.main import app
from app.services import comfy_client
from app.services.comfy_client import (
    ComfyError,
    ComfyQueueFullError,
    ComfyQueueTimeoutError,
)


def _make_png(width: int = 16, height: int = 12) -> bytes:
    img = Image.new("RGBA", (width, height), (10, 20, 30, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_multi_layer_psd(width: int = 20, height: int = 18) -> bytes:
    psd = PSDImage.new("RGBA", (width, height))

    bg_img = Image.new("RGBA", (width, height), (0, 0, 255, 255))
    fg_img = Image.new("RGBA", (8, 8), (255, 0, 0, 255))
    empty_img = Image.new("RGBA", (4, 4), (0, 0, 0, 0))

    psd.append(PixelLayer.frompil(bg_img, psd, "background", top=0, left=0))
    psd.append(PixelLayer.frompil(fg_img, psd, "foreground", top=6, left=4))
    psd.append(PixelLayer.frompil(empty_img, psd, "empty_layer", top=0, left=0))

    buf = io.BytesIO()
    psd.save(buf)
    return buf.getvalue()


def test_config_defaults_and_error_protocol(monkeypatch):
    assert settings.comfyui_max_queue_size == 0
    assert settings.comfyui_timeout >= 900

    client = TestClient(app)

    # 1. precheck 429
    async def fake_precheck_full():
        raise ComfyQueueFullError("队列已满，请等待")

    monkeypatch.setattr("app.routers.convert.check_comfy_queue_available", fake_precheck_full)
    resp_429 = client.post(
        "/api/see-through/convert",
        files={"image": ("input.png", _make_png(), "image/png")},
    )
    assert resp_429.status_code == 429
    assert resp_429.json() == {"code": 429, "message": "队列已满，请等待", "data": None}

    async def fake_precheck_ok():
        return None

    monkeypatch.setattr("app.routers.convert.check_comfy_queue_available", fake_precheck_ok)

    # 2. runtime 429
    async def fake_convert_429(*args, **kwargs):
        raise ComfyQueueFullError("队列已满，请等待")

    monkeypatch.setattr("app.routers.convert.convert_image_to_psd", fake_convert_429)
    resp_r429 = client.post(
        "/api/see-through/convert",
        files={"image": ("input.png", _make_png(), "image/png")},
    )
    assert resp_r429.status_code == 429
    assert resp_r429.json() == {"code": 429, "message": "队列已满，请等待", "data": None}

    # 3. runtime 504 timeout
    async def fake_convert_504(*args, **kwargs):
        raise ComfyQueueTimeoutError("排队超时，请稍后重试")

    monkeypatch.setattr("app.routers.convert.convert_image_to_psd", fake_convert_504)
    resp_504 = client.post(
        "/api/see-through/convert",
        files={"image": ("input.png", _make_png(), "image/png")},
    )
    assert resp_504.status_code == 504
    assert resp_504.json() == {"code": 504, "message": "排队超时，请稍后重试", "data": None}

    # 4. missing image -> 422 with code/message/data
    resp_422 = client.post("/api/see-through/convert")
    assert resp_422.status_code == 422
    assert resp_422.json()["code"] == 422
    assert resp_422.json()["message"]
    assert resp_422.json()["data"] is None

    # 5. invalid type / empty / corrupt / invalid output_format -> 400
    assert client.post(
        "/api/see-through/convert",
        files={"image": ("note.txt", b"hello", "text/plain")},
    ).status_code == 400

    assert client.post(
        "/api/see-through/convert",
        files={"image": ("empty.png", b"", "image/png")},
    ).status_code == 400

    assert client.post(
        "/api/see-through/convert",
        files={"image": ("corrupt.png", b"not-an-image", "image/png")},
    ).status_code == 400

    assert client.post(
        "/api/see-through/convert",
        files={"image": ("input.png", _make_png(), "image/png")},
        data={"output_format": "zip"},
    ).status_code == 400


def test_default_psd_chinese_filename_octet_stream_and_cleanup(monkeypatch):
    cleaned = []
    psd_bytes = _make_multi_layer_psd(16, 12)

    async def fake_precheck():
        return None

    async def fake_convert(image_bytes, filename, content_type, request_id=None):
        return psd_bytes, "角色立绘.psd", "tok-psd"

    async def fake_cleanup(token):
        cleaned.append(token)
        return True

    monkeypatch.setattr("app.routers.convert.check_comfy_queue_available", fake_precheck)
    monkeypatch.setattr("app.routers.convert.convert_image_to_psd", fake_convert)
    monkeypatch.setattr("app.routers.convert.cleanup_by_token", fake_cleanup)

    client = TestClient(app)
    resp = client.post(
        "/api/see-through/convert",
        files={"image": ("角色立绘.png", _make_png(16, 12), "application/octet-stream")},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/vnd.adobe.photoshop"
    assert resp.headers["x-cleanup-token"] == "tok-psd"
    assert resp.headers["content-disposition"] == (
        'attachment; filename="seethrough.psd"; '
        "filename*=UTF-8''%E8%A7%92%E8%89%B2%E7%AB%8B%E7%BB%98.psd"
    )
    assert resp.content == psd_bytes
    assert cleaned == ["tok-psd"]


def test_json_output_extracts_layers_and_recomposites_pixels(monkeypatch):
    # 模型 PSD 是 20x18，模拟原图是 40x36 (2x)
    psd_bytes = _make_multi_layer_psd(20, 18)

    async def fake_precheck():
        return None

    async def fake_convert(image_bytes, filename, content_type, request_id=None):
        return psd_bytes, "scene.psd", "tok-json"

    async def fake_cleanup(token):
        return True

    monkeypatch.setattr("app.routers.convert.check_comfy_queue_available", fake_precheck)
    monkeypatch.setattr("app.routers.convert.convert_image_to_psd", fake_convert)
    monkeypatch.setattr("app.routers.convert.cleanup_by_token", fake_cleanup)

    client = TestClient(app)

    # 1) 同尺寸 20x18：trim=true + restore_original_size=true 精确像素拼回
    resp_exact = client.post(
        "/api/see-through/convert",
        files={"image": ("scene.png", _make_png(20, 18), "image/png")},
        data={"output_format": "json", "restore_original_size": "true", "trim": "true"},
    )
    assert resp_exact.status_code == 200
    body = resp_exact.json()
    assert body["code"] == 200
    assert body["message"] == "success"
    exact_data = body["data"]
    assert exact_data["original_width"] == 20
    assert exact_data["original_height"] == 18
    assert exact_data["canvas_width"] == 20
    assert exact_data["canvas_height"] == 18
    assert exact_data["layer_count"] == 3

    l0, l1, l2 = exact_data["layers"]
    assert l0["name"] == "background" and l0["z_index"] == 0
    assert l1["name"] == "foreground" and l1["z_index"] == 1
    assert l1["x"] == 4 and l1["y"] == 6 and l1["width"] == 8 and l1["height"] == 8
    assert l2["name"] == "empty_layer" and l2["empty"] is True and l2["width"] == 1 and l2["height"] == 1

    canvas_exact = Image.new("RGBA", (exact_data["canvas_width"], exact_data["canvas_height"]), (0, 0, 0, 0))
    for layer in sorted(exact_data["layers"], key=lambda item: item["z_index"]):
        patch = Image.open(io.BytesIO(base64.b64decode(layer["base64"]))).convert("RGBA")
        assert patch.size == (layer["width"], layer["height"])
        canvas_exact.alpha_composite(patch, dest=(layer["x"], layer["y"]))
    assert canvas_exact.getpixel((0, 0)) == (0, 0, 255, 255)
    assert canvas_exact.getpixel((4, 6)) == (255, 0, 0, 255)
    assert canvas_exact.getpixel((11, 13)) == (255, 0, 0, 255)
    assert canvas_exact.getpixel((12, 14)) == (0, 0, 255, 255)

    # 2) 原图 40x36 (2x)：restore_original_size=true 自动缩放对齐到 40x36 画布
    resp = client.post(
        "/api/see-through/convert",
        files={"image": ("scene.png", _make_png(40, 36), "image/png")},
        data={"output_format": "json", "restore_original_size": "true", "trim": "true"},
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["original_width"] == 40
    assert data["original_height"] == 36
    assert data["canvas_width"] == 40
    assert data["canvas_height"] == 36

    canvas = Image.new("RGBA", (data["canvas_width"], data["canvas_height"]), (0, 0, 0, 0))
    for layer in sorted(data["layers"], key=lambda item: item["z_index"]):
        patch = Image.open(io.BytesIO(base64.b64decode(layer["base64"]))).convert("RGBA")
        assert patch.size == (layer["width"], layer["height"])
        canvas.alpha_composite(patch, dest=(layer["x"], layer["y"]))
    assert canvas.getpixel((0, 0)) == (0, 0, 255, 255)
    r, g, b, a = canvas.getpixel((16, 20))
    assert r >= 245 and g == 0 and b <= 10 and a == 255
    assert canvas.getpixel((35, 30)) == (0, 0, 255, 255)

    # trim=false + restore_original_size=false (保留 PSD 原尺寸 20x18，全画布对齐)
    resp_full = client.post(
        "/api/see-through/convert",
        files={"image": ("scene.png", _make_png(40, 36), "image/png")},
        data={"output_format": "json", "restore_original_size": "false", "trim": "false"},
    )
    assert resp_full.status_code == 200
    full_data = resp_full.json()["data"]
    assert full_data["canvas_width"] == 20 and full_data["canvas_height"] == 18
    assert full_data["layers"][1]["x"] == 0 and full_data["layers"][1]["y"] == 0
    assert full_data["layers"][1]["width"] == 20 and full_data["layers"][1]["height"] == 18
    assert full_data["layers"][1]["bbox"] == {"x": 4, "y": 6, "width": 8, "height": 8}


def test_convert_failure_triggers_remote_cleanup(monkeypatch):
    cleaned_payloads = []

    async def fake_upload(client, base_url, image_bytes, filename, content_type, request_key):
        return f"seethrough/requests/{request_key}/{request_key}.png"

    async def fake_enqueue(client, base_url, upload_name, filename_prefix):
        raise ComfyError("模拟提交失败")

    async def fake_cleanup_remote(data):
        cleaned_payloads.append(data)

    monkeypatch.setattr(comfy_client.settings, "comfyui_base_url", "http://127.0.0.1:9999")
    monkeypatch.setattr(comfy_client, "_upload_input_image", fake_upload)
    monkeypatch.setattr(comfy_client, "_enqueue_prompt", fake_enqueue)
    monkeypatch.setattr(comfy_client, "cleanup_remote_resources", fake_cleanup_remote)

    try:
        asyncio.run(comfy_client.convert_image_to_psd(_make_png(), "fail.png", "image/png"))
        raise AssertionError("Expected ComfyError")
    except ComfyError:
        pass

    assert len(cleaned_payloads) == 1
    assert cleaned_payloads[0]["uploaded_name"].endswith(".png")
    assert len(cleaned_payloads[0]["directories"]) == 2


def test_health_cleanup_and_ui_routes(monkeypatch):
    async def fake_cleanup(token):
        return token == "valid-tok"

    monkeypatch.setattr("app.routers.cleanup.cleanup_by_token", fake_cleanup)

    client = TestClient(app)
    assert client.get("/api/see-through/health/live").status_code == 200
    health_resp = client.get("/api/see-through/health")
    assert health_resp.status_code == 200
    assert health_resp.json()["data"]["service"] == "see_through"

    assert client.post("/api/see-through/cleanup", json={"token": "valid-tok"}).json()["data"] == {"cleaned": True}
    assert client.post("/api/see-through/cleanup", json={"token": "missing"}).json()["data"] == {
        "cleaned": False,
        "reason": "not_found",
    }

    assert client.get("/api/see-through/ui").status_code == 200
    root_resp = client.get("/", follow_redirects=False)
    assert root_resp.status_code == 302
    assert root_resp.headers["location"] == "/api/see-through/ui"
