import io

from fastapi.testclient import TestClient
from PIL import Image

from app.config import settings
from app.main import app
from app.services.comfy_client import (
    ComfyQueueFullError,
    ComfyQueueTimeoutError,
)


def _make_png() -> bytes:
    img = Image.new("RGBA", (8, 8), (10, 20, 30, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_config_and_error_protocol(monkeypatch):
    assert settings.comfyui_concurrency == 0
    assert settings.comfyui_max_queue_size == 0

    client = TestClient(app)

    # 1. missing image -> 422 with code/message/data
    resp_422 = client.post("/api/ai-rembg/remove-background")
    assert resp_422.status_code == 422
    assert resp_422.json()["code"] == 422
    assert resp_422.json()["message"]
    assert resp_422.json()["data"] is None

    # 2. precheck 429
    async def fake_precheck_full():
        raise ComfyQueueFullError("队列已满，请等待")

    monkeypatch.setattr("app.routers.remove_bg.check_comfy_queue_available", fake_precheck_full)
    resp_429 = client.post(
        "/api/ai-rembg/remove-background",
        files={"image": ("input.png", _make_png(), "image/png")},
    )
    assert resp_429.status_code == 429
    assert resp_429.json() == {"code": 429, "message": "队列已满，请等待", "data": None}

    async def fake_precheck_ok():
        return None

    monkeypatch.setattr("app.routers.remove_bg.check_comfy_queue_available", fake_precheck_ok)

    # 3. runtime 504 timeout
    async def fake_remove_timeout(*args, **kwargs):
        raise ComfyQueueTimeoutError("上游队列等待超时，请稍后重试")

    monkeypatch.setattr("app.routers.remove_bg.remove_background", fake_remove_timeout)
    resp_504 = client.post(
        "/api/ai-rembg/remove-background",
        files={"image": ("input.png", _make_png(), "image/png")},
    )
    assert resp_504.status_code == 504
    assert resp_504.json() == {"code": 504, "message": "上游队列等待超时，请稍后重试", "data": None}

    # 4. normal upload (including application/octet-stream with .png extension) -> 200 image/png
    png_bytes = _make_png()

    async def fake_remove_ok(*args, **kwargs):
        return png_bytes, "input_removebg.png", "tok-rembg-1"

    async def fake_cleanup(token: str):
        return True

    monkeypatch.setattr("app.routers.remove_bg.remove_background", fake_remove_ok)
    monkeypatch.setattr("app.routers.remove_bg.cleanup_by_token", fake_cleanup)
    resp_ok = client.post(
        "/api/ai-rembg/remove-background",
        files={"image": ("input.png", png_bytes, "application/octet-stream")},
    )
    assert resp_ok.status_code == 200
    assert resp_ok.headers["content-type"] == "image/png"
    assert resp_ok.content == png_bytes
