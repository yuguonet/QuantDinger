"""Claude Desktop 第三方推理模式专用的本地模型名映射代理。

设计点：
- Claude Desktop 第三方模式强制 inferenceModels[].name 为 Anthropic 风格名，
  而天翼网关只接受自有模型名（Xing* / TeleChat*），两侧规则冲突，故在此做请求时改写。
- 凭据不落新副本：每次启动从 ~/.claude/settings.json 的 env 段读取，
  与 Claude Code CLI 共用同一个 Key 源，避免明文扩散。
- 流式响应用 requests stream=True 逐块透传，不缓存、不重组 SSE 事件。
- 只监听 127.0.0.1，不对局域网暴露。

易错点：
- 桌面版把 inferenceGatewayBaseUrl 与 '/v1/messages' 拼接，故路由必须严格匹配 /v1/*。
- 天翼网关拒绝 Anthropic 风格名（403 套餐不支持），映射必须在转发前完成。
- 不要在本文件写死 API Key 或端口；端口可用 QD_CLAUDE_GATEWAY_PORT 覆盖。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Iterator

import requests
from flask import Flask, Response, jsonify, request, stream_with_context

_SETTINGS_PATH = Path.home() / ".claude" / "settings.json"
_PORT = int(os.environ.get("QD_CLAUDE_GATEWAY_PORT", "15723"))
_TIMEOUT = (10, 300)

_MODEL_MAP: dict[str, str] = {
    "claude-sonnet-4-5": os.environ.get("QD_MAP_SONNET", "Xing4.1-Preview"),
    "claude-opus-4-1": os.environ.get("QD_MAP_OPUS", "TeleChat3-438B-A24B"),
    "claude-haiku-4-5": os.environ.get("QD_MAP_HAIKU", "Xing4.0-29B-A4B"),
}
_FALLBACK_MODEL = os.environ.get("QD_MAP_FALLBACK", "Xing4.1-Preview")


def _load_upstream() -> tuple[str, str]:
    data = json.loads(_SETTINGS_PATH.read_text(encoding="utf-8"))
    env = data.get("env", {})
    base = str(env.get("ANTHROPIC_BASE_URL", "")).rstrip("/")
    token = str(env.get("ANTHROPIC_AUTH_TOKEN", ""))
    if not base or not token:
        raise RuntimeError("settings.json 缺少 ANTHROPIC_BASE_URL / ANTHROPIC_AUTH_TOKEN")
    return base, token


_BASE_URL, _TOKEN = _load_upstream()
app = Flask(__name__)


def _map_model(name: str) -> str:
    if not name:
        return _FALLBACK_MODEL
    if name in _MODEL_MAP:
        return _MODEL_MAP[name]
    lowered = name.lower()
    if "opus" in lowered:
        return _MODEL_MAP["claude-opus-4-1"]
    if "haiku" in lowered:
        return _MODEL_MAP["claude-haiku-4-5"]
    return _MODEL_MAP["claude-sonnet-4-5"] if "claude" in lowered else _FALLBACK_MODEL


def _upstream_headers() -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {_TOKEN}",
        "anthropic-version": request.headers.get("anthropic-version", "2023-06-01"),
    }


def _iter_stream(response: requests.Response) -> Iterator[bytes]:
    try:
        for chunk in response.iter_content(chunk_size=4096):
            if chunk:
                yield chunk
    finally:
        response.close()


@app.route("/health", methods=["GET"])
def _health() -> Response:
    return jsonify({"ok": True, "upstream": _BASE_URL, "models": _MODEL_MAP})


@app.route("/api/hello", methods=["GET", "HEAD"])
def _hello() -> Response:
    return Response(status=200)


@app.route("/v1/models", methods=["GET"])
def _models() -> Response:
    data = [
        {"id": alias, "object": "model", "display_name": real, "type": "model"}
        for alias, real in _MODEL_MAP.items()
    ]
    return jsonify({"data": data})


@app.route("/v1/messages", methods=["POST"])
def _messages() -> Response:
    payload = request.get_json(silent=True) or {}
    original = payload.get("model", "")
    payload["model"] = _map_model(original)
    app.logger.info("model mapped: %s -> %s", original, payload["model"])
    stream = bool(payload.get("stream"))
    try:
        upstream = requests.post(
            f"{_BASE_URL}/v1/messages",
            json=payload,
            headers=_upstream_headers(),
            stream=stream,
            timeout=_TIMEOUT,
        )
    except requests.RequestException as exc:
        app.logger.error("upstream request failed: %s", type(exc).__name__)
        return Response(
            json.dumps({"type": "error", "error": {"type": "api_error", "message": "upstream unavailable"}}),
            status=502,
            content_type="application/json",
        )
    if stream:
        return Response(
            stream_with_context(_iter_stream(upstream)),
            status=upstream.status_code,
            content_type="text/event-stream",
        )
    return Response(
        upstream.content,
        status=upstream.status_code,
        content_type=upstream.headers.get("Content-Type", "application/json"),
    )


@app.route("/v1/messages/count_tokens", methods=["POST"])
def _count_tokens() -> Response:
    payload = request.get_json(silent=True) or {}
    payload["model"] = _map_model(payload.get("model", ""))
    try:
        upstream = requests.post(
            f"{_BASE_URL}/v1/messages/count_tokens",
            json=payload,
            headers=_upstream_headers(),
            timeout=_TIMEOUT,
        )
    except requests.RequestException:
        return Response(json.dumps({"input_tokens": 0}), status=200, content_type="application/json")
    return Response(upstream.content, status=upstream.status_code, content_type="application/json")


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=_PORT, threaded=True)
