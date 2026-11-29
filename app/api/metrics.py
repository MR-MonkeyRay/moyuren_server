"""Prometheus 指标端点。"""

import hmac

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.core.errors import ErrorCode, error_response, get_http_status
from app.core.metrics import registry

router = APIRouter()


@router.api_route("/metrics", methods=["GET", "HEAD"], include_in_schema=False)
async def metrics(request: Request) -> Response:
    """导出进程内 Prometheus 指标（支持常量时间 Bearer 鉴权与 HEAD 探测；未启用时返回 404）。"""
    config = getattr(request.app.state, "config", None)
    if config is None or not config.metrics.enabled:
        raise HTTPException(status_code=404, detail="Not Found")

    expected_token = getattr(config.metrics, "auth_token", "")
    if expected_token:
        auth_header = request.headers.get("authorization", "")
        token = auth_header[7:] if auth_header.startswith("Bearer ") else ""
        if not token or not hmac.compare_digest(
            token.encode("utf-8"), expected_token.encode("utf-8")
        ):
            return JSONResponse(
                content=error_response(
                    ErrorCode.AUTH_UNAUTHORIZED, "无效的指标访问凭证"
                ),
                status_code=get_http_status(ErrorCode.AUTH_UNAUTHORIZED),
                headers={"Cache-Control": "no-store", "WWW-Authenticate": "Bearer"},
            )

    payload = generate_latest(registry)
    headers = {
        "Content-Type": CONTENT_TYPE_LATEST,
        "Cache-Control": "no-store",
        "Content-Length": str(len(payload)),
    }
    if request.method == "HEAD":
        return Response(status_code=200, headers=headers)
    return Response(content=payload, headers=headers)
