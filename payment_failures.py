"""
2ヶ月目以降の支払い（更新の請求）でカード決済ができなかった人の一覧（Stripe 連携）。

【記録するシート】
・「決済失敗」… 決済に失敗した請求書ごとに1行。失敗の理由（カードの残高不足・期限切れなど）も日本語で載せる。
   1回目の支払い（申し込み時・お試しが終わって最初の支払い）は載せない。
   失敗したあと、再試行や会員のカード変更で払えた請求書も「今の状態：支払い済み」として残す。
   DFS Collective など、リジェ以外のサービスの請求書も「サービス」の列を分けて載せる。
   会費免除の人（入力シートの「会費免除」が「はい」など）は載せない。前から載っていた行は、定期処理で消す。
   「メモ」の列だけは手で書き込んでよい（作り直しても残す）。それ以外の列は自動で書き直す。

【更新のタイミング】
・Stripe の invoice.payment_failed の知らせ … その請求書の行を追加・更新
・Stripe の invoice.paid の知らせ          … 載っている請求書なら「支払い済み」に更新
・6時間ごとの定期処理                       … まだ払われていない行の状態を読み直す
・!決済失敗同期                              … Stripe の請求書をすべて読み直して、シートを作り直す

【Stripe 側の設定】
Webhook の送信するイベントに invoice.payment_failed を追加しておく。
"""

from __future__ import annotations

import time
from datetime import datetime

import referral
from referral import JST, _append, _get, _lock, _now_text, _rows, _sheet, _stripe, _update

SHEET_FAILURES = "決済失敗"

referral._HEADERS[SHEET_FAILURES] = [
    "最初の失敗日", "名前", "メールアドレス", "DiscordID", "サービス", "プラン", "何回目の支払い", "請求額",
    "今の状態", "失敗の回数", "失敗の理由", "理由の詳細", "カード", "最後の失敗日", "次の再試行日",
    "契約の状態", "メモ", "Stripeの請求書ページ",
    "Stripe請求書ID", "StripeサブスクリプションID", "Stripe顧客ID", "更新日時",
]

SERVICE_REJE = "リジェ"
SERVICE_OTHER = "リジェ以外（DFS Collectiveなど）"

STATE_UNPAID = "未払い（Stripeが再試行中）"
STATE_PAID = "支払い済み（失敗のあと支払われた）"
STATE_UNCOLLECTIBLE = "回収不能"
STATE_VOID = "請求の取り消し"
_STATE_BY_STATUS = {"open": STATE_UNPAID, "paid": STATE_PAID, "uncollectible": STATE_UNCOLLECTIBLE, "void": STATE_VOID}

_SUBSCRIPTION_STATUS = {
    "active": "契約中",
    "trialing": "お試し中",
    "past_due": "支払い遅れ（再試行中）",
    "unpaid": "未払いで停止",
    "canceled": "解約済み",
    "incomplete": "未完了",
    "incomplete_expired": "未完了のまま期限切れ",
    "paused": "一時停止",
}

# カード会社から返ってくる、断られた理由（decline_code）
_DECLINE_REASONS = {
    "insufficient_funds": "残高・利用枠の不足",
    "expired_card": "カードの有効期限切れ",
    "card_velocity_exceeded": "利用限度額・回数の超過",
    "withdrawal_count_limit_exceeded": "利用限度額・回数の超過",
    "lost_card": "紛失届の出ているカード",
    "stolen_card": "盗難届の出ているカード",
    "pickup_card": "カード会社が利用を止めているカード",
    "restricted_card": "利用が制限されているカード",
    "do_not_honor": "カード会社に断られた（理由は非公開）",
    "generic_decline": "カード会社に断られた（理由は非公開）",
    "call_issuer": "カード会社に断られた（会員からカード会社へ問い合わせが必要）",
    "card_not_supported": "このカードでは定期支払いができない",
    "currency_not_supported": "このカードでは日本円の支払いができない",
    "transaction_not_allowed": "このカードでは定期支払いができない",
    "not_permitted": "このカードでは定期支払いができない",
    "service_not_allowed": "このカードでは定期支払いができない",
    "fraudulent": "不正利用の疑いで断られた",
    "merchant_blacklist": "不正利用の疑いで断られた",
    "security_violation": "不正利用の疑いで断られた",
    "incorrect_number": "カード番号の誤り",
    "invalid_number": "カード番号の誤り",
    "incorrect_cvc": "セキュリティコードの誤り",
    "invalid_cvc": "セキュリティコードの誤り",
    "invalid_expiry_month": "有効期限の誤り",
    "invalid_expiry_year": "有効期限の誤り",
    "incorrect_zip": "郵便番号の誤り",
    "authentication_required": "本人確認（3Dセキュア）が必要",
    "approve_with_id": "カード会社の承認が取れなかった",
    "issuer_not_available": "カード会社につながらなかった",
    "processing_error": "決済の処理中のエラー",
    "reenter_transaction": "決済の処理中のエラー",
    "try_again_later": "一時的なエラー",
    "account_closed": "解約されたカード・口座",
    "new_account_information_available": "カードの情報が古い（新しいカードがある）",
    "no_action_taken": "カード会社に断られた（理由は非公開）",
    "revocation_of_authorization": "会員がカード会社に支払いの停止を依頼",
    "revocation_of_all_authorizations": "会員がカード会社に支払いの停止を依頼",
    "stop_payment_order": "会員がカード会社に支払いの停止を依頼",
    "highest_risk_level": "Stripeの不正防止で止めた",
}

# 決済のエラーの種類（failure_code・エラーの code）
_ERROR_REASONS = {
    "card_declined": "カード会社に断られた",
    "expired_card": "カードの有効期限切れ",
    "incorrect_cvc": "セキュリティコードの誤り",
    "incorrect_number": "カード番号の誤り",
    "processing_error": "決済の処理中のエラー",
    "authentication_required": "本人確認（3Dセキュア）が必要",
    "payment_intent_authentication_failure": "本人確認（3Dセキュア）に失敗・未完了",
    "card_decline_rate_limit_exceeded": "短い間に何度も断られたため一時停止",
    "payment_method_not_available": "支払い方法が使えない",
    "invoice_no_customer_line_items": "請求の内容がない",
}


def _int(value) -> int:
    text = str(value or "").replace(",", "").strip()
    try:
        return int(float(text))
    except ValueError:
        return 0


def _reason_text(failure_code: str, decline_code: str, outcome_reason: str = "") -> str:
    for code in (decline_code, outcome_reason):
        if code and code in _DECLINE_REASONS:
            return _DECLINE_REASONS[code]
    if failure_code and failure_code in _ERROR_REASONS:
        reason = _ERROR_REASONS[failure_code]
        return reason if not decline_code else f"{reason}（{decline_code}）"
    return failure_code or decline_code or "不明"


def _payment_intents_of(invoice) -> list:
    """請求書の支払い（PaymentIntent）の一覧。API のバージョンによってたどり方が違う。"""
    intent_ids = []
    if _get(invoice, "payment_intent"):  # 古いAPIのバージョン
        intent_ids.append(_get(invoice, "payment_intent"))
    else:
        try:
            for payment in _stripe().InvoicePayment.list(invoice=invoice["id"], limit=20).data:
                intent = _get(payment, "payment", "payment_intent")
                if intent and intent not in intent_ids:
                    intent_ids.append(intent)
        except Exception as error:  # noqa: BLE001
            print(f"請求書 {invoice['id']} の支払いを確認できませんでした：{error}")
    intents = []
    for intent_id in intent_ids:
        if not isinstance(intent_id, str):
            intent_id = _get(intent_id, "id")
        try:
            intents.append(_stripe().PaymentIntent.retrieve(intent_id))
        except Exception as error:  # noqa: BLE001
            print(f"支払い {intent_id} を確認できませんでした：{error}")
    return intents


def _failed_attempts(invoice) -> tuple[list, list]:
    """（失敗した Charge の一覧（古い順）, PaymentIntent の一覧）。"""
    intents = _payment_intents_of(invoice)
    failed = []
    for intent in intents:
        try:
            charges = _stripe().Charge.list(payment_intent=intent["id"], limit=100).auto_paging_iter()
            failed.extend(c for c in charges if _get(c, "status") == "failed")
        except Exception as error:  # noqa: BLE001
            print(f"支払い {intent['id']} の決済を確認できませんでした：{error}")
    failed.sort(key=lambda c: _get(c, "created", default=0) or 0)
    return failed, intents


def _card_text(charge) -> str:
    card = _get(charge, "payment_method_details", "card")
    if not card:
        return ""
    brand = str(_get(card, "brand", default="") or "").upper()
    last4 = _get(card, "last4", default="") or ""
    month = _get(card, "exp_month", default="")
    year = _get(card, "exp_year", default="")
    expiry = f"（期限 {int(month):02d}/{str(year)[-2:]}）" if month and year else ""
    return f"{brand} ****{last4}{expiry}".strip()


def _paid_count_before(subscription_id: str, invoice) -> int:
    """この請求書より前に、同じ契約で実際に支払われた（0円でない）請求書の数。"""
    created = _get(invoice, "created", default=0) or 0
    count = 0
    for other in _stripe().Invoice.list(subscription=subscription_id, status="paid", limit=100).auto_paging_iter():
        if other["id"] == invoice["id"]:
            continue
        if (_get(other, "created", default=0) or 0) < created and (_get(other, "amount_paid", default=0) or 0) > 0:
            count += 1
    return count


def _is_target(invoice) -> bool:
    """毎月の更新の請求で、決済を1回以上試した請求書か（中身はあとで詳しく確かめる）。"""
    if _get(invoice, "billing_reason") != "subscription_cycle":
        return False  # 申し込み時の請求・プラン変更の差額などは対象外
    if int(_get(invoice, "total", default=0) or 0) <= 0:
        return False
    if not referral._subscription_id_of_invoice(invoice):
        return False
    return int(_get(invoice, "attempt_count", default=0) or 0) >= 1 and _get(invoice, "status") != "draft"


def build_row(invoice) -> dict | None:
    """
    決済に失敗した、2ヶ月目以降の請求書の行を作る。対象でなければ None。
    （1回で支払えた請求書・1回目の支払いの請求書は None）
    """
    if not _is_target(invoice):
        return None
    if _get(invoice, "status") == "paid" and int(_get(invoice, "attempt_count", default=0) or 0) <= 1:
        return None  # 1回で支払えた
    subscription_id = referral._subscription_id_of_invoice(invoice)
    paid_before = _paid_count_before(subscription_id, invoice)
    if paid_before < 1:
        return None  # 1回目の支払い（お試しが終わって最初の支払いなど）
    failed, intents = _failed_attempts(invoice)
    if not failed and _get(invoice, "status") == "paid":
        return None  # 試した回数は2回以上でも、失敗の記録がない（失敗ではない）
    subscription = _stripe().Subscription.retrieve(subscription_id)
    customer = referral._customer(subscription["customer"])

    if failed:
        last = failed[-1]
        failure_code = _get(last, "failure_code", default="") or ""
        decline_code = _get(last, "outcome", "reason", default="") or ""
        reason = _reason_text(failure_code, decline_code)
        detail_parts = [
            _get(last, "failure_message", default="") or "",
            _get(last, "outcome", "seller_message", default="") or "",
        ]
        codes = "／".join(c for c in dict.fromkeys((failure_code, decline_code)) if c)
        detail = " ".join(p for p in dict.fromkeys(detail_parts) if p)
        if codes:
            detail = f"{detail}（{codes}）" if detail else codes
        card = _card_text(last)
        first_failed = referral._date_text(_get(failed[0], "created"))
        last_failed = referral._date_text(_get(last, "created"))
        failed_count = len(failed)
    else:
        # 決済まで進まなかった（カードの登録がない・本人確認が必要など）
        error = None
        for intent in intents:
            error = _get(intent, "last_payment_error") or error
        failure_code = _get(error, "code", default="") or ""
        decline_code = _get(error, "decline_code", default="") or ""
        if error:
            reason = _reason_text(failure_code, decline_code)
            detail = _get(error, "message", default="") or ""
        elif not _get(invoice, "default_payment_method") and not _get(subscription, "default_payment_method") \
                and not _get(customer, "invoice_settings", "default_payment_method"):
            reason, detail = "支払い方法（カード）が登録されていない", ""
        else:
            reason, detail = "不明", ""
        card = ""
        when = _get(invoice, "status_transitions", "finalized_at") or _get(invoice, "created")
        first_failed = last_failed = referral._date_text(when)
        failed_count = max(1, int(_get(invoice, "attempt_count", default=1) or 1) - (1 if _get(invoice, "status") == "paid" else 0))

    next_attempt = _get(invoice, "next_payment_attempt")
    sub_status = _get(subscription, "status", default="")
    sub_state = _SUBSCRIPTION_STATUS.get(sub_status, sub_status)
    if _get(subscription, "cancel_at_period_end") and sub_status not in ("canceled",):
        sub_state += "（期間の終わりで解約予定）"
    return {
        "最初の失敗日": first_failed,
        "名前": _get(customer, "name", default="") or "",
        "メールアドレス": _get(customer, "email", default="") or "",
        "DiscordID": _get(subscription, "metadata", "discord_id", default="") or "",
        "サービス": SERVICE_OTHER if referral._is_other_service(subscription) else SERVICE_REJE,
        "プラン": referral._plan_of_subscription(subscription),
        "何回目の支払い": f"{paid_before + 1}回目",
        "請求額": int(_get(invoice, "amount_due", default=0) or _get(invoice, "total", default=0) or 0),
        "今の状態": _STATE_BY_STATUS.get(_get(invoice, "status"), _get(invoice, "status", default="")),
        "失敗の回数": failed_count,
        "失敗の理由": reason,
        "理由の詳細": detail,
        "カード": card,
        "最後の失敗日": last_failed,
        "次の再試行日": referral._date_text(next_attempt) if next_attempt and _get(invoice, "status") == "open" else "",
        "契約の状態": sub_state,
        "Stripeの請求書ページ": f"https://dashboard.stripe.com/invoices/{invoice['id']}",
        "Stripe請求書ID": invoice["id"],
        "StripeサブスクリプションID": subscription_id,
        "Stripe顧客ID": customer["id"],
        "更新日時": _now_text(),
    }


def _exempt_checker():
    """
    「決済失敗」の行が会費免除の人のものかを調べる関数を返す。
    行に DiscordID が無いときは、「契約者一覧」で契約から DiscordID を探す。
    """
    exempt = referral.exempt_members()
    if not exempt:
        return lambda row: False
    linked = {
        r["StripeサブスクリプションID"]: r["DiscordID"]
        for r in _rows(referral.SHEET_SUBSCRIBERS) if r["StripeサブスクリプションID"]
    }
    return lambda row: (row["DiscordID"] or linked.get(row["StripeサブスクリプションID"], "")) in exempt


def _remove_exempt_rows() -> int:
    """会費免除の人の行を「決済失敗」から消す。消した行の数を返す。"""
    is_exempt = _exempt_checker()
    numbers = [r["_row"] for r in _rows(SHEET_FAILURES) if is_exempt(r)]
    for number in sorted(numbers, reverse=True):  # 行番号がずれないように、下から消す
        _sheet(SHEET_FAILURES).delete_rows(number)
    return len(numbers)


def record_invoice(invoice) -> bool:
    """
    Webhook 用：請求書の行を追加・更新する。
    invoice.payment_failed なら追加か更新、invoice.paid なら載っている行だけ更新する。変えたら True。
    """
    if not _is_target(invoice):
        return False
    with _lock:
        rows = _rows(SHEET_FAILURES)
        existing = next((r for r in rows if r["Stripe請求書ID"] == invoice["id"]), None)
        if existing is None and _get(invoice, "status") == "paid" \
                and int(_get(invoice, "attempt_count", default=0) or 0) <= 1:
            return False  # 1回で支払えた、ふつうの支払い
        row = build_row(_stripe().Invoice.retrieve(invoice["id"]))
        if row is None:
            return False
        if _exempt_checker()(row):
            if existing is not None:
                _sheet(SHEET_FAILURES).delete_rows(existing["_row"])
            return existing is not None
        if existing is not None:
            row["メモ"] = existing["メモ"]
            _update(SHEET_FAILURES, existing["_row"], row)
        else:
            _append(SHEET_FAILURES, row)
        return True


def _write_all(rows: list[dict]):
    headers = referral._HEADERS[SHEET_FAILURES]
    rows = sorted(rows, key=lambda r: (r["最後の失敗日"], r["最初の失敗日"]), reverse=True)  # 新しい順
    values = [headers] + [[str(r.get(h, "")) for h in headers] for r in rows]
    sheet = _sheet(SHEET_FAILURES)
    sheet.clear()
    if sheet.row_count < len(values):
        sheet.add_rows(len(values) - sheet.row_count)
    sheet.update(range_name="A1", values=values, value_input_option="RAW")


def sync_all(since: datetime | None = None) -> dict:
    """
    Stripe の請求書をすべて読み直して「決済失敗」シートを作り直す（管理者コマンド用）。
    since を指定したら、その日より前に作られた請求書は今の行をそのまま残す。「メモ」は残す。
    """
    result = {"checked": 0, "rows": 0, "unpaid": 0}
    params = {"limit": 100}
    if since is not None:
        params["created"] = {"gte": int(since.timestamp())}
    with _lock:
        old = {r["Stripe請求書ID"]: r for r in _rows(SHEET_FAILURES)}
        new: dict[str, dict] = {}
        for invoice in _stripe().Invoice.list(**params).auto_paging_iter():
            result["checked"] += 1
            if not _is_target(invoice):
                continue
            if _get(invoice, "status") == "paid" and int(_get(invoice, "attempt_count", default=0) or 0) <= 1:
                continue
            try:
                row = build_row(invoice)
            except Exception as error:  # noqa: BLE001 - 1件読めなくても残りは続ける
                print(f"請求書 {invoice['id']} の決済失敗を確認できませんでした：{error}")
                if invoice["id"] in old:
                    new[invoice["id"]] = old[invoice["id"]]
                continue
            if row is None:
                continue
            row["メモ"] = old.get(invoice["id"], {}).get("メモ", "")
            new[invoice["id"]] = row
        if since is not None:  # 読み直さなかった、前からある行は残す
            for invoice_id, row in old.items():
                new.setdefault(invoice_id, row)
        is_exempt = _exempt_checker()
        new = {invoice_id: row for invoice_id, row in new.items() if not is_exempt(row)}
        _write_all(list(new.values()))
        result["rows"] = len(new)
        result["unpaid"] = sum(1 for r in new.values() if r["今の状態"] == STATE_UNPAID)
    return result


def refresh_unpaid() -> int:
    """
    定期処理用：会費免除の人の行を消し、まだ払われていない行（と契約の状態）を読み直す。
    変えた行の数を返す。
    """
    with _lock:
        changed = _remove_exempt_rows()
        for row in _rows(SHEET_FAILURES):
            if row["今の状態"] != STATE_UNPAID or not row["Stripe請求書ID"]:
                continue
            try:
                new = build_row(_stripe().Invoice.retrieve(row["Stripe請求書ID"]))
            except Exception as error:  # noqa: BLE001
                print(f"請求書 {row['Stripe請求書ID']} の状態を確認できませんでした：{error}")
                continue
            if new is None:
                continue
            new["メモ"] = row["メモ"]
            keys = [h for h in referral._HEADERS[SHEET_FAILURES] if h != "更新日時"]
            if any(str(new.get(k, "")) != row.get(k, "") for k in keys):
                _update(SHEET_FAILURES, row["_row"], new)
                changed += 1
                time.sleep(1.1)  # シートの書き込み回数の上限に当たらないように
    return changed


def unpaid_rows() -> list[dict]:
    return [r for r in _rows(SHEET_FAILURES) if r["今の状態"] == STATE_UNPAID]


def describe_unpaid(rows: list[dict]) -> str:
    """Discord に表示する、未払いの人の一覧。"""
    if not rows:
        return "いま未払いの人はいません。"
    lines = []
    for r in rows:
        who = r["名前"] or r["メールアドレス"] or r["Stripe顧客ID"]
        mention = f" <@{r['DiscordID']}>" if r["DiscordID"] else ""
        retry = f"／次の再試行 {r['次の再試行日']}" if r["次の再試行日"] else ""
        lines.append(
            f"・{who}{mention}：{r['プラン']} {_int(r['請求額']):,}円（{r['何回目の支払い']}）"
            f"／{r['失敗の理由']}／失敗{r['失敗の回数']}回{retry}"
        )
    return "\n".join(lines)
