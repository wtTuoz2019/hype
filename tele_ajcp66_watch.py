"""监控 Telegram 群组 @ajcp66 的新信号，复刻推送到我们自己的群。

- 用 config.ini 的 Telegram 账号读 @ajcp66 消息（session 已登录）
- 只推「交易员卡片」消息；去掉对方链接/群名，按钮换成我们自己的
- 对比 data/ajcp66_pushed.json 去重；首次只建基线不刷屏

用法：
    python3 tele_ajcp66_watch.py --once --dry   # 干跑：看会推什么
    python3 tele_ajcp66_watch.py                # 常驻轮询推送
"""

import argparse
import asyncio
import configparser
import json
import os
import re
import ssl
import sys
import time
import urllib.request
from pathlib import Path

from telethon import TelegramClient

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
GROUP = "ajcp66"
STORE = DATA_DIR / "ajcp66_pushed.json"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip("'\"")
        if key and key not in os.environ:
            os.environ[key] = val


def _load_config() -> dict:
    config = configparser.ConfigParser()
    config.read(ROOT / "config.ini")
    return {
        "api_id": int(config["Telegram"]["api_id"]),
        "api_hash": str(config["Telegram"]["api_hash"]).strip(),
        "phone": str(config["Telegram"]["phone"]).strip(),
        "username": str(config["Telegram"]["username"]).strip(),
    }


def is_signal(text: str) -> bool:
    """只认交易员信号卡片；纯链接/闲聊不推。"""
    t = str(text or "")
    return "交易员：" in t and "永续" in t


def clean_text(text: str) -> str:
    """去掉对方链接、@提及、多余空行；保留卡片正文（北京时间已内嵌）。"""
    t = str(text or "")
    t = re.sub(r"https?://\S+", "", t)          # 一切外链（x.com / t.me 等）
    t = re.sub(r"@[A-Za-z0-9_]{4,}", "", t)     # @提及
    lines = [ln.rstrip() for ln in t.splitlines()]
    # 压缩连续空行
    out: list[str] = []
    blank = False
    for ln in lines:
        if not ln.strip():
            if blank:
                continue
            blank = True
        else:
            blank = False
        out.append(ln)
    return "\n".join(out).strip()


def _tg_send(text: str, chat_id: str) -> bool:
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token or not chat_id:
        print(f"[watch] skipped (no token/chat): {text[:40]}")
        return False
    if token.lower().startswith("bot") and ":" in token[3:]:
        token = token[3:]
    keyboard = []
    gate = (os.environ.get("TELEGRAM_GATE_REGISTER_URL") or "").strip()
    group = (os.environ.get("TELEGRAM_AI_GROUP_URL") or "").strip()
    if gate:
        keyboard.append([{"text": "第一步：注册GATE交易所", "url": gate}])
    if group:
        keyboard.append([{"text": "第二步：申请进入AI信号群", "url": group}])
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if keyboard:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": UA},
        method="POST",
    )
    ctx = ssl._create_unverified_context()
    try:
        with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
            resp.read()
        print(f"[watch] sent → {chat_id}")
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[watch] send failed: {exc}")
        return False


def _load_pushed() -> set[str]:
    if STORE.is_file():
        try:
            loaded = json.loads(STORE.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                return {str(x) for x in loaded}
        except (OSError, json.JSONDecodeError):
            pass
    return set()


def _save_pushed(seen: set[str]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    STORE.write_text(json.dumps(sorted(seen, key=lambda s: int(s) if s.isdigit() else 0)[-8000:], ensure_ascii=False), encoding="utf-8")


def _make_client(cfg: dict) -> TelegramClient:
    # session 数据库 busy_timeout，避免上一进程没退干净时 database is locked
    from telethon.sessions import SQLiteSession

    session = SQLiteSession(str(ROOT / "tele_ajcp66"))
    try:
        session._conn.execute(f"PRAGMA busy_timeout = 30000")
    except Exception:  # noqa: BLE001
        pass
    client = TelegramClient(session, cfg["api_id"], cfg["api_hash"], timeout=30)
    return client


async def _connect_with_retry(client: TelegramClient, phone: str, tries: int = 30) -> bool:
    """网络抖动/重启后连不上时持续重试（每次间隔 15s），连上返回 True。"""
    for i in range(1, tries + 1):
        try:
            await client.connect()
            return True
        except Exception as exc:  # noqa: BLE001
            print(f"[watch] connect attempt {i} failed: {exc}", flush=True)
            await asyncio.sleep(15)
    return False


async def run(*, once: bool, dry: bool) -> None:
    _load_dotenv(ROOT / "web" / ".env")
    chat_id = (os.environ.get("TELEGRAM_NOTIFY_CHAT_ID") or "").strip() or "-5485116235"
    cfg = _load_config()
    client = None
    entity = None
    for i in range(1, 40):
        try:
            client = _make_client(cfg)
            if not await _connect_with_retry(client, cfg["phone"]):
                continue
            if not await client.is_user_authorized():
                print("未登录：先运行 python3 tele_ajcp66.py --login", file=sys.stderr)
                return
            entity = await client.get_entity(GROUP)
            break
        except Exception as exc:  # noqa: BLE001  session 被上一进程锁住等
            print(f"[watch] startup attempt {i} failed: {exc}", flush=True)
            try:
                if client:
                    await client.disconnect()
            except Exception:  # noqa: BLE001
                pass
            client = None
            entity = None
            await asyncio.sleep(30)
    if client is None or entity is None:
        print("[watch] give up starting; exit", file=sys.stderr)
        return

    seen = _load_pushed()
    baseline = not STORE.is_file()
    all_ids: list[str] = []
    disconnected_streak = 0
    while True:
        try:
            fresh: list[tuple[int, str]] = []
            all_ids.clear()
            async for msg in client.iter_messages(entity, limit=30):
                mid = str(msg.id)
                all_ids.append(mid)
                text = clean_text(msg.message or "")
                if not is_signal(text):
                    continue
                if mid in seen:
                    continue
                fresh.append((msg.id, text))
            all_ids.sort(key=lambda s: int(s))
            if baseline:
                _save_pushed({x for x in all_ids})
                print(f"[watch] baseline only: {len(all_ids)} messages recorded")
                baseline = False
            else:
                fresh.sort(key=lambda pair: pair[0])
                for mid, text in fresh[:10]:
                    if dry:
                        print("=" * 50)
                        print(f"[dry] would push #{mid}:")
                        print(text)
                    else:
                        _tg_send(text, chat_id)
                        time.sleep(0.6)
                    seen.add(str(mid))
                if fresh:
                    _save_pushed(seen)
        except Exception as exc:  # noqa: BLE001  网络抖动等 → 等下一轮
            print(f"[watch] poll error: {exc}", flush=True)
            # telethon 自动重连失败后会永久僵死（Cannot send requests while
            # disconnected），连续多轮同样错误 → 退出交给 launchd 重新拉起
            if "disconnected" in str(exc):
                disconnected_streak += 1
                if disconnected_streak >= 6:  # ~2 分钟持续掉线
                    print("[watch] connection dead; exiting for launchd restart", flush=True)
                    try:
                        await client.disconnect()
                    except Exception:  # noqa: BLE001
                        pass
                    return
            else:
                disconnected_streak = 0
        else:
            disconnected_streak = 0
        if once:
            break
        await asyncio.sleep(20)
    await client.disconnect()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="只拉一轮")
    ap.add_argument("--dry", action="store_true", help="干跑不真发")
    args = ap.parse_args()
    asyncio.run(run(once=args.once, dry=args.dry))
    return 0


if __name__ == "__main__":
    sys.exit(main())