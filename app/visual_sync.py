"""视觉共享群消息解析、数据包归属匹配与同步。"""

import argparse
import json
import logging
import multiprocessing
import re
import sqlite3
import threading
import time
import uuid
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime
import unicodedata
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from app.config import ROOT, Settings
from app.feishu import FeishuClient
from app.notifications import alert_open_id, deliver as deliver_notice, escape_text, load_notifications, send_error
from app.recommendation import product_owner, user_ids
from app.rules import plain
from app.visual_state import check_progress, postgres, uses_postgres

logger = logging.getLogger(__name__)
ZONE = ZoneInfo("Asia/Shanghai")
RETRY_DELAYS = (30, 60, 120, 240)
MAX_ATTEMPTS = len(RETRY_DELAYS) + 1


def retry_at(attempt):
    """根据当前尝试次数计算下次执行时间；次数用尽时返回空值。"""
    return time.time() + RETRY_DELAYS[attempt - 1] if attempt < MAX_ATTEMPTS else None


def retry_result(attempt):
    """返回该次失败后的重试安排，供日志使用。"""
    return f"{RETRY_DELAYS[attempt - 1]} 秒后重试" if attempt < MAX_ATTEMPTS else "停止自动重试"


def query(db, sql, args):
    """两种后端共用参数化 SQL。这里的问号只表示绑定参数。"""
    if not isinstance(db, sqlite3.Connection):
        sql = sql.replace("?", "%s")
    return db.execute(sql, args)


def claim_attempt(db, key, previous, *, registering):
    """预占一次尝试。参数 db：状态库；key：任务标识；previous：该环节已有次数；registering：是否正在登记。返回值：是否取得执行权。"""
    column = "register_attempts" if registering else "notify_attempts"
    phase = "record IS NULL" if registering else "record IS NOT NULL"
    # 提前落盘，使进程在等待外部回执时退出也会保留重试间隔和上限。
    updated = query(db, f"UPDATE jobs SET {column}={column}+1, retry_at=? WHERE id=? AND {phase} "
                         f"AND sent=0 AND {column}=? AND retry_at<=?",
                         (retry_at(previous + 1), key, previous, time.time())).rowcount
    db.commit()
    return bool(updated)


def listen_visual_events(settings, on_message, on_connected):
    """通过服务端 SDK 订阅群消息。参数 settings：飞书应用和目标群配置；on_message：接收目标群消息 ID 的回调；on_connected：首次连接或重连成功后的补读回调。返回值：无，持续监听。"""
    import lark_oapi as lark

    def received(data):
        """筛选目标群的人员消息，并通知读取线程。"""
        event = data.event
        if event.message.chat_id == settings.visual_sync_chat_id and event.sender.sender_type == "user":
            on_message(event.message.message_id)

    def ignore(_data):
        """已读和表情事件只向飞书确认接收。"""

    handler = (lark.EventDispatcherHandler.builder("", "")
               .register_p2_im_message_receive_v1(received)
               .register_p2_im_message_message_read_v1(ignore)
               .register_p2_im_message_reaction_created_v1(ignore)
               .register_p2_im_message_reaction_deleted_v1(ignore)
               .build())

    class VisualEventClient(lark.ws.Client):
        async def _connect(self):
            """握手成功后触发补读，覆盖 SDK 的首次连接与内部自动重连。"""
            await super()._connect()
            on_connected()

    client = VisualEventClient(settings.app_id, settings.app_secret, event_handler=handler,
                               log_level=lark.LogLevel.WARNING)
    client.start()


def _event_worker(settings, wake, stop):
    """在独立进程运行阻塞式 SDK。参数 settings：应用配置；wake：唤醒同步信号；stop：退出信号。返回值：无。"""
    logging.basicConfig(level=logging.INFO)

    def notify(message_id):
        """记录事件并唤醒处理线程。"""
        logger.info("收到视觉群消息事件 %s", message_id)
        wake.set()

    def connected():
        """连接就绪后唤醒读取线程，补回连接建立之前的消息。"""
        logger.info("视觉群长连接已就绪，准备补读")
        wake.set()

    incident = str(uuid.uuid4())
    while not stop.is_set():
        try:
            listen_visual_events(settings, notify, connected)
            incident = str(uuid.uuid4())
        except Exception as exc:
            send_error("", "群消息长连接", exc, FeishuClient(settings), "视觉共享群监听", visual=True, incident=incident)
            logger.warning("视觉群长连接中断（%s），30 秒后重连", type(exc).__name__)
        stop.wait(30)


def message_link(message):
    """根据飞书返回的链接或群聊、话题中的消息位置生成原消息链接。"""
    if message.get("message_app_link"):
        return message["message_app_link"]
    chat = message.get("chat_id")
    if not chat:
        return None
    thread = message.get("thread_id")
    position = message.get("thread_message_position")
    if thread and str(position).isdecimal():
        params = dict(openchatid=chat, openthreadid=thread, open_chat_id=chat,
                      open_thread_id=thread, thread_position=position)
        return "https://applink.feishu.cn/client/thread/open?" + urlencode(params)
    position = message.get("message_position")
    if str(position).isdecimal():
        return "https://applink.feishu.cn/client/chat/open?" + urlencode(dict(openChatId=chat, position=position))
    return None


def message_text(message, *, include_mentions=True):
    """功能说明：还原消息的可读正文。参数 message：群消息；include_mentions：是否还原人员提及。返回值：消息文字、链接和原有分段。"""
    body = json.loads(message["body"]["content"])
    mentions = {item["key"]: ("@" + item["name"] if include_mentions else "") for item in message.get("mentions", [])}
    if message["msg_type"] == "text":
        text = re.sub(r"@_user_\d+", lambda m: mentions.get(m[0], m[0]), body["text"])
        # 飞书粘贴的段落有时以 HTML 文本返回，路径不能吞掉下一段的货号。
        if re.search(r"(?i)<p>.*?</p>", text, re.S):
            text = re.sub(r"(?i)</p>\s*<p>|<br\s*/?>", "\n", text)
            text = re.sub(r"(?i)</?p>", "", text)
        return text
    lines = [body["title"]] if body.get("title") else []
    for paragraph in body.get("content", body.get("content_v2", [])):
        pieces = []
        for node in paragraph:
            if node["tag"] == "at":
                if include_mentions:
                    pieces.append(mentions.get(node.get("user_id"), "@" + node.get("user_name", "")))
            elif node["tag"] == "a" and node.get("href") != node.get("text"):
                pieces.append(f"{node.get('text', '')} {node.get('href', '')}")
            else:
                pieces.append(node.get("text", ""))
        lines.append("".join(pieces))
    return "\n".join(lines).strip("\n")


def message_image_keys(message):
    """按群消息原始顺序读取图片键，并合并同一张图片的重复引用。"""
    body = json.loads(message["body"]["content"])
    paragraphs = body.get("content", body.get("content_v2", [])) if message["msg_type"] == "post" else []
    return list(dict.fromkeys(node["image_key"] for paragraph in paragraphs for node in paragraph
                              if node.get("tag") == "img" and node.get("image_key")))


def demand_type(text, config):
    """根据本款发布说明判定上新或优化。"""
    if re.search(config["negative_pattern"], text):
        return ""
    if re.search(config["change_pattern"], text):
        return "优化"
    if re.search(config["new_pattern"], text):
        return "上新"
    return ""


def directory_change(text, config):
    """只认路径外的修改说明，避免把文件夹名中的「修改」当成通知。"""
    # 仅将口语写法归一到现有规则，原文仍原样入表。
    text = text.replace("加了赠品", "加赠品")
    text = re.sub(r"(?<!增)加了?备注", "增加备注", text)
    # 支持路径后同一行的「详情页已修改」等说明，普通目录名可含空格。
    path = (r"(?im)(?<![a-z0-9])(?:[a-z]:[\\/]|\\\\|smb://)\S[^\n]*?"
            r"(?=$|[ \t]+(?:主图|详情页?|图片|文案|数据包)?已(?:经)?(?:" + config["change_pattern"] + "))")
    description, paths = re.subn(path, "", text)
    if not paths or demand_type(description, config) != "优化":
        return False
    negative = (r"(?:(?:不用|无需|不需要|不要|先别|暂不|取消|不必).{0,8}|(?:不|未|没|没有)\s*)"
                r"(?:" + config["change_pattern"] + ")")
    return not re.search(r"[?？吗]|是否|么\s*$|" + negative, description)


def products(text, config):
    """功能说明：按商品段落提取独立款及组合。参数 text：消息正文；config：匹配规则。返回值：货号、品名及需求类型序列。"""
    sections = []
    header = []
    pattern = re.compile(config["code_pattern"])
    lines = []
    for line in text.splitlines():
        line = re.split(r"[A-Za-z]:[\\/]|\\\\|https?://|@", line, maxsplit=1)[0].strip()
        # 文案中的国标号如 GB/T18830-2009 不能拆成 T18830 款。
        line = re.sub(r"(?i)(?<![a-z0-9])GB\s*[/／]\s*T\s*\d{4,}(?:[-—]\d{4})?", "", line).strip()
        if not line:
            continue
        positions = list(pattern.finditer(line))
        start = 0
        for previous, following in zip(positions, positions[1:]):
            between = line[previous.end():following.start()].strip(" -、，,；;")
            if between and "+" not in between and "＋" not in between:
                lines.append(line[start:following.start()])
                start = following.start()
        lines.append(line[start:])
    for line in lines:
        codes = list(dict.fromkeys(x.upper() for x in pattern.findall(line)))
        if codes:
            title = pattern.sub("", line).strip(" -、+，:：")
            # 商品标题和操作说明常在同一行，以空白、业务动作或括注分隔。
            cut = re.search(r"\s{2,}|[（(](?:公司级别|检测报告未出)|数据包|(?:主图|详情页?|模特图|文案|充绒量|数据成分|检测报告)(?=.{0,12}(?:" + config["change_pattern"] + r"))|"
                            + config["new_pattern"] + "|" + config["change_pattern"], title)
            name = (title[:cut.start()] if cut else title).strip(" -、+，:：\\（(")
            sections.append((codes, name, [line]))
        elif sections:
            sections[-1][2].append(line)
        else:
            header.append(line)
    seen = set()
    for codes, name, lines in sections:
        key = (" ".join(codes), name)
        if key not in seen:
            seen.add(key)
            kind = demand_type("\n".join(lines), config) or demand_type("\n".join(header), config)
            yield *key, kind


class VisualSync:
    """共用正式同步和历史预览的消息处理器。"""

    def __init__(self, client):
        self.client = client
        self.bot = None
        self.chat_id = client.settings.visual_sync_chat_id
        if not self.chat_id.startswith("oc_"):
            raise ValueError("请在 .env 中设置 VISUAL_SYNC_CHAT_ID，填写 oc_ 开头的飞书群 ID")
        self.config = json.loads((ROOT / "config/visual_sync.json").read_text())
        recommendation = json.loads((ROOT / "config/recommendation.json").read_text())
        self.product = dict(recommendation["product"], code_pattern=self.config["code_pattern"])
        self.members = recommendation["members"]
        self.member_field = recommendation["member_field"]
        self.roster = None
        self.owner_routes = self.config.get("owner_routes", {})
        for owner, pool in self.owner_routes.items():
            if (not isinstance(pool, list) or not pool or any(n not in self.members for n in pool)
                    or len(pool) != len(set(pool)) or set(pool).intersection(recommendation["excluded_owners"])):
                raise ValueError(f"视觉群承接人员配置无效：{owner}")
        self.catalog = None

    def owner_label(self, value):
        """兼容旧多选和飞书人员字段。仅按人员 ID 认人，不猜昵称。"""
        if isinstance(value, list):
            if len(value) != 1:
                return ""
            value = value[0]
        if isinstance(value, dict) and ("id" in value or "name" in value):
            uid = value.get("id")
            if not isinstance(uid, str) or not uid:
                return ""
            for name, configured in self.members.items():
                if uid == configured:
                    return name
            # 新成员必须同时在负荷表和商品归属表中，不能凭显示名加入轮转。
            table = getattr(self.client.settings, "members_table_id", "")
            if not table:
                return ""
            if self.roster is None:
                rows = self.client.get_records(table, fields=[self.member_field])
                self.roster = {uid for row in rows for uid in user_ids(row["fields"].get(self.member_field))}
            return uid if uid in self.roster else ""
        label = plain(value)
        return label if label in self.members or label in self.owner_routes else ""

    def resolve(self, codes, name):
        """功能说明：按完整货号组合和品名版本查认领人。参数 codes：货号串；name：通知品名。返回值：品名、原认领人和待确认原因。"""
        pattern = re.compile(self.config["code_pattern"], re.I)
        target = set(codes.split())
        if self.catalog is None:
            self.catalog = []
            self.roster = None
            try:
                for source in self.product["sources"]:
                    table = getattr(self.client.settings, source["table_setting"])
                    fields = [self.product["title_field"], self.product["owner_field"]]
                    self.catalog.extend(self.client.get_records(table, self.client.settings.product_base_token, fields))
            except Exception:
                self.catalog = None
                raise
            logger.info("年度数据包归属已加载，共 %d 条", len(self.catalog))

        field = self.product["owner_field"]
        titles = []
        for record in self.catalog:
            title = plain(record["fields"].get(self.product["title_field"]))
            if set(pattern.findall(title.upper())) == target:
                titles.append((record, pattern.sub("", title).strip(" -、+，")))
        # 旧表多选沿用原有货号兜底。人员字段需区分同一货号下的版本和错填的品名。
        owners = [r["fields"].get(field) for r, _ in titles]
        people = any(isinstance(value, dict) and "id" in value or
                     isinstance(value, list) and user_ids(value) for value in owners)

        def normalized(value):
            value = unicodedata.normalize("NFKC", value).replace("版)", ")")
            if people:
                value = re.sub(r"亲子款?", "", value.casefold())
                value = value.replace("成人款", "成人").replace("儿童款", "儿童")
            return "".join(ch for ch in value if ch.isalnum())

        key = normalized(name)
        candidates, named, variants = [], [], []
        for record, catalog_name in titles:
            candidates.append(record)
            product_key = normalized(catalog_name)
            if product_key and key.startswith(product_key):
                named.append((len(product_key), record, catalog_name))
            elif product_key in (key + "成人", key + "儿童", key + "单款", key + "拼款"):
                variants.append(record)
        if named:
            length = max(item[0] for item in named)
            candidates = [record for size, record, _ in named if size == length]
            best = next(title for size, _, title in named if size == length)
            # 源品名后紧跟操作描述时截断；保留消息明确写出的版本括注。
            if "(" not in name and "（" not in name:
                name = " ".join(best.split())
        elif people and key and any(title for _, title in titles):
            # 省略版本时，仍须通过下方的负责人一致性检查。
            if not variants:
                return name, None, "货号与数据包品名不一致，请核对款式及版本。"
            candidates = variants

        # 复用平台与组合款规则时仅转换副本，不改变同一批次中其他款式的匹配依据。
        candidates = [dict(r, fields={**r["fields"], field: self.owner_label(r["fields"].get(field))})
                      for r in candidates]
        owner, reason, _, _ = product_owner({"title": codes, "platform": self.config["platform"]},
                                            candidates, self.product)
        if not owner:
            return name, None, reason
        if not name and candidates:
            name = pattern.sub("", plain(candidates[0]["fields"][self.product["title_field"]])).strip(" -")
        return name, owner, ""

    def plan(self, message):
        """功能说明：提取待登记款式。参数 message：一条真实群消息。返回值：原认领人和登记字段，待确认时认领人为空。"""
        cfg = self.config
        mentions = {x["id"] for x in message.get("mentions", [])}
        sender = message.get("sender", {})
        if (message.get("deleted") or sender.get("sender_type") != "user"
                or message["msg_type"] not in {"text", "post"}
                or not mentions.intersection((cfg["always_mention"], cfg["conditional_mention"]))):
            return []
        body = message_text(message)
        date = datetime.fromtimestamp(int(message["create_time"]) / 1000, ZONE)
        date = date.replace(hour=0, minute=0, second=0, microsecond=0)
        link = message_link(message)
        common = dict(body=body, platform=cfg["platform"], sender=[{"id": sender["id"]}],
                      date=int(date.timestamp() * 1000))
        if link:
            common["source_link"] = {"text": "查看原消息", "link": link}
        text = message_text(message, include_mentions=False)
        items = list(products(text, cfg))
        if not items and directory_change(text, cfg):
            # 批量通知先保留原文。品名留空，避免把待确认的消息计为一个具体款式。
            common.update(kind="优化", body="【待确认】请按目录核对款式和负责人\n" + body)
            return [(None, {cfg["fields"][k]: v for k, v in common.items()})]

        rows = []
        for codes, name, kind in items:
            if not kind and cfg["always_mention"] not in mentions:
                continue
            name, owner, reason = self.resolve(codes, name)
            values = dict(common, code=codes, name=name)
            if not owner:
                if not kind:
                    continue
                values["body"] = f"【待确认】{reason}\n{body}"
                logger.warning("[优化] 款式待确认 %s %s", codes, reason)
            if kind:
                values["kind"] = kind
            rows.append((owner, {cfg["fields"][k]: v for k, v in values.items()}))
        return rows

    def source_key(self, message, row):
        """普通任务按款式去重，待确认目录只按消息去重。"""
        fields = self.config["fields"]
        return message["message_id"], row.get(fields["code"], ""), row.get(fields["name"], "")

    @staticmethod
    def next_owner(pool, previous):
        if previous in pool:
            return pool[(pool.index(previous) + 1) % len(pool)]
        return pool[0]

    def preview(self, message, seen, rotation):
        """只在本次预览内去重和轮换，不访问任何状态库。"""
        fields = self.config["fields"]
        rows = []
        for owner, row in self.plan(message):
            source = self.source_key(message, row)
            if source in seen:
                continue
            seen.add(source)
            if owner is not None:
                pool = self.owner_routes.get(owner, [owner])
                rotation[owner] = self.next_owner(pool, rotation.get(owner))
                assignee = rotation[owner]
                row[fields["owner"]] = [{"id": self.members.get(assignee, assignee)}]
            rows.append(row)
        return rows

    def queue_message(self, db, message, plan=None):
        """功能说明：按款式去重并确定承接人，与读取进度一并提交。参数 db：同步状态库；message：群消息。返回值：本次新增任务的完整字段列表。"""
        fields = self.config["fields"]
        rows = []
        if plan is None:
            plan = self.plan(message)
        for owner, row in plan:
            source = json.dumps(self.source_key(message, row))
            pool = self.owner_routes.get(owner, [owner])
            # 先取得该款的唯一登记位置。重复事件和并行读取都不会多占轮次。
            slot = query(db,
                "INSERT INTO jobs (id, source, notification_body) VALUES (?,?,?) "
                "ON CONFLICT(source) DO NOTHING RETURNING id",
                (str(uuid.uuid4()), source, message_text(message, include_mentions=False)),
            ).fetchone()
            if slot is None:
                logger.info("[优化] 已跳过（重复群消息） 商品=%s %s message=%s",
                            row.get(fields["code"], ""), row.get(fields["name"], "待确认目录"), message["message_id"])
                continue
            assignee = pool[0]
            if len(pool) > 1:
                previous = query(db, "SELECT last_member FROM owner_rotation WHERE owner=?", (owner,)).fetchone()
                assignee = self.next_owner(pool, previous[0] if previous else None)
                query(db, "INSERT INTO owner_rotation(owner, last_member) VALUES (?,?) "
                           "ON CONFLICT(owner) DO UPDATE SET last_member=excluded.last_member", (owner, assignee))
            if assignee is not None:
                row[fields["owner"]] = [{"id": self.members.get(assignee, assignee)}]
            query(db, "UPDATE jobs SET payload=? WHERE id=?", (json.dumps(row, ensure_ascii=False), slot[0]))
            if owner != assignee:
                logger.info("视觉需求承接 款号=%s 原认领人=%s 负责人=%s", row[fields["code"]], owner, assignee)
            rows.append(row)
        if rows:
            self.register_images(db, message)
        return rows

    def messages(self, start=None, end=None, limit=None):
        """功能说明：按时间分页读取群消息。参数 start、end：起止毫秒；limit：历史预览上限。返回值：消息迭代器。"""
        params = dict(container_id_type="chat", container_id=self.chat_id,
                      page_size=min(limit or 50, 50), sort_type="ByCreateTimeDesc" if limit else "ByCreateTimeAsc")
        if start is not None:
            params.update(start_time=str(start // 1000), end_time=str((end + 999) // 1000))
        count = 0
        cursors = set()
        while True:
            data = self.client.material_get("/im/v1/messages", params, retry_transient=False)
            for message in data["items"]:
                if start is None or start <= int(message["create_time"]) < end:
                    yield message
                    count += 1
                    if limit and count >= limit:
                        return
            if not data.get("has_more"):
                return
            token = data.get("page_token")
            if not token or token in cursors:
                raise RuntimeError("群历史消息分页异常")
            cursors.add(token)
            params["page_token"] = token

    def reminder_card(self, row, record, owner_id, body):
        """生成视觉需求私聊卡片。参数 row：已登记字段；record：记录 ID，空值链接到需求表；owner_id：通知应用下的负责人 Open ID；body：去掉人员提及的原文。返回值：飞书卡片。"""
        fields = self.config["fields"]
        code, name = row[fields["code"]], row[fields["name"]]
        kind = row.get(fields["kind"], "")
        designer = alert_open_id(row[fields["sender"]][0]["id"], self.client, self.bot)
        lines = [f"**商品：** {escape_text(code + ' ' + name)}"]
        if body.strip():
            lines.append(f"**修改内容：**\n{escape_text(body, limit=None)}")
        lines.extend([f'**负责人：** <at id="{owner_id}"></at>', f'**视觉设计：** <at id="{designer}"></at>'])
        return self.visual_card(row, record, f"数据包{kind} · 负责人提醒", "purple", lines)

    def visual_card(self, row, record, title, color, lines):
        """两类通知都保留原消息和飞书记录入口。"""
        fields = self.config["fields"]
        url = f"https://feishu.cn/base/{self.client.settings.base_token}?table={self.config['table']}"
        buttons = []
        source = row.get(fields["source_link"], {}).get("link")
        if source:
            buttons.append(("查看原消息", source))
        buttons.append(("查看需求", f"{url}&record={record}") if record else ("查看需求表", url))
        columns = []
        for label, link in buttons:
            button = {"tag": "button", "text": {"tag": "plain_text", "content": label}, "type": "default",
                      "behaviors": [{"type": "open_url", "default_url": link}]}
            columns.append({"tag": "column", "width": "auto", "elements": [button]})
        return {"schema": "2.0",
                "header": {"template": color, "title": {"tag": "plain_text", "content": title}},
                "body": {"elements": [{"tag": "markdown", "content": "\n".join(lines)},
                                      {"tag": "column_set", "flex_mode": "none", "columns": columns}]}}

    def notify_directory_review(self, row, record, body, key):
        """复用视觉群异常接收人及逐人回执，不向未确认的美工派单。"""
        path = self.client.settings.fields_path.parent / "notifications.toml"
        config = load_notifications(path, "error")
        recipients = [person for person in config.get("recipients", []) if person["enabled"]]
        if not recipients:
            logger.warning("[优化] 目录已登记，未启用待确认提醒 record=%s", record)
            return
        lines = ["群消息未逐款列出货号，已在优化表登记。请对照目录和已有任务核实款式及负责人，避免重复派单。",
                 escape_text(body, limit=1000)]
        card = self.visual_card(row, record, "视觉群优化 · 目录待确认", "orange", lines)
        if not deliver_notice(record, {}, self.client, recipients, "error", version=f"directory/{key}",
                              content=card, source="优化", title="目录待确认"):
            raise RuntimeError("目录待确认提醒发送失败")

    def register_images(self, db, message):
        """保存待同步图片。参数 db：同步状态库；message：命中需求的群消息。返回值：无，随需求一起提交。"""
        for index, key in enumerate(message_image_keys(message)):
            query(db, "INSERT INTO message_images (message, image, position) VALUES (?,?,?) "
                       "ON CONFLICT(message,image) DO NOTHING", (message["message_id"], key, index))

    def attach_images(self, db, message_id, row):
        """填充待登记记录的附件。参数 db：同步状态库；message_id：原消息 ID；row：待填写的记录字段。返回值：无。"""
        attachments = []
        for image, token in query(db, "SELECT image, token FROM message_images WHERE message=? ORDER BY position",
                                       (message_id,)).fetchall():
            if not token:
                token = self.client.upload_message_image(message_id, image)
                query(db, "UPDATE message_images SET token=? WHERE message=? AND image=?", (token, message_id, image))
                db.commit()
                logger.info("视觉群图片已上传 message=%s image=%s", message_id, image)
            attachments.append({"file_token": token})
        if attachments:
            row[self.config["fields"]["attachments"]] = attachments

    def deliver(self, db):
        """功能说明：登记待处理款并通知负责人。参数 db：同步状态库。返回值：无，逐步保存记录及提醒结果。"""
        fields = self.config["fields"]
        due = query(db,
            "SELECT id, payload, record, source, notification_body, register_attempts, notify_attempts "
            "FROM jobs WHERE sent=0 AND retry_at<=?", (time.time(),),
        ).fetchall()
        for key, payload, record, source, notification_body, registrations, notifications in due:
            if not record:
                if not claim_attempt(db, key, registrations, registering=True):
                    continue
                attempt = registrations + 1
                try:
                    row = json.loads(payload)
                    self.attach_images(db, json.loads(source)[0], row)
                    record = self.client.create_visual_record(self.config["table"], row, key)
                    # 待核对的款式只登记，不计为已发送，也不进入提醒重试队列。
                    pending = fields["code"] in row and fields["owner"] not in row
                    query(db, "UPDATE jobs SET record=?, retry_at=? WHERE id=?", (record, None if pending else 0, key))
                    db.commit()
                    if pending:
                        logger.info("[优化] 已登记待确认款式 %s record=%s", row[fields["code"]], record)
                        continue
                except Exception as exc:
                    query(db, "UPDATE jobs SET retry_at=? WHERE id=?", (retry_at(attempt), key))
                    db.commit()
                    logger.exception("[优化] 登记失败 第 %s/%s 次，%s id=%s", attempt, MAX_ATTEMPTS, retry_result(attempt), key)
                    send_error("", "视觉需求登记", exc, self.client, f"视觉需求 {key}", visual=True,
                               table_id=self.config["table"], incident=f"{key}/register/{type(exc).__name__}")
                    continue

            if not claim_attempt(db, key, notifications, registering=False):
                continue
            attempt = notifications + 1
            owner = "待解析"
            product = key
            review = False
            try:
                row = json.loads(payload)
                review = fields["owner"] not in row and fields["code"] not in row
                if review:
                    self.notify_directory_review(row, record, notification_body, key)
                    query(db, "UPDATE jobs SET sent=1 WHERE id=?", (key,))
                    db.commit()
                    continue
                product = f"{row.get(fields['code'], '')} {row.get(fields['name'], '')}".strip()
                owner_id = row[fields["owner"]][0]["id"]
                owner = next((name for name, uid in self.members.items() if uid == owner_id), owner_id)
                settings = self.client.settings
                if self.bot is None:
                    self.bot = FeishuClient(replace(settings, app_id=settings.alert_app_id,
                                                    app_secret=settings.alert_app_secret))
                if notification_body is None:
                    # 已有待发送任务按原消息 ID 恢复正文，以区分真实提及和普通的 @ 字符。
                    source_id = json.loads(source)[0]
                    original = self.client.material_get(f"/im/v1/messages/{source_id}", retry_transient=False)["items"][0]
                    notification_body = message_text(original, include_mentions=False)
                    query(db, "UPDATE jobs SET notification_body=? WHERE id=?", (notification_body, key))
                    db.commit()
                recipient = alert_open_id(owner_id, self.client, self.bot)
                card = self.reminder_card(row, record, recipient, notification_body)
                message_id = self.bot.send_card(recipient, card, key, retry_transient=False)
                query(db, "UPDATE jobs SET sent=1 WHERE id=?", (key,))
                db.commit()
                logger.info("[优化] 已发送 商品=%s 接收人=%s record=%s message=%s", product, owner, record, message_id)
            except Exception as exc:
                query(db, "UPDATE jobs SET retry_at=? WHERE id=?", (retry_at(attempt), key))
                db.commit()
                logger.exception("[优化] 发送失败 商品=%s 接收人=%s 第 %s/%s 次，%s record=%s",
                                 product, owner, attempt, MAX_ATTEMPTS, retry_result(attempt), record)
                # 目录提醒与告警使用同一名单，失败时只重试原卡片。
                if review:
                    continue
                stage = "发送负责人提醒"
                send_error(record, stage, exc, self.client, title=product,
                           visual=True, table_id=self.config["table"],
                           incident=f"{key}/{stage}/{type(exc).__name__}/{getattr(exc, 'code', '')}")

    @staticmethod
    def prepare_jobs(db):
        """初始化通知状态并升级已有任务。参数 db：同步状态库。返回值：无。"""
        db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, source TEXT UNIQUE, payload TEXT, record TEXT, sent INTEGER DEFAULT 0)")
        db.execute("CREATE TABLE IF NOT EXISTS message_images (message TEXT, image TEXT, position INTEGER, token TEXT, "
                   "PRIMARY KEY (message, image))")
        columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
        db.execute("CREATE TABLE IF NOT EXISTS owner_rotation (owner TEXT PRIMARY KEY, last_member TEXT NOT NULL)")
        if "notification_body" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN notification_body TEXT")
        if "notify_attempts" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN notify_attempts INTEGER NOT NULL DEFAULT 0")
        if "register_attempts" not in columns:
            db.execute("ALTER TABLE jobs ADD COLUMN register_attempts INTEGER NOT NULL DEFAULT 0")
        if "retry_at" not in columns:
            db.execute("SAVEPOINT migrate_retry_at")
            db.execute("ALTER TABLE jobs ADD COLUMN retry_at REAL DEFAULT 0")
            if "notify_after" in columns:
                # 保留升级前已停发的任务；在途通知按已经尝试的次数衔接新间隔。
                db.execute("UPDATE jobs SET retry_at=CASE WHEN notify_attempts>=3 THEN NULL "
                           "WHEN notify_attempts=2 THEN notify_after+? ELSE notify_after END WHERE sent=0",
                           (RETRY_DELAYS[1] - 30,))
            db.execute("RELEASE migrate_retry_at")

    @contextmanager
    def open_store(self, started):
        if uses_postgres():
            with postgres() as db:
                check_progress(db, self.chat_id)
                yield db
            return

        path = self.client.settings.rules_cache_path.parent / "visual_sync.sqlite3"
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db:
            self.prepare_jobs(db)
            db.execute("CREATE TABLE IF NOT EXISTS progress (chat TEXT PRIMARY KEY, cursor INTEGER)")
            db.execute("INSERT OR IGNORE INTO progress VALUES (?,?)", (self.chat_id, started))
            db.commit()
            db.execute("CREATE TABLE IF NOT EXISTS read_retries (chat TEXT PRIMARY KEY, attempts INTEGER, retry_at REAL)")
            yield db

    def poll(self, stop, started, wake):
        """按连接和消息事件补读群历史，独立处理待重试任务。"""
        chat = self.chat_id
        with self.open_store(started) as db:
            read_pending = False
            while not stop.is_set():
                retry = query(db, "SELECT attempts, retry_at FROM read_retries WHERE chat=?", (chat,)).fetchone()
                # 活跃重试按保存的时间执行；次数用尽后，只响应下一轮外部事件。
                if retry and retry[1] is not None:
                    read_pending = time.time() >= retry[1]
                if read_pending:
                    start = query(db, "SELECT cursor FROM progress WHERE chat=?", (chat,)).fetchone()[0]
                    end = int(time.time() * 1000) - 3000
                    if end > start:
                        attempt = retry[0] + 1 if retry and retry[1] is not None else 1
                        query(db, "INSERT INTO read_retries (chat,attempts,retry_at) VALUES (?,?,?) "
                                   "ON CONFLICT(chat) DO UPDATE SET attempts=excluded.attempts, retry_at=excluded.retry_at",
                                   (chat, attempt, retry_at(attempt)))
                        db.commit()
                        try:
                            self.catalog = None
                            # 先完成飞书分页与归属查询，避免网络等待期间占用事务池。
                            batch = []
                            for msg in self.messages(start, end):
                                plan = self.plan(msg)
                                if plan:
                                    batch.append((msg, plan))
                                else:
                                    logger.info("视觉群消息 %s 新增 0 款", msg["message_id"])
                            with db if isinstance(db, sqlite3.Connection) else db.transaction():
                                for message, plan in batch:
                                    rows = self.queue_message(db, message, plan)
                                    logger.info("视觉群消息 %s 新增 %d 款", message["message_id"], len(rows))
                                updated = query(db, "UPDATE progress SET cursor=? WHERE chat=? AND cursor=?",
                                                     (end, chat, start))
                                if not updated.rowcount:
                                    raise RuntimeError("视觉群进度已变化，撤销本次补读")
                                query(db, "DELETE FROM read_retries WHERE chat=?", (chat,))
                            if retry:
                                logger.info("[优化] 群消息补读已恢复")
                        except Exception as exc:
                            db.rollback()
                            query(db, "UPDATE read_retries SET retry_at=? WHERE chat=?", (retry_at(attempt), chat))
                            db.commit()
                            if attempt == 1:
                                logger.exception("[优化] 群消息读取失败，%s", retry_result(attempt))
                                send_error("", "读取与解析群消息", exc, self.client, title="视觉共享群同步",
                                           visual=True, incident=f"{chat}/read/{start}")
                            elif attempt == MAX_ATTEMPTS:
                                logger.exception("[优化] 群消息读取第 %s 次失败，停止本轮自动补读", attempt)
                self.deliver(db)
                deadline, = query(db,
                    "SELECT MIN(retry_at) FROM (SELECT retry_at FROM jobs WHERE sent=0 "
                    "UNION ALL SELECT retry_at FROM read_retries WHERE chat=?) AS pending", (chat,),
                ).fetchone()
                wait = max(0, deadline - time.time()) if deadline is not None else None
                read_pending = wake.wait(wait)
                if read_pending:
                    wake.clear()
                    # 历史接口按秒分页，等到消息进入上面的三秒可读窗口再取。
                    stop.wait(3.1)


def start_visual_sync(settings):
    """功能说明：启动共享群事件监听和历史补读。参数 settings：运行配置。返回值：停止信号的回调。"""
    worker = VisualSync(FeishuClient(settings))
    if uses_postgres():
        # 连接飞书前验证迁入的状态，严禁用部署时间代替旧进度。
        with postgres() as db:
            check_progress(db, worker.chat_id)
    context = multiprocessing.get_context("spawn")
    wake = context.Event()
    stop = context.Event()
    started = int(time.time() * 1000)
    listener = context.Process(target=_event_worker, args=(settings, wake, stop), name="visual-events", daemon=True)
    listener.start()

    def run():
        """运行同步线程，意外退出时报告程序错误并从已保存进度恢复。"""
        incident = str(uuid.uuid4())
        while not stop.is_set():
            try:
                worker.poll(stop, started, wake)
                return
            except Exception as exc:
                logger.exception("视觉群处理线程异常，30 秒后恢复")
                send_error("", "视觉群处理线程", exc, worker.client, "视觉共享群同步",
                           visual=True, incident=incident)
                stop.wait(30)
                wake.set()

    threading.Thread(target=run, name="visual-sync", daemon=True).start()
    logger.info("视觉共享群服务端事件监听与历史补读已启动")

    def close():
        """关闭长连接进程，唤醒并结束读取线程。"""
        stop.set()
        wake.set()
        if listener.is_alive():
            listener.terminate()
        listener.join()

    return close


def main():
    """功能说明：只读回放历史消息。参数：从命令行读取样本数。返回值：无，通过日志输出预览。"""
    parser = argparse.ArgumentParser(description="只读回放视觉群历史消息")
    parser.add_argument("--preview", type=int, required=True, metavar="条数")
    args = parser.parse_args()
    if args.preview < 1:
        parser.error("预览条数必须为正数")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    worker = VisualSync(FeishuClient(Settings.from_env()))
    counts = Counter()
    names = {v: k for k, v in worker.members.items()}
    fields = worker.config["fields"]
    seen, rotation = set(), {}
    for message in reversed(list(worker.messages(limit=args.preview))):
        rows = worker.preview(message, seen, rotation)
        counts["读取"] += 1
        counts["拟入表消息" if rows else "跳过消息"] += 1
        for row in rows:
            if fields["owner"] not in row:
                label = "款式待确认" if fields["code"] in row else "目录待确认"
                counts[label] += 1
                logger.info("预览 %s %s %s，暂不派单", message["message_id"], label, row.get(fields["code"], ""))
                continue
            kind = row.get(fields["kind"], "类型留空")
            counts[kind] += 1
            logger.info("预览 %s %s %s %s → %s", message["message_id"], kind, row[fields["code"]],
                        row[fields["name"]], names.get(row[fields["owner"]][0]["id"], "负荷表成员"))
    logger.info("只读回放完成 %s", dict(counts))


if __name__ == "__main__":
    main()
