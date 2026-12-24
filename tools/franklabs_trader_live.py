#!/usr/bin/env python3
"""自动拉取 franklabs.cc「K线实盘」全部交易员开/加/减/平仓。

数据源：站点解析 Discord 实盘通知后的统一 JSON（非交易所官方 API）。
登录态 Cookie；请求必须带本站 Origin/Referer。

环境变量（勿写进 git）:
  FRANKLABS_EMAIL / FRANKLABS_PASSWORD
  也可放同目录 franklabs.env（KEY=VALUE），或 ../web/.env

Cookie 模式（推荐，绕过滑块）:
  1. 浏览器登录 franklabs.cc → DevTools → Application → Cookies → 复制 session 值
  2. python3 tools/franklabs_trader_live.py --set-cookie "session=你的值"
  3. cron 用 --no-captcha：只用 Cookie，失效时推 Telegram 群通知

示例:
  python3 tools/franklabs_trader_live.py --sync
  python3 tools/franklabs_trader_live.py --traders aoying --symbol BTC
  python3 tools/franklabs_trader_live.py --directory
  python3 tools/franklabs_trader_live.py --login-save --directory   # 自动登录并存 Cookie
  python3 tools/franklabs_trader_live.py --no-captcha --sync        # cron：只用 Cookie，失效推群
  python3 tools/franklabs_trader_live.py --set-cookie "session=abc" # 手动设置 Cookie
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.cookiejar import Cookie, CookieJar
from pathlib import Path
from typing import Any

import cv2
import numpy as np

try:
    import certifi
except ImportError:  # pragma: no cover
    certifi = None  # type: ignore

BASE = "https://franklabs.cc"
API = f"{BASE}/api"
UA = "Mozilla/5.0 (franklabs-trader-live-fetch)"
ROOT = Path(__file__).resolve().parent
DEFAULT_OUT_DIR = ROOT / "data" / "franklabs_trader_live"


def _ssl_context() -> ssl.SSLContext:
    if certifi is not None:
        return ssl.create_default_context(cafile=certifi.where())
    return ssl.create_default_context()


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key:
            continue
        value = value.strip().strip("'").strip('"')
        os.environ.setdefault(key, value)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


COOKIE_FILE = ROOT / "franklabs_cookies.json"


def _save_cookies(jar: CookieJar, path: Path = COOKIE_FILE) -> None:
    """Persist session cookies so cron runs skip the slider captcha."""
    rows = []
    for c in jar:
        rows.append({
            "name": c.name,
            "value": c.value,
            "domain": c.domain,
            "path": c.path,
            "expires": c.expires,
            "secure": c.secure,
        })
    path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")


def _load_cookies(jar: CookieJar, path: Path = COOKIE_FILE) -> bool:
    """Load persisted cookies; returns False when none/failed."""
    if not path.is_file():
        return False
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(rows, list) or not rows:
        return False
    for r in rows:
        try:
            jar.set_cookie(Cookie(
                version=0,
                name=r["name"],
                value=r["value"],
                port=None,
                port_specified=False,
                domain=r.get("domain", ""),
                domain_specified=bool(r.get("domain")),
                domain_initial_dot=r.get("domain", "").startswith("."),
                path=r.get("path", "/"),
                path_specified=bool(r.get("path")),
                secure=bool(r.get("secure")),
                expires=r.get("expires"),
                discard=r.get("expires") is None,
                comment=None,
                comment_url=None,
                rest={},
            ))
        except (KeyError, TypeError, ValueError):
            return False
    return True


def _tg_notify(text: str) -> None:
    """Best-effort Telegram group notification.

    告警群优先 FRANKLABS_ALERT_CHAT_ID（默认 -5485116235），bot token 复用
    web/.env 的 TELEGRAM_BOT_TOKEN。
    """
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    # 告警群：FRANKLABS_ALERT_CHAT_ID 优先；未配置时用默认群
    chat_id = (os.environ.get("FRANKLABS_ALERT_CHAT_ID") or "-5485116235").strip()
    if not token or not chat_id:
        print(f"[notify] skipped (no bot token): {text}")
        return
    if token.lower().startswith("bot") and ":" in token[3:]:
        token = token[3:]
    body = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": UA},
    )
    # Some local networks intercept TLS; fall back to unverified context.
    for ctx in (_ssl_context(), ssl._create_unverified_context()):
        try:
            with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
                resp.read()
            print("[notify] sent")
            return
        except Exception as exc:  # noqa: BLE001
            last = exc
    print(f"[notify] failed: {last}")


class Client:
    def __init__(self) -> None:
        self.jar = CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=_ssl_context()),
            urllib.request.HTTPCookieProcessor(self.jar),
        )

    def _req(
        self,
        method: str,
        url: str,
        *,
        body: dict | None = None,
        referer: str = f"{BASE}/trader-live",
        retries: int = 3,
    ) -> Any:
        data = None if body is None else json.dumps(body).encode()
        headers = {
            "User-Agent": UA,
            "Accept": "application/json",
            "Origin": BASE,
            "Referer": referer,
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        last_err: Exception | None = None
        for attempt in range(retries):
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with self.opener.open(req, timeout=45) as resp:
                    raw = resp.read().decode()
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode(errors="replace")
                if exc.code in (429, 502, 503, 504) and attempt + 1 < retries:
                    wait = min(30, 8 * (attempt + 1)) if exc.code == 429 else 1.5 * (attempt + 1)
                    print(f"[retry] HTTP {exc.code} wait {wait:.0f}s ({attempt + 1}/{retries})")
                    time.sleep(wait)
                    last_err = RuntimeError(f"HTTP {exc.code} {url}: {detail[:300]}")
                    continue
                raise RuntimeError(f"HTTP {exc.code} {url}: {detail[:300]}") from exc
            except Exception as exc:  # noqa: BLE001
                if attempt + 1 < retries:
                    time.sleep(1.5 * (attempt + 1))
                    last_err = exc
                    continue
                raise
        raise RuntimeError(str(last_err or "request failed"))

    def _login_challenge(self, email: str) -> dict:
        return self._req(
            "POST",
            f"{API}/auth/login-challenge",
            body={"email": email},
            referer=f"{BASE}/login",
            retries=6,
        )

    @staticmethod
    def _find_gap_x(bg_gray: np.ndarray, piece_y: int) -> int | None:
        """Left edge of the dark cutout whose top row == piece_y.

        The cutout is ~40x48. Dark decoys (borders/shadows) differ in size or
        vertical offset; requiring y == piece_y plus piece-like dimensions and
        picking the largest such blob isolates the real gap.
        """
        _, dark = cv2.threshold(bg_gray, 60, 255, cv2.THRESH_BINARY_INV)
        contours, _ = cv2.findContours(dark, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        best: tuple[float, int] | None = None
        for c in contours:
            x, y, w, h = cv2.boundingRect(c)
            if y == piece_y and 36 <= w <= 56 and 44 <= h <= 52:
                area = float(cv2.contourArea(c))
                if best is None or area > best[0]:
                    best = (area, x)
        if best is not None:
            return best[1]
        # Fallback 1: widest dark run in the middle row of the piece band.
        ymid = min(159, max(0, piece_y + 24))
        row = bg_gray[ymid] < 60
        runs: list[tuple[int, int]] = []
        start = -1
        for j, d in enumerate(row):
            if d and start < 0:
                start = j
            elif not d and start >= 0:
                runs.append((start, j - 1))
                start = -1
        if start >= 0:
            runs.append((start, 319))
        wide = [(a, b) for a, b in runs if 35 <= b - a + 1 <= 55]
        if wide:
            return wide[0][0]
        # Fallback 2: the gap blob may merge with nearby dark scenery into one
        # oversized contour. Find the sharp light->dark transition inside any
        # piece-like dark region in the band.
        _, dark = cv2.threshold(bg_gray, 60, 255, cv2.THRESH_BINARY_INV)
        contours, _ = cv2.findContours(dark, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for c in contours:
            x, y, w, h = cv2.boundingRect(c)
            if abs(y - piece_y) <= 8 and w > 56 and h >= 44:
                band = bg_gray[max(0, y):min(160, y + 48), :]
                if band.size == 0:
                    continue
                col_dark = (band < 60).sum(axis=0) / band.shape[0] * 100
                for cx in range(x, min(320, x + w)):
                    if col_dark[cx] > 50:
                        lookback = col_dark[max(0, cx - 5):cx]
                        if len(lookback) > 0 and lookback.mean() < 30:
                            return cx
        return None

    @staticmethod
    def _solve_puzzle(challenge: dict) -> int:
        """Return the slider x position that aligns the puzzle piece with the gap.

        Frontend renders the 48px piece image with left = m/320 (m = slider
        value, 0..272). The server expects m such that the piece lands on the
        cutout; measured live, m == cutout left edge (contour x at y == piece_y).
        """
        bg_raw = base64.b64decode(challenge["background"].split(",", 1)[1])
        bg = cv2.imdecode(np.frombuffer(bg_raw, np.uint8), cv2.IMREAD_COLOR)
        if bg is None:
            raise RuntimeError("无法解码验证图片")
        piece_y = int(challenge.get("piece_y") or 0)
        bg_gray = cv2.cvtColor(bg, cv2.COLOR_BGR2GRAY)
        gap_x = Client._find_gap_x(bg_gray, piece_y)
        if gap_x is None:
            raise RuntimeError("验证图中没有缺口")
        return max(0, min(272, gap_x))

    def login(
        self,
        email: str,
        password: str,
        max_attempts: int = 8,
        use_saved_cookies: bool = True,
        save_cookies: bool = False,
    ) -> dict:
        """Log in, preferring a persisted session over the slider captcha.

        1. If saved cookies exist and /auth/me accepts them, reuse the session.
        2. Otherwise solve the slider captcha (fresh challenge per attempt;
           a wrong answer invalidates the challenge, and the endpoint is rate
           limited, so back off between attempts).
        3. On success optionally persist cookies for later runs.
        """
        if use_saved_cookies and _load_cookies(self.jar):
            try:
                me = self.me()
                if me.get("user") or me.get("id") or me.get("email"):
                    if save_cookies:
                        _save_cookies(self.jar)
                    return me
            except RuntimeError:
                pass  # session expired; fall through to captcha login

        last: dict = {}
        for attempt in range(max_attempts):
            challenge = self._login_challenge(email)
            try:
                position = self._solve_puzzle(challenge)
            except RuntimeError as exc:
                last = {"detail": str(exc)}
                time.sleep(8)
                continue
            try:
                result = self._req(
                    "POST",
                    f"{API}/auth/login",
                    body={
                        "email": email,
                        "password": password,
                        "challenge_id": challenge.get("challenge_id"),
                        "challenge_position": position,
                    },
                    referer=f"{BASE}/login",
                    retries=3,  # allow 429 backoff on the login POST itself
                )
                if save_cookies:
                    _save_cookies(self.jar)
                return result
            except RuntimeError as exc:
                msg = str(exc)
                last = {"detail": msg}
                # "验证图中没有缺口" = detection failure, retry with fresh challenge
                if "没有缺口" in msg or "无法解码" in msg:
                    time.sleep(3)
                    continue
                if "滑块" not in msg and "429" not in msg:
                    raise  # credential error etc. — no point retrying
                print(f"[login] attempt {attempt + 1} rejected: {msg[:80]}")
                time.sleep(10)
        raise RuntimeError(f"HTTP 400 {API}/auth/login: {json.dumps(last, ensure_ascii=False)}")

    def me(self) -> dict:
        return self._req("GET", f"{API}/auth/me")

    def trader_live(self, **params: Any) -> dict:
        qs = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None and v != ""})
        # 站点对 events 限流较严，多给几次 429 退避
        return self._req("GET", f"{API}/trader-live?{qs}", retries=8)

    def directory(self) -> dict:
        return self.trader_live(action="directory")

    def events(
        self,
        *,
        traders: str,
        symbol: str = "",
        limit: int = 200,
        cursor: str = "",
        include_snapshots: bool = True,
    ) -> dict:
        return self.trader_live(
            action="events",
            traders=traders,
            symbol=symbol or None,
            limit=str(limit),
            cursor=cursor or None,
            include_snapshots="true" if include_snapshots else "false",
        )

    def pull_trader_events(
        self,
        *,
        trader_id: str,
        symbol: str = "",
        page_size: int = 200,
        max_pages: int = 80,
        include_snapshots: bool = True,
    ) -> list[dict]:
        rows: list[dict] = []
        cursor = ""
        for _ in range(max_pages):
            page = self.events(
                traders=trader_id,
                symbol=symbol,
                limit=page_size,
                cursor=cursor,
                include_snapshots=include_snapshots,
            )
            items = page.get("items") or []
            rows.extend(items)
            if not page.get("has_more"):
                break
            cursor = page.get("next_cursor") or page.get("cursor") or ""
            if not cursor:
                break
        return rows

    def pull_all_events(
        self,
        *,
        traders: str,
        symbol: str = "",
        page_size: int = 200,
        max_pages: int = 80,
        include_snapshots: bool = True,
    ) -> list[dict]:
        """默认按交易员逐个拉取后合并，避免多人全标的 502。"""
        ids = [x.strip() for x in traders.split(",") if x.strip()]
        if not ids:
            return []
        rows: list[dict] = []
        seen: set[str] = set()
        for i, tid in enumerate(ids):
            if i:
                time.sleep(8.0)
            print(f"  [{i + 1}/{len(ids)}] {tid}")
            for item in self.pull_trader_events(
                trader_id=tid,
                symbol=symbol,
                page_size=page_size,
                max_pages=max_pages,
                include_snapshots=include_snapshots,
            ):
                eid = str(item.get("event_id") or "")
                if eid and eid in seen:
                    continue
                if eid:
                    seen.add(eid)
                rows.append(item)
        rows.sort(key=lambda r: str(r.get("message_ts") or ""), reverse=True)
        return rows


def resolve_trader_ids(client: Client, traders_arg: str) -> tuple[str, list[dict]]:
    """traders_arg 空 / all / * → directory 全部；否则用指定列表。"""
    directory = client.directory()
    all_traders = [t for t in (directory.get("traders") or []) if isinstance(t, dict) and t.get("id")]
    raw = (traders_arg or "").strip().lower()
    if raw in ("", "all", "*", "全部"):
        ids = ",".join(str(t["id"]) for t in all_traders)
        return ids, all_traders
    want = {x.strip() for x in traders_arg.split(",") if x.strip()}
    picked = [t for t in all_traders if str(t.get("id")) in want]
    missing = want - {str(t.get("id")) for t in picked}
    if missing:
        ids = ",".join(sorted(want))
    else:
        ids = ",".join(str(t["id"]) for t in picked)
    return ids, all_traders


def _merge_with_previous(latest: Path, fresh: list[dict]) -> list[dict]:
    """把本轮新拉到的记录合并进上一份 latest.json，避免 cron 只翻 1 页时丢掉历史。

    同一 event_id 以新数据为准。每位交易员只保留最新一条 snapshot，防止持仓快照堆积。
    """
    old: list[dict] = []
    if latest.is_file():
        try:
            prev = json.loads(latest.read_text(encoding="utf-8"))
            old = [r for r in (prev.get("items") or []) if isinstance(r, dict)]
        except (OSError, json.JSONDecodeError):
            old = []
    by_id: dict[str, dict] = {}
    no_id: list[dict] = []
    for row in old + fresh:
        eid = str(row.get("event_id") or "")
        if eid:
            by_id[eid] = row
        else:
            no_id.append(row)
    merged = list(by_id.values()) + no_id
    latest_snap: dict[str, dict] = {}
    kept: list[dict] = []
    for row in merged:
        if str(row.get("action") or "").lower() != "snapshot":
            kept.append(row)
            continue
        tid = str(row.get("trader_id") or "")
        prev = latest_snap.get(tid)
        if prev is None or str(row.get("message_ts") or "") >= str(prev.get("message_ts") or ""):
            latest_snap[tid] = row
    kept.extend(latest_snap.values())
    kept.sort(key=lambda r: str(r.get("message_ts") or ""), reverse=True)
    return kept


def write_sync(
    out_dir: Path,
    *,
    traders: str,
    symbol: str,
    directory: dict,
    items: list[dict],
    keep_snaps: int = 0,
    push_days: int = 0,
    push_group: bool = False,
) -> Path:
    """默认只覆盖 latest.json，避免每 5 分钟落一份 7MB+ 历史。

    keep_snaps>0 时才额外留 events_*.json，并自动删超出份数。
    push_days>0 时额外写 push.json：只含最近 N 天事件 + 每人最新持仓
    snapshot + 交易员目录，体积从 6-8MB 缩到几十 KB，供 HTTP 推送用
    （避开 nginx body 限制和站点限流，全量数据仍留在本地）。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "fetched_at": _utc_now(),
        "traders": traders,
        "symbol": symbol,
        "count": len(items),
        "directory": {
            "traders": directory.get("traders") or [],
            "hot_symbols": directory.get("hot_symbols") or [],
            "symbols": directory.get("symbols") or [],
            "coverage": directory.get("coverage"),
        },
        "items": items,
    }
    latest = out_dir / "latest.json"
    text = json.dumps(payload, ensure_ascii=False)
    latest.write_text(text, encoding="utf-8")

    days = max(0, int(push_days))
    if days > 0:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
        recent = [r for r in items if str(r.get("message_ts") or "") >= cutoff]
        snaps: dict[str, dict] = {}
        for row in recent:
            if str(row.get("action") or "").lower() != "snapshot":
                continue
            tid = str(row.get("trader_id") or "")
            prev = snaps.get(tid)
            if prev is None or str(row.get("message_ts") or "") >= str(prev.get("message_ts") or ""):
                snaps[tid] = row
        push_items = recent + [s for s in snaps.values() if s not in recent]
        push_payload = {
            "fetched_at": payload["fetched_at"],
            "traders": traders,
            "symbol": symbol,
            "count": len(push_items),
            "directory": payload["directory"],
            "items": push_items,
        }
        tmp = out_dir / "push.json.tmp"
        tmp.write_text(json.dumps(push_payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(out_dir / "push.json")

    keep = max(0, int(keep_snaps))
    snap_path = ""
    if keep > 0:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        snap = out_dir / f"events_{stamp}.json"
        snap.write_text(text, encoding="utf-8")
        snap_path = str(snap)
    # 清理历史：keep=0 全删；keep>0 只留最近 N 份
    snaps = sorted(out_dir.glob("events_*.json"), reverse=True)
    for old in snaps[keep:]:
        try:
            old.unlink()
        except OSError:
            pass

    meta = {
        "fetched_at": payload["fetched_at"],
        "count": len(items),
        "traders": traders,
        "symbol": symbol or "*",
        "latest": str(latest),
        "snapshot": snap_path,
        "keep_snaps": keep,
    }
    (out_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    if push_group:
        _push_new_open_group(out_dir, items)
    return latest


def _open_close_label(row: dict) -> str:
    """action+side → 中文信号 label；非开/加/减/平返回空。"""
    action = str(row.get("action") or "").lower()
    side = str(row.get("side") or "").lower()
    table = {
        ("open", "long"): "开多",
        ("open", "short"): "开空",
        ("add", "long"): "加多",
        ("add", "short"): "加空",
        ("close", "long"): "平多",
        ("close", "short"): "平空",
        ("reduce", "long"): "减多",
        ("reduce", "short"): "减空",
    }
    return table.get((action, side), "")


def _fmt_num(val) -> str:
    try:
        num = float(str(val).replace(",", "").replace("+", "").strip())
    except (TypeError, ValueError):
        return str(val or "").strip()
    return f"{num:,.2f}" if abs(num) < 1_000_000_000 else f"{num:,.0f}"


def _find_latest_snapshot(items: list[dict], trader_id: str) -> dict | None:
    """从事件里找该交易员最新 snapshot（拿当前持仓/浮盈）。"""
    best: dict | None = None
    for row in items:
        if str(row.get("action") or "").lower() != "snapshot":
            continue
        if str(row.get("trader_id") or "") != trader_id:
            continue
        if best is None or str(row.get("message_ts") or "") >= str(best.get("message_ts") or ""):
            best = row
    return best


def _to_bjt(ts_raw: str) -> str:
    """UTC ISO 时间 → 北京时间 'YYYY-MM-DD HH:MM'；解析失败退回原样截取。"""
    ts_raw = str(ts_raw or "").strip()
    if not ts_raw:
        return ""
    try:
        dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return ts_raw[:16].replace("T", " ")


def _event_dedup_key(row: dict) -> str:
    """同一交易员连发的同方向同币种加/减单合并成一条（源站会连发多条）。

    key 用「交易员+方向+币种」（跨小时也能合并）；发送时选 change_value 最大
    （最新一笔）的那条，其时间/数量即代表这一轮操作。
    """
    return "|".join(
        [
            str(row.get("trader_id") or ""),
            str(row.get("action") or "").lower(),
            str(row.get("side") or "").lower(),
            str(row.get("symbol") or row.get("source_symbol") or "").upper(),
        ]
    )


def _pick_latest_of_group(rows: list[dict]) -> dict:
    """同组多条里选 message_ts 最新的一条。"""
    best = rows[0]
    for row in rows[1:]:
        if str(row.get("message_ts") or "") >= str(best.get("message_ts") or ""):
            best = row
    return best


def _signal_card_text(row: dict, snap: dict | None = None) -> str:
    """一条开/加/减/平事件 → 群信号文字（对齐站内 signal_card 格式）。

    snap = 该交易员最新 snapshot：补当前持仓、持仓价值、浮盈、账户杠杆。
    """
    label = _open_close_label(row)
    side = str(row.get("side") or "").lower()
    action = {"open": "开仓", "add": "加仓", "close": "平仓", "reduce": "减仓"}.get(
        str(row.get("action") or "").lower(), label or "开单"
    )
    side_word = "做空" if side == "short" else ("做多" if side == "long" else "")
    coin = str(row.get("symbol") or row.get("source_symbol") or "").upper()
    if coin and "USDT" not in coin:
        coin = f"{coin}USDT"
    lev = str(row.get("leverage") or row.get("account_leverage") or "").strip()
    if lev and "x" not in lev.lower() and "倍" not in lev:
        lev = f"{lev}x"
    margin = str(row.get("margin_mode") or row.get("margin") or "").strip()
    if lev and margin:
        lev = f"{lev} | {margin}"
    elif margin and not lev:
        lev = margin
    qty_raw = str(row.get("change_value") or "").strip()
    unit = str(row.get("change_unit") or "").strip().upper()
    base_coin = coin.split("USDT")[0]
    qty_note = ""
    if qty_raw and unit == base_coin:
        # 明确标了币数量单位（罕见）
        qty = f"{_fmt_num(qty_raw)} {unit}"
    elif qty_raw:
        # change_value 是 USDT 名义价值（已用 snapshot pnl_pct/value 交叉验证），换算成币数量
        px_for_qty = row.get("position_entry_price") or row.get("execution_price")
        if px_for_qty:
            try:
                coins = float(qty_raw.replace(",", "")) / float(str(px_for_qty).replace(",", ""))
                qty_note = f"（≈{coins:,.2f} {base_coin}）"
            except (TypeError, ValueError, ZeroDivisionError):
                qty_note = ""
        qty = f"{_fmt_num(qty_raw)} USDT"
    else:
        qty = ""
    signed = action in ("开仓", "加仓")
    if qty and signed and not qty.startswith(("+", "-")) and unit != base_coin:
        qty = "+" + qty
    emoji = {"开仓": "🔴" if side_word == "做空" else "🟢", "加仓": "🟡", "减仓": "🟠", "平仓": "⚪"}.get(
        action, "🟡"
    )
    ts_raw = str(row.get("message_ts") or "")
    when = _to_bjt(ts_raw)
    lines = [
        f"👤 交易员：【{row.get('trader_name') or row.get('trader_id') or '交易员'}】",
        "",
        f"{emoji} {action} | {coin or '—'} 永续",
        f"方向：{side_word or '—'}",
    ]
    if lev:
        lines.append(f"杠杆：{lev}")
    if qty:
        lines.append(f"{action}金额：{qty}{qty_note}")
    px = row.get("execution_price") or row.get("position_entry_price") or ""
    if px:
        lines.append(f"{action}价格：{_fmt_num(px)} USDT")
    entry = row.get("position_entry_price")
    if entry:
        lines.append(f"持仓均价：{_fmt_num(entry)} USDT")
    size = row.get("position_value_after") or row.get("position_size_after") or ""
    if size:
        lines.append(f"持仓价值：{_fmt_num(size)} USDT")
    liq = row.get("liquidation_price") or row.get("liq_price") or row.get("liq") or ""
    if liq:
        lines.append(f"强平价格：{_fmt_num(liq)} USDT")
    if when:
        lines.append(f"时间：{when}")

    # ── 该交易员当前持仓（最新 snapshot）──
    if snap:
        positions = snap.get("positions") or []
        acct_lev = str(snap.get("account_leverage") or "").strip()
        if positions:
            lines.append("")
            lines.append(f"📊 当前持仓（{len(positions)} 单）：")
            for p in positions:
                p_side = "空" if str(p.get("side") or "") == "short" else "多"
                p_sym = str(p.get("symbol") or "").upper()
                p_lev = str(p.get("leverage") or "").strip()
                p_entry = p.get("entry_price")
                p_val = p.get("value")
                p_upnl = p.get("unrealized_pnl")
                seg = [f"  {p_side} {p_sym}"]
                if p_entry:
                    seg.append(f"均价 {_fmt_num(p_entry)}")
                if p_lev:
                    seg.append(f"{p_lev}x")
                if p_val not in (None, ""):
                    try:
                        seg.append(f"价值 {_fmt_num(float(str(p_val).replace(',', '')))}")
                    except (TypeError, ValueError):
                        pass
                if p_upnl not in (None, ""):
                    try:
                        upnl = float(str(p_upnl).replace(",", ""))
                        arrow = "+" if upnl >= 0 else ""
                        seg.append(f"浮盈 {arrow}{_fmt_num(upnl)}")
                    except (TypeError, ValueError):
                        pass
                lines.append(" ".join(seg))
        if acct_lev and acct_lev not in lev:
            lines.append(f"账户杠杆：{acct_lev}x")
        snap_ts = _to_bjt(str(snap.get("message_ts") or ""))
        if snap_ts:
            lines.append(f"（持仓更新于 {snap_ts}）")
    return "\n".join(lines)


def _tg_send(text: str, *, chat_id: str) -> None:
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token or not chat_id:
        print(f"[group] skipped (no token/chat): {text[:40]}")
        return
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
    for ctx in (_ssl_context(), ssl._create_unverified_context()):
        try:
            with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
                resp.read()
            print(f"[group] sent → {chat_id}")
            return
        except Exception as exc:  # noqa: BLE001
            last = exc
    print(f"[group] failed: {last}")


def _push_new_open_group(out_dir: Path, items: list[dict]) -> None:
    """本地新开单推群：对比 pushed.json，推没推过的开/加/减/平。

    开关 TELEGRAM_PUSH_FRANKLABS=1；群 = TELEGRAM_NOTIFY_CHAT_ID，
    没配则退回 FRANKLABS_ALERT_CHAT_ID / 默认群。首次只建基线不刷屏。
    """
    if (os.environ.get("TELEGRAM_PUSH_FRANKLABS") or "") != "1":
        return
    chat_id = (
        (os.environ.get("TELEGRAM_NOTIFY_CHAT_ID") or "").strip()
        or (os.environ.get("FRANKLABS_ALERT_CHAT_ID") or "").strip()
        or "-5485116235"
    )
    store = out_dir / "pushed.json"
    seen: set[str] = set()
    if store.is_file():
        try:
            loaded = json.loads(store.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                seen = {str(x) for x in loaded}
        except (OSError, json.JSONDecodeError):
            seen = set()

    fresh: list[tuple[str, dict]] = []
    all_ids: list[str] = []
    for row in items:
        if not _open_close_label(row):
            continue
        eid = str(row.get("event_id") or "")
        if not eid:
            continue
        all_ids.append(eid)
        if eid in seen:
            continue
        fresh.append((eid, row))

    # 第一次跑：只记基线，不把历史刷出去
    if not store.is_file():
        store.write_text(json.dumps(all_ids[-8000:], ensure_ascii=False), encoding="utf-8")
        print(f"[group] baseline only: {len(all_ids)} existing events recorded")
        return

    fresh.sort(key=lambda pair: str(pair[1].get("message_ts") or ""))
    # 同组去重：同交易员+动作+方向+币种连发多条 → 只推最新一条
    groups: dict[str, list[tuple[str, dict]]] = {}
    for eid, row in fresh:
        groups.setdefault(_event_dedup_key(row), []).append((eid, row))
    to_send: list[tuple[str, dict]] = []
    suppressed = 0
    for _gkey, members in groups.items():
        pick_eid, pick_row = _pick_latest_of_group(members)
        to_send.append((pick_eid, pick_row))
        suppressed += len(members) - 1
    to_send.sort(key=lambda pair: str(pair[1].get("message_ts") or ""))
    pushed = 0
    for eid, row in to_send[:20]:
        snap = _find_latest_snapshot(items, str(row.get("trader_id") or ""))
        _tg_send(_signal_card_text(row, snap), chat_id=chat_id)
        pushed += 1
        time.sleep(0.5)  # Telegram 限速
    merged = list(seen) + [eid for eid, _ in fresh]
    uniq: list[str] = []
    mark: set[str] = set()
    for eid in merged:
        if eid not in mark:
            mark.add(eid)
            uniq.append(eid)
    store.write_text(json.dumps(uniq[-8000:], ensure_ascii=False), encoding="utf-8")
    print(f"[group] pushed={pushed} merged_dups={suppressed}")


def main() -> int:
    _load_dotenv(ROOT / "franklabs.env")
    _load_dotenv(ROOT.parent / "web" / ".env")  # /www/wwwroot/hype/tools → ../web/.env
    _load_dotenv(ROOT.parent / "hype" / "web" / ".env")  # 本机 future_test/tools 布局
    _load_dotenv(ROOT.parent.parent / "tools" / "franklabs.env")  # future_test/tools
    _load_dotenv(ROOT.parent.parent / "tools" / ".env")  # future_test/tools/.env

    parser = argparse.ArgumentParser(description="拉取 franklabs K线实盘开单信息（默认全部交易员）")
    parser.add_argument("--email", default=os.environ.get("FRANKLABS_EMAIL", ""))
    parser.add_argument("--password", default=os.environ.get("FRANKLABS_PASSWORD", ""))
    parser.add_argument("--traders", default="all", help="交易员 id 逗号分隔；默认 all=目录全部")
    parser.add_argument("--symbol", default="", help="如 BTC；空=全部标的")
    parser.add_argument("--directory", action="store_true", help="只拉交易员目录/热门标的")
    parser.add_argument("--sync", action="store_true", help="写入 data/franklabs_trader_live/latest.json（适合 cron）")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="--sync 输出目录")
    parser.add_argument("--json", dest="out", default="", help="额外写出一份完整 JSON")
    parser.add_argument("--limit-print", type=int, default=12)
    parser.add_argument("--no-snapshots", action="store_true", help="不拉持仓 snapshot")
    parser.add_argument(
        "--max-pages",
        type=int,
        default=80,
        help="每位交易员最多翻页数；cron 建议 1（最新一页含持仓 snapshot）",
    )
    parser.add_argument("--page-size", type=int, default=200, help="每页条数；cron 建议 50，降低限流")
    parser.add_argument(
        "--rotate",
        type=int,
        default=0,
        help="每轮只拉 N 位交易员并轮转；0=全部。用来避开站点 429",
    )
    parser.add_argument(
        "--keep-snaps",
        type=int,
        default=0,
        help="额外保留 events_*.json 份数；默认 0=只覆盖 latest.json 并删光历史",
    )
    parser.add_argument(
        "--push-days",
        type=int,
        default=0,
        help=">0 时额外写 push.json（最近 N 天事件+最新持仓 snapshot），体积几十 KB，供 HTTP 推送",
    )
    parser.add_argument(
        "--push-group",
        action="store_true",
        help="本地新开单直接推 Telegram 群（需 TELEGRAM_PUSH_FRANKLABS=1）；对比 pushed.json 去重",
    )
    parser.add_argument(
        "--login-save",
        action="store_true",
        help="登录成功后保存 Cookie 到 tools/franklabs_cookies.json（人工登录一次，cron 复用）",
    )
    parser.add_argument(
        "--no-captcha",
        action="store_true",
        help="只用已保存 Cookie，不尝试滑块登录；失效时推 Telegram 群通知",
    )
    parser.add_argument(
        "--set-cookie",
        default="",
        metavar="RAW",
        help="直接设置 Cookie，格式 'session=abc123' 或 'name=val; name2=val2'（浏览器 DevTools 复制）",
    )
    parser.add_argument(
        "--manual-login",
        action="store_true",
        help="打开浏览器登录页，人工过滑块后自动保存 Cookie（失效时用）",
    )
    args = parser.parse_args()

    if args.manual_login:
        return manual_login()

    if args.set_cookie:
        # Parse raw cookie string and save
        pairs = [p.strip() for p in args.set_cookie.split(";") if "=" in p]
        rows = []
        for pair in pairs:
            name, _, value = pair.partition("=")
            rows.append({
                "name": name.strip(),
                "value": value.strip(),
                "domain": "franklabs.cc",
                "path": "/",
                "expires": None,
                "secure": True,
            })
        COOKIE_FILE.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        print(f"saved {len(rows)} cookie(s) → {COOKIE_FILE}")
        return 0

    if not args.no_captcha and (not args.email or not args.password):
        print("请设置 FRANKLABS_EMAIL / FRANKLABS_PASSWORD，或写 tools/franklabs.env", file=sys.stderr)
        return 2

    client = Client()
    if args.no_captcha:
        # Cookie-only mode: fail fast with a group notification when expired.
        if not _load_cookies(client.jar):
            _tg_notify("⚠️ franklabs 采集：没有已保存的登录 Cookie。请先在本机运行：\npython3 tools/franklabs_trader_live.py --login-save --directory")
            return 3
        try:
            login = client.me()
        except RuntimeError as exc:
            _tg_notify(f"⚠️ franklabs 登录已失效，需要手动重新登录。\n{exc}")
            return 3
        user = login.get("user") or {}
        print(f"session ok user_id={user.get('id')} email={user.get('email')}")
    else:
        login = client.login(
            args.email,
            args.password,
            save_cookies=args.login_save,
        )
        user = login.get("user") or {}
        print(f"login ok user_id={user.get('id')} email={user.get('email')}")
        if args.login_save:
            print(f"cookies saved → {COOKIE_FILE}")

    if args.directory:
        data = client.directory()
        traders = data.get("traders") or []
        print(
            f"traders={len(traders)} hot={len(data.get('hot_symbols') or [])} "
            f"symbols={len(data.get('symbols') or [])}"
        )
        for t in traders:
            print(f"  {t.get('id'):20} {t.get('name')} events={t.get('events_count')}")
        if args.out:
            Path(args.out).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"wrote {args.out}")
        return 0

    trader_ids, directory_traders = resolve_trader_ids(client, args.traders)
    directory = {
        "traders": directory_traders,
        "hot_symbols": [],
        "symbols": [],
        "coverage": None,
    }
    if args.sync or args.traders.strip().lower() in ("", "all", "*", "全部"):
        directory = client.directory()
        if args.traders.strip().lower() in ("", "all", "*", "全部"):
            trader_ids = ",".join(str(t["id"]) for t in (directory.get("traders") or []) if t.get("id"))

    all_ids = [x for x in trader_ids.split(",") if x]
    pull_ids = all_ids
    rotate_n = max(0, int(args.rotate))
    rotate_path = Path(args.out_dir) / "rotate.json"
    if rotate_n and len(all_ids) > rotate_n:
        start = 0
        if rotate_path.is_file():
            try:
                start = int(json.loads(rotate_path.read_text(encoding="utf-8")).get("next") or 0)
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                start = 0
        start %= len(all_ids)
        pull_ids = [all_ids[(start + i) % len(all_ids)] for i in range(rotate_n)]
        rotate_path.parent.mkdir(parents=True, exist_ok=True)
        rotate_path.write_text(
            json.dumps({"next": (start + rotate_n) % len(all_ids), "pulled": pull_ids}, ensure_ascii=False),
            encoding="utf-8",
        )
        print(f"rotate {rotate_n}/{len(all_ids)} start={start} → {','.join(pull_ids)}")

    n_traders = len(pull_ids)
    print(f"pulling traders={n_traders} symbol={args.symbol or '*'} …")
    items = client.pull_all_events(
        traders=",".join(pull_ids),
        symbol=args.symbol,
        page_size=max(1, int(args.page_size)),
        max_pages=max(1, int(args.max_pages)),
        include_snapshots=not args.no_snapshots,
    )
    if args.sync:
        items = _merge_with_previous(Path(args.out_dir) / "latest.json", items)
    print(f"events={len(items)}")
    for row in items[: args.limit_print]:
        print(
            f"{row.get('message_ts')} {str(row.get('trader_id') or ''):16} "
            f"{str(row.get('action') or ''):8} {str(row.get('side') or '-'):5} "
            f"{str(row.get('symbol') or '-'):8} "
            f"entry={row.get('position_entry_price') or row.get('execution_price') or '-'}"
        )

    if args.sync:
        path = write_sync(
            Path(args.out_dir),
            traders=trader_ids,
            symbol=args.symbol,
            directory=directory,
            items=items,
            keep_snaps=args.keep_snaps,
            push_days=args.push_days,
            push_group=args.push_group,
        )
        print(f"synced {path} (keep_snaps={args.keep_snaps}, push_days={args.push_days})")

    if args.out:
        payload = {
            "fetched_at": _utc_now(),
            "traders": trader_ids,
            "symbol": args.symbol,
            "count": len(items),
            "items": items,
        }
        Path(args.out).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        print(f"wrote {args.out}")
    return 0


def manual_login(wait_sec: int = 300) -> int:
    """用 Playwright 驱动本机 Chrome：自动填账号密码，人工只滑验证码。

    用法: python3 franklabs_trader_live.py --manual-login
    流程: 启动有头 Chrome → 打开 https://franklabs.cc/login →
    自动填入 email/password → 用户只拖动滑块 → 点登录 →
    检测登录成功 → 提取 session cookie → 保存并验证。
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("需要 playwright: pip3 install playwright（无需下载浏览器，用本机 Chrome）")
        return 6

    # 读取凭据
    _load_dotenv(ROOT / "franklabs.env")
    _load_dotenv(ROOT.parent / "web" / ".env")
    _load_dotenv(ROOT.parent / "hype" / "web" / ".env")
    _load_dotenv(ROOT.parent.parent / "tools" / "franklabs.env")
    email = os.environ.get("FRANKLABS_EMAIL", "")
    password = os.environ.get("FRANKLABS_PASSWORD", "")
    if not email or not password:
        print("缺少 FRANKLABS_EMAIL / FRANKLABS_PASSWORD，无法自动填入")
        return 6

    url = f"{BASE}/login"
    with sync_playwright() as p:
        try:
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=str(Path.home() / ".franklabs-chrome-profile"),
                headless=False, channel="chrome",
                args=["--disable-blink-features=AutomationControlled"],
            )
        except Exception:  # noqa: BLE001
            # 回退：旧版临时窗口（cookie 不持久化，仅当次提取）
            ctx = p.chromium.launch(headless=False, channel="chrome")
            ctx = ctx.new_context()
        page = ctx.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        print(f"已打开浏览器: {url}")

        # 自动填入账号密码（等页面渲染）
        try:
            page.wait_for_selector('input[type="email"], input[name="email"], input[placeholder*="邮箱"], input[placeholder*="邮件"]', timeout=10000)
            email_sel = 'input[type="email"], input[name="email"], input[placeholder*="邮箱"], input[placeholder*="邮件"]'
            page.fill(email_sel, email)
            print(f"已填入邮箱: {email}")
        except Exception as exc:  # noqa: BLE001
            print(f"填邮箱失败（请手动填）: {exc}")

        try:
            page.wait_for_selector('input[type="password"], input[name="password"]', timeout=5000)
            page.fill('input[type="password"], input[name="password"]', password)
            print("已填入密码")
        except Exception as exc:  # noqa: BLE001
            print(f"填密码失败（请手动填）: {exc}")

        print("→ 请只需拖动滑块完成人机验证，然后点登录")
        print(f"（最长等待 {wait_sec} 秒）")

        deadline = time.time() + wait_sec
        saved_cookies = []
        last_url = page.url
        while time.time() < deadline:
            time.sleep(1)
            try:
                # 每秒检查一次 cookie：找 franklabs_session（主登录凭证）
                # franklabs.cc 登录后设置 franklabs_session cookie
                cookies = ctx.cookies()
                fl_cookies = [c for c in cookies if "franklabs.cc" in (c.get("domain") or "") and c.get("name") and c.get("value")]
                session_cookie = next((c for c in fl_cookies if c["name"] == "franklabs_session"), None)
                if session_cookie:
                    saved_cookies = fl_cookies
                    print(f"检测到 franklabs_session (长度 {len(session_cookie['value'])})")
                    break
                # 也检查 URL 是否已离开登录页（可能登录成功跳转了）
                current_url = page.url
                if current_url != last_url and "/login" not in current_url:
                    print(f"页面已跳转: {current_url}")
                    cookies = ctx.cookies()
                    fl_cookies = [c for c in cookies if "franklabs.cc" in (c.get("domain") or "") and c.get("name") and c.get("value")]
                    session_cookie = next((c for c in fl_cookies if c["name"] == "franklabs_session"), None)
                    if session_cookie:
                        saved_cookies = fl_cookies
                        print(f"检测到 franklabs_session (长度 {len(session_cookie['value'])})")
                        break
                    last_url = current_url
            except Exception as e:
                print(f"检测出错: {e}")
                break

        try:
            ctx.close()
        except Exception:  # noqa: BLE001
            pass

    if not saved_cookies:
        print("超时：没有检测到登录 Cookie")
        return 5

    COOKIE_FILE.write_text(json.dumps([
        {
            "name": c["name"],
            "value": c["value"],
            "domain": c.get("domain", "franklabs.cc"),
            "path": c.get("path", "/"),
            "expires": None,
            "secure": c.get("secure", True),
        }
        for c in saved_cookies
    ], ensure_ascii=False), encoding="utf-8")
    print(f"登录成功，Cookie 已保存 → {COOKIE_FILE}")

    # 验证
    try:
        client = Client()
        if _load_cookies(client.jar):
            me = client.me()
            user = me.get("user") or {}
            print(f"session ok user_id={user.get('id')} email={user.get('email')}")
            return 0
    except RuntimeError as exc:
        print(f"Cookie 已保存但验证失败: {exc}")
        return 4
    return 4


if __name__ == "__main__":
    raise SystemExit(main())
