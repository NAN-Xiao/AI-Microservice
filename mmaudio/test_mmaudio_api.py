import copy

from fastapi.testclient import TestClient

from app.main import app
from app.services.comfy_client import (
    ComfyQueueFullError,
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
    _inject_uploaded_video(wf, "mmaudio/requests/req1/req1.mp4")
    _inject_sampler_params(wf, prompt="footsteps", negative_prompt="music", seed=42)
    _inject_filename_prefix(wf, "mmaudio/requests/req1/result")

    assert wf["91"]["inputs"]["video"] == "mmaudio/requests/req1/req1.mp4"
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
    assert captured == {"prompt": "sword clash", "negative_prompt": "bgm", "seed": 123}
    assert resp.headers["content-disposition"] == (
        'attachment; filename="mmaudio.mp4"; '
        "filename*=UTF-8''%E6%89%93%E6%88%8F%E7%89%87%E6%AE%B5_mmaudio.mp4"
    )
    assert client.get("/api/mmaudio/health/live").status_code == 200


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
