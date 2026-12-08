"""
コミュニティ枠・発信チャンネルの追加料金（Stripe の月額の追加項目）。

【ルール】
・プレミアムプラン（月額4,400円）には、コミュニティ枠1つと発信チャンネル1つが含まれる
・2つ目以降は、コミュニティ枠が1つにつき月1,100円、発信チャンネルが1つにつき月4,400円
・追加料金は、作った（または削除した）次の更新日から満額で増減する（日割りはしない）

【仕組み】
・誰がどのチャンネル・枠を持っているかを、スプレッドシートの「チャンネル管理」シートに記録する
  （作成リクエストを承認したときに自動で記録。前からあるものは管理者が !チャンネル登録 で登録）
・持っている数から「追加料金の数」を計算し、持ち主の Stripe の契約に追加項目として反映する
  （数を毎回計算し直すので、何度実行しても結果は同じ）

【プレミアムプランでなくなったとき】
・プレミアムプランから別のプラン（アフィリエイト・スタンダード）に変えた・解約したら、
  その人が持っている発信チャンネルとコミュニティ枠を「停止中」にする
    発信チャンネル … 会員から見えない状態にする（持ち主も見えない。管理者は見える）
    コミュニティ枠 … 投稿をロックして、書き込めない状態にする
  停止中のものは追加料金の数に入れない（その分の追加料金は外れる）
・猶予（CHANNEL_GRACE_DAYS 日、標準7日）のうちにプレミアムプランに戻せば、元どおりに戻す
・猶予が過ぎてもプレミアムプランでなければ、Discordから削除して「削除済み」にする

【必要な環境変数】
STRIPE_PRICE_EXTRA_POST    … 「コミュニティ枠の追加」月1,100円 の価格ID（price_...）
STRIPE_PRICE_EXTRA_CHANNEL … 「発信チャンネルの追加」月4,400円 の価格ID
（任意）CHANNEL_GRACE_DAYS … 停止してから削除するまでの日数（標準：7）
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta

import referral
from referral import _append, _get, _lock, _now_text, _rows, _update

SHEET_CHANNELS = "チャンネル管理"
referral._HEADERS[SHEET_CHANNELS] = [
    "種類", "チャンネルID", "名前", "持ち主DiscordID", "持ち主", "作成日", "追加料金（月額）", "状態", "メモ",
    "停止日", "停止前の設定",
]

KIND_POST = "p"     # コミュニティ枠（forum_request.KIND_POST と同じ）
KIND_CHANNEL = "c"  # 発信チャンネル（forum_request.KIND_CHANNEL と同じ）
KIND_LABEL = {KIND_POST: "コミュニティ枠", KIND_CHANNEL: "発信チャンネル"}
FEE = {KIND_POST: 1100, KIND_CHANNEL: 4400}
INCLUDED = 1  # プレミアムプランに含まれる数（種類ごと）

STATUS_ACTIVE = "有効"
STATUS_DELETED = "削除済み"
STATUS_SUSPENDED = "停止中"  # プレミアムプランでなくなったため停止（猶予が過ぎたら削除）

GRACE_DAYS = int(os.getenv("CHANNEL_GRACE_DAYS", "7") or 7)


def _price_id(kind: str) -> str:
    return referral.PRICE_EXTRA_POST if kind == KIND_POST else referral.PRICE_EXTRA_CHANNEL


def _owned(discord_id: str, kind: str) -> list[dict]:
    rows = [
        r for r in _rows(SHEET_CHANNELS)
        if r["持ち主DiscordID"] == str(discord_id) and r["種類"] == KIND_LABEL[kind] and r["状態"] == STATUS_ACTIVE
    ]
    return sorted(rows, key=lambda r: (r["作成日"], r["_row"]))


def fee_if_added(discord_id: str, kind: str) -> int:
    """この人がもう1つ作ったときにかかる追加料金（含まれる数の範囲なら0）。"""
    with _lock:
        return FEE[kind] if len(_owned(discord_id, kind)) >= INCLUDED else 0


def register(kind: str, channel_id: int | str, name: str, owner_id: int | str, owner_name: str, note: str = ""):
    """チャンネル・枠を「チャンネル管理」に記録する（同じチャンネルが既にあれば持ち主などを書き直す）。"""
    with _lock:
        existing = next((r for r in _rows(SHEET_CHANNELS) if r["チャンネルID"] == str(channel_id)), None)
        item = {
            "種類": KIND_LABEL[kind], "チャンネルID": str(channel_id), "名前": name,
            "持ち主DiscordID": str(owner_id), "持ち主": owner_name,
            "作成日": existing["作成日"] if existing else _now_text(),
            "追加料金（月額）": existing["追加料金（月額）"] if existing else "", "状態": STATUS_ACTIVE, "メモ": note,
            "停止日": "", "停止前の設定": "",
        }
        if existing is not None:
            _update(SHEET_CHANNELS, existing["_row"], item)
        else:
            _append(SHEET_CHANNELS, item)


def mark_deleted(channel_id: int | str) -> str | None:
    """チャンネル・枠が削除されたら記録を「削除済み」にする。持ち主のDiscordIDを返す（記録が無ければ None）。"""
    with _lock:
        row = next(
            (r for r in _rows(SHEET_CHANNELS) if r["チャンネルID"] == str(channel_id) and r["状態"] == STATUS_ACTIVE),
            None,
        )
        if row is None:
            return None
        row.update({"状態": STATUS_DELETED, "追加料金（月額）": "", "メモ": f"{_now_text()} に削除"})
        _update(SHEET_CHANNELS, row["_row"], row)
        return row["持ち主DiscordID"]


def kind_of(row: dict) -> str:
    return KIND_POST if row["種類"] == KIND_LABEL[KIND_POST] else KIND_CHANNEL


def rows_of(discord_id: str, status: str) -> list[dict]:
    """この人が持っているチャンネル・枠のうち、指定した状態のもの。"""
    with _lock:
        return [r for r in _rows(SHEET_CHANNELS) if r["持ち主DiscordID"] == str(discord_id) and r["状態"] == status]


def mark_suspended(channel_id: int | str, saved: dict | None):
    """「停止中」にする。saved は元に戻すための権限の設定（発信チャンネルのみ）。"""
    _set_status(channel_id, STATUS_ACTIVE, {
        "状態": STATUS_SUSPENDED, "追加料金（月額）": "", "停止日": referral._now_text(),
        "停止前の設定": json.dumps(saved, ensure_ascii=False) if saved else "",
        "メモ": f"{referral._now_text()} にプレミアムプランでなくなったため停止",
    })


def mark_restored(channel_id: int | str):
    """「停止中」から「有効」に戻す。"""
    _set_status(channel_id, STATUS_SUSPENDED, {
        "状態": STATUS_ACTIVE, "停止日": "", "停止前の設定": "",
        "メモ": f"{referral._now_text()} にプレミアムプランに戻ったため再開",
    })


def mark_removed(channel_id: int | str, memo: str):
    """「停止中」のものを、猶予が過ぎて削除したので「削除済み」にする。"""
    _set_status(channel_id, STATUS_SUSPENDED, {"状態": STATUS_DELETED, "停止前の設定": "", "メモ": memo})


def _set_status(channel_id: int | str, current: str, changes: dict):
    with _lock:
        row = next(
            (r for r in _rows(SHEET_CHANNELS) if r["チャンネルID"] == str(channel_id) and r["状態"] == current), None
        )
        if row is None:
            return
        row.update(changes)
        _update(SHEET_CHANNELS, row["_row"], row)


def saved_settings(row: dict) -> dict:
    try:
        return json.loads(row.get("停止前の設定") or "{}")
    except ValueError:
        return {}


def due_for_removal() -> list[dict]:
    """停止してから猶予（GRACE_DAYS日）が過ぎたもの。"""
    limit = datetime.now(referral.JST).replace(tzinfo=None) - timedelta(days=GRACE_DAYS)
    due = []
    with _lock:
        for row in _rows(SHEET_CHANNELS):
            if row["状態"] != STATUS_SUSPENDED:
                continue
            try:
                stopped = datetime.strptime(row["停止日"], "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue  # 停止日が読めないものは消さない（管理者が確認する）
            if stopped <= limit:
                due.append(row)
    return due


def removal_date_text(row_or_now: dict | None = None) -> str:
    """削除予定日（停止日＋猶予）。引数なしなら今から猶予後。"""
    base = datetime.now(referral.JST)
    if row_or_now:
        try:
            base = datetime.strptime(row_or_now["停止日"], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    return (base + timedelta(days=GRACE_DAYS)).strftime("%Y-%m-%d")


def sync(discord_id: str) -> dict:
    """
    この人の追加料金を、持っている数に合わせて Stripe の契約に反映する。
    戻り値：{"extra": {種類: 追加料金の数}, "monthly": 追加料金の合計（円）, "status": 結果}
      status … "ok"／"none"（追加料金なし）／"no_subscription"（Discordと結び付いた契約が無い）
              ／"no_price"（追加料金の価格IDが未設定）
    """
    result = {"extra": {}, "monthly": 0, "status": "ok"}
    with _lock:
        for kind in (KIND_POST, KIND_CHANNEL):
            owned = _owned(discord_id, kind)
            result["extra"][kind] = max(0, len(owned) - INCLUDED)
            # シートの「追加料金（月額）」：古い順に、含まれる数を超えた分に金額を書く
            for index, row in enumerate(owned):
                fee = FEE[kind] if index >= INCLUDED else 0
                if str(row["追加料金（月額）"]) != str(fee):
                    row["追加料金（月額）"] = fee
                    _update(SHEET_CHANNELS, row["_row"], row)
        result["monthly"] = sum(FEE[k] * n for k, n in result["extra"].items())

        subscriptions = referral.alive_subscriptions_of(discord_id) if referral.is_configured() else []
        if not subscriptions:
            result["status"] = "no_subscription" if result["monthly"] else "none"
            return result
        subscription = subscriptions[0]
        items = _get(subscription, "items", "data", default=[]) or []
        for kind, quantity in result["extra"].items():
            price_id = _price_id(kind)
            if not price_id:
                if quantity:
                    result["status"] = "no_price"
                continue
            item = next((i for i in items if _get(i, "price", "id", default="") == price_id), None)
            # proration_behavior="none"：日割りせず、次回の更新日から満額で増減する
            if quantity and item is None:
                referral._stripe().SubscriptionItem.create(
                    subscription=subscription["id"], price=price_id, quantity=quantity, proration_behavior="none"
                )
            elif quantity and int(_get(item, "quantity", default=0) or 0) != quantity:
                referral._stripe().SubscriptionItem.modify(item["id"], quantity=quantity, proration_behavior="none")
            elif not quantity and item is not None:
                referral._stripe().SubscriptionItem.delete(item["id"], proration_behavior="none")
        if result["status"] == "ok" and not result["monthly"]:
            result["status"] = "none"
    return result


def describe(result: dict) -> str:
    """sync の結果を、管理者向けの1〜2行の文にする。"""
    parts = [f"{KIND_LABEL[k]}の追加 {n}つ（月{FEE[k] * n:,}円）" for k, n in result["extra"].items() if n]
    if result["status"] == "none":
        return "追加料金：なし（プレミアムプランに含まれる数の範囲内）"
    text = "追加料金：" + "、".join(parts) + f" ＝ 月{result['monthly']:,}円"
    if result["status"] == "ok":
        return text + "（次回の更新日から請求）"
    if result["status"] == "no_subscription":
        return text + "\n⚠️ Discordと結び付いたStripeの契約が無いため、請求を設定できませんでした。" \
            "`!契約紐付け @会員 メールアドレス` のあと `!追加料金同期 @会員` を打ってください（会費免除の方は対象外）。"
    return text + "\n⚠️ RailwayのVariablesに追加料金の価格ID（STRIPE_PRICE_EXTRA_POST／STRIPE_PRICE_EXTRA_CHANNEL）がありません。"
