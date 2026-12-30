"""
Discordの中にいるのに、Stripeの決済がされていない会員の一覧（Stripe 連携）。

【書き出すシート】
・「未決済者」… Discordで「会員」ロールを持つ人のうち、支払いの済んだリジェの契約が見つからない人を1人1行で載せる。
   「メモ」の列だけは手で書き込んでよい（作り直しても残す）。それ以外の列は自動で書き直す。
   決済が確認できた人・退出した人・「会員」ロールが外れた人は、次の更新で自動で消える。

【載せない人】
・「会員」ロールが無い人、bot
・契約中の人（解約予定でも、支払い済みの期間が残っている人を含む）
・無料お試し中の人（まだ支払い日が来ていない）
・「入力シート」の「会費免除」に「はい」などが入っている人
・HIDDEN_IDS に書いてある人（運営の判断で載せない人）
DFS Collective など、リジェ以外の契約だけの人は、リジェの決済が無いので載せる。

【区分】
・支払い遅れ・未払い … 契約はあるが、カード決済ができていない
・解約済み           … 契約が終わったのに、「会員」ロールのまま残っている
・契約なし           … Stripeにリジェの契約が見つからない
・要確認             … 名前かメールアドレスが同じ契約はあるが、Discordと結び付いていない
                       （払っている可能性が高い。!契約紐付け で結び付けると消える）

【更新のタイミング】
botの起動時と6時間ごと、!未決済者 を打ったとき。
"""

from __future__ import annotations

import referral
from referral import _get, _lock, _now_text, _rows, _sheet, _stripe

SHEET_UNPAID = "未決済者"

# 運営の判断で、このシートに載せない人の DiscordID（会費免除とは別。ほかの機能には影響しない）
HIDDEN_IDS = {
    "1553021286786277426",
    "970480100703338527",
}

HEADERS = [
    "区分", "名前", "Discordの表示名", "Discordのユーザー名", "DiscordID", "プラン", "契約の状態",
    "未払いの金額", "契約が終わった日", "メールアドレス", "対応", "メモ", "更新日時",
]
referral._HEADERS[SHEET_UNPAID] = HEADERS

KIND_OVERDUE = "支払い遅れ・未払い"
KIND_CANCELED = "解約済み"
KIND_NONE = "契約なし"
KIND_CHECK = "要確認"
KINDS = [KIND_OVERDUE, KIND_CANCELED, KIND_NONE, KIND_CHECK]  # シートに並べる順番

_ACTIONS = {
    KIND_OVERDUE: "カードの確認・変更をお願いする（理由は「決済失敗」シート）",
    KIND_CANCELED: "続けるなら再度申し込み、続けないなら退会の手続き",
    KIND_NONE: "申し込みをお願いする。別のメールアドレスで払っていたら !契約紐付け",
    KIND_CHECK: "本人の契約なら !契約紐付け @会員 メールアドレス",
}

_OK_STATUSES = ("active", "trialing")
_STATUS_LABELS = {
    "active": "契約中",
    "trialing": "お試し中",
    "past_due": "支払い遅れ（再試行中）",
    "unpaid": "未払いで停止",
    "paused": "一時停止",
    "incomplete": "最初の支払いが未完了",
    "incomplete_expired": "最初の支払いが未完了のまま期限切れ",
    "canceled": "解約済み",
}
# 1人に契約がいくつもあるとき、どれを載せるか（先にあるほど優先）
_STATUS_ORDER = ["past_due", "unpaid", "paused", "incomplete", "canceled", "incomplete_expired"]


def _email_key(email) -> str:
    return str(email or "").strip().lower()


def load_contracts() -> list[dict]:
    """Stripe にあるリジェの契約をすべて読む（解約したものも含む）。DFS Collective などは除く。"""
    with _lock:  # Stripe側に DiscordID が無い契約は、「契約者一覧」の DiscordID を使う
        sheet_ids = {
            r["StripeサブスクリプションID"]: r["DiscordID"]
            for r in _rows(referral.SHEET_SUBSCRIBERS) if r["DiscordID"]
        }
    contracts = []
    found = _stripe().Subscription.list(status="all", limit=100, expand=["data.customer"])
    for subscription in found.auto_paging_iter():
        if referral._is_other_service(subscription):
            continue
        customer = _get(subscription, "customer")
        contracts.append({
            "id": subscription["id"],
            "discord_id": str(
                _get(subscription, "metadata", "discord_id", default="") or sheet_ids.get(subscription["id"], "")
            ).strip(),
            "status": _get(subscription, "status", default=""),
            "plan": referral._plan_of_subscription(subscription),
            "name": _get(customer, "name", default="") or "",
            "email": _get(customer, "email", default="") or "",
            "created": _get(subscription, "created", default=0) or 0,
            "ended": _get(subscription, "ended_at") or _get(subscription, "canceled_at"),
        })
    return contracts


def classify(member: dict, contracts: list[dict], name_keys) -> dict | None:
    """
    会員1人の行を作る（載せなくてよい人は None）。
    member は {"id", "name", "display_name", "username", "names"（照らし合わせる名前の一覧）, "email"}。
    """
    mine = [c for c in contracts if c["discord_id"] == member["id"]]
    if any(c["status"] in _OK_STATUSES for c in mine):
        return None

    def order(contract):
        status = contract["status"]
        rank = _STATUS_ORDER.index(status) if status in _STATUS_ORDER else len(_STATUS_ORDER)
        return rank, -contract["created"]

    contract = min(mine, key=order) if mine else None
    if contract is None or contract["status"] in ("canceled", "incomplete", "incomplete_expired"):
        # 別の契約で払っていて、Discordと結び付いていないだけかもしれない
        keys = set()
        for name in member["names"]:
            keys |= name_keys(name)
        email = _email_key(member.get("email"))
        candidates = [
            c for c in contracts
            if not c["discord_id"] and c["status"] in referral._ALIVE_STATUSES
            and ((email and _email_key(c["email"]) == email) or keys & name_keys(c["name"]))
        ]
        if candidates:
            # メールアドレスが同じもの → 支払いの済んでいるもの の順に優先
            contract = min(candidates, key=lambda c: (
                not (email and _email_key(c["email"]) == email), c["status"] not in _OK_STATUSES, -c["created"]
            ))
            return _row(KIND_CHECK, member, contract)
    if contract is None:
        return _row(KIND_NONE, member, None)
    if contract["status"] == "canceled":
        return _row(KIND_CANCELED, member, contract)
    if contract["status"] == "incomplete_expired":
        return _row(KIND_NONE, member, contract)  # 申し込みの途中でやめた人
    return _row(KIND_OVERDUE, member, contract)


def _row(kind: str, member: dict, contract: dict | None) -> dict:
    contract = contract or {}
    status = contract.get("status", "")
    return {
        "区分": kind,
        "名前": member["name"],
        "Discordの表示名": member["display_name"],
        "Discordのユーザー名": member["username"],
        "DiscordID": member["id"],
        "プラン": contract.get("plan", ""),
        "契約の状態": _STATUS_LABELS.get(status, status),
        "未払いの金額": "",
        "契約が終わった日": referral._date_text(contract.get("ended")) if status == "canceled" else "",
        "メールアドレス": contract.get("email", "") or member.get("email", ""),
        "対応": _ACTIONS[kind],
        "メモ": "",
        "更新日時": "",
        "_contract_id": contract.get("id", "") if kind == KIND_OVERDUE else "",
    }


def _open_amount(subscription_id: str) -> str:
    """まだ払われていない請求書の合計（円）。確かめられなければ空。"""
    try:
        invoices = _stripe().Invoice.list(subscription=subscription_id, status="open", limit=100)
        total = sum(int(_get(i, "amount_remaining", default=0) or 0) for i in invoices.auto_paging_iter())
    except Exception as error:  # noqa: BLE001 - 金額が分からなくても一覧には載せる
        print(f"契約 {subscription_id} の未払いの金額を確認できませんでした：{error}")
        return ""
    return str(total) if total else ""


def _write(rows: list[dict]):
    """シートを丸ごと書き直す。1回の書き込みで済ませ、途中で失敗しても「メモ」が消えないようにする。"""
    with _lock:
        sheet = _sheet(SHEET_UNPAID)
        old = sheet.get_all_values()
        header = [str(h).strip() for h in old[0]] if old else []
        memos = {}
        if "DiscordID" in header and "メモ" in header:
            id_col, memo_col = header.index("DiscordID"), header.index("メモ")
            memos = {
                r[id_col].strip().lstrip("'"): r[memo_col]
                for r in old[1:] if len(r) > max(id_col, memo_col) and r[memo_col].strip()
            }
        now = _now_text()
        values = [HEADERS]
        for row in rows:
            row = {**row, "メモ": memos.get(row["DiscordID"], ""), "更新日時": now}
            values.append([str(row.get(h, "")) for h in HEADERS])
        values += [[""] * len(HEADERS)] * (len(old) - len(values))  # 前より減った分の行を空にする
        if sheet.row_count < len(values):
            sheet.add_rows(len(values) - sheet.row_count)
        sheet.update(range_name="A1", values=values, value_input_option="RAW")


def update(members: list[dict], name_keys) -> dict:
    """
    「未決済者」シートを作り直す。members は「会員」ロールを持つ人（bot を除く）の一覧。
    戻り値：{"members": 会員の人数, "exempt": 会費免除の人の名前（会員以外も含む）,
              "not_moved": 会費免除を「紹介コード」シートから移せなかった人の名前, "hidden": 載せない設定の人数, "rows": 載せた行}
    """
    if not members:
        # Discordの読み込みに失敗したときに、シートを空にしてしまわないように
        raise RuntimeError("「会員」ロールの人が1人も見つからなかったため、シートを書き換えませんでした。")
    with _lock:
        codes = {r["DiscordID"]: r for r in _rows(referral.SHEET_CODES) if r["DiscordID"]}
    not_moved = referral.move_exempt_to_input_sheet()
    exempt = referral.exempt_members(force_refresh=True)
    contracts = load_contracts()
    rows, hidden = [], 0
    for member in members:
        if member["id"] in exempt:
            continue
        if member["id"] in HIDDEN_IDS:
            hidden += 1
            continue
        email = codes.get(member["id"], {}).get("Stripeのメールアドレス", "")
        row = classify({**member, "email": email}, contracts, name_keys)
        if row is None:
            continue
        if row["_contract_id"]:
            row["未払いの金額"] = _open_amount(row["_contract_id"])
        rows.append(row)
    rows.sort(key=lambda r: (KINDS.index(r["区分"]), r["名前"]))
    _write(rows)
    return {"members": len(members), "exempt": sorted(exempt.values()), "not_moved": not_moved,
            "hidden": hidden, "rows": rows}


def describe(result: dict) -> str:
    """Discord に表示する結果（人数だけ。名前はシートで確認する）。"""
    rows = result["rows"]
    lines = [f"💳 「会員」ロールの {result['members']}人のうち、決済を確認できない人：{len(rows)}人"]
    lines += [f"・{kind}：{count}人" for kind in KINDS if (count := sum(r["区分"] == kind for r in rows))]
    if result["exempt"]:
        lines.append(f"（会費免除の {len(result['exempt'])}人は除いています：{'、'.join(result['exempt'])}）")
    if result["not_moved"]:
        lines.append(
            f"⚠️ 入力シートに行（DiscordID）が無いため、会費免除を移せなかった人：{'、'.join(result['not_moved'])}"
            "（今は「紹介コード」シートの設定のまま免除にしています）"
        )
    if result["hidden"]:
        lines.append(f"（載せない設定の {result['hidden']}人は除いています）")
    lines.append(f"一覧はスプレッドシートの「{SHEET_UNPAID}」シートにあります。")
    return "\n".join(lines)
