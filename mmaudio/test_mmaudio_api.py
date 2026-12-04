import copy

from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.services.comfy_client import (
    ComfyQueueFullError,
    ComfyQueueTimeoutError,
    _inject_filename_prefix,
    _inject_sampler_params,
    _inject_uploaded_video,
    _load_workflow_template,
    _pick_saved_video,
)
from app.services.video_preprocess import PreprocessedVideo


def _fake_preprocessed(filename: str = "input.mp4") -> PreprocessedVideo:
    return PreprocessedVideo(
        video_bytes=b"\x00\x00\x00\x18ftypmp42",
        filename=filename,
        original_size_bytes=100,
        processed_size_bytes=80,
        original_duration=5.0,
        target_duration=5.0,
        width=640,
        height=360,
        fps=24.0,
    )


def test_workflow_injection_and_audio_mp4_priority():
    wf = copy.deepcopy(_load_workflow_template())
    _inject_uploaded_video(wf, "mmaudio/requests/req1/req1.mp4", target_duration=10.0, target_fps=24.0)
    _inject_sampler_params(wf, prompt="footsteps", negative_prompt="music", seed=42)
    _inject_filename_prefix(wf, "mmaudio/requests/req1/result")

    assert wf["91"]["inputs"]["video"] == "mmaudio/requests/req1/req1.mp4"
    assert wf["91"]["inputs"]["frame_load_cap"] == 240
    assert wf["92"]["inputs"]["prompt"] == "footsteps"
    assert wf["92"]["inputs"]["negative_prompt"] == "music"
    assert wf["92"]["inputs"]["seed"] == 42
    assert wf["97"]["inputs"]["filename_prefix"] == "mmaudio/requests/req1/result"
    assert wf["97"]["inputs"]["save_output"] is True

    history = {
        "outputs": {
            "97": {
                "gifs": [
                    {"filename": "result_00001.mp4", "subfolder": "mmaudio/requests/req1", "type": "output"},
                    {"filename": "result_00001-audio.mp4", "subfolder": "mmaudio/requests/req1", "type": "output"},
                ]
            }
        }
    }
    picked = _pick_saved_video(history, "req1")
    assert picked["filename"] == "result_00001-audio.mp4"


def test_video_audio_queue_full_returns_http_429(monkeypatch):
    async def fake_preprocess(video_bytes, filename):
        return _fake_preprocessed(filename)

    async def fake_generate(*args, **kwargs):
        raise ComfyQueueFullError("队列已满，请等待")

    monkeypatch.setattr("app.routers.mmaudio.preprocess_video", fake_preprocess)
    monkeypatch.setattr("app.routers.mmaudio.generate_video_audio", fake_generate)

    client = TestClient(app)
    resp = client.post(
        "/api/mmaudio/video-audio",
        files={"video": ("input.mp4", b"\x00\x00\x00\x18ftypmp42", "video/mp4")},
    )
    assert resp.status_code == 429
    assert resp.json()["message"] == "队列已满，请等待"


def test_video_audio_forwards_params_and_chinese_filename(monkeypatch):
    captured = {}

    async def fake_preprocess(video_bytes, filename):
        return _fake_preprocessed("打戏片段.mp4")

    async def fake_generate(*args, **kwargs):
        captured.update(kwargs)
        return b"\x00\x00\x00\x18ftypmp42", "打戏片段_mmaudio.mp4", "cleanup-token"

    async def fake_cleanup(token):
        return True

    monkeypatch.setattr("app.routers.mmaudio.preprocess_video", fake_preprocess)
    monkeypatch.setattr("app.routers.mmaudio.generate_video_audio", fake_generate)
    monkeypatch.setattr("app.routers.mmaudio.cleanup_by_token", fake_cleanup)

    client = TestClient(app)
    resp = client.post(
        "/api/mmaudio/video-audio",
        files={"video": ("打戏片段.mp4", b"\x00\x00\x00\x18ftypmp42", "video/mp4")},
        data={"prompt": "sword clash", "negative_prompt": "bgm", "seed": "123"},
    )
    assert resp.status_code == 200
    assert captured == {
        "prompt": "sword clash",
        "negative_prompt": "bgm",
        "seed": 123,
        "target_duration": 5.0,
        "target_fps": 24.0,
    }
    assert resp.headers["X-Audio-Engine"] == "mmaudio"
    assert resp.headers["X-Prompt-Source"] == "manual"
    assert resp.headers["X-Shot-Count"] == "1"
    assert resp.headers["X-Audio-Prompt"] == "sword%20clash"
    assert resp.headers["X-Audio-Detail"] == "bgm"
    assert resp.headers["content-disposition"] == (
        'attachment; filename="mmaudio.mp4"; '
        "filename*=UTF-8''%E6%89%93%E6%88%8F%E7%89%87%E6%AE%B5_mmaudio.mp4"
    )
    health_resp = client.get("/api/mmaudio/health")
    assert health_resp.status_code == 200
    health_data = health_resp.json()["data"]
    assert "llm_enabled" in health_data
    assert "llm_model" in health_data
    assert client.get("/api/mmaudio/health/live").status_code == 200


def test_unified_params_and_error_protocol(monkeypatch):
    assert settings.comfyui_max_queue_size == 0
    captured = {}

    async def fake_precheck():
        return None

    async def fake_preprocess(video_bytes, filename):
        return _fake_preprocessed(filename)

    async def fake_generate(*args, **kwargs):
        captured.update(kwargs)
        return b"\x00\x00\x00\x18ftypmp42", "input_mmaudio.mp4", "tok"

    async def fake_cleanup(token):
        return True

    monkeypatch.setattr("app.routers.mmaudio.check_comfy_queue_available", fake_precheck)
    monkeypatch.setattr("app.routers.mmaudio.preprocess_video", fake_preprocess)
    monkeypatch.setattr("app.routers.mmaudio.generate_video_audio", fake_generate)
    monkeypatch.setattr("app.routers.mmaudio.cleanup_by_token", fake_cleanup)

    client = TestClient(app)

    # 兼容 ThinkSound 字段，caption 自动回退为 prompt
    resp = client.post(
        "/api/mmaudio/video-audio",
        files={"video": ("input.mp4", b"\x00\x00\x00\x18ftypmp42", "video/mp4")},
        data={
            "caption": "ocean waves",
            "cot_description": "steady surf",
            "foley_by_shot": "false",
            "negative_prompt": "speech",
        },
    )
    assert resp.status_code == 200
    assert captured["prompt"] == "ocean waves"
    assert captured["negative_prompt"] == "speech"

    # seed < 0 返回 400 + message
    resp_neg_seed = client.post(
        "/api/mmaudio/video-audio",
        files={"video": ("input.mp4", b"\x00\x00\x00\x18ftypmp42", "video/mp4")},
        data={"seed": "-1"},
    )
    assert resp_neg_seed.status_code == 400
    assert resp_neg_seed.json() == {"code": 400, "message": "seed 不能为负数", "data": None}

    # 缺失 video 返回 422 + code/message/data
    resp_422 = client.post("/api/mmaudio/video-audio")
    assert resp_422.status_code == 422
    assert resp_422.json()["code"] == 422
    assert resp_422.json()["message"]
    assert resp_422.json()["data"] is None

    # 上游排队超时返回 504 + code/message/data
    async def fake_timeout(*args, **kwargs):
        raise ComfyQueueTimeoutError("排队超时，请稍后重试")

    monkeypatch.setattr("app.routers.mmaudio.generate_video_audio", fake_timeout)
    resp_504 = client.post(
        "/api/mmaudio/video-audio",
        files={"video": ("input.mp4", b"\x00\x00\x00\x18ftypmp42", "video/mp4")},
    )
    assert resp_504.status_code == 504
    assert resp_504.json() == {"code": 504, "message": "排队超时，请稍后重试", "data": None}


def test_precheck_queue_full_rejects_before_preprocess(monkeypatch):
    preprocess_called = False

    async def fake_precheck():
        raise ComfyQueueFullError("队列已满，请等待")

    async def fake_preprocess(video_bytes, filename):
        nonlocal preprocess_called
        preprocess_called = True
        return _fake_preprocessed(filename)

    monkeypatch.setattr("app.routers.mmaudio.check_comfy_queue_available", fake_precheck)
    monkeypatch.setattr("app.routers.mmaudio.preprocess_video", fake_preprocess)

    client = TestClient(app)
    resp = client.post(
        "/api/mmaudio/video-audio",
        files={"video": ("input.mp4", b"\x00\x00\x00\x18ftypmp42", "video/mp4")},
    )
    assert resp.status_code == 429
    assert preprocess_called is False
