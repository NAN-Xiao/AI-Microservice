import io

from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.services.comfy_client import (
    ComfyQueueFullError,
    ComfyQueueTimeoutError,
)
from app.services.video_preprocess import PreprocessedVideo


def _fake_mp4() -> bytes:
    return b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"


def test_config_and_error_protocol(monkeypatch):
    assert settings.comfyui_concurrency == 0
    assert settings.comfyui_max_queue_size == 0

    client = TestClient(app)

    # 1. missing video -> 422 with code/message/data
    resp_422 = client.post("/api/depth-anything/video-depth")
    assert resp_422.status_code == 422
    assert resp_422.json()["code"] == 422
    assert resp_422.json()["message"]
    assert resp_422.json()["data"] is None

    # 2. precheck 429
    async def fake_precheck_full():
        raise ComfyQueueFullError("队列已满，请等待")

    monkeypatch.setattr("app.routers.depth.check_comfy_queue_available", fake_precheck_full)
    resp_429 = client.post(
        "/api/depth-anything/video-depth",
        files={"video": ("input.mp4", _fake_mp4(), "video/mp4")},
    )
    assert resp_429.status_code == 429
    assert resp_429.json() == {"code": 429, "message": "队列已满，请等待", "data": None}

    async def fake_precheck_ok():
        return None

    async def fake_preprocess(video_bytes: bytes, filename: str):
        return PreprocessedVideo(
            video_bytes=video_bytes,
            filename=filename,
            original_size_bytes=len(video_bytes),
            processed_size_bytes=len(video_bytes),
            original_duration=2.0,
            target_duration=2.0,
            width=64,
            height=64,
            fps=24.0,
        )

    monkeypatch.setattr("app.routers.depth.check_comfy_queue_available", fake_precheck_ok)
    monkeypatch.setattr("app.routers.depth.preprocess_video", fake_preprocess)

    # 3. runtime 504 timeout
    async def fake_generate_timeout(*args, **kwargs):
        raise ComfyQueueTimeoutError("上游队列等待超时，请稍后重试")

    monkeypatch.setattr("app.routers.depth.generate_video_depth", fake_generate_timeout)
    resp_504 = client.post(
        "/api/depth-anything/video-depth",
        files={"video": ("input.mp4", _fake_mp4(), "video/mp4")},
    )
    assert resp_504.status_code == 504
    assert resp_504.json() == {"code": 504, "message": "上游队列等待超时，请稍后重试", "data": None}

    # 4. normal flow -> 200 video/mp4
    async def fake_generate_ok(*args, **kwargs):
        return _fake_mp4(), "input_depth.mp4", "tok-depth-1"

    async def fake_cleanup(token: str):
        return True

    monkeypatch.setattr("app.routers.depth.generate_video_depth", fake_generate_ok)
    monkeypatch.setattr("app.routers.depth.cleanup_by_token", fake_cleanup)
    resp_ok = client.post(
        "/api/depth-anything/video-depth",
        files={"video": ("input.mp4", _fake_mp4(), "video/mp4")},
    )
    assert resp_ok.status_code == 200
    assert resp_ok.headers["content-type"] == "video/mp4"
    assert resp_ok.content == _fake_mp4()
