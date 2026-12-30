"""
リジェコミュニティの紹介制度（Stripe 連携）。

【流れ】
1. 会員が Discord の「紹介リンク」ボタンから、自分の紹介コードと紹介リンクを受け取る
   （紹介リンク：https://resense-inc.com/reje/?ref=コード）。
   報酬を会費から差し引くために、Stripe に登録したメールアドレスも入力してもらう。
2. 紹介リンクから来た人がサイトの料金表で申し込むと、コードが Stripe の
   client_reference_id として決済に付く（サイト側の reje/index.html で設定）。
3. Stripe から届く知らせ（Webhook）を受けて、スプレッドシートに記録する。
   ・customer.subscription.*   → 「契約者一覧」：誰がどのプランか
   ・checkout.session.completed → 「紹介記録」：誰の紹介で入ったか
   ・invoice.paid              → 「紹介報酬」：紹介された人が払った月ごとに1行（付与は翌月末）
                                  ／「売上明細」：リジェの支払いごとに1行（sales.py）
   ・charge.refunded           → 「売上明細」の返金額（sales.py）
   ・invoice.payment_failed    → 「決済失敗」：2ヶ月目以降の支払いでカード決済ができなかった請求（payment_failures.py）
4. 定期処理で、付与日（支払った月の翌月末）が来た報酬を、紹介者の Stripe の残高に
   クレジットとして入れる（＝次回の会費から自動で差し引かれる）。
   ただし、クレジットは「次回の会費1回分」までにする。会費を超える分は「振込集計」シートに
   月ごと・紹介者ごとにまとめ、運営が手で口座に振り込む（振り込んだら状態を「振込済み」にする）。

【報酬のルール（紹介制度規約より）】
・紹介された人のプランで、スタンダードプラン（2,200円）なら月500円、アフィリエイトプラン（3,300円）なら月750円、
  プレミアムプラン（4,400円）なら月1,000円
・報酬を受け取れるのは、紹介された人が支払った時点で、紹介者がアフィリエイトプランか
  プレミアムプランの会員のときだけ（スタンダードプランの会員の紹介は記録だけ残す）
・付与する時点で紹介者が退会していたら付与しない
・紹介者本人による入会は対象外
・紹介者が無料お試し期間中（trialing）に、紹介された人が支払った分は対象外。
  お試しが終わって（8日目以降）有料の会員になってからの支払い分から対象になる
・紹介された人の無料お試し期間中は 0円 の請求なので、報酬は発生しない（8日目以降の支払いから発生）

【必要な環境変数】
STRIPE_API_KEY         … Stripe の秘密キー（制限付きキー推奨。顧客・サブスクリプション・請求書・Checkout の読み取り、
                          顧客の残高（Customer balance）とサブスクリプションの書き込み）
STRIPE_WEBHOOK_SECRET  … Webhook の署名シークレット（whsec_...）
（任意）STRIPE_PRICE_GENERAL / STRIPE_PRICE_AFFILIATE / STRIPE_PRICE_CREATOR … プランの価格ID。
        未設定なら金額（2,200円／3,300円／4,400円）で見分ける
（任意）REFERRAL_LINK_BASE … 紹介リンクの元のURL（標準：https://resense-inc.com/reje/）
（任意）TRIAL_PLANS … 1週間無料のお試しを付けてよいプランの金額（標準：3300,4400）。
        それ以外のプラン（2,200円など）がお試し中で始まったら、お試しを外してすぐ課金する
（任意）TRIAL_ONCE_PER_PERSON … 1（標準）なら、前に同じサービスの契約があった人（同じメールアドレス）の
        お試しを外してすぐ課金する（お試しは初回のみ）。リジェとDFS Collectiveは別々に数える。0 なら確かめない

【1週間無料のお試し（料金表の設定は Stripe 側）】
・料金表は5つ：スタンダード／アフィリエイト／アフィリエイト（7日間無料）／プレミアム／プレミアム（7日間無料）。
  無料付きの版も金額は同じなので、プランは金額で同じプランとして扱う（ロール・紹介特典の金額も同じ）
・お試し中（trialing）の契約も「続いている契約」として扱い、Discordへの参加・ロールの付与ができる
・お試し中の 0円 の請求書では紹介報酬も売上も記録しない（お試しが終わって実際に払ったときに記録する）
・お試し中にサーバーから抜けると「期間の終わりで解約」になるので、料金はかからない
"""

from __future__ import annotations

import calendar
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

import gspread
from google.oauth2.service_account import Credentials

try:
    import stripe
except ImportError:  # requirements.txt に入れているが、念のため
    stripe = None

JST = timezone(timedelta(hours=9))

STRIPE_API_KEY = os.getenv("STRIPE_API_KEY", "")
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "")
PRICE_GENERAL = os.getenv("STRIPE_PRICE_GENERAL", "")
PRICE_AFFILIATE = os.getenv("STRIPE_PRICE_AFFILIATE", "")
PRICE_CREATOR = os.getenv("STRIPE_PRICE_CREATOR", "")
# チャンネルの追加料金（月額）の価格ID。プランではないので、プランの判定・紹介特典の計算からは外す
PRICE_EXTRA_POST = os.getenv("STRIPE_PRICE_EXTRA_POST", "")        # コミュニティ枠の追加 月1,100円
PRICE_EXTRA_CHANNEL = os.getenv("STRIPE_PRICE_EXTRA_CHANNEL", "")  # 発信チャンネルの追加 月4,400円
ADDON_PRICE_IDS = {p for p in (PRICE_EXTRA_POST, PRICE_EXTRA_CHANNEL) if p}
REFERRAL_LINK_BASE = os.getenv("REFERRAL_LINK_BASE", "https://resense-inc.com/reje/")
# 会員が自分でプラン変更・解約できる Stripe のカスタマーポータルのログインURL（任意。Discordと契約が結び付いていない人向け）
PORTAL_LOGIN_URL = os.getenv("STRIPE_PORTAL_LOGIN_URL", "")
# プランごとに付ける Discord のロール（スタンダードはロールなし）
AFFILIATE_ROLE_NAME = os.getenv("AFFILIATE_ROLE_NAME", "⭐️").strip()
PREMIUM_ROLE_NAME = os.getenv("PREMIUM_ROLE_NAME", "🌟").strip()

PLAN_GENERAL = "スタンダードプラン"
PLAN_AFFILIATE = "アフィリエイトプラン"
PLAN_CREATOR = "プレミアムプラン"
PLAN_LEGACY = "旧会員プラン"  # 3プランになる前からの会員（月1,100円）。ロールなし・紹介特典なし
REWARD_BY_PLAN = {PLAN_GENERAL: 500, PLAN_AFFILIATE: 750, PLAN_CREATOR: 1000}
# 金額でプランを見分ける（1,100円の「コミュニティ枠の追加」は価格IDで先に除外しているので、旧会員と混ざらない）
_PLAN_BY_AMOUNT = {1100: PLAN_LEGACY, 2200: PLAN_GENERAL, 3300: PLAN_AFFILIATE, 4400: PLAN_CREATOR}
# 同じStripeで扱っている、リジェ以外のサービスの金額（DFS Collective 月2,999円など）。契約者一覧には載せない
OTHER_SERVICE_AMOUNTS = {
    int(a) for a in os.getenv("OTHER_SERVICE_AMOUNTS", "2999").replace(" ", "").split(",") if a.isdigit()
}
# 1週間無料のお試しを付けてよいプラン（金額で指定）。それ以外のプランのお試しは外す
TRIAL_PLAN_AMOUNTS = {
    int(a) for a in os.getenv("TRIAL_PLANS", "3300,4400").replace(" ", "").split(",") if a.isdigit()
}
TRIAL_ONCE_PER_PERSON = os.getenv("TRIAL_ONCE_PER_PERSON", "1").strip() not in ("0", "false", "no", "")
REFERRER_PLANS = (PLAN_CREATOR, PLAN_AFFILIATE)  # 紹介特典を受け取れるプラン（先にあるほど優先）
_NOT_REFERRER_PLAN = "紹介者が紹介特典の対象プラン（アフィリエイト・プレミアム）ではありません"
_REFERRER_IN_TRIAL = "紹介者が無料お試し期間中（お試し期間中の紹介特典は発生しません）"


def _referrer_rank(plan: str) -> int:
    """紹介特典を受け取れるプランほど小さい数（並べ替え用）。"""
    return REFERRER_PLANS.index(plan) if plan in REFERRER_PLANS else len(REFERRER_PLANS)

STATUS_SCHEDULED = "予定"
STATUS_GRANTED = "付与済み"
STATUS_EXCLUDED = "対象外"
STATUS_ERROR = "エラー"

SHEET_CODES = "紹介コード"
SHEET_REFERRALS = "紹介記録"
SHEET_REWARDS = "紹介報酬"
SHEET_SUBSCRIBERS = "契約者一覧"
SHEET_TRANSFERS = "振込集計"

TRANSFER_UNPAID = "未振込"

_HEADERS = {
    SHEET_CODES: ["紹介コード", "DiscordID", "名前", "Stripeのメールアドレス", "発行日時", "更新日時"],
    SHEET_REFERRALS: [
        "入会日時", "紹介コード", "紹介者", "紹介者DiscordID", "入会した人", "入会した人のメール",
        "プラン", "StripeサブスクリプションID", "Stripe顧客ID",
    ],
    SHEET_REWARDS: [
        "支払日", "紹介コード", "紹介者", "入会した人", "プラン", "報酬額", "会費から差し引き", "振込",
        "付与予定日", "状態", "付与日", "メモ", "Stripe請求書ID", "StripeサブスクリプションID",
    ],
    SHEET_TRANSFERS: ["付与月", "紹介コード", "紹介者", "DiscordID", "振込額", "状態", "振込日", "メモ"],
    SHEET_SUBSCRIBERS: [
        "Stripe顧客ID", "名前", "メールアドレス", "プラン", "状態", "開始日", "解約日",
        "紹介コード", "StripeサブスクリプションID", "更新日時", "DiscordID", "お試し終了日",
    ],
}

_CODE_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # 見間違えやすい 0/O・1/I/L は使わない
_CODE_PATTERN = re.compile(r"^[A-Z0-9]{4,20}$")

_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
_lock = threading.RLock()  # Webhook（Flaskのスレッド）と定期処理が同時にシートを書き換えないように
_sheets: dict[str, gspread.Worksheet] = {}


class ReferralError(Exception):
    """会員にそのまま見せてよいエラー。"""


def is_configured() -> bool:
    return bool(stripe and STRIPE_API_KEY)


def _stripe():
    if not is_configured():
        raise ReferralError("Stripe の設定（STRIPE_API_KEY）がまだありません。運営に連絡してください。")
    stripe.api_key = STRIPE_API_KEY
    return stripe


def _now_text() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S")


def _date_text(ts: int | float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts, JST).strftime("%Y-%m-%d")


def _get(obj, *keys, default=None):
    """Stripe のオブジェクト（辞書のように扱える）から、入れ子のキーを安全に取り出す。"""
    for key in keys:
        if obj is None:
            return default
        try:
            obj = obj[key]
        except (KeyError, IndexError, TypeError):
            return default
    return default if obj is None else obj


# ---------------------------------------------------------------------------
# スプレッドシート
# ---------------------------------------------------------------------------

# Googleスプレッドシートの「1分あたりの回数の上限」（エラー429）に当たったときに、待ってやり直す秒数
_QUOTA_WAITS = (5, 10, 20, 30, 30, 30)


class _QuotaRetryClient(gspread.HTTPClient):
    """
    回数の上限（429）に当たったら、少し待って同じ操作をやり直す。
    429 は何も書き込まれずに断られた返事なので、やり直しても二重に書き込まれない（ほかのエラーはやり直さない）。
    """

    def request(self, *args, **kwargs):
        for wait in _QUOTA_WAITS:
            try:
                return super().request(*args, **kwargs)
            except gspread.exceptions.APIError as error:
                if error.response.status_code != 429:
                    raise
                print(f"スプレッドシートの回数の上限に当たったため、{wait}秒待ってやり直します。")
                time.sleep(wait)
        return super().request(*args, **kwargs)


def _sheet(name: str) -> gspread.Worksheet:
    with _lock:
        if name in _sheets:
            return _sheets[name]
        raw_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
        spreadsheet_id = os.getenv("SPREADSHEET_ID")
        if not raw_json or not spreadsheet_id:
            raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON / SPREADSHEET_ID が設定されていません。")
        creds = Credentials.from_service_account_info(json.loads(raw_json, strict=False), scopes=_SCOPES)
        spreadsheet = gspread.authorize(creds, http_client=_QuotaRetryClient).open_by_key(spreadsheet_id)
        try:
            sheet = spreadsheet.worksheet(name)
        except gspread.exceptions.WorksheetNotFound:
            headers = _HEADERS[name]
            sheet = spreadsheet.add_worksheet(title=name, rows=1000, cols=len(headers))
            sheet.append_row(headers, value_input_option="RAW")
        else:
            # 列を後から足したときは、見出しの行も足す（今ある行の中身はそのまま）
            current = sheet.row_values(1)
            headers = _HEADERS[name]
            if len(current) < len(headers):
                if sheet.col_count < len(headers):
                    sheet.add_cols(len(headers) - sheet.col_count)
                sheet.update(range_name="A1", values=[headers], value_input_option="RAW")
        _sheets[name] = sheet
        return sheet


def _rows(name: str) -> list[dict]:
    """シートの全行を {見出し: 値, "_row": 行番号} の形で返す。"""
    values = _sheet(name).get_all_values()
    headers = _HEADERS[name]
    rows = []
    for number, row in enumerate(values[1:], start=2):
        row = list(row) + [""] * (len(headers) - len(row))
        item = {h: str(row[i]).strip() for i, h in enumerate(headers)}
        item["_row"] = number
        rows.append(item)
    return rows


def _append(name: str, item: dict):
    _sheet(name).append_row([str(item.get(h, "")) for h in _HEADERS[name]], value_input_option="RAW", table_range="A1")


def _update(name: str, row_number: int, item: dict):
    headers = _HEADERS[name]
    last_col = gspread.utils.rowcol_to_a1(row_number, len(headers))
    _sheet(name).update(
        range_name=f"A{row_number}:{last_col}",
        values=[[str(item.get(h, "")) for h in headers]],
        value_input_option="RAW",
    )


# ---------------------------------------------------------------------------
# 紹介コード（Discord のボタンから使う）
# ---------------------------------------------------------------------------

EXEMPT_HEADER = "会費免除"  # 入力シートの見出し（無ければ、いちばん右に自動で足す）
_EXEMPT_CACHE_SECONDS = 60  # 紹介特典をまとめて付与するときなどに、1件ごとにシートを読まないように
_exempt_cache = {"data": None, "fetched_at": 0.0}
_old_exempt_column_gone = False  # 「紹介コード」シートの古い「会費免除」列が、もう無いことを確かめたか


def _is_yes(value) -> bool:
    return str(value or "").strip().lower() in ("はい", "○", "◯", "yes", "true", "1", "免除")


def _cell(row: list, col: int) -> str:
    return str(row[col]).strip().lstrip("'") if col < len(row) else ""


def _input_sheet() -> gspread.Worksheet:
    return _sheet(SHEET_SUBSCRIBERS).spreadsheet.worksheet(INPUT_SHEET_NAME)


def _input_people(values: list[list]) -> dict[str, dict]:
    """
    入力シートの DiscordID → {"name": 名前, "rows": その人の行番号}。
    1人が複数行に分かれていて、DiscordIDが1行にしか無いときは、同じ名前でDiscordIDが空の行もその人の行とする。
    """
    import sheets_client

    headers = [str(h).strip() for h in values[0]] if values else []
    for header in (sheets_client.HEADER_DISCORD_ID, sheets_client.HEADER_NAME):
        if header not in headers:
            raise RuntimeError(f"「{INPUT_SHEET_NAME}」に「{header}」の列がありません。")
    id_col, name_col = headers.index(sheets_client.HEADER_DISCORD_ID), headers.index(sheets_client.HEADER_NAME)
    people: dict[str, dict] = {}
    no_id: dict[str, list[int]] = {}
    for number, row in enumerate(values[1:], start=2):
        discord_id, name = _cell(row, id_col), _cell(row, name_col)
        if discord_id:
            person = people.setdefault(discord_id, {"name": name, "rows": []})
            person["name"] = person["name"] or name
            person["rows"].append(number)
        elif name:
            no_id.setdefault(name, []).append(number)
    for person in people.values():
        person["rows"] += no_id.get(person["name"], [])
    return people


def _old_exempt() -> tuple[int | None, dict[str, str]]:
    """「紹介コード」シートに古い「会費免除」列が残っていれば（列番号（1始まり）, {DiscordID: 名前}）。"""
    global _old_exempt_column_gone
    if _old_exempt_column_gone:
        return None, {}
    values = _sheet(SHEET_CODES).get_all_values()
    headers = [str(h).strip() for h in values[0]] if values else []
    if EXEMPT_HEADER not in headers:
        _old_exempt_column_gone = True
        return None, {}
    col = headers.index(EXEMPT_HEADER)
    id_col, name_col = headers.index("DiscordID"), headers.index("名前")
    return col + 1, {
        _cell(row, id_col): _cell(row, name_col) for row in values[1:] if _is_yes(_cell(row, col)) and _cell(row, id_col)
    }


def exempt_members(force_refresh: bool = False) -> dict[str, str]:
    """
    会費免除の人（入力シートの「会費免除」列に「はい」などが入っている人）の {DiscordID: 名前}。
    「紹介コード」シートからまだ移せていない人も含める。
    """
    with _lock:
        now = time.time()
        if force_refresh or _exempt_cache["data"] is None or now - _exempt_cache["fetched_at"] > _EXEMPT_CACHE_SECONDS:
            values = _input_sheet().get_all_values()
            headers = [str(h).strip() for h in values[0]] if values else []
            found = {}
            if EXEMPT_HEADER in headers:
                col = headers.index(EXEMPT_HEADER)
                found = {
                    discord_id: person["name"] for discord_id, person in _input_people(values).items()
                    if any(_is_yes(_cell(values[n - 1], col)) for n in person["rows"])
                }
            _exempt_cache["data"] = {**_old_exempt()[1], **found}
            _exempt_cache["fetched_at"] = now
        return dict(_exempt_cache["data"])


def is_exempt(code_row: dict | None) -> bool:
    """
    会費免除の紹介者か（入力シートの「会費免除」列に「はい」などが入っている人）。
    会費を払っていないので Stripe の契約は確かめず、紹介特典は全額を振込にする。
    """
    discord_id = (code_row or {}).get("DiscordID", "")
    return bool(discord_id) and discord_id in exempt_members()


def _ensure_input_columns(sheet: gspread.Worksheet, values: list[list], names: list[str]) -> list[str]:
    """入力シートに足りない見出しを、いちばん右に足す。足したあとの見出しの一覧を返す。"""
    headers = [str(h).strip() for h in values[0]]
    missing = [h for h in names if h not in headers]
    if missing:
        last = max(len(headers), max((len(r) for r in values), default=0))
        headers += [""] * (last - len(headers))
        if sheet.col_count < last + len(missing):
            sheet.add_cols(last + len(missing) - sheet.col_count)
        start = gspread.utils.rowcol_to_a1(1, last + 1)
        sheet.update(range_name=start, values=[missing], value_input_option="RAW")
        headers += missing
    return headers


def move_exempt_to_input_sheet() -> list[str]:
    """
    入力シートに「会費免除」の列を用意し、「紹介コード」シートの「会費免除」を移す（何度呼んでも結果は同じ）。
    全員を移せたら、「紹介コード」シートの列を消す。入力シートに行が無くて移せなかった人の名前を返す
    （その人は「紹介コード」シートの列に残し、会費免除のまま扱う）。
    """
    with _lock:
        sheet = _input_sheet()
        values = sheet.get_all_values()
        if not values:
            return []
        people = _input_people(values)
        headers = _ensure_input_columns(sheet, values, [EXEMPT_HEADER])
        old_col, old = _old_exempt()
        if old_col is None:
            return []
        col = headers.index(EXEMPT_HEADER)
        updates = [
            {"range": gspread.utils.rowcol_to_a1(number, col + 1), "values": [["はい"]]}
            for discord_id in old if discord_id in people
            for number in people[discord_id]["rows"]
            if not _is_yes(_cell(values[number - 1], col))
        ]
        if updates:
            sheet.batch_update(updates, value_input_option="RAW")
        _exempt_cache["data"] = None
        left = [name or discord_id for discord_id, name in old.items() if discord_id not in people]
        if not left:
            _sheet(SHEET_CODES).delete_columns(old_col)
        return left


def referral_link(code: str) -> str:
    sep = "&" if "?" in REFERRAL_LINK_BASE else "?"
    return f"{REFERRAL_LINK_BASE}{sep}ref={code}"


def get_code_for_member(discord_id: str) -> dict | None:
    with _lock:
        return next((r for r in _rows(SHEET_CODES) if r["DiscordID"] == str(discord_id)), None)


def _find_code(code: str) -> dict | None:
    code = (code or "").strip().upper()
    if not _CODE_PATTERN.match(code):
        return None
    return next((r for r in _rows(SHEET_CODES) if r["紹介コード"] == code), None)


def issue_code(discord_id: str, name: str, email: str) -> dict:
    """紹介コードを発行する（発行済みなら、名前とメールアドレスだけ更新して同じコードを返す）。"""
    email = (email or "").strip()
    if email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise ReferralError("メールアドレスの形が正しくありません。もう一度入力してください。")
    with _lock:
        rows = _rows(SHEET_CODES)
        mine = next((r for r in rows if r["DiscordID"] == str(discord_id)), None)
        if mine is not None:
            mine.update({"名前": name, "Stripeのメールアドレス": email, "更新日時": _now_text()})
            _update(SHEET_CODES, mine["_row"], mine)
            return mine
        used = {r["紹介コード"] for r in rows}
        while True:
            code = "".join(secrets.choice(_CODE_CHARS) for _ in range(6))
            if code not in used:
                break
        item = {
            "紹介コード": code, "DiscordID": str(discord_id), "名前": name,
            "Stripeのメールアドレス": email, "発行日時": _now_text(), "更新日時": _now_text(),
        }
        _append(SHEET_CODES, item)
        return item


# ---------------------------------------------------------------------------
# Stripe の情報の読み取り
# ---------------------------------------------------------------------------

def _plan_of_price(price) -> str:
    price_id = _get(price, "id", default="")
    if price_id in ADDON_PRICE_IDS:
        return ""  # チャンネルの追加料金はプランではない
    if PRICE_CREATOR and price_id == PRICE_CREATOR:
        return PLAN_CREATOR
    if PRICE_AFFILIATE and price_id == PRICE_AFFILIATE:
        return PLAN_AFFILIATE
    if PRICE_GENERAL and price_id == PRICE_GENERAL:
        return PLAN_GENERAL
    return _PLAN_BY_AMOUNT.get(_get(price, "unit_amount", default=0), "")


def _plan_of_subscription(subscription) -> str:
    for item in _get(subscription, "items", "data", default=[]) or []:
        plan = _plan_of_price(_get(item, "price"))
        if plan:
            return plan
    return "不明"


def _customer(customer_id: str):
    return _stripe().Customer.retrieve(customer_id)


def _active_subscription_of(customer_id: str):
    """その顧客の続いているサブスクリプション（無ければ None）。"""
    subs = _stripe().Subscription.list(customer=customer_id, status="all", limit=20)
    alive = [s for s in subs.auto_paging_iter() if _get(s, "status") in ("active", "trialing", "past_due")]
    if not alive:
        return None
    # 紹介特典を受け取れるプランを優先する（同じプランなら、お試し中でない契約を優先）
    alive.sort(key=lambda s: (_referrer_rank(_plan_of_subscription(s)), _get(s, "status") == "trialing"))
    return alive[0]


def _referrer_customer(code_row: dict):
    """紹介者の Stripe 顧客と、続いているサブスクリプション（見つからなければ None, None）。"""
    email = code_row.get("Stripeのメールアドレス", "")
    if not email:
        return None, None
    customers = _stripe().Customer.list(email=email, limit=10)
    best = (None, None)
    for customer in customers.auto_paging_iter():
        sub = _active_subscription_of(customer["id"])
        if sub is not None:
            if _plan_of_subscription(sub) in REFERRER_PLANS:
                return customer, sub
            if best[0] is None or best[1] is None:
                best = (customer, sub)
        elif best[0] is None:
            best = (customer, None)
    return best


def _subscription_id_of_invoice(invoice) -> str:
    # API のバージョンによって、請求書のサブスクリプションIDの場所が違う
    return (
        _get(invoice, "subscription", default="")
        or _get(invoice, "parent", "subscription_details", "subscription", default="")
        or ""
    )


def _referral_code_of_subscription(subscription) -> str:
    """サブスクリプションに付いた紹介コード（メタデータ → 申し込み時の Checkout の client_reference_id の順に探す）。"""
    code = _get(subscription, "metadata", "referral_code", default="")
    if code:
        return code
    sessions = _stripe().checkout.Session.list(subscription=subscription["id"], limit=1)
    for session in sessions.data:
        code = (_get(session, "client_reference_id", default="") or "").strip().upper()
        if code and _find_code(code) is not None:
            try:  # 次からすぐ分かるように、サブスクリプションにも書いておく
                _stripe().Subscription.modify(subscription["id"], metadata={"referral_code": code})
            except Exception as error:  # noqa: BLE001 - 書けなくても Checkout から毎回探せる
                print(f"サブスクリプションに紹介コードを書けませんでした：{error}")
            return code
    return ""


# ---------------------------------------------------------------------------
# Webhook（Flask から呼ぶ）
# ---------------------------------------------------------------------------

def handle_webhook(payload: bytes, signature: str) -> tuple[str, int]:
    """Stripe からの知らせを処理する。戻り値は (本文, HTTPステータス)。"""
    if not is_configured() or not STRIPE_WEBHOOK_SECRET:
        return "stripe is not configured", 503
    try:
        event = _stripe().Webhook.construct_event(payload, signature, STRIPE_WEBHOOK_SECRET)
    except Exception as error:  # noqa: BLE001 - 署名が合わないものは受け付けない
        print(f"Stripe Webhook の署名を確認できませんでした：{error}")
        return "invalid signature", 400

    kind = event["type"]
    obj = event["data"]["object"]
    try:
        with _lock:
            if kind.startswith("customer.subscription."):
                if kind == "customer.subscription.created":
                    enforce_trial_rules(obj)
                _record_subscription(obj)
            elif kind == "checkout.session.completed":
                _record_checkout(obj)
                _send_welcome_mail(obj)
            elif kind == "invoice.paid":
                _record_invoice(obj)
                import sales

                sales.record_invoice(obj)
                _record_payment_failure(obj)  # 決済に失敗したあと払われたら、「決済失敗」の行を更新
            elif kind == "invoice.payment_failed":
                _record_payment_failure(obj)
            elif kind == "charge.refunded":
                import sales

                sales.record_refund(obj)
    except Exception as error:  # noqa: BLE001 - 500 を返すと Stripe が時間をおいて送り直してくれる
        import traceback

        traceback.print_exception(type(error), error, error.__traceback__)
        return "error", 500
    return "ok", 200


def _record_payment_failure(invoice):
    """「決済失敗」シート（payment_failures.py）。書けなくても他の記録の処理は失敗にしない。"""
    try:
        import payment_failures

        payment_failures.record_invoice(invoice)
    except Exception as error:  # noqa: BLE001
        print(f"決済失敗の記録でエラー：{error}")


def _send_welcome_mail(session):
    """
    お礼メール（welcome_mail.py）。送れなくても記録の処理は失敗にしない。
    お試し中の申し込みは決済金額が 0円 なので、プランの月額とお試しの終わりの日を契約から取って渡す。
    """
    try:
        import welcome_mail

        amount, trial_end = None, None
        subscription_id = _get(session, "subscription", default="")
        if subscription_id:
            # 先にお試しの決まり（2,200円は対象外・初回のみ）を当ててから、メールの文面を決める
            subscription = enforce_trial_rules({"id": subscription_id})
            amount = _plan_amount(subscription) or None
            if _get(subscription, "status") == "trialing":
                trial_end = _get(subscription, "trial_end")
        welcome_mail.send_for_checkout(session, OTHER_SERVICE_AMOUNTS, amount=amount, trial_end=trial_end)
    except Exception as error:  # noqa: BLE001
        print(f"お礼メールの送信でエラー：{error}")


# ---------------------------------------------------------------------------
# 7日間無料のお試し版の申し込み（HPのボタン → Bot の /reje/trial → Stripe の決済画面）
# Stripe の料金表は1つに4商品までなので、お試し版は料金表を使わず、Bot が決済画面を作る
# ---------------------------------------------------------------------------

TRIAL_DAYS = int(os.getenv("TRIAL_DAYS", "7") or 7)
TRIAL_CANCEL_URL = os.getenv("TRIAL_CANCEL_URL", "https://resense-inc.com/reje/#join")
# お試し版の価格ID（任意）。無ければ「お試し」を名前に含む商品の月額の価格を、金額で探す
_TRIAL_PLANS = {
    "affiliate": (PLAN_AFFILIATE, 3300, "STRIPE_PRICE_TRIAL_AFFILIATE"),
    "premium": (PLAN_CREATOR, 4400, "STRIPE_PRICE_TRIAL_PREMIUM"),
}
_trial_price_cache: dict[str, str] = {}


def _trial_price_id(plan_key: str) -> str:
    plan, amount, env = _TRIAL_PLANS[plan_key]
    if os.getenv(env, "").strip():
        return os.getenv(env, "").strip()
    if plan_key in _trial_price_cache:
        return _trial_price_cache[plan_key]
    fallback = ""
    prices = _stripe().Price.list(active=True, currency="jpy", type="recurring", limit=100, expand=["data.product"])
    for price in prices.auto_paging_iter():
        if _get(price, "unit_amount") != amount or _get(price, "recurring", "interval") != "month":
            continue
        if price["id"] in ADDON_PRICE_IDS or not _get(price, "product", "active", default=True):
            continue
        name = _get(price, "product", "name", default="") or ""
        if "お試し" in name or "トライアル" in name:
            _trial_price_cache[plan_key] = price["id"]
            return price["id"]
        if not fallback and "リジェ" in name:
            fallback = price["id"]
    if not fallback:
        raise ReferralError("お試し版のプランが見つかりません。運営にお問い合わせください。")
    _trial_price_cache[plan_key] = fallback
    return fallback


def create_trial_checkout(plan_key: str, ref: str, base_url: str) -> str:
    """お試し版（7日間無料）の決済画面を作り、そのURLを返す。決済後は Bot の /join（Discordに参加）へ戻す。"""
    if plan_key not in _TRIAL_PLANS:
        raise ReferralError("プランの指定が正しくありません。もう一度お申し込みのページからお進みください。")
    plan, amount, _ = _TRIAL_PLANS[plan_key]
    params = {
        "mode": "subscription",
        "line_items": [{"price": _trial_price_id(plan_key), "quantity": 1}],
        "subscription_data": {"trial_period_days": TRIAL_DAYS},
        "payment_method_collection": "always",  # お試しでもカードの登録は必須（8日目に自動で引き落とす）
        "success_url": base_url.rstrip("/") + "/join?session_id={CHECKOUT_SESSION_ID}",
        "cancel_url": TRIAL_CANCEL_URL,
        "locale": "ja",
        "custom_text": {"submit": {"message": (
            f"{plan}（月額{amount:,}円・税込）の{TRIAL_DAYS}日間無料お試しです。"
            f"無料期間が終わる{TRIAL_DAYS + 1}日目に、ご登録のカードから月額会費を自動でお引き落としします。"
            "無料期間中にご解約いただければ料金はかかりません。お試し期間中は紹介特典は発生しません。"
        )}},
    }
    code = (ref or "").strip().upper()
    if _CODE_PATTERN.match(code) and _find_code(code) is not None:
        params["client_reference_id"] = code  # 紹介リンクから来た人（料金表と同じく紹介として記録する）
    session = _stripe().checkout.Session.create(**params)
    return session["url"]


def _plan_amount(subscription) -> int:
    """契約のプランの月額（チャンネルの追加料金は除く）。分からなければ 0。"""
    for item in _get(subscription, "items", "data", default=[]) or []:
        if _get(item, "price", "id", default="") in ADDON_PRICE_IDS:
            continue
        amount = _get(item, "price", "unit_amount", default=0) or 0
        if amount:
            return int(amount)
    return 0


def _had_previous_subscription(subscription) -> bool:
    """
    同じ人（同じ顧客・同じメールアドレス）に、この契約より前の「同じサービス」の契約があるか。
    リジェの契約ならリジェの契約だけ、DFS Collective などリジェ以外の契約ならリジェ以外の契約だけを数える。
    """
    other_service = _is_other_service(subscription)
    customer = _customer(subscription["customer"])
    customer_ids = {customer["id"]}
    email = _get(customer, "email", default="")
    if email:
        customer_ids |= {c["id"] for c in _stripe().Customer.list(email=email, limit=20).auto_paging_iter()}
    for customer_id in customer_ids:
        for other in _stripe().Subscription.list(customer=customer_id, status="all", limit=50).auto_paging_iter():
            if other["id"] == subscription["id"] or _is_other_service(other) != other_service:
                continue
            if _get(other, "status") in ("incomplete", "incomplete_expired"):
                continue  # 申し込みの途中でやめたものは数えない
            return True
    return False


def enforce_trial_rules(subscription):
    """
    お試し中で始まった契約が、お試しの対象か確かめる。対象外ならお試しを外して、すぐ課金する。
    ・お試しを付けてよいのは TRIAL_PLAN_AMOUNTS のプランだけ（2,200円のスタンダードは対象外）
    ・TRIAL_ONCE_PER_PERSON なら、前に同じサービスの契約があった人は対象外（お試しは初回のみ）
      リジェはリジェの契約、DFS Collective などリジェ以外はリジェ以外の契約で数える
      （リジェ以外は、プランの金額の決まりは当てない。無料期間は Stripe の Payment Link 側で付けている）
    何度呼んでも同じ結果になる。最新の契約を返す。
    """
    subscription = _stripe().Subscription.retrieve(subscription["id"])
    if _get(subscription, "status") != "trialing":
        return subscription
    other_service = _is_other_service(subscription)
    if _get(subscription, "metadata", "trial_checked", default=""):
        return subscription  # 確かめ済み
    reason = ""
    amount = _plan_amount(subscription)
    if not other_service and amount not in TRIAL_PLAN_AMOUNTS:
        reason = f"お試し対象外のプラン（月{amount:,}円）"
    elif TRIAL_ONCE_PER_PERSON and _had_previous_subscription(subscription):
        service = "DFS Collective などリジェ以外のサービス" if other_service else "リジェ"
        reason = f"前に{service}の契約がある（お試しは初回のみ）"
    if reason:
        print(f"お試しを外してすぐ課金します（{subscription['id']}）：{reason}")
        return _stripe().Subscription.modify(
            subscription["id"],
            trial_end="now",
            proration_behavior="none",
            metadata={"trial_checked": "1", "trial_removed": reason},
        )
    return _stripe().Subscription.modify(subscription["id"], metadata={"trial_checked": "1"})


def _is_other_service(subscription) -> bool:
    """リジェ以外のサービス（DFS Collective など）の契約か。"""
    items = _get(subscription, "items", "data", default=[]) or []
    amounts = [_get(i, "price", "unit_amount", default=0) for i in items if _get(i, "price", "id", default="") not in ADDON_PRICE_IDS]
    return bool(amounts) and all(a in OTHER_SERVICE_AMOUNTS for a in amounts)


def _record_subscription(subscription, mirror: bool = True):
    """
    「契約者一覧」を更新する（サブスクリプション1つにつき1行）。
    mirror=True なら、Discordと結び付いた人の分を「入力シート」にも書き写す
    （まとめて処理するときは False にして、最後に mirror_to_input_sheet() を1回呼ぶ）。
    """
    subscription = _stripe().Subscription.retrieve(subscription["id"])  # 最新の状態を取り直す
    if _is_other_service(subscription):
        # リジェ以外の契約は載せない（前に載ってしまった行があれば消す）
        for row in reversed(_rows(SHEET_SUBSCRIBERS)):
            if row["StripeサブスクリプションID"] == subscription["id"]:
                _sheet(SHEET_SUBSCRIBERS).delete_rows(row["_row"])
        return
    customer = _customer(subscription["customer"])
    ended = _get(subscription, "ended_at") or _get(subscription, "canceled_at")
    item = {
        "Stripe顧客ID": customer["id"],
        "名前": _get(customer, "name", default=""),
        "メールアドレス": _get(customer, "email", default=""),
        "プラン": _plan_of_subscription(subscription),
        "状態": (
            f"解約予定（{_date_text(_period_end(subscription))}）"
            if _get(subscription, "cancel_at_period_end") and _get(subscription, "status") in ("active", "trialing", "past_due")
            else {
                "active": "契約中", "trialing": "お試し中", "past_due": "支払い遅れ", "unpaid": "未払い",
                "canceled": "解約", "incomplete": "手続き中", "incomplete_expired": "手続き期限切れ", "paused": "一時停止",
            }.get(_get(subscription, "status", default=""), _get(subscription, "status", default=""))
        ),
        "開始日": _date_text(_get(subscription, "start_date")),
        "解約日": _date_text(ended) if _get(subscription, "status") == "canceled" else "",
        "紹介コード": _get(subscription, "metadata", "referral_code", default=""),
        "StripeサブスクリプションID": subscription["id"],
        "更新日時": _now_text(),
        "DiscordID": _get(subscription, "metadata", "discord_id", default=""),
        # お試しを外した契約は trial_end が「外した時刻」になるので載せない
        "お試し終了日": (
            _date_text(_get(subscription, "trial_end"))
            if _get(subscription, "trial_end") and not _get(subscription, "metadata", "trial_removed", default="")
            else ""
        ),
    }
    existing = next((r for r in _rows(SHEET_SUBSCRIBERS) if r["StripeサブスクリプションID"] == subscription["id"]), None)
    if existing is not None:
        if not item["紹介コード"]:
            item["紹介コード"] = existing["紹介コード"]
        if not item["DiscordID"]:
            item["DiscordID"] = existing["DiscordID"]
        _update(SHEET_SUBSCRIBERS, existing["_row"], item)
    else:
        _append(SHEET_SUBSCRIBERS, item)
    # Discordと結び付いている契約なら、プランに合わせてロールを付け外しする
    if item["DiscordID"]:
        _notify_roles(item["DiscordID"], item["プラン"], _get(subscription, "status") in _ALIVE_STATUSES)
        if mirror:
            try:
                mirror_to_input_sheet({item["DiscordID"]})
            except Exception as error:  # noqa: BLE001 - 書き写しに失敗しても、契約者一覧の記録は済んでいる
                print(f"入力シートへの契約情報の書き写しに失敗しました：{error}")


# ---------------------------------------------------------------------------
# 「入力シート」への書き写し（DiscordIDで結び付け、その人の全部の行に契約の情報を書く）
# ---------------------------------------------------------------------------

INPUT_SHEET_NAME = os.getenv("SHEET_NAME", "入力シート")
# 入力シートに足す列（見出しが無ければ、いちばん右に自動で足す）。左は入力シートの見出し、右は契約者一覧の見出し
_MIRROR_COLUMNS = [
    ("契約プラン", "プラン"),
    ("契約状態", "状態"),
    ("Stripeのメールアドレス", "メールアドレス"),
    ("契約開始日", "開始日"),
    ("Stripe顧客ID", "Stripe顧客ID"),
]
_ALIVE_LABELS = ("契約中", "お試し中", "支払い遅れ", "解約予定")


def _best_contracts() -> dict[str, dict]:
    """DiscordID → 入力シートに書く契約（続いている契約を優先し、その中で更新日時が新しいもの）。"""
    best: dict[str, dict] = {}
    for row in _rows(SHEET_SUBSCRIBERS):
        discord_id = row["DiscordID"]
        if not discord_id:
            continue
        rank = (row["状態"].startswith(_ALIVE_LABELS), row["更新日時"])
        current = best.get(discord_id)
        if current is None or rank > (current["状態"].startswith(_ALIVE_LABELS), current["更新日時"]):
            best[discord_id] = row
    return best


def mirror_to_input_sheet(discord_ids: set[str] | None = None) -> int:
    """
    「契約者一覧」の契約の情報を、「入力シート」の同じDiscordIDの全部の行に書き写す。
    discord_ids を渡したらその人だけ、None なら全員。書き換えたセルの数を返す。
    """
    import sheets_client

    with _lock:
        contracts = _best_contracts()
        sheet = _sheet(SHEET_SUBSCRIBERS).spreadsheet.worksheet(INPUT_SHEET_NAME)
        values = sheet.get_all_values()
        if not values:
            return 0
        headers = [str(h).strip() for h in values[0]]
        if sheets_client.HEADER_DISCORD_ID not in headers:
            raise RuntimeError(f"「{INPUT_SHEET_NAME}」に「{sheets_client.HEADER_DISCORD_ID}」の列がありません。")
        headers = _ensure_input_columns(sheet, values, [h for h, _ in _MIRROR_COLUMNS])
        id_col = headers.index(sheets_client.HEADER_DISCORD_ID)
        updates = []
        for number, row in enumerate(values[1:], start=2):
            discord_id = (row[id_col] if id_col < len(row) else "").strip().lstrip("'")
            if not discord_id or discord_id not in contracts:
                continue
            if discord_ids is not None and discord_id not in discord_ids:
                continue
            contract = contracts[discord_id]
            for header, source in _MIRROR_COLUMNS:
                col = headers.index(header)
                new = str(contract.get(source, ""))
                old = row[col] if col < len(row) else ""
                if old != new:
                    updates.append({"range": gspread.utils.rowcol_to_a1(number, col + 1), "values": [[new]]})
        if updates:
            sheet.batch_update(updates, value_input_option="RAW")
        return len(updates)
# Discord との結び付け（決済後の参加・ロール・プラン変更）
# ---------------------------------------------------------------------------

_ALIVE_STATUSES = ("active", "trialing", "past_due")
_role_hook = None  # bot.py が登録する：(DiscordID, プラン, 契約が続いているか) を受け取ってロールを付け外しする


def set_role_hook(func):
    global _role_hook
    _role_hook = func


def _notify_roles(discord_id: str, plan: str, alive: bool):
    if _role_hook is None:
        return
    try:
        _role_hook(str(discord_id), plan, alive)
    except Exception as error:  # noqa: BLE001 - ロールの更新に失敗しても記録は続ける
        print(f"ロールの更新を依頼できませんでした（{discord_id}）：{error}")


def role_for_plan(plan: str) -> str:
    """プランに付けるロールの名前（ロールなしなら空文字）。"""
    return {PLAN_AFFILIATE: AFFILIATE_ROLE_NAME, PLAN_CREATOR: PREMIUM_ROLE_NAME}.get(plan, "")


def checkout_join_info(session_id: str) -> dict:
    """
    決済が終わった Checkout の情報（決済後の「Discordに参加」ページ用）。
    支払いが済んでいなければ ReferralError。
    """
    if not session_id or not session_id.startswith("cs_"):
        raise ReferralError("お申し込みの情報が見つかりません。お手数ですが運営にお問い合わせください。")
    session = _stripe().checkout.Session.retrieve(session_id)
    subscription_id = _get(session, "subscription", default="")
    if _get(session, "status") != "complete" or not subscription_id:
        raise ReferralError("お支払いがまだ完了していません。完了してから、もう一度このページを開いてください。")
    subscription = _stripe().Subscription.retrieve(subscription_id)
    return {
        "subscription_id": subscription_id,
        "plan": _plan_of_subscription(subscription),
        "discord_id": _get(subscription, "metadata", "discord_id", default=""),
    }


def link_discord(subscription_id: str, discord_id: str, mirror: bool = True):
    """契約に DiscordID を結び付ける（以後、プラン変更・解約に合わせてロールを自動で付け外しする）。"""
    with _lock:
        _stripe().Subscription.modify(subscription_id, metadata={"discord_id": str(discord_id)})
        _record_subscription({"id": subscription_id}, mirror=mirror)


def _period_end(subscription):
    """今の支払い期間の終わり（APIのバージョンによって、サブスクリプション本体か各項目にある）。"""
    end = _get(subscription, "current_period_end")
    if end:
        return end
    items = _get(subscription, "items", "data", default=[]) or []
    ends = [_get(item, "current_period_end") for item in items if _get(item, "current_period_end")]
    return max(ends) if ends else _get(subscription, "cancel_at")


def alive_subscriptions_of(discord_id: str) -> list:
    """Discordと結び付いた、続いている契約（Stripe側のメタデータ → 契約者一覧 の順に探す）。"""
    subscriptions = {}
    try:  # Stripe側のメタデータで探す（いちばん確実）
        found = _stripe().Subscription.search(query=f"metadata['discord_id']:'{int(discord_id)}'", limit=20)
        subscriptions.update({s["id"]: s for s in found.auto_paging_iter()})
    except Exception as error:  # noqa: BLE001 - 検索が使えないときは「契約者一覧」から探す
        print(f"Stripeの契約の検索に失敗したので、契約者一覧から探します：{error}")
        for row in _rows(SHEET_SUBSCRIBERS):
            if row["DiscordID"] == str(discord_id) and row["StripeサブスクリプションID"]:
                subscriptions[row["StripeサブスクリプションID"]] = _stripe().Subscription.retrieve(
                    row["StripeサブスクリプションID"]
                )
    return [s for s in subscriptions.values() if _get(s, "status") in _ALIVE_STATUSES]


def has_alive_premium(discord_id: str) -> bool:
    """この人に、続いているプレミアムプランの契約があるか（Stripeに問い合わせられないときは例外）。"""
    return any(_plan_of_subscription(s) == PLAN_CREATOR for s in alive_subscriptions_of(discord_id))


def unlinked_subscribers() -> list[dict]:
    """「契約者一覧」のうち、続いているのにDiscordと結び付いていない契約（!契約一括紐付け 用）。"""
    with _lock:
        return [
            r for r in _rows(SHEET_SUBSCRIBERS)
            if not r["DiscordID"] and r["StripeサブスクリプションID"]
            and (r["状態"] in ("契約中", "お試し中", "支払い遅れ") or r["状態"].startswith("解約予定"))
        ]


def link_by_email(discord_id: str, email: str, mirror: bool = True) -> list[str]:
    """
    メールアドレスでStripeの契約を探して、DiscordIDを結び付ける（前からいる会員用の !契約紐付け）。
    結び付けた契約のプラン名のリストを返す（見つからなければ空）。
    """
    plans = []
    email = (email or "").strip()
    if not email:
        return plans
    for customer in _stripe().Customer.list(email=email, limit=10).auto_paging_iter():
        for subscription in _stripe().Subscription.list(customer=customer["id"], status="all", limit=20).auto_paging_iter():
            if _get(subscription, "status") not in _ALIVE_STATUSES:
                continue
            link_discord(subscription["id"], discord_id, mirror=mirror)
            plans.append(_plan_of_subscription(subscription))
    return plans


def cancel_on_leave(discord_id: str) -> list[dict]:
    """
    サーバーから退出した人の、Discordと結び付いた契約を「今の支払い期間の終わりで解約」にする。
    （支払い済みの期間はそのまま使え、返金はしない）
    戻り値：解約予定にした契約ごとの {"plan", "end"（YYYY-MM-DD）}。結び付いた契約が無ければ空。
    """
    results = []
    with _lock:
        for subscription in alive_subscriptions_of(discord_id):
            if not _get(subscription, "cancel_at_period_end"):
                subscription = _stripe().Subscription.modify(
                    subscription["id"],
                    cancel_at_period_end=True,
                    metadata={"canceled_reason": "Discordサーバーから退出"},
                )
            results.append({
                "plan": _plan_of_subscription(subscription),
                "end": _date_text(_period_end(subscription)),
            })
            try:
                _record_subscription({"id": subscription["id"]})
            except Exception as error:  # noqa: BLE001 - 契約者一覧の更新はWebhookでも行われる
                print(f"契約者一覧の更新に失敗しました：{error}")
    return results


def portal_url_for(discord_id: str, return_url: str) -> str | None:
    """
    Discordと結び付いた契約の、プラン変更画面（Stripe のカスタマーポータル）のURL。
    結び付いた契約が無ければ None（呼び出し側でポータルのログインURLを案内する）。
    """
    with _lock:
        rows = [r for r in _rows(SHEET_SUBSCRIBERS) if r["DiscordID"] == str(discord_id)]
    for row in reversed(rows):  # 新しい契約を優先
        subscription = _stripe().Subscription.retrieve(row["StripeサブスクリプションID"])
        if _get(subscription, "status") not in _ALIVE_STATUSES:
            continue
        session = _stripe().billing_portal.Session.create(
            customer=subscription["customer"],
            return_url=return_url,
            flow_data={
                "type": "subscription_update",
                "subscription_update": {"subscription": subscription["id"]},
            },
        )
        return session["url"]
    return None


def _record_checkout(session):
    """紹介リンクから申し込まれたら「紹介記録」に1行追加する。"""
    code = (_get(session, "client_reference_id", default="") or "").strip().upper()
    subscription_id = _get(session, "subscription", default="")
    if not code or not subscription_id:
        return
    code_row = _find_code(code)
    if code_row is None:
        print(f"Stripe の申し込みに、登録されていない紹介コード「{code}」が付いていました。")
        return
    if any(r["StripeサブスクリプションID"] == subscription_id for r in _rows(SHEET_REFERRALS)):
        return  # 同じ知らせが2回届いた
    subscription = _stripe().Subscription.retrieve(subscription_id)
    try:
        _stripe().Subscription.modify(subscription_id, metadata={"referral_code": code})
    except Exception as error:  # noqa: BLE001
        print(f"サブスクリプションに紹介コードを書けませんでした：{error}")
    customer = _customer(subscription["customer"])
    _append(SHEET_REFERRALS, {
        "入会日時": _now_text(),
        "紹介コード": code,
        "紹介者": code_row["名前"],
        "紹介者DiscordID": code_row["DiscordID"],
        "入会した人": _get(customer, "name", default=""),
        "入会した人のメール": _get(customer, "email", default=""),
        "プラン": _plan_of_subscription(subscription),
        "StripeサブスクリプションID": subscription_id,
        "Stripe顧客ID": customer["id"],
    })
    # 契約者一覧にも紹介コードを反映する
    for row in _rows(SHEET_SUBSCRIBERS):
        if row["StripeサブスクリプションID"] == subscription_id and row["紹介コード"] != code:
            row["紹介コード"] = code
            _update(SHEET_SUBSCRIBERS, row["_row"], row)


def _end_of_next_month(ts: int) -> str:
    paid = datetime.fromtimestamp(ts, JST)
    year, month = (paid.year + 1, 1) if paid.month == 12 else (paid.year, paid.month + 1)
    return f"{year:04d}-{month:02d}-{calendar.monthrange(year, month)[1]:02d}"


def _record_invoice(invoice):
    """紹介で入った人の支払いがあったら「紹介報酬」に1行追加する（付与は翌月末）。"""
    if (_get(invoice, "amount_paid", default=0) or 0) <= 0:
        return
    subscription_id = _subscription_id_of_invoice(invoice)
    if not subscription_id:
        return
    if any(r["Stripe請求書ID"] == invoice["id"] for r in _rows(SHEET_REWARDS)):
        return  # 同じ知らせが2回届いた
    subscription = _stripe().Subscription.retrieve(subscription_id)
    code = _referral_code_of_subscription(subscription)
    if not code:
        return  # 紹介ではない入会
    code_row = _find_code(code)
    if code_row is None:
        return

    plan = _plan_of_subscription(subscription)
    customer = _customer(subscription["customer"])
    paid_at = _get(invoice, "status_transitions", "paid_at") or _get(invoice, "created") or time.time()
    item = {
        "支払日": _date_text(paid_at),
        "紹介コード": code,
        "紹介者": code_row["名前"],
        "入会した人": _get(customer, "name", default="") or _get(customer, "email", default=""),
        "プラン": plan,
        "報酬額": REWARD_BY_PLAN.get(plan, 0),
        "会費から差し引き": "",
        "振込": "",
        "付与予定日": _end_of_next_month(int(paid_at)),
        "状態": STATUS_SCHEDULED,
        "付与日": "",
        "メモ": "",
        "Stripe請求書ID": invoice["id"],
        "StripeサブスクリプションID": subscription_id,
    }

    if is_exempt(code_row):
        # 会費免除の紹介者：Stripeの契約は確かめない（付与日に全額を振込にする）
        if not item["報酬額"]:
            item.update({"状態": STATUS_EXCLUDED, "メモ": f"プランを判別できません（{plan}）"})
        else:
            item["メモ"] = "会費免除の紹介者（全額振込）"
        _append(SHEET_REWARDS, item)
        return

    # 支払った時点で、紹介者が紹介特典の対象プランか確かめる（規約：スタンダードプランの紹介者には報酬なし）
    referrer, referrer_sub = _referrer_customer(code_row)
    if not item["報酬額"]:
        item.update({"状態": STATUS_EXCLUDED, "メモ": f"プランを判別できません（{plan}）"})
    elif referrer is not None and referrer["id"] == customer["id"]:
        item.update({"状態": STATUS_EXCLUDED, "メモ": "紹介者本人による入会"})
    elif referrer is None:
        # メールアドレスの間違いなどもあり得るので、付与日に改めて確かめる
        item["メモ"] = "紹介者のStripeの契約が見つかりません（付与日に再確認）"
    elif referrer_sub is None or _plan_of_subscription(referrer_sub) not in REFERRER_PLANS:
        item.update({"状態": STATUS_EXCLUDED, "メモ": _NOT_REFERRER_PLAN})
    elif _get(referrer_sub, "status") == "trialing":
        # 無料お試し期間中の紹介者には特典なし（お試しが終わってからの支払い分から対象）
        item.update({"状態": STATUS_EXCLUDED, "メモ": _REFERRER_IN_TRIAL})
    _append(SHEET_REWARDS, item)


# ---------------------------------------------------------------------------
# 報酬の付与（定期処理・管理者コマンドから呼ぶ）
# ---------------------------------------------------------------------------

def _monthly_fee(subscription) -> int:
    """紹介者の毎月の会費（クレジットの上限に使う）。"""
    for item in _get(subscription, "items", "data", default=[]) or []:
        if _get(item, "price", "id", default="") in ADDON_PRICE_IDS:
            continue  # チャンネルの追加料金は会費に含めない
        amount = _get(item, "price", "unit_amount", default=0) or 0
        if amount:
            return int(amount) * int(_get(item, "quantity", default=1) or 1)
    return 4400


def _invoice_charges(invoice_id: str, invoice=None) -> list:
    """請求書の支払い（Charge）の一覧。"""
    invoice = invoice or _stripe().Invoice.retrieve(invoice_id)
    charge_ids = []
    if _get(invoice, "charge"):  # 古いAPIのバージョン
        charge_ids.append(invoice["charge"])
    else:  # 新しいAPIのバージョンでは、請求書の支払い（InvoicePayment）からたどる
        try:
            for payment in _stripe().InvoicePayment.list(invoice=invoice_id, limit=10).data:
                charge = _get(payment, "payment", "charge")
                intent = _get(payment, "payment", "payment_intent")
                if charge:
                    charge_ids.append(charge)
                elif intent:
                    latest = _get(_stripe().PaymentIntent.retrieve(intent), "latest_charge")
                    if latest:
                        charge_ids.append(latest)
        except Exception as error:  # noqa: BLE001 - 確かめられないときは返金なしとして続ける
            print(f"請求書 {invoice_id} の支払いを確認できませんでした：{error}")
    return [_stripe().Charge.retrieve(charge_id) for charge_id in charge_ids]


def invoice_refunded_amount(invoice_id: str) -> int:
    """請求書の支払いのうち、返金された金額（円）。"""
    return sum(int(_get(c, "amount_refunded", default=0) or 0) for c in _invoice_charges(invoice_id))


def _invoice_refunded(invoice_id: str) -> bool:
    """請求書の支払いが返金・取り消しされたか（紹介制度規約 第4条：返金された決済の特典は発生しない）。"""
    invoice = _stripe().Invoice.retrieve(invoice_id)
    if _get(invoice, "status") in ("void", "uncollectible"):
        return True
    for charge in _invoice_charges(invoice_id, invoice):
        if _get(charge, "refunded") or (_get(charge, "amount_refunded", default=0) or 0) > 0:
            return True
    return False


def grant_due_rewards() -> dict:
    """
    付与予定日が来た報酬を渡す。
    ・紹介者の Stripe の残高にクレジットとして入れる（次回の会費から差し引かれる）。ただし、
      まだ使われていないクレジットと合わせて「会費1回分」までにする
    ・会費を超える分は「振込」として記録し、「振込集計」シートに月ごと・紹介者ごとにまとめる
    """
    result = {"granted": 0, "amount": 0, "credit": 0, "transfer": 0, "excluded": 0, "errors": []}
    today = datetime.now(JST).strftime("%Y-%m-%d")
    with _lock:
        codes = {r["紹介コード"]: r for r in _rows(SHEET_CODES)}
        outstanding: dict[str, int] = {}  # 紹介者の顧客ID → まだ使われていないクレジット（円）
        for row in _rows(SHEET_REWARDS):
            if row["状態"] != STATUS_SCHEDULED or not row["付与予定日"] or row["付与予定日"] > today:
                continue
            code_row = codes.get(row["紹介コード"])
            try:
                if is_exempt(code_row):
                    # 会費免除の紹介者：会費から差し引けないので、全額を振込にする
                    if row["Stripe請求書ID"] and _invoice_refunded(row["Stripe請求書ID"]):
                        row.update({"状態": STATUS_EXCLUDED, "メモ": "紹介された方の決済が返金・取り消しされました"})
                        result["excluded"] += 1
                    else:
                        amount = int(row["報酬額"] or 0)
                        row.update({
                            "状態": STATUS_GRANTED, "付与日": today, "会費から差し引き": 0, "振込": amount,
                            "メモ": "会費免除の紹介者（全額振込）",
                        })
                        result["granted"] += 1
                        result["amount"] += amount
                        result["transfer"] += amount
                    _update(SHEET_REWARDS, row["_row"], row)
                    continue
                referrer, referrer_sub = _referrer_customer(code_row) if code_row else (None, None)
                if referrer is None or referrer_sub is None:
                    row.update({"状態": STATUS_EXCLUDED, "メモ": "付与日に紹介者の契約が見つかりません（退会・メールアドレス違い）"})
                    result["excluded"] += 1
                elif row["Stripe請求書ID"] and _invoice_refunded(row["Stripe請求書ID"]):
                    row.update({"状態": STATUS_EXCLUDED, "メモ": "紹介された方の決済が返金・取り消しされました"})
                    result["excluded"] += 1
                elif "紹介者のStripeの契約が見つかりません" in row["メモ"] and _plan_of_subscription(referrer_sub) not in REFERRER_PLANS:
                    row.update({"状態": STATUS_EXCLUDED, "メモ": _NOT_REFERRER_PLAN})
                    result["excluded"] += 1
                elif "紹介者のStripeの契約が見つかりません" in row["メモ"] and _get(referrer_sub, "status") == "trialing":
                    row.update({"状態": STATUS_EXCLUDED, "メモ": _REFERRER_IN_TRIAL})
                    result["excluded"] += 1
                else:
                    amount = int(row["報酬額"] or 0)
                    if referrer["id"] not in outstanding:
                        balance = _get(_customer(referrer["id"]), "balance", default=0) or 0
                        outstanding[referrer["id"]] = max(0, -int(balance))  # マイナスの残高＝クレジット
                    room = max(0, _monthly_fee(referrer_sub) - outstanding[referrer["id"]])
                    credit = min(amount, room)
                    transfer = amount - credit
                    if credit:
                        _stripe().Customer.create_balance_transaction(
                            referrer["id"],
                            amount=-credit,  # マイナス＝クレジット（次回の会費から差し引かれる）
                            currency="jpy",
                            description=f"紹介特典（{row['入会した人']}さん・{row['支払日']}のお支払い分）",
                            metadata={"invoice": row["Stripe請求書ID"]},
                            idempotency_key=f"referral-reward-{row['Stripe請求書ID']}",  # 二重に付与しない
                        )
                        outstanding[referrer["id"]] += credit
                    row.update({
                        "状態": STATUS_GRANTED, "付与日": today, "会費から差し引き": credit, "振込": transfer,
                        "メモ": "会費を超える分は振込" if transfer else "",
                    })
                    result["granted"] += 1
                    result["amount"] += amount
                    result["credit"] += credit
                    result["transfer"] += transfer
            except Exception as error:  # noqa: BLE001 - 1件失敗しても続ける（次回また試す）
                row.update({"状態": STATUS_SCHEDULED, "メモ": f"付与エラー（次回再試行）：{error}"[:300]})
                result["errors"].append(f"{row['紹介者']}：{error}")
            _update(SHEET_REWARDS, row["_row"], row)
        _rebuild_transfers(codes)
    return result


def _rebuild_transfers(codes: dict[str, dict]):
    """
    「紹介報酬」の振込の分を、付与した月・紹介者ごとに合計して「振込集計」シートに書く。
    毎回「紹介報酬」から計算し直すので、途中で止まっても合計がずれない。
    運営が書き込んだ「状態」「振込日」「メモ」はそのまま残す。
    """
    totals: dict[tuple[str, str], int] = {}
    for row in _rows(SHEET_REWARDS):
        amount = int(row["振込"] or 0) if str(row["振込"]).strip().lstrip("-").isdigit() else 0
        if row["状態"] == STATUS_GRANTED and amount > 0 and row["付与日"]:
            key = (row["付与日"][:7], row["紹介コード"])
            totals[key] = totals.get(key, 0) + amount
    existing = {(r["付与月"], r["紹介コード"]): r for r in _rows(SHEET_TRANSFERS)}
    for (month, code), amount in sorted(totals.items()):
        code_row = codes.get(code, {})
        row = existing.get((month, code))
        if row is None:
            _append(SHEET_TRANSFERS, {
                "付与月": month, "紹介コード": code, "紹介者": code_row.get("名前", ""),
                "DiscordID": code_row.get("DiscordID", ""), "振込額": amount, "状態": TRANSFER_UNPAID,
            })
        elif str(row["振込額"]) != str(amount):
            if row["状態"] and row["状態"] != TRANSFER_UNPAID:
                row["メモ"] = (f"振込額が {row['振込額']}円 → {amount}円 に変わりました。差額をご確認ください。 " + row["メモ"])[:300]
            row["振込額"] = amount
            _update(SHEET_TRANSFERS, row["_row"], row)


def sync_all_subscriptions() -> int:
    """Stripe のすべてのサブスクリプションを「契約者一覧」に反映する（管理者コマンド用）。件数を返す。"""
    count = 0
    with _lock:
        for subscription in _stripe().Subscription.list(status="all", limit=100).auto_paging_iter():
            _record_subscription(subscription, mirror=False)
            count += 1
            time.sleep(1.1)  # シートの書き込み回数の上限（1分あたり60回）に当たらないように
        mirror_to_input_sheet()  # 入力シートへは最後にまとめて1回で書き写す
    return count


def _referrer_trial_end(code_row: dict) -> str:
    """紹介者が無料お試し期間中なら、お試しの終わりの日（YYYY-MM-DD）。お試し中でなければ空。"""
    if is_exempt(code_row) or not is_configured():
        return ""
    try:
        _, sub = _referrer_customer(code_row)
    except Exception as error:  # noqa: BLE001 - 表示のためだけなので、確かめられなければ出さない
        print(f"紹介者のお試し期間を確認できませんでした：{error}")
        return ""
    if sub is None or _get(sub, "status") != "trialing":
        return ""
    return _date_text(_get(sub, "trial_end"))


def member_summary(discord_id: str) -> dict:
    """紹介者本人向けの集計（紹介した人数・付与済み・予定の報酬）。"""
    with _lock:
        mine = get_code_for_member(discord_id)
        if mine is None:
            return {"referred": 0, "granted": 0, "credit": 0, "transfer": 0, "scheduled": 0, "trial_end": "", "exempt": False}
        code = mine["紹介コード"]
        referred = sum(1 for r in _rows(SHEET_REFERRALS) if r["紹介コード"] == code)
        rewards = [r for r in _rows(SHEET_REWARDS) if r["紹介コード"] == code]
    return {
        "referred": referred,
        "granted": sum(int(r["報酬額"] or 0) for r in rewards if r["状態"] == STATUS_GRANTED),
        "credit": sum(int(r["会費から差し引き"] or 0) for r in rewards if r["状態"] == STATUS_GRANTED),
        "transfer": sum(int(r["振込"] or 0) for r in rewards if r["状態"] == STATUS_GRANTED),
        "scheduled": sum(int(r["報酬額"] or 0) for r in rewards if r["状態"] == STATUS_SCHEDULED),
        "trial_end": _referrer_trial_end(mine),
        "exempt": is_exempt(mine),
    }
