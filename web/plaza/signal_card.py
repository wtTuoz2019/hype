"""把巨鲸开单排成 Telegram 文字（对齐常见信号群格式）。"""

from __future__ import annotations

_ACTION_TITLE = {
    "开多": "开仓",
    "开空": "开仓",
    "加多": "加仓",
    "加空": "加仓",
    "减多": "减仓",
    "减空": "减仓",
    "平多": "平仓",
    "平空": "平仓",
}


def _action_emoji(action: str, side: str) -> str:
    if action == "开仓":
        return "🔴" if side == "做空" else "🟢"
    if action == "加仓":
        return "🟡"
    if action == "减仓":
        return "🟠"
    if action == "平仓":
        return "⚪"
    return "🟡"


def _to_float(val) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(str(val).replace(",", "").replace("+", "").strip())
    except (TypeError, ValueError):
        return None


def _fmt_usdt(val) -> str:
    num = _to_float(val)
    if num is None:
        text = str(val or "").strip()
        if not text:
            return ""
        return text if "USDT" in text.upper() else f"{text} USDT"
    return f"{num:,.2f} USDT"


def _fmt_qty(val, coin: str, *, signed: bool = False) -> str:
    raw = str(val or "").strip()
    if not raw:
        return ""
    num = _to_float(raw)
    unit = f" {coin}" if coin else ""
    if num is None:
        return f"{raw}{unit}".strip()
    body = f"{abs(num):g}" if abs(num) >= 1 or num == 0 else f"{abs(num):.4f}".rstrip("0").rstrip(".")
    if signed:
        if raw.startswith("-") or num < 0:
            sign = "-"
        else:
            sign = "+"
        return f"{sign}{body}{unit}".strip()
    return f"{body}{unit}".strip()


def format_signal_text(card: dict) -> str:
    """card 字段：name, action, symbol, side, leverage, qty, price, entry, size, liq, when。"""
    name = str(card.get("name") or "交易员")
    label = str(card.get("label") or "")
    action = str(card.get("action") or _ACTION_TITLE.get(label) or label or "开单")
    symbol = str(card.get("symbol") or "—")
    if symbol and "USDT" not in symbol.upper():
        symbol = f"{symbol}USDT"
    coin = symbol.replace("USDT", "") if symbol.endswith("USDT") else symbol
    side = str(card.get("side") or "")
    if not side:
        if "空" in label:
            side = "做空"
        elif "多" in label:
            side = "做多"

    lines = [
        f"👤 交易员：【{name}】",
        "",
        f"{_action_emoji(action, side)} {action} | {symbol} 永续",
        f"方向：{side or '—'}",
    ]
    leverage = str(card.get("leverage") or "").strip()
    if leverage:
        lines.append(f"杠杆：{leverage}")
    qty = str(card.get("qty") or "").strip()
    if qty:
        lines.append(f"{action}数量：{qty}")
    price = str(card.get("price") or "").strip()
    if price:
        lines.append(f"{action}价格：{price}")
    entry = str(card.get("entry") or "").strip()
    if entry:
        lines.append(f"持仓均价：{entry}")
    size = str(card.get("size") or "").strip()
    if size:
        lines.append(f"总持仓量：{size}")
    liq = str(card.get("liq") or "").strip()
    if liq:
        lines.append(f"强平价格：{liq}")
    when = str(card.get("when") or "").strip()
    if when:
        lines.append(f"时间：{when}")
    return "\n".join(lines)


def card_from_hype(row) -> dict:
    from datetime import datetime, timezone as dt_tz

    from django.utils import timezone

    name = (row.leader.name or "").strip() or (row.leader.address[:8] + "…" + row.leader.address[-4:])
    try:
        when = timezone.localtime(datetime.fromtimestamp(row.time_ms / 1000, tz=dt_tz.utc)).strftime(
            "%Y-%m-%d %H:%M"
        )
    except Exception:  # noqa: BLE001
        when = ""
    coin = row.coin or ""
    label = row.label or ""
    action = _ACTION_TITLE.get(label, label or "开单")
    side = "做空" if "空" in label else ("做多" if "多" in label else "")
    signed = action in ("开仓", "加仓")
    qty_src = row.delta_szi or ""
    return {
        "name": name,
        "label": label,
        "action": action,
        "symbol": coin,
        "side": side,
        "leverage": "",
        "qty": _fmt_qty(qty_src, coin, signed=signed or str(qty_src).startswith(("+", "-"))),
        "price": _fmt_usdt(row.px) if row.px else "",
        "entry": "",
        "size": _fmt_qty(row.szi, coin) if row.szi else "",
        "liq": "",
        "when": when,
    }


def card_from_franklabs(row: dict) -> dict:
    from plaza.franklabs_trend import _event_label, _parse_ts
    from django.utils import timezone as dj_tz

    action_raw = str(row.get("action") or "").lower()
    side_raw = str(row.get("side") or "").lower()
    label = _event_label(action_raw, side_raw)
    action = _ACTION_TITLE.get(label, label or action_raw)
    ts = _parse_ts(row)
    when = dj_tz.localtime(ts).strftime("%Y-%m-%d %H:%M") if ts else ""
    coin = str(row.get("symbol") or row.get("source_symbol") or "").upper()
    qty = row.get("change_value") or row.get("sz") or ""
    px = row.get("execution_price") or row.get("position_entry_price") or ""
    lev = row.get("leverage") or row.get("account_leverage") or ""
    if lev and "x" not in str(lev).lower() and "倍" not in str(lev):
        lev = f"{lev}x"
    margin = str(row.get("margin_mode") or row.get("margin") or "").strip()
    if lev and margin:
        lev = f"{lev} | {margin}"
    elif margin and not lev:
        lev = margin
    liq = row.get("liquidation_price") or row.get("liq_price") or row.get("liq") or ""
    size = row.get("position_size_after") or row.get("position_value_after") or ""
    signed = action in ("开仓", "加仓")
    return {
        "name": str(row.get("trader_name") or row.get("trader_id") or "交易员"),
        "label": label,
        "action": action,
        "symbol": coin,
        "side": "做空" if side_raw == "short" else ("做多" if side_raw == "long" else ""),
        "leverage": str(lev or ""),
        "qty": _fmt_qty(qty, coin, signed=signed),
        "price": _fmt_usdt(px) if px else "",
        "entry": _fmt_usdt(row.get("position_entry_price")) if row.get("position_entry_price") else "",
        "size": _fmt_qty(size, coin) if size else "",
        "liq": _fmt_usdt(liq) if liq else "",
        "when": when,
    }
