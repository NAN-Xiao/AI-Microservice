import asyncio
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
)
from app.services.prompt_generator import (
    GeneratedPrompts,
    compute_shot_boundaries_from_rgb24,
    resolve_thinksound_prompts,
)
from app.services.video_preprocess import PreprocessedVideo


def _fake_preprocessed(filename: str = "input.mp4") -> PreprocessedVideo:
    return PreprocessedVideo(
        video_bytes=b"\x00\x00\x00\x18ftypmp42",
        filename=filename,
        original_size_bytes=100,
        processed_size_bytes=80,
        original_duration=6.0,
        target_duration=6.0,
        width=640,
        height=360,
        fps=25.0,
    )


def test_workflow_uses_full_thinksound_ckpt_and_injects_params():
    wf = copy.deepcopy(_load_workflow_template())
    assert wf["135"]["inputs"]["thinksound_model"] == "thinksound.ckpt"

    _inject_uploaded_video(wf, "thinksound/requests/req1/req1.mp4", target_duration=35.0)
    _inject_sampler_params(
        wf,
        caption="footsteps on gravel",
        cot_description="Crisp dry shoe crunches on loose gravel.",
        foley_by_shot=True,
        seed=99,
    )
    _inject_filename_prefix(wf, "thinksound/requests/req1/result")

    assert wf["91"]["inputs"]["video"] == "thinksound/requests/req1/req1.mp4"
    assert wf["91"]["inputs"]["frame_load_cap"] == 750
    assert wf["116"]["inputs"]["caption"] == "footsteps on gravel"
    assert wf["116"]["inputs"]["cot_description"] == "Crisp dry shoe crunches on loose gravel."
    assert wf["116"]["inputs"]["foley_by_shot"] is True
    assert wf["116"]["inputs"]["seed"] == 99
    assert wf["97"]["inputs"]["filename_prefix"] == "thinksound/requests/req1/result"


def test_shot_boundary_detector_splits_hard_cuts_and_ignores_flash():
    frame_bytes = 24 * 24 * 3
    dark = bytes([20]) * frame_bytes
    bright = bytes([220]) * frame_bytes
    flash = bytes([250]) * frame_bytes
    # 50 frames @ 25fps = 2.0s; hard cut at frame 25, 1-frame flash at frame 12
    frames = [dark] * 12 + [flash] + [dark] * 12 + [bright] * 25
    bounds = compute_shot_boundaries_from_rgb24(b"".join(frames), duration=2.0)
    assert bounds == [0, 25, 50]


def test_resolve_prompts_uses_llm_when_caption_not_given(monkeypatch):
    async def fake_extract(video_bytes, duration, detect_cuts):
        return [(0.0, 3.0), (3.0, 6.0)], [[b"jpg1"], [b"jpg2"]]

    async def fake_vlm(shot_ranges, shot_keyframes, user_hint):
        assert user_hint == "突出脚步声"
        return (
            "footsteps in hallway\n\nwooden door creaking open",
            "Steady leather shoe taps in a corridor.\n\nA dry wooden hinge creak followed by a latch click.",
        )

    monkeypatch.setattr("app.services.prompt_generator._extract_shots_and_keyframes", fake_extract)
    monkeypatch.setattr("app.services.prompt_generator._call_vlm_for_foley_prompts", fake_vlm)

    res = asyncio.run(
        resolve_thinksound_prompts(
            b"fake-video",
            6.0,
            prompt="突出脚步声",
            foley_by_shot=True,
        )
    )
    assert res.source == "llm"
    assert res.shot_count == 2
    assert "\n\n" in res.caption


def test_video_audio_api_end_to_end_and_precheck_429(monkeypatch):
    async def fake_precheck_ok():
        return None

    async def fake_preprocess(video_bytes, filename):
        return _fake_preprocessed("厨房切菜.mp4")

    async def fake_resolve(*args, **kwargs):
        return GeneratedPrompts(
            caption="chopping peppers",
            cot_description="Crisp knife taps on wooden board.",
            foley_by_shot=True,
            shot_count=1,
            source="llm",
        )

    async def fake_generate(*args, **kwargs):
        assert kwargs["caption"] == "chopping peppers"
        return b"\x00\x00\x00\x18ftypmp42", "厨房切菜_thinksound.mp4", "cleanup-token"

    async def fake_cleanup(token):
        return True

    monkeypatch.setattr("app.routers.thinksound.check_comfy_queue_available", fake_precheck_ok)
    monkeypatch.setattr("app.routers.thinksound.preprocess_video", fake_preprocess)
    monkeypatch.setattr("app.routers.thinksound.resolve_thinksound_prompts", fake_resolve)
    monkeypatch.setattr("app.routers.thinksound.generate_video_audio", fake_generate)
    monkeypatch.setattr("app.routers.thinksound.cleanup_by_token", fake_cleanup)

    client = TestClient(app)
    resp = client.post(
        "/api/thinksound/video-audio",
        files={"video": ("厨房切菜.mp4", b"\x00\x00\x00\x18ftypmp42", "video/mp4")},
        data={"prompt": "切菜声"},
    )
    assert resp.status_code == 200
    assert resp.headers["X-Audio-Engine"] == "thinksound"
    assert resp.headers["X-Prompt-Source"] == "llm"
    assert resp.headers["X-Shot-Count"] == "1"
    assert resp.headers["X-Audio-Prompt"] == "chopping%20peppers"
    assert resp.headers["X-Audio-Detail"] == "Crisp%20knife%20taps%20on%20wooden%20board."
    assert resp.headers["X-ThinkSound-Caption"] == "chopping%20peppers"
    assert resp.headers["content-disposition"] == (
        'attachment; filename="thinksound.mp4"; '
        "filename*=UTF-8''%E5%8E%A8%E6%88%BF%E5%88%87%E8%8F%9C_thinksound.mp4"
    )

    health_resp = client.get("/api/thinksound/health")
    assert health_resp.status_code == 200
    health_data = health_resp.json()["data"]
    assert "llm_enabled" in health_data
    assert "llm_model" in health_data

    async def fake_precheck_full():
        raise ComfyQueueFullError("队列已满，请等待")

    monkeypatch.setattr("app.routers.thinksound.check_comfy_queue_available", fake_precheck_full)
    resp_429 = client.post(
        "/api/thinksound/video-audio",
        files={"video": ("厨房切菜.mp4", b"\x00\x00\x00\x18ftypmp42", "video/mp4")},
    )
    assert resp_429.status_code == 429
    assert resp_429.json() == {"code": 429, "message": "队列已满，请等待", "data": None}


def test_unified_params_and_error_protocol(monkeypatch):
    assert settings.comfyui_max_queue_size == 0
    captured_resolve = {}

    async def fake_precheck():
        return None

    async def fake_preprocess(video_bytes, filename):
        return _fake_preprocessed(filename)

    async def fake_resolve(*args, **kwargs):
        captured_resolve.update(kwargs)
        return GeneratedPrompts(
            caption="footsteps",
            cot_description="Crisp steps.",
            foley_by_shot=False,
            shot_count=1,
            source="manual",
        )

    async def fake_timeout(*args, **kwargs):
        raise ComfyQueueTimeoutError("排队超时，请稍后重试")

    monkeypatch.setattr("app.routers.thinksound.check_comfy_queue_available", fake_precheck)
    monkeypatch.setattr("app.routers.thinksound.preprocess_video", fake_preprocess)
    monkeypatch.setattr("app.routers.thinksound.resolve_thinksound_prompts", fake_resolve)
    monkeypatch.setattr("app.routers.thinksound.generate_video_audio", fake_timeout)

    client = TestClient(app)

    # seed < 0 返回 400 + message
    resp_neg_seed = client.post(
        "/api/thinksound/video-audio",
        files={"video": ("input.mp4", b"\x00\x00\x00\x18ftypmp42", "video/mp4")},
        data={"seed": "-1"},
    )
    assert resp_neg_seed.status_code == 400
    assert resp_neg_seed.json() == {"code": 400, "message": "seed 不能为负数", "data": None}

    # 缺失 video 返回 422 + code/message/data
    resp_422 = client.post("/api/thinksound/video-audio")
    assert resp_422.status_code == 422
    assert resp_422.json()["code"] == 422
    assert resp_422.json()["message"]
    assert resp_422.json()["data"] is None

    # 传递 negative_prompt，且上游排队超时返回 504 + code/message/data
    resp_504 = client.post(
        "/api/thinksound/video-audio",
        files={"video": ("input.mp4", b"\x00\x00\x00\x18ftypmp42", "video/mp4")},
        data={"prompt": "footsteps", "negative_prompt": "music", "foley_by_shot": "false"},
    )
    assert captured_resolve["negative_prompt"] == "music"
    assert resp_504.status_code == 504
    assert resp_504.json() == {"code": 504, "message": "排队超时，请稍后重试", "data": None}
