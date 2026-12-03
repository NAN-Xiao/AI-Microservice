"""
ThinkSound 配置。
加载顺序：
1. settings.yaml（可通过 THINKSOUND_CONFIG 指定）
2. 环境变量覆盖
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent

_LOCAL_PATH = Path(os.environ.get("THINKSOUND_CONFIG", str(PROJECT_ROOT / "settings.yaml")))


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    with path.open(encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return data if isinstance(data, dict) else {}


def _load_file_config() -> dict[str, Any]:
    return _load_yaml(_LOCAL_PATH)


def _section_get(cfg: dict[str, Any], section: str, key: str, default: Any) -> Any:
    sec = cfg.get(section) or {}
    return sec.get(key, default) if isinstance(sec, dict) else default


def _from_env(key: str, file_val: Any, cast=str) -> Any:
    if key not in os.environ:
        if cast is int:
            return int(file_val)
        if cast is float:
            return float(file_val)
        if file_val is None:
            return ""
        return str(file_val)
    raw = os.environ[key]
    if cast is int:
        return int(raw)
    if cast is float:
        return float(raw)
    return raw


def _env_bool(key: str, file_val: Any) -> bool:
    raw = os.environ.get(key)
    if raw is None:
        return bool(file_val)
    return raw.lower() in ("1", "true", "yes", "on")


def _build_settings() -> "Settings":
    c = _load_file_config()

    return Settings(
        host=_from_env("HOST", _section_get(c, "server", "host", "127.0.0.1")),
        port=_from_env("PORT", _section_get(c, "server", "port", 9008), int),
        debug=_env_bool("DEBUG", _section_get(c, "server", "debug", False)),
        log_to_file=_env_bool("LOG_TO_FILE", _section_get(c, "server", "log_to_file", True)),
        service_name=str(_section_get(c, "service", "name", "thinksound")),
        comfyui_base_url=str(
            _from_env("COMFYUI_BASE_URL", _section_get(c, "comfyui", "base_url", ""))
        ).rstrip("/"),
        comfyui_timeout=_from_env(
            "COMFYUI_TIMEOUT",
            _section_get(c, "comfyui", "timeout_seconds", 900),
            int,
        ),
        comfyui_poll_interval=_from_env(
            "COMFYUI_POLL_INTERVAL",
            _section_get(c, "comfyui", "poll_interval_seconds", 1),
            float,
        ),
        comfyui_concurrency=_from_env(
            "COMFYUI_CONCURRENCY",
            _section_get(c, "comfyui", "concurrency", 0),
            int,
        ),
        comfyui_max_queue_size=_from_env(
            "COMFYUI_MAX_QUEUE_SIZE",
            _section_get(c, "comfyui", "max_queue_size", 10),
            int,
        ),
        workflow_path=str(
            _from_env(
                "COMFYUI_WORKFLOW_PATH",
                _section_get(c, "comfyui", "workflow_path", "resources/workflow.json"),
            )
        ),
        workflow_input_node_id=str(
            _from_env("COMFYUI_WORKFLOW_INPUT_NODE_ID", _section_get(c, "comfyui", "workflow_input_node_id", "91"))
        ),
        workflow_input_field=str(
            _from_env("COMFYUI_WORKFLOW_INPUT_FIELD", _section_get(c, "comfyui", "workflow_input_field", "video"))
        ),
        workflow_sampler_node_id=str(
            _from_env("COMFYUI_WORKFLOW_SAMPLER_NODE_ID", _section_get(c, "comfyui", "workflow_sampler_node_id", "116"))
        ),
        workflow_save_node_id=str(
            _from_env("COMFYUI_WORKFLOW_SAVE_NODE_ID", _section_get(c, "comfyui", "workflow_save_node_id", "97"))
        ),
        comfyui_client_id=str(
            _from_env("COMFYUI_CLIENT_ID", _section_get(c, "comfyui", "client_id", ""))
        ),
        llm_enabled=_env_bool("LLM_ENABLED", _section_get(c, "llm", "enabled", True)),
        llm_api_url=str(
            _from_env("LLM_API_URL", _section_get(c, "llm", "api_url", ""))
        ).rstrip("/"),
        llm_api_key=str(
            _from_env("LLM_API_KEY", _section_get(c, "llm", "api_key", ""))
        ),
        llm_model=str(
            _from_env("LLM_MODEL", _section_get(c, "llm", "model", "qwen3.5-plus"))
        ),
        llm_timeout=_from_env(
            "LLM_TIMEOUT",
            _section_get(c, "llm", "timeout_seconds", 60),
            int,
        ),
        video_max_duration=_from_env(
            "VIDEO_MAX_DURATION_SECONDS",
            _section_get(c, "video", "max_duration_seconds", 30.0),
            float,
        ),
        video_max_dimension=_from_env(
            "VIDEO_MAX_DIMENSION",
            _section_get(c, "video", "max_dimension", 1280),
            int,
        ),
        video_max_fps=_from_env(
            "VIDEO_MAX_FPS",
            _section_get(c, "video", "max_fps", 30.0),
            float,
        ),
        video_crf=_from_env(
            "VIDEO_CRF",
            _section_get(c, "video", "crf", 23),
            int,
        ),
        video_preset=str(
            _from_env("VIDEO_PRESET", _section_get(c, "video", "preset", "veryfast"))
        ),
        video_preprocess_concurrency=_from_env(
            "VIDEO_PREPROCESS_CONCURRENCY",
            _section_get(c, "video", "preprocess_concurrency", 2),
            int,
        ),
        video_preprocess_timeout=_from_env(
            "VIDEO_PREPROCESS_TIMEOUT",
            _section_get(c, "video", "preprocess_timeout_seconds", 180),
            int,
        ),
        nacos_enabled=str(_from_env("NACOS_ENABLED", _section_get(c, "nacos", "enabled", "true"))),
        nacos_server_addr=_from_env("NACOS_SERVER_ADDR", _section_get(c, "nacos", "server_addr", "127.0.0.1:8848")),
        nacos_service_name=_from_env("NACOS_SERVICE_NAME", _section_get(c, "nacos", "service_name", "thinksound-service")),
        nacos_namespace=_from_env("NACOS_NAMESPACE", _section_get(c, "nacos", "namespace", "")),
        nacos_group=_from_env("NACOS_GROUP", _section_get(c, "nacos", "group", "DEFAULT_GROUP")),
        nacos_username=_from_env("NACOS_USERNAME", _section_get(c, "nacos", "username", "nacos")),
        nacos_password=_from_env("NACOS_PASSWORD", _section_get(c, "nacos", "password", "nacos")),
    )


@dataclass
class Settings:
    host: str
    port: int
    debug: bool
    log_to_file: bool
    service_name: str
    comfyui_base_url: str
    comfyui_timeout: int
    comfyui_poll_interval: float
    comfyui_concurrency: int
    comfyui_max_queue_size: int
    workflow_path: str
    workflow_input_node_id: str
    workflow_input_field: str
    workflow_sampler_node_id: str
    workflow_save_node_id: str
    comfyui_client_id: str
    llm_enabled: bool
    llm_api_url: str
    llm_api_key: str
    llm_model: str
    llm_timeout: int
    video_max_duration: float
    video_max_dimension: int
    video_max_fps: float
    video_crf: int
    video_preset: str
    video_preprocess_concurrency: int
    video_preprocess_timeout: int
    nacos_enabled: str
    nacos_server_addr: str
    nacos_service_name: str
    nacos_namespace: str
    nacos_group: str
    nacos_username: str
    nacos_password: str


settings = _build_settings()
