"""Flask Webhook 服务入口。"""

import atexit
import hmac
import logging
import os
import re

from flask import Flask, jsonify, request

from app.config import Settings, load_fields
from app.notifications import DeliveryFailure, RECORD_NOTIFICATION_EVENTS, notify_record, send_error
from app.feishu import FeishuClient
from app.dispatch import Dispatcher
from app.task_logging import configure_logging

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None, dispatcher=None) -> Flask:
    """功能说明：创建应用。参数 settings：可选运行配置；dispatcher：可选后台处理器。返回值：Flask 应用。"""
    settings = settings or Settings.from_env()
    configure_logging()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    load_fields(settings.fields_path)
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
    mode = os.getenv("DESIGN_DISPATCH_MODE", "live")
    if mode == "standby":
        # 在创建任务队列、注册通知处理器或启动长连接之前返回。
        @app.get("/health")
        def standby_health():
            return jsonify(status="ok", mode="standby")

        @app.post("/webhook/task")
        @app.post("/webhook/notify")
        def unavailable():
            return jsonify(error="standby"), 503

        return app
    if mode != "live":
        raise ValueError("DESIGN_DISPATCH_MODE 必须是 standby 或 live")
    owned = dispatcher is None
    dispatcher = dispatcher or Dispatcher(settings)
    app.extensions["dispatcher"] = dispatcher
    if owned:
        atexit.register(dispatcher.close)
        if os.getenv("VISUAL_SYNC_ENABLED") == "1":
            from app.visual_sync import start_visual_sync
            try:
                atexit.register(start_visual_sync(settings))
            except Exception as exc:
                send_error("", "启动视觉群同步", exc, FeishuClient(settings), "视觉共享群同步", visual=True)
                raise

    @app.get("/health")
    def health():
        """返回进程存活状态，不代表飞书或模型已连接成功。"""
        return jsonify(status="ok")

    @app.post("/webhook/task")
    def webhook():
        """功能说明：鉴权并接收任务。参数：无，读取当前 HTTP 请求。返回值：JSON 回执及状态码。"""
        provided = request.headers.get("X-Webhook-Token", "")
        if not hmac.compare_digest(provided.encode(), settings.webhook_token.encode()):
            logger.warning("Webhook 鉴权失败")
            return jsonify(error="unauthorized"), 401
        payload = request.get_json(silent=True)
        record_id = payload.get("record_id") if isinstance(payload, dict) else None
        if not isinstance(record_id, str) or not re.fullmatch(r"rec[A-Za-z0-9]{1,125}", record_id):
            return jsonify(error="record_id 必须是有效的飞书记录 ID"), 400
        try:
            accepted = dispatcher.submit(record_id)
        except (ValueError, RuntimeError) as exc:
            logger.exception("任务接收失败：record_id=%s", record_id)
            send_error(record_id, "接收需求", exc, FeishuClient(settings))
            return jsonify(error="服务配置异常或繁忙，请查看日志后重试"), 503
        return jsonify(status="accepted" if accepted else "duplicate", record_id=record_id), (202 if accepted else 200)

    @app.post("/webhook/notify")
    def notify():
        """功能说明：验证自动化请求并同步发送流程通知。参数：无，读取请求 JSON。返回值：发送状态与 HTTP 状态码，失败可使用相同事件重试。"""
        provided = request.headers.get("X-Webhook-Token", "")
        if not hmac.compare_digest(provided.encode(), settings.webhook_token.encode()):
            return jsonify(error="unauthorized"), 401
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify(error="请求体必须为 JSON 对象"), 400
        record_id, event = payload.get("record_id"), payload.get("event")
        if not isinstance(record_id, str) or not re.fullmatch(r"rec[A-Za-z0-9]{1,125}", record_id):
            return jsonify(error="record_id 无效"), 400
        if not isinstance(event, str) or event not in RECORD_NOTIFICATION_EVENTS:
            return jsonify(error="event 无效"), 400
        try:
            status = notify_record(record_id, event, load_fields(settings.fields_path), FeishuClient(settings))
            if status in {"skipped", "disabled"}:
                reason = "未满足发送条件" if status == "skipped" else "通知未启用"
                logger.info("[需求] 已跳过（%s） 事件=%s record=%s", reason, event, record_id)
            return jsonify(status=status, record_id=record_id, event=event)
        except Exception as exc:
            if not isinstance(exc, DeliveryFailure):
                logger.exception("[需求] 流程通知失败 事件=%s record=%s", event, record_id)
            stage = {"leader_confirmed": "组长确认通知", "assignee_confirmed": "负责人确认通知",
                     "deadline_reminder": "截止日期提醒"}[event]
            send_error(record_id, stage, exc, FeishuClient(settings))
            return jsonify(error="通知失败，请查看日志并重试"), 503

    logger.info("Flask 服务初始化完成")
    return app
