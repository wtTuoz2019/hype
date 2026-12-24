"""抓取 Telegram 群组 @ajcp66 的订单消息（复用 config.ini 的 Telegram 账号）。

参考 tele_etfs.py：telethon 客户端 + config.ini 凭证，session 持久化免重复登录。

用法：
    python3 tele_ajcp66.py --login    # 首次：输入验证码/密码，存 session
    python3 tele_ajcp66.py            # 拉最近 30 条打印并存 data/ajcp66_messages.json
    python3 tele_ajcp66.py --limit 100
"""

import asyncio
import configparser
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
GROUP = "ajcp66"


def _load_config() -> dict:
    config = configparser.ConfigParser()
    config.read(ROOT / "config.ini")
    return {
        "api_id": int(config["Telegram"]["api_id"]),
        "api_hash": str(config["Telegram"]["api_hash"]).strip(),
        "phone": str(config["Telegram"]["phone"]).strip(),
        "username": str(config["Telegram"]["username"]).strip(),
    }


def _make_client(cfg: dict) -> TelegramClient:
    return TelegramClient(str(ROOT / "tele_ajcp66"), cfg["api_id"], cfg["api_hash"])


async def login() -> None:
    cfg = _load_config()
    client = _make_client(cfg)
    import os

    async def code_callback():
        code = os.environ.get("TG_LOGIN_CODE", "").strip()
        if not code:
            code = input("Please enter the code you received: ").strip()
        return code

    await client.start(phone=cfg["phone"], code_callback=code_callback)
    me = await client.get_me()
    print(f"logged in as {me.first_name} (@{me.username}) — session saved")
    await client.disconnect()


async def fetch(limit: int) -> None:
    cfg = _load_config()
    client = _make_client(cfg)
    await client.connect()
    if not await client.is_user_authorized():
        print("未登录：先运行 python3 tele_ajcp66.py --login 完成验证码登录", file=sys.stderr)
        return

    me = await client.get_me()
    print(f"logged in as {me.first_name} (@{me.username})")

    entity = await client.get_entity(GROUP)
    print(f"group: {getattr(entity, 'title', GROUP)}")

    rows = []
    async for msg in client.iter_messages(entity, limit=limit):
        rows.append(
            {
                "id": msg.id,
                "date": msg.date.astimezone(timezone.utc).isoformat() if msg.date else None,
                "text": msg.message or "",
                "has_media": bool(msg.media),
            }
        )
    rows.sort(key=lambda r: str(r["date"] or ""))

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    out = DATA_DIR / "ajcp66_messages.json"
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"saved {len(rows)} messages → {out}\n")
    for r in rows[-limit:]:
        print("=" * 60)
        print(f"#{r['id']}  {r['date']}")
        print(r["text"][:800])
    await client.disconnect()


def main() -> None:
    if "--login" in sys.argv:
        asyncio.run(login())
        return
    limit = 30
    if "--limit" in sys.argv:
        limit = int(sys.argv[sys.argv.index("--limit") + 1])
    asyncio.run(fetch(limit))


if __name__ == "__main__":
    main()