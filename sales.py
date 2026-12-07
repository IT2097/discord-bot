"""
リジェコミュニティの売上の管理（Stripe 連携）。

【記録するシート】
・「売上明細」… リジェの請求書が支払われるたびに1行（Stripe の invoice.paid の知らせで記録）
   お試し中の 0円 の請求書は記録しない。DFS Collective など、リジェ以外のサービスの請求書も記録しない。
   返金されたら（charge.refunded の知らせ）、その行の「返金額」を書き換える。
・「月別売上」… 「売上明細」「紹介報酬」「契約者一覧」から月ごとに計算し直して、まるごと書き直す
   （6時間ごとの定期処理と、!売上集計 で更新。手で書き込んだ内容は残らないので、メモは別のシートへ）

【Stripe 側の設定】
Webhook の送信するイベントに invoice.paid と charge.refunded を入れておく（charge.refunded は売上のために追加）。
最初の1回は !売上同期 で、これまでの支払いを取り込む。

【金額の見方】
・請求額      … その月の請求の合計（プラン料金＋追加料金）
・紹介特典の差し引き … 紹介特典のクレジットで会費から差し引いた分（その分は入金されない）
・入金額      … 実際にカードから入金された額（＝請求額 − 紹介特典の差し引き）
・紹介報酬の振込 … 会費から差し引ききれず、口座に振り込む紹介報酬（付与した月で数える）
・差引売上    … 入金額 − 返金額 − 紹介報酬の振込
  （Stripe の決済手数料は含めていない）
"""

from __future__ import annotations

import time
from datetime import datetime

import referral
from referral import JST, _append, _get, _lock, _now_text, _rows, _sheet, _stripe, _update

SHEET_SALES = "売上明細"
SHEET_MONTHLY = "月別売上"

referral._HEADERS[SHEET_SALES] = [
    "支払日", "名前", "メールアドレス", "DiscordID", "プラン", "種類",
    "プラン料金", "追加料金", "請求額", "紹介特典の差し引き", "入金額", "返金額",
    "紹介コード", "Stripe請求書ID", "StripeサブスクリプションID", "Stripe顧客ID", "記録日時",
]
_PLAN_COLUMNS = [referral.PLAN_GENERAL, referral.PLAN_AFFILIATE, referral.PLAN_CREATOR, referral.PLAN_LEGACY]
referral._HEADERS[SHEET_MONTHLY] = [
    "月", "入金件数", *_PLAN_COLUMNS, "追加料金", "請求額", "紹介特典の差し引き", "入金額", "返金額",
    "紹介報酬の振込", "差引売上", "新規契約", "うちお試しで開始", "お試しから有料", "解約", "更新日時",
]

KIND_FIRST = "初回"
KIND_AFTER_TRIAL = "お試し後の初回"
KIND_RENEWAL = "更新"
KIND_OTHER = "プラン変更など"


def _int(value) -> int:
    text = str(value or "").replace(",", "").strip()
    try:
        return int(float(text))
    except ValueError:
        return 0


def _line_price_id(line) -> str:
    # API のバージョンによって、請求書の明細の価格IDの場所が違う
    return (
        _get(line, "price", "id", default="")
        or _get(line, "pricing", "price_details", "price", default="")
        or _get(line, "plan", "id", default="")
        or ""
    )


def _split_lines(invoice) -> tuple[int, int]:
    """請求書の明細を（プラン料金, 追加料金）に分ける。"""
    plan_total, addon_total = 0, 0
    lines = _get(invoice, "lines", "data", default=[]) or []
    if _get(invoice, "lines", "has_more", default=False):
        lines = list(_stripe().Invoice.list_lines(invoice["id"], limit=100).auto_paging_iter())
    for line in lines:
        amount = int(_get(line, "amount", default=0) or 0)
        if _line_price_id(line) in referral.ADDON_PRICE_IDS:
            addon_total += amount
        else:
            plan_total += amount
    return plan_total, addon_total


def _kind_of(invoice, subscription, rows_of_subscription: list[dict]) -> str:
    """請求の種類（初回・お試し後の初回・更新・プラン変更など）。"""
    reason = _get(invoice, "billing_reason", default="")
    if reason == "subscription_create":
        return KIND_FIRST
    trial_end = _get(subscription, "trial_end")
    trial_removed = _get(subscription, "metadata", "trial_removed", default="")
    if trial_end and not trial_removed:
        # お試しが終わって最初の請求は、請求の期間がお試しの終わりから始まる
        for line in _get(invoice, "lines", "data", default=[]) or []:
            start = _get(line, "period", "start", default=0) or 0
            if abs(int(start) - int(trial_end)) < 3600:
                return KIND_AFTER_TRIAL
    if trial_removed and not rows_of_subscription:
        return KIND_FIRST  # お試しを外してすぐ課金した、最初の請求
    if reason == "subscription_cycle":
        return KIND_RENEWAL
    return KIND_OTHER


def record_invoice(invoice, existing_rows: list[dict] | None = None) -> bool:
    """
    支払われた請求書を「売上明細」に1行追加する（同じ請求書は1回だけ）。記録したら True。
    existing_rows … まとめて記録するときに、毎回シートを読み直さないで済むように渡す。
    """
    total = int(_get(invoice, "total", default=0) or 0)
    if total <= 0:
        return False  # お試し中の 0円 の請求書など
    subscription_id = referral._subscription_id_of_invoice(invoice)
    if not subscription_id:
        return False  # 契約に結び付かない請求（単発の請求など）は扱わない
    with _lock:
        rows = existing_rows if existing_rows is not None else _rows(SHEET_SALES)
        if any(r["Stripe請求書ID"] == invoice["id"] for r in rows):
            return False  # 同じ知らせが2回届いた
        subscription = _stripe().Subscription.retrieve(subscription_id)
        if referral._is_other_service(subscription):
            return False  # DFS Collective など
        customer = referral._customer(subscription["customer"])
        plan_total, addon_total = _split_lines(invoice)
        amount_paid = int(_get(invoice, "amount_paid", default=0) or 0)
        amount_due = int(_get(invoice, "amount_due", default=total) or 0)
        paid_at = _get(invoice, "status_transitions", "paid_at") or _get(invoice, "created") or time.time()
        item = {
            "支払日": referral._date_text(paid_at),
            "名前": _get(customer, "name", default=""),
            "メールアドレス": _get(customer, "email", default=""),
            "DiscordID": _get(subscription, "metadata", "discord_id", default=""),
            "プラン": referral._plan_of_subscription(subscription),
            "種類": _kind_of(invoice, subscription, [r for r in rows if r["StripeサブスクリプションID"] == subscription_id]),
            "プラン料金": plan_total,
            "追加料金": addon_total,
            "請求額": total,
            "紹介特典の差し引き": max(0, total - amount_due),
            "入金額": amount_paid,
            "返金額": 0,
            "紹介コード": _get(subscription, "metadata", "referral_code", default=""),
            "Stripe請求書ID": invoice["id"],
            "StripeサブスクリプションID": subscription_id,
            "Stripe顧客ID": customer["id"],
            "記録日時": _now_text(),
        }
        _append(SHEET_SALES, item)
        rows.append(item)
        return True


def _invoice_id_of_charge(charge) -> str:
    invoice_id = _get(charge, "invoice", default="")  # 古いAPIのバージョン
    if invoice_id:
        return invoice_id
    intent = _get(charge, "payment_intent", default="")
    if not intent:
        return ""
    try:  # 新しいAPIのバージョンでは、請求書の支払い（InvoicePayment）から探す
        payments = _stripe().InvoicePayment.list(payment={"type": "payment_intent", "payment_intent": intent}, limit=1)
        for payment in payments.data:
            return _get(payment, "invoice", default="") or ""
    except Exception as error:  # noqa: BLE001
        print(f"返金された支払いの請求書を探せませんでした：{error}")
    return ""


def record_refund(charge) -> bool:
    """返金があったら「売上明細」のその請求書の行の「返金額」を書き換える。書き換えたら True。"""
    invoice_id = _invoice_id_of_charge(charge)
    if not invoice_id:
        return False
    with _lock:
        row = next((r for r in _rows(SHEET_SALES) if r["Stripe請求書ID"] == invoice_id), None)
        if row is None:
            return False  # リジェ以外の請求書、またはまだ記録していない請求書（!売上同期 で返金も読み直す）
        refunded = referral.invoice_refunded_amount(invoice_id)
        if _int(row["返金額"]) == refunded:
            return False
        row["返金額"] = refunded
        _update(SHEET_SALES, row["_row"], row)
        return True


def sync_invoices(since: datetime | None = None) -> dict:
    """
    Stripe の支払い済みの請求書を読み込んで、「売上明細」に足りない分を記録する（管理者コマンド用）。
    返金額も読み直す。最後に「月別売上」を作り直す。
    """
    result = {"checked": 0, "added": 0, "refunds": 0}
    params = {"status": "paid", "limit": 100}
    if since is not None:
        params["created"] = {"gte": int(since.timestamp())}
    with _lock:
        rows = _rows(SHEET_SALES)
        by_invoice = {r["Stripe請求書ID"]: r for r in rows}
        for invoice in _stripe().Invoice.list(**params).auto_paging_iter():
            result["checked"] += 1
            if invoice["id"] in by_invoice:
                continue
            if record_invoice(invoice, existing_rows=rows):
                result["added"] += 1
                time.sleep(1.1)  # シートの書き込み回数の上限（1分あたり60回）に当たらないように
        # 返金の読み直し（返金の知らせを受け取る前の分も拾う）
        for row in _rows(SHEET_SALES):
            if since is not None and row["支払日"] < since.strftime("%Y-%m-%d"):
                continue
            try:
                refunded = referral.invoice_refunded_amount(row["Stripe請求書ID"])
            except Exception as error:  # noqa: BLE001
                print(f"請求書 {row['Stripe請求書ID']} の返金を確認できませんでした：{error}")
                continue
            if refunded != _int(row["返金額"]):
                row["返金額"] = refunded
                _update(SHEET_SALES, row["_row"], row)
                result["refunds"] += 1
                time.sleep(1.1)
        rebuild_monthly()
    return result


def _blank_month(month: str) -> dict:
    item = {h: 0 for h in referral._HEADERS[SHEET_MONTHLY]}
    item["月"] = month
    return item


def monthly_totals() -> dict[str, dict]:
    """月（YYYY-MM）→ その月の集計。"""
    months: dict[str, dict] = {}

    def month_of(key: str) -> dict:
        return months.setdefault(key, _blank_month(key))

    for row in _rows(SHEET_SALES):
        if not row["支払日"]:
            continue
        m = month_of(row["支払日"][:7])
        m["入金件数"] += 1
        if row["プラン"] in _PLAN_COLUMNS:
            m[row["プラン"]] += _int(row["プラン料金"])
        m["追加料金"] += _int(row["追加料金"])
        m["請求額"] += _int(row["請求額"])
        m["紹介特典の差し引き"] += _int(row["紹介特典の差し引き"])
        m["入金額"] += _int(row["入金額"])
        m["返金額"] += _int(row["返金額"])
        if row["種類"] == KIND_AFTER_TRIAL:
            m["お試しから有料"] += 1
    for row in _rows(referral.SHEET_REWARDS):
        if row["状態"] == referral.STATUS_GRANTED and row["付与日"] and _int(row["振込"]) > 0:
            month_of(row["付与日"][:7])["紹介報酬の振込"] += _int(row["振込"])
    for row in _rows(referral.SHEET_SUBSCRIBERS):
        if row["開始日"]:
            m = month_of(row["開始日"][:7])
            m["新規契約"] += 1
            if row.get("お試し終了日"):
                m["うちお試しで開始"] += 1
        if row["解約日"]:
            month_of(row["解約日"][:7])["解約"] += 1
    for m in months.values():
        m["差引売上"] = m["入金額"] - m["返金額"] - m["紹介報酬の振込"]
    return months


def rebuild_monthly() -> dict[str, dict]:
    """「月別売上」シートを、まるごと計算し直して書き直す。集計を返す。"""
    with _lock:
        months = monthly_totals()
        headers = referral._HEADERS[SHEET_MONTHLY]
        now = _now_text()
        values = [headers]
        for key in sorted(months, reverse=True):  # 新しい月を上に
            months[key]["更新日時"] = now
            values.append([months[key][h] for h in headers])
        sheet = _sheet(SHEET_MONTHLY)
        sheet.clear()
        if sheet.row_count < len(values):
            sheet.add_rows(len(values) - sheet.row_count)
        sheet.update(range_name="A1", values=values, value_input_option="RAW")
        return months


def describe_month(month: dict) -> str:
    """Discord に表示する、1か月分の売上のまとめ。"""
    plans = "／".join(f"{p.replace('プラン', '')} {month[p]:,}円" for p in _PLAN_COLUMNS if month[p])
    return "\n".join([
        f"**{month['月']}**",
        f"・入金額：{month['入金額']:,}円（{month['入金件数']}件）／請求額：{month['請求額']:,}円",
        f"　内訳：{plans or 'なし'}／追加料金 {month['追加料金']:,}円",
        f"・紹介特典の差し引き：{month['紹介特典の差し引き']:,}円／紹介報酬の振込：{month['紹介報酬の振込']:,}円"
        f"／返金：{month['返金額']:,}円",
        f"・差引売上：**{month['差引売上']:,}円**",
        f"・新規契約：{month['新規契約']}件（うちお試しで開始 {month['うちお試しで開始']}件）"
        f"／お試しから有料：{month['お試しから有料']}件／解約：{month['解約']}件",
    ])


def this_and_last_month(months: dict[str, dict]) -> list[dict]:
    today = datetime.now(JST)
    this_key = today.strftime("%Y-%m")
    last_key = f"{today.year - 1}-12" if today.month == 1 else f"{today.year:04d}-{today.month - 1:02d}"
    return [months.get(k) or _blank_month(k) for k in (this_key, last_key)]
