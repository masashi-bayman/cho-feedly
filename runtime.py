"""
run_daily.py と notify.py が共有する実行時の部品。

notify.py は収集モジュールを一切 import しない。収集側の依存が壊れても
通知だけは送れるようにするため、両方が使うものはここに置く。
"""

from __future__ import annotations

import json
import logging
import re
import sys
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any

JST = timezone(timedelta(hours=9), "JST")

# ログに混入した Webhook URL を伏せるための保険
WEBHOOK_RE = re.compile(r"https://(?:\w+\.)?discord(?:app)?\.com/api/webhooks/\S+", re.IGNORECASE)
WEBHOOK_MASK = "https://discord.com/api/webhooks/***"


class RedactSecrets(logging.Filter):
    """ログに Webhook URL が混ざっていたら伏せ字にする。

    そもそも出力しない作りにしているが、journalctl は残り続けるので
    最後の砦として全レコードを通す。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        if WEBHOOK_RE.search(message):
            record.msg = WEBHOOK_RE.sub(WEBHOOK_MASK, message)
            record.args = ()
        return True


def redact(text: str) -> str:
    return WEBHOOK_RE.sub(WEBHOOK_MASK, text)


def setup_logging(verbose: bool) -> None:
    # journald が時刻を付けるので、こちらでは付けない
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    for handler in logging.getLogger().handlers:
        handler.addFilter(RedactSecrets())


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    """途中で落ちても壊れたファイルを残さないよう、書いてから差し替える。

    PWA 側や通知側が同じファイルを読むため、半端な JSON を見せない。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    temporary.replace(path)
