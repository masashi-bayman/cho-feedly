#!/usr/bin/env python3
"""
保存済みの data/digest.json を、決まった時刻に Discord へ送る。

収集と通知を分けるためのもの。収集は 06:00 に寝ている間に済ませておき、
鳴らすのは起きている時間にする。06:00 に鳴らしても寝ていて気付かないため。

    06:00  run_daily.py --no-discord   収集 → 選別 → 保存 → サイト更新
    08:30  notify.py digest  --slot morning   本文を送る
    19:30  notify.py reminder --slot evening  短い案内を送る

使い方:
    python3 notify.py digest   --slot morning            # 本文を送る
    python3 notify.py reminder --slot evening            # 件数と入口だけの短い案内
    python3 notify.py digest   --slot morning --dry-run  # 送らずに中身を表示
    python3 notify.py digest   --slot morning --force    # 日付・送信済みの確認を飛ばす（手動の再送用）

送らない条件:
    - digest.json が今日の分でない
      朝の収集が失敗したか、まだ終わっていない。昨日の分を送り直さないため
    - 同じ枠（--slot）で今日すでに送った
      Pi の再起動や手動実行で二重に送らないため

終了コード:
    0  送った / 今日はすでに送ってある / --dry-run
    1  digest.json が無い・古い / 送信に失敗した
    2  設定が足りない（Webhook URL が無い）

このファイルは収集モジュールを一切 import しない。収集側の依存が壊れても、
保存済みの digest があれば通知は届くようにするため。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from envfile import load_dotenv  # noqa: E402
from publishers import discord as discord_publisher  # noqa: E402
from runtime import JST, redact, setup_logging, write_json_atomic  # noqa: E402

LOG = logging.getLogger("notify")

DEFAULT_ENV_PATH = REPO_ROOT / ".env"
DIGEST_PATH = REPO_ROOT / "data" / "digest.json"
# 枠ごとに「何日の分を送ったか」を覚えておく。二重送信を防ぐためだけのもの
STATE_PATH = REPO_ROOT / "data" / "notify_state.json"

KINDS = ("digest", "reminder")


def digest_date(digest: dict[str, Any]) -> date | None:
    """digest の generated_at を JST の日付にする。読めなければ None。"""
    try:
        generated_at = datetime.fromisoformat(str(digest.get("generated_at")))
    except (TypeError, ValueError):
        return None
    if generated_at.tzinfo is None:
        generated_at = generated_at.replace(tzinfo=JST)
    return generated_at.astimezone(JST).date()


def load_state(path: Path) -> dict[str, Any]:
    """送信済みの記録を読む。壊れていたら空とみなす。

    記録が読めないことを理由に送らないより、まれに二重に送る方がよい。
    """
    try:
        with path.open(encoding="utf-8") as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        LOG.warning("%s が読めません (%s)。送信済みの記録は無いものとして続けます", path, exc)
        return {}


def build(kind: str, digest: dict[str, Any]) -> dict[str, Any]:
    if kind == "reminder":
        return discord_publisher.build_reminder_payload(digest)
    return discord_publisher.build_payload(digest, discord_publisher.Options())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="保存済みの digest を Discord へ送ります")
    parser.add_argument("kind", choices=KINDS,
                        help="digest: 本文を送る / reminder: 件数と入口だけの短い案内")
    parser.add_argument("--slot", required=True,
                        help="送信枠の名前（morning / evening など）。二重送信の判定に使う")
    parser.add_argument("--digest", default=str(DIGEST_PATH), help="digest.json のパス")
    parser.add_argument("--state", default=str(STATE_PATH), help="送信済みの記録のパス")
    parser.add_argument("--env", default=str(DEFAULT_ENV_PATH), help=".env のパス")
    parser.add_argument("--today", metavar="YYYY-MM-DD", help="今日の日付を上書きする（確認用）")
    parser.add_argument("--dry-run", action="store_true", help="送らずに中身を表示する。記録も残さない")
    parser.add_argument("--force", action="store_true",
                        help="日付と送信済みの確認を飛ばして送る（手動の再送用）")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug ログまで出す")
    args = parser.parse_args(argv)

    setup_logging(args.verbose)
    load_dotenv(Path(args.env))

    if args.today:
        try:
            today = date.fromisoformat(args.today)
        except ValueError:
            LOG.error("--today を解釈できません: %s", args.today)
            return 2
    else:
        today = datetime.now(JST).date()

    digest_path = Path(args.digest)
    try:
        with digest_path.open(encoding="utf-8") as f:
            digest = json.load(f)
    except FileNotFoundError:
        LOG.error("%s がありません。朝の収集が一度も成功していません", digest_path)
        return 1
    except (OSError, ValueError) as exc:
        LOG.error("%s が読めません: %s", digest_path, exc)
        return 1

    made_on = digest_date(digest)
    if made_on != today and not args.force:
        # 昨日の分を送り直すくらいなら、送らずに気付いてもらう方がよい
        LOG.error(
            "digest.json が今日の分ではありません（%s の分）。朝の収集が失敗したか、"
            "まだ終わっていません。送信をやめます。"
            "確認: journalctl -u daily-digest.service -n 80",
            made_on or "日付不明",
        )
        return 1

    state_path = Path(args.state)
    state = load_state(state_path)
    already = state.get(args.slot) or {}
    if already.get("date") == today.isoformat() and not args.force and not args.dry_run:
        LOG.info("%s 枠は今日すでに送ってあります（%s）。送りません",
                 args.slot, already.get("sent_at", "時刻不明"))
        return 0

    payload = build(args.kind, digest)
    if args.kind == "digest" and not payload["embeds"]:
        LOG.error("配信できる Embed がありません。送信をやめます")
        return 1

    if args.dry_run:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        LOG.info("--dry-run のため送信しませんでした（%s / %s 枠）", args.kind, args.slot)
        return 0

    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook_url:
        LOG.error("DISCORD_WEBHOOK_URL が未設定です。.env を確認してください")
        return 2

    try:
        discord_publisher.post_to_discord(webhook_url, payload, discord_publisher.Options())
    except discord_publisher.PublishError as exc:
        LOG.error("送信に失敗しました: %s", redact(str(exc)))
        return 1

    state[args.slot] = {
        "date": today.isoformat(),
        "kind": args.kind,
        "sent_at": datetime.now(JST).isoformat(timespec="seconds"),
    }
    try:
        write_json_atomic(state_path, state)
    except OSError as exc:
        # 送れてはいるので失敗扱いにしない。次に同じ枠が動くと二重に送る可能性はある
        LOG.warning("送信済みの記録を書けませんでした (%s)", exc)

    LOG.info("送りました（%s / %s 枠 / %s の分）", args.kind, args.slot, made_on)
    return 0


if __name__ == "__main__":
    sys.exit(main())
