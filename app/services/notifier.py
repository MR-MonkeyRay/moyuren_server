"""异步 webhook 通知、签名与每日发送状态。"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import tempfile
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

import httpx

from app.core.config import NotifyConfig, NotifyTrigger, WebhookConfig
from app.core.errors import StorageError, WebhookDeliveryError
from app.core.filelock import async_file_lock, run_in_thread_shielded
from app.core.fileutil import set_output_permissions
from app.core.metrics import record_notify
from app.core.network import create_async_client, safe_exception_for_log

# HTTPX 会记录完整请求 URL，包括路径中的机器人令牌。
_webhook_request: ContextVar[bool] = ContextVar("webhook_request", default=False)


class _WebhookLogFilter(logging.Filter):
    """在 Webhook 请求期间拦截 httpx/httpcore 日志，防止路径中的机器人令牌泄露。"""

    def filter(self, record: logging.LogRecord) -> bool:
        """处于 Webhook 请求上下文时丢弃底层 HTTP 日志。"""
        return not _webhook_request.get()


_http_log_filter = _WebhookLogFilter()
for _logger_name in (
    "httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2",
    "httpcore.proxy", "httpcore.socks",
):
    logging.getLogger(_logger_name).addFilter(_http_log_filter)


class WebhookNotifier:
    """向多平台推送日历图片通知，负责请求签名、凭据脱敏与跨进程按日去重。"""

    def __init__(
        self,
        config: NotifyConfig,
        cache_dir: Path,
        base_domain: str,
        logger: logging.Logger,
        http_client: httpx.AsyncClient | None = None,
        proxy_url: str | None = None,
    ) -> None:
        """使用共享 HTTP 客户端，或按需创建并自行管理客户端。"""
        self.config = config
        self._state_file = cache_dir / "notify_state.json"
        self._base_domain = base_domain.rstrip("/")
        self._logger = logger
        self._client = http_client
        self._owns_client = http_client is None
        self._proxy_url = proxy_url
        self._lock = asyncio.Lock()
        self._lock_file = cache_dir / ".notify_state.lock"
        self._state_mtime_ns = self._get_state_mtime_ns()
        self._state = self._read_state()

    def _get_state_mtime_ns(self) -> int | None:
        """返回状态文件的纳秒修改时间，文件不存在时返回 None。"""
        try:
            return self._state_file.stat().st_mtime_ns
        except OSError:
            return None

    def _sync_external_state(self) -> None:
        """当外部进程更新过状态文件时重新读取并合并已发送记录。"""
        current_mtime_ns = self._get_state_mtime_ns()
        if current_mtime_ns is None or current_mtime_ns == self._state_mtime_ns:
            return
        disk_state = self._read_state()
        self._state_mtime_ns = current_mtime_ns
        # 同日多进程增量合并各 webhook 已发模板；磁盘日期更新则直接切到新一天，更旧则忽略防回退
        if disk_state["date"] == self._state["date"]:
            for name, templates in disk_state["sent"].items():
                self._state["sent"].setdefault(name, {}).update(templates)
        elif disk_state["date"] > self._state["date"]:
            self._state = disk_state

    def _read_state(self) -> dict[str, Any]:
        """读取并校验磁盘上的发送去重状态文件；缺失、损坏或结构非法时返回空状态。"""
        try:
            state = json.loads(self._state_file.read_text(encoding="utf-8"))
            if not isinstance(state, dict) or not isinstance(state.get("date"), str):
                raise StorageError("Invalid notification state")
            sent = state.get("sent")
            if not isinstance(sent, dict) or not all(
                isinstance(name, str) and isinstance(templates, dict)
                and all(isinstance(template, str) and isinstance(updated, (int, float, str))
                        and not isinstance(updated, bool)
                        for template, updated in templates.items())
                for name, templates in sent.items()
            ):
                raise StorageError("Invalid notification sent state")
            return state
        except FileNotFoundError:
            # 首次启动尚无发送记录，属正常情况
            return {"date": "", "sent": {}}
        except (OSError, UnicodeError, ValueError, StorageError):
            self._logger.warning("Notification state missing or invalid; starting empty")
            return {"date": "", "sent": {}}

    def _save_state(self) -> None:
        """原子保存成功发送记录，不保留任何密钥。"""
        tmp_path: Path | None = None
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._state_file.parent,
                prefix=".notify_", suffix=".tmp", delete=False,
            ) as handle:
                tmp_path = Path(handle.name)
                json.dump(self._state, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            set_output_permissions(tmp_path)
            os.replace(tmp_path, self._state_file)
            self._state_mtime_ns = self._get_state_mtime_ns()
        except OSError as exc:
            raise StorageError("Failed to persist notification state") from exc
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    async def close(self) -> None:
        """仅关闭本服务自行管理的客户端。"""
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def notify(
        self,
        images: dict[str, str],
        data: dict[str, Any],
        trigger: NotifyTrigger = "manual",
    ) -> None:
        """按触发器、模板过滤与每日单次规则推送通知，内部捕获异常以免影响调用方。"""
        try:
            await self._notify(images, data, trigger)
        except Exception as exc:
            self._logger.warning("Notification processing failed: %s", type(exc).__name__)

    async def _notify(
        self, images: dict[str, str], data: dict[str, Any], trigger: NotifyTrigger,
    ) -> None:
        """在状态锁内检查发送条件并记录发送成功的消息。"""
        # 串行检查状态并加跨进程文件锁，避免多协程或多进程在同一天重复推送。
        async with self._lock, async_file_lock(self._lock_file, timeout=5.0):
            await asyncio.to_thread(self._sync_external_state)
            date = str(data["date"])
            if self._state["date"] != date:
                self._state = {"date": date, "sent": {}}
            for webhook in self.config.webhooks:
                for template, filename in images.items():
                    sent = self._state["sent"].get(webhook.name, {})
                    if (
                        not self.config.enabled
                        or trigger not in self.config.triggers
                        or (webhook.templates is not None and template not in webhook.templates)
                        or (self.config.once_per_day and template in sent)
                    ):
                        record_notify(webhook.name, "skipped")
                        continue
                    try:
                        image_url = f"{self._base_domain}/static/{filename}"
                        await self._deliver(webhook, template, image_url, data)
                    except Exception as exc:
                        record_notify(webhook.name, "failure")
                        self._log_failure(webhook, exc)
                        continue
                    record_notify(webhook.name, "success")
                    self._state["sent"].setdefault(webhook.name, {})[template] = data.get("updated_at", "")
                    # 每发成功一条立即在屏蔽线程中落盘，防止后续批次失败或协程取消导致重发或写盘竞争
                    try:
                        await run_in_thread_shielded(self._save_state)
                    except Exception as exc:
                        self._logger.warning(
                            "Notification state write failed: %s", safe_exception_for_log(exc)
                        )

    def _log_failure(self, webhook: WebhookConfig, exc: Exception) -> None:
        """记录脱敏后的推送失败日志（抹除 URL 路径/查询串、认证凭据、签名密钥及内嵌 Bot Token）。"""
        url = webhook.url.get_secret_value() if webhook.url else ""
        secret = webhook.secret.get_secret_value() if webhook.secret else ""
        status = (
            exc.response.status_code if isinstance(exc, httpx.HTTPStatusError)
            else exc.status_code if isinstance(exc, WebhookDeliveryError) else None
        )
        parts = urlsplit(url)
        path_values = [unquote(part) for part in parts.path.split("/") if part]
        sensitive_values = (
            url, secret, *path_values,
            # Telegram 路径形如 /bot<token>/sendPhoto，额外把去掉 "bot" 前缀的裸 token 加入脱敏列表
            *(part[3:] for part in path_values if part.startswith("bot") and len(part) > 3),
            *(value for _, value in parse_qsl(parts.query)),
            parts.username or "", parts.password or "",
        )
        self._logger.warning(
            "Notification failed webhook=%s type=%s status=%s: %s",
            webhook.name, webhook.type, status,
            safe_exception_for_log(exc, url, secret, sensitive_values=sensitive_values),
        )

    def _payload(
        self, webhook: WebhookConfig, template: str, image_url: str, data: dict[str, Any],
    ) -> tuple[str, dict[str, Any], dict[str, str]]:
        """组装各平台请求 URL、消息体与请求头（飞书/钉钉在此附带签名，generic 仅写入时间戳头）。"""
        url = webhook.url.get_secret_value() if webhook.url else ""
        secret = webhook.secret.get_secret_value() if webhook.secret else ""
        date = str(data["date"])
        title = f"摸鱼日历 {date} {data.get('weekday', '')}".strip()
        description = str(data.get("lunar_date", ""))
        if data.get("is_stale", False):
            description += "\n部分数据为缓存（非当日数据）"
        caption = f"{title}\n{description}".strip()
        headers = {"Content-Type": "application/json"}
        payload: dict[str, Any]
        if webhook.type == "wecom":
            payload = {"msgtype": "news", "news": {"articles": [{
                "title": title, "description": caption, "url": image_url, "picurl": image_url,
            }]}}
        elif webhook.type == "feishu":
            payload = {"msg_type": "post", "content": {"post": {"zh_cn": {
                "title": title, "content": [[
                    {"tag": "text", "text": description},
                    {"tag": "a", "text": "查看日历", "href": image_url},
                ]],
            }}}}
            if secret:
                timestamp = str(int(time.time()))
                payload.update(timestamp=timestamp, sign=base64.b64encode(hmac.new(
                    f"{timestamp}\n{secret}".encode(), b"", hashlib.sha256,
                ).digest()).decode())
        elif webhook.type == "dingtalk":
            payload = {"msgtype": "markdown", "markdown": {
                "title": title, "text": f"### {title}\n![]({image_url})\n{description}",
            }}
            if secret:
                timestamp = str(int(time.time() * 1000))
                sign = base64.b64encode(hmac.new(
                    secret.encode(), f"{timestamp}\n{secret}".encode(), hashlib.sha256,
                ).digest()).decode()
                parts = urlsplit(url)
                query = list(parse_qsl(parts.query, keep_blank_values=True))
                query.extend((("timestamp", timestamp), ("sign", sign)))
                url = urlunsplit(parts._replace(query=urlencode(query)))
        elif webhook.type == "telegram":
            parts = urlsplit(url)
            url = urlunsplit(parts._replace(path=parts.path.rstrip("/") + "/sendPhoto"))
            payload = {"chat_id": webhook.chat_id, "photo": image_url, "caption": caption}
        else:
            payload = {
                "event": "moyuren.generated", "date": date, "template": template,
                "image_url": image_url, "updated_at": data.get("updated_at"),
                "is_stale": bool(data.get("is_stale", False)),
            }
            if secret:
                headers["X-Moyuren-Timestamp"] = str(int(time.time()))
        return url, payload, headers

    async def _deliver(
        self, webhook: WebhookConfig, template: str, image_url: str, data: dict[str, Any],
    ) -> None:
        """网络或 5xx 错误重试一次；平台返回业务失败时不重试。"""
        if self._client is None:
            self._client = create_async_client(proxy_url=self._proxy_url)
        for attempt in range(2):
            # 每次尝试重新组装 payload 与 URL，刷新签名时间戳并避免钉钉重试时重复拼接 query 参数
            url, payload, headers = self._payload(webhook, template, image_url, data)
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if webhook.type == "generic" and webhook.secret:
                # 签名覆盖 "<timestamp>.<body>"，接收方可据时间戳拒绝重放
                signed = headers["X-Moyuren-Timestamp"].encode() + b"." + body
                signature = hmac.new(webhook.secret.get_secret_value().encode(), signed, hashlib.sha256)
                headers["X-Moyuren-Signature"] = f"sha256={signature.hexdigest()}"
            try:
                token = _webhook_request.set(True)
                try:
                    response = await self._client.post(
                        url, content=body, headers=headers,
                        timeout=httpx.Timeout(self.config.timeout_sec), follow_redirects=False,
                    )
                finally:
                    _webhook_request.reset(token)
                if response.status_code >= 500 and attempt == 0:
                    await asyncio.sleep(0.1)
                    continue
                if not response.is_success:
                    raise WebhookDeliveryError("Webhook HTTP response rejected", response.status_code)
                if webhook.type != "generic":
                    try:
                        result = response.json()
                    except (ValueError, UnicodeError) as exc:
                        raise WebhookDeliveryError(
                            "Invalid webhook provider response", response.status_code,
                        ) from exc
                    field = "ok" if webhook.type == "telegram" else (
                        "code" if webhook.type == "feishu" else "errcode"
                    )
                    success = result.get(field) if isinstance(result, dict) else None
                    if (webhook.type == "telegram" and success is not True) or (
                        webhook.type != "telegram" and (type(success) is not int or success != 0)
                    ):
                        # 平台错误文本可能回显凭据，禁止写入日志。
                        raise WebhookDeliveryError("Webhook provider rejected the message", response.status_code)
                return
            except httpx.TransportError:
                if attempt != 0:
                    raise
                await asyncio.sleep(0.1)
