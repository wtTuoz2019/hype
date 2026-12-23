"""franklabs 数据推送接口：本地采集 → POST 到服务器保存。

安全：请求头 X-Push-Token 必须等于 INGEST_PUSH_TOKEN（web/.env 配置）。
接口不做登录校验，但 token 不对一律 403，且只写固定目录，不执行任何内容。
推送成功后顺手触发「新开单推群」（TELEGRAM_PUSH_FRANKLABS=1 时生效）。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path

from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

# latest.json 约 6-8MB；放宽上传限制到 32MB
DATA_UPLOAD_MAX_MEMORY_SIZE = 32 * 1024 * 1024

OUT_DIR = Path(settings.BASE_DIR).parent / "tools" / "data" / "franklabs_trader_live"


def _check_token(request) -> bool:
    expected = (getattr(settings, "INGEST_PUSH_TOKEN", "") or "").strip()
    if not expected:
        return False  # 未配置 token 时接口关闭
    got = (request.headers.get("X-Push-Token") or "").strip()
    return bool(got) and got == expected


@csrf_exempt
@require_POST
def franklabs_ingest(request):
    """接收本地采集的 latest.json / meta.json 并原子落盘。

    POST /api/ingest/franklabs/
    Header: X-Push-Token: <token>
    Body:   {"fetched_at": ..., "items": [...], "meta": {...}}  (JSON, ≤32MB)
    """
    if not _check_token(request):
        return JsonResponse({"ok": False, "detail": "forbidden"}, status=403)

    length = request.META.get("CONTENT_LENGTH") or ""
    if length.isdigit() and int(length) > DATA_UPLOAD_MAX_MEMORY_SIZE:
        return JsonResponse({"ok": False, "detail": "payload too large"}, status=413)

    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"ok": False, "detail": "invalid json"}, status=400)

    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        return JsonResponse({"ok": False, "detail": "payload must be object with items list"}, status=400)

    # 只允许关键字段，防止塞任意内容
    clean = {
        "fetched_at": str(payload.get("fetched_at") or ""),
        "traders": str(payload.get("traders") or ""),
        "symbol": str(payload.get("symbol") or ""),
        "count": len(payload["items"]),
        "items": payload["items"],
    }
    if not clean["fetched_at"]:
        clean["fetched_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    try:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        latest = OUT_DIR / "latest.json"
        # 原子写：先临时文件再 rename，避免半截文件
        fd, tmp_name = tempfile.mkstemp(dir=str(OUT_DIR), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(clean, f, ensure_ascii=False)
        os.replace(tmp_name, latest)

        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        meta_out = {
            "fetched_at": clean["fetched_at"],
            "count": clean["count"],
            "traders": clean["traders"],
            "symbol": clean["symbol"] or "*",
            "latest": str(latest),
            "pushed_from": request.META.get("REMOTE_ADDR", ""),
        }
        meta_out.update({k: v for k, v in meta.items() if k in ("keep_snaps",)})
        (OUT_DIR / "meta.json").write_text(
            json.dumps(meta_out, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError as exc:
        return JsonResponse({"ok": False, "detail": f"write failed: {exc}"}, status=500)

    # 落盘成功后顺手推群：读刚落盘的 latest.json，推没推过的开/加/减/平。
    # 后台线程执行，推送失败不影响接口 200。
    threading.Thread(target=_push_group_safely, name="franklabs-tg-push", daemon=True).start()

    return JsonResponse({"ok": True, "count": clean["count"], "path": str(latest)})


def _push_group_safely() -> None:
    from django.db import close_old_connections

    close_old_connections()
    try:
        from plaza.telegram_notify import push_franklabs_new_events

        push_franklabs_new_events()
    except Exception as exc:  # noqa: BLE001
        print(f"franklabs 推群失败: {exc}", flush=True)
    finally:
        close_old_connections()