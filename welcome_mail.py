"""
Stripe で決済が完了したお客さんに、お礼と「ご契約内容のご確認」のメールを自動で送る。

・リジェコミュニティ（月2,200／3,300／4,400円）なら差出人「リジェコミュニティ」、Discordサーバーの参加URLを載せる
・DFS Collective（月2,999円など OTHER_SERVICE_AMOUNTS の金額）なら差出人「DFS Collective」
・どちらも、7日間無料のお試しで始まった申し込みなら、無料期間の終了日と引き落としの案内を載せる
・どちらかは決済金額で見分ける
・送信は Resend（https://resend.com）の API を使う。RESEND_API_KEY が無ければ何もしない

【必要な環境変数】
RESEND_API_KEY        … Resend の APIキー（re_...）
（任意）MAIL_FROM_ADDRESS … 差出人のアドレス（標準：info@resense-inc.com。Resend で認証したドメインのもの）
（任意）MAIL_REPLY_TO     … 返信先（標準：差出人と同じ）
REJE_DISCORD_INVITE_URL … リジェのDiscordサーバーの招待URL（期限なし）。空ならメールに載せない
（任意）DFS_MAIL_URL      … DFSのメールに載せる案内URL（公式LINEなど）。空なら載せない
"""

from __future__ import annotations

import html
import os
from datetime import datetime, timedelta, timezone

import requests

RESEND_API_KEY = os.getenv("RESEND_API_KEY", "").strip()
FROM_ADDRESS = os.getenv("MAIL_FROM_ADDRESS", "info@resense-inc.com").strip()
REPLY_TO = os.getenv("MAIL_REPLY_TO", "").strip() or FROM_ADDRESS
REJE_INVITE_URL = os.getenv("REJE_DISCORD_INVITE_URL", "").strip()
DFS_URL = os.getenv("DFS_MAIL_URL", "https://lin.ee/YRXZIfp").strip()  # DFS会員専用の公式LINE
COMPANY = "株式会社RE.sense"
CONTACT = "info@resense-inc.com"

_PLAN_NAMES = {2200: "スタンダードプラン（月額2,200円・税込）", 3300: "アフィリエイトプラン（月額3,300円・税込）",
               4400: "プレミアムプラン（月額4,400円・税込）"}


def is_configured() -> bool:
    return bool(RESEND_API_KEY)


def _get(obj, key, default=None):
    """
    Stripe のデータから値を取り出す。
    stripe ライブラリ 15 以降のデータは辞書ではなく .get() が使えないため、[] で取り出す。
    """
    try:
        value = obj[key]
    except (KeyError, TypeError):
        return default
    return default if value is None else value


def _yen(amount: int) -> str:
    return f"{amount:,}円"


def _date_jp(ts: int) -> str:
    day = datetime.fromtimestamp(int(ts), timezone(timedelta(hours=9)))
    return f"{day.year}年{day.month}月{day.day}日"


def _reje_mail(name: str, amount: int, trial_end: int | None = None) -> tuple[str, str, list[str]]:
    plan = _PLAN_NAMES.get(amount, f"月額{_yen(amount)}（税込）")
    if trial_end:
        # 1週間無料のお試しで始まった申し込み（カードは登録済み・まだ引き落としていない）
        end = _date_jp(trial_end)
        lines = [
            f"{name} 様" if name else "お客様",
            "",
            "このたびは「リジェコミュニティ」にお申し込みいただき、誠にありがとうございます。",
            "お申し込みとクレジットカードのご登録を確認いたしました。",
            "",
            "■ 無料お試し期間",
            f"　{end}まで無料でご利用いただけます。",
            f"　{end}に、ご登録のクレジットカードから初回の月額料金を自動でお引き落としします。",
            "　お試し期間中にご解約いただいた場合、料金はかかりません。",
            "",
            "■ ご契約内容",
            f"　プラン：{plan}",
            "　お支払い：お試し期間の終了後、毎月の自動更新（クレジットカード）",
            "",
            "ご契約内容に誤りがないか、ご確認をお願いいたします。",
        ]
        subject = "【リジェコミュニティ】お申し込みありがとうございます（無料お試し期間のご案内）"
    else:
        lines = [
            f"{name} 様" if name else "お客様",
            "",
            "このたびは「リジェコミュニティ」にご入会いただき、誠にありがとうございます。",
            "お申し込みとお支払いを確認いたしました。",
            "",
            "■ ご契約内容",
            f"　プラン：{plan}",
            "　お支払い：毎月の自動更新（クレジットカード）",
            "",
            "ご契約内容に誤りがないか、ご確認をお願いいたします。",
        ]
        subject = "【リジェコミュニティ】ご入会ありがとうございます（ご契約内容のご確認）"
    if REJE_INVITE_URL:
        lines += [
            "",
            "■ コミュニティへのご参加",
            "下のURLから、リジェコミュニティのDiscordサーバーにご参加ください。",
            REJE_INVITE_URL,
        ]
    return subject, "リジェコミュニティ", lines


def _dfs_mail(name: str, amount: int, trial_end: int | None = None) -> tuple[str, str, list[str]]:
    """
    DFS Collective のお礼メール（先方の文面 2026-12-03）。フッターも DFS 専用なので、これだけで完結する。
    trial_end があれば7日間無料のお試しで始まった申し込みなので、無料期間と引き落とし日の案内を加える。
    """
    end = _date_jp(trial_end) if trial_end else ""
    lines = [
        f"{name} 様" if name else "お客様",
        "",
        "このたびは「DFS Collective」にご入会いただき、誠にありがとうございます。",
        "",
        ("お申し込みおよびクレジットカードのご登録が正常に完了いたしました。" if trial_end
         else "お申し込みおよびお支払いが正常に完了いたしました。"),
        "",
    ]
    if trial_end:
        lines += [
            "■ 無料お試し期間",
            "",
            f"{end}まで無料でご利用いただけます。",
            f"{end}に、ご登録のクレジットカードから初回の月額料金を自動でお引き落としします。",
            "お試し期間中にご解約いただいた場合、料金はかかりません。",
            "",
        ]
    lines += [
        "■ ご入会後のお手続き【重要】",
        "",
        "会員確認および今後のご案内のため、以下のお手続きをお願いいたします。",
        "",
        "① DFS Collective会員専用公式LINEを友だち追加",
        "",
        DFS_URL,
        "",
        "② トーク画面より、お申し込み時のお名前（フルネーム）を送信",
        "",
        "※必ずお申し込み時と同じお名前を送信してください。",
        "",
        "■ ご契約内容",
        "",
        "・プラン：DFS Collective 月額会員プラン",
        f"・月額料金：{_yen(amount)}（税込）",
        "・お支払い方法：クレジットカード",
        "・契約形態：" + ("無料お試し期間の終了後、毎月の自動更新" if trial_end else "毎月の自動更新"),
        "",
        "ご契約内容に誤りがないか、ご確認をお願いいたします。",
        "",
        "解約はいつでも可能です。"
        + ("料金がかからないようにするには、お試し期間の終了日の前日までにお手続きください。" if trial_end
           else "次回更新日の前日までにお手続きください。"),
        "",
        "DFS Collectiveを通じて、新たな知識や学び、可能性を広げていただければ幸いです。",
        "",
        "今後ともDFS Collectiveをよろしくお願いいたします。",
        "",
        "――――――――――――――",
        "DFS Collective",
        f"運営：{COMPANY}",
        f"お問い合わせ：{CONTACT}",
        "https://resense-inc.com/",
        "――――――――――――――",
        "",
        "※本メールは決済完了後に自動送信しております。",
        "※お心当たりのない場合は、お手数ですがお問い合わせください。",
    ]
    subject = ("【DFS Collective】お申し込みありがとうございます（無料お試し期間のご案内）" if trial_end
               else "【DFS Collective】ご入会ありがとうございます（ご契約内容のご確認）")
    return subject, "DFS Collective", lines


def _footer(trial: bool = False) -> list[str]:
    return [
        "",
        "解約はいつでも可能です。"
        + ("料金がかからないようにするには、お試し期間の終了日の前日までにお手続きください。" if trial
           else "次回更新日の前日までにお手続きください。"),
        "ご不明な点は、このメールへの返信でお問い合わせください。",
        "",
        "――――――――――――――",
        f"運営：{COMPANY}",
        f"お問い合わせ：{CONTACT}",
        "https://resense-inc.com/",
        "※このメールは自動でお送りしています。お心当たりのない場合はお手数ですがご連絡ください。",
    ]


def _to_html(lines: list[str]) -> str:
    out = []
    for line in lines:
        text = html.escape(line)
        if line.startswith("https://"):
            text = f'<a href="{text}">{text}</a>'
        elif line.startswith("■"):
            text = f"<b>{text}</b>"
        out.append(text)
    return ('<div style="font-family:sans-serif;font-size:15px;line-height:1.8;color:#222">'
            + "<br>".join(out) + "</div>")


def build(session, other_service_amounts: set[int], amount: int | None = None, trial_end: int | None = None):
    """
    Checkout の内容からメールを作る。送らないものは None。
    amount … プランの月額（お試し中は決済金額が 0円 なので、契約から取った月額を渡す。None なら決済金額）
    trial_end … 無料お試しの終わり（UNIXtime）。お試しでなければ None
    """
    if _get(session, "status") not in (None, "complete"):
        return None
    details = _get(session, "customer_details")
    email = _get(details, "email") or _get(session, "customer_email")
    if not email:
        return None
    name = _get(details, "name", "").strip()
    amount = int(amount or _get(session, "amount_total") or 0)
    if amount in other_service_amounts:
        subject, sender, lines = _dfs_mail(name, amount, trial_end)
    else:
        subject, sender, lines = _reje_mail(name, amount, trial_end)
    if sender == "リジェコミュニティ":
        lines += _footer(trial=bool(trial_end))
    return {
        "from": f"{sender} <{FROM_ADDRESS}>",
        "to": [email],
        "reply_to": REPLY_TO,
        "subject": subject,
        "text": "\n".join(lines),
        "html": _to_html(lines),
    }


def send_for_checkout(session, other_service_amounts: set[int], amount: int | None = None,
                      trial_end: int | None = None) -> None:
    """決済完了（checkout.session.completed）でお礼メールを送る。同じ申し込みには1回だけ。"""
    session_id = _get(session, "id", "")
    if not is_configured():
        print(f"お礼メールを送りませんでした（{session_id}）：RESEND_API_KEY が設定されていません")
        return
    mail = build(session, other_service_amounts, amount=amount, trial_end=trial_end)
    if mail is None:
        print(f"お礼メールを送りませんでした（{session_id}）：申し込みが完了していないか、メールアドレスがありません")
        return
    res = requests.post(
        "https://api.resend.com/emails",
        json=mail,
        headers={
            "Authorization": f"Bearer {RESEND_API_KEY}",
            # Stripe が同じ知らせを送り直しても、同じメールが2通届かないようにする
            "Idempotency-Key": f"welcome-{session_id}",
        },
        timeout=15,
    )
    if res.status_code >= 300:
        print(f"お礼メールを送れませんでした（{res.status_code}）：{res.text[:300]}")
    else:
        print(f"お礼メールを送りました：{mail['subject']}")
