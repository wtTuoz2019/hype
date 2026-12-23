"""把新开单快讯推到 Telegram 群。

配置（.env）：
  TELEGRAM_BOT_TOKEN=...
  TELEGRAM_NOTIFY_CHAT_ID=-100…
  TELEGRAM_SITE_URL=https://p.c7.pro
  TELEGRAM_NOTIFY_LABELS=
  TELEGRAM_PUSH_HYPE=0              # 站内 hype 巨鲸，1=开
  TELEGRAM_PUSH_FRANKLABS=0         # 网站同步巨鲸，1=开
  TELEGRAM_GATE_REGISTER_URL=       # 第一步按钮，稍后填
  TELEGRAM_AI_GROUP_URL=            # 第二步按钮，稍后填
"""

from __future__ import annotations

import json
import threading
import urllib.request

from django.conf import settings


def _bot_ready() -> bool:
    return bool((settings.TELEGRAM_BOT_TOKEN or "").strip() and (settings.TELEGRAM_NOTIFY_CHAT_ID or "").strip())


def _flag(name: str) -> bool:
    return bool(getattr(settings, name, False))


def hype_push_on() -> bool:
    return _bot_ready() and _flag("TELEGRAM_PUSH_HYPE")


def franklabs_push_on() -> bool:
    return _bot_ready() and _flag("TELEGRAM_PUSH_FRANKLABS")


def _wanted_label(label: str) -> bool:
    raw = (getattr(settings, "TELEGRAM_NOTIFY_LABELS", "") or "").strip()
    if not raw:
        return True
    allow = {part.strip() for part in raw.split(",") if part.strip()}
    return str(label or "") in allow


def _token() -> str:
    token = settings.TELEGRAM_BOT_TOKEN.strip()
    # 有人会把接口前缀 bot 一起贴进来；真正 token 是 数字:密钥
    if token.lower().startswith("bot") and ":" in token[3:]:
        token = token[3:]
    return token


def _post(method: str, payload: dict) -> dict:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{_token()}/{method}",
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "alphascope-notify"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8") or "{}")
    if not data.get("ok"):
        raise RuntimeError(data.get("description") or "telegram api failed")
    return data


def button_markup() -> dict | None:
    """两个 URL 按钮。网址空则跳过该按钮。"""
    gate = (getattr(settings, "TELEGRAM_GATE_REGISTER_URL", "") or "").strip()
    group = (getattr(settings, "TELEGRAM_AI_GROUP_URL", "") or "").strip()
    row = []
    if gate:
        row.append({"text": "第一步：注册GATE交易所", "url": gate})
    if group:
        row.append({"text": "第二步：申请进入AI信号群", "url": group})
    if not row:
        return None
    keyboard = [[btn] for btn in row]
    return {"inline_keyboard": keyboard}


def format_signal_message(row) -> str:
    from plaza.signal_card import card_from_hype, format_signal_text

    return format_signal_text(card_from_hype(row))


def send_text(text: str, *, chat_id: str | None = None, buttons: bool = True) -> None:
    if not _bot_ready() and not chat_id:
        raise RuntimeError("未配置 TELEGRAM_BOT_TOKEN / TELEGRAM_NOTIFY_CHAT_ID")
    target = (chat_id or settings.TELEGRAM_NOTIFY_CHAT_ID or "").strip()
    payload = {
        "chat_id": target,
        "text": text,
        "disable_web_page_preview": True,
    }
    if buttons:
        markup = button_markup()
        if markup:
            payload["reply_markup"] = markup
    _post("sendMessage", payload)


def notify_trade_signal(signal_id: int) -> None:
    """默认异步推送。需 TELEGRAM_PUSH_HYPE=1。测试可设 TELEGRAM_NOTIFY_SYNC=True。"""
    if not hype_push_on():
        return

    def _run() -> None:
        from django.db import close_old_connections

        close_old_connections()
        try:
            from .models import TradeSignal

            row = TradeSignal.objects.select_related("leader").filter(pk=signal_id).first()
            if row is None or not row.leader.enabled:
                return
            if not _wanted_label(row.label):
                return
            send_text(format_signal_message(row))
        except Exception as exc:  # noqa: BLE001
            print(f"Telegram 群通知失败: {exc}", flush=True)
        finally:
            close_old_connections()

    if getattr(settings, "TELEGRAM_NOTIFY_SYNC", False):
        _run()
    else:
        threading.Thread(target=_run, name=f"tg-notify-{signal_id}", daemon=True).start()


def push_franklabs_new_events(*, limit: int = 20) -> dict:
    """读 latest.json，只推尚未推过的开/加/减/平。首次只建基线，不刷屏。"""
    from plaza.franklabs_trend import _pack_open_close, franklabs_json_paths, load_franklabs_payload
    from plaza.signal_card import card_from_franklabs, format_signal_text

    result = {"ok": True, "pushed": 0, "baseline": False, "skipped": 0, "reason": ""}
    if not franklabs_push_on():
        result["reason"] = "switch_off"
        return result
    raw = load_franklabs_payload()
    if not raw:
        result["reason"] = "no_sync"
        return result

    store = None
    for path in franklabs_json_paths():
        if path.is_file():
            store = path.parent / "pushed.json"
            break
    if store is None:
        result["reason"] = "no_store"
        return result

    seen: set[str] = set()
    if store.is_file():
        try:
            loaded = json.loads(store.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                seen = {str(x) for x in loaded}
        except (OSError, json.JSONDecodeError):
            seen = set()

    items = [row for row in (raw.get("items") or []) if isinstance(row, dict)]
    fresh = []
    for row in items:
        packed = _pack_open_close(row)
        if not packed:
            continue
        eid = str(row.get("event_id") or packed.get("id") or "")
        if not eid:
            continue
        if eid in seen:
            continue
        fresh.append((eid, row))

    # 第一次打开：记下现有 id，不把历史全推出去
    if not store.is_file():
        ids = []
        for row in items:
            packed = _pack_open_close(row)
            if packed:
                eid = str(row.get("event_id") or packed.get("id") or "")
                if eid:
                    ids.append(eid)
        store.write_text(json.dumps(ids[-8000:], ensure_ascii=False), encoding="utf-8")
        result["baseline"] = True
        result["skipped"] = len(ids)
        return result

    fresh.sort(key=lambda pair: str(pair[1].get("message_ts") or ""))
    pushed_ids = list(seen)
    for eid, row in fresh[: max(1, int(limit))]:
        send_text(format_signal_text(card_from_franklabs(row)))
        pushed_ids.append(eid)
        result["pushed"] += 1
    # 超出本轮上限的也记下来，避免下轮重复；未推的下轮不再当新单
    for eid, _row in fresh[max(1, int(limit)) :]:
        pushed_ids.append(eid)
        result["skipped"] += 1
    uniq: list[str] = []
    seen2: set[str] = set()
    for eid in pushed_ids:
        if eid in seen2:
            continue
        seen2.add(eid)
        uniq.append(eid)
    store.write_text(json.dumps(uniq[-8000:], ensure_ascii=False), encoding="utf-8")
    return result
