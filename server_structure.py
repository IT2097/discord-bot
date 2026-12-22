"""
Discordサーバーの構成（カテゴリ・チャンネル・ロール・権限）を、専用のスプレッドシートに書き出すモジュール。

【目的】
サーバーの仕組みを、Discordを開かなくても一覧で確認できるようにする（Claudeからも読める）。
Discord側は読み取るだけで、チャンネルやロールの設定は一切変えない。

【書き出すシート】毎回まるごと書き直すので、手で書き込んだ内容は残らない
・「概要」      … チャンネル数・ロール数など
・「チャンネル」… カテゴリごとのチャンネルと、見える人・書き込める人
・「ロール」    … ロールの人数と、持っている強い権限
・「権限の設定」… カテゴリ・チャンネルに個別に設定されている許可・禁止

【書き出さないもの】
・メッセージ、スレッド（マッチングルーム・問い合わせ・フォーラムの投稿）の名前と中身
・会員の名前やID（個人に付いた権限は人数だけ。主がいるチャンネルの説明も省略する）
・個人だけに見える部屋（以前の方式のマッチングルームなど）は、名前も出さず数だけ

【準備】
書き出し先のスプレッドシートを、サービスアカウントのメールアドレスに「編集者」で共有しておく。
共有できていないときは、!構成出力 がそのメールアドレスを表示する。
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone

import gspread
from google.oauth2.service_account import Credentials

# 会員情報のスプレッドシート（SPREADSHEET_ID）とは別の、構成だけを入れる専用のスプレッドシート
STRUCTURE_SPREADSHEET_ID = os.getenv(
    "STRUCTURE_SPREADSHEET_ID", "1-tsibzPQHJLv1QiBYkV_uEvgmCdWJl1r5qoDvWAQK_4"
).strip()

JST = timezone(timedelta(hours=9))
_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
_TOPIC_LIMIT = 300
_CHANNEL_LIMIT = 500  # Discordの上限（カテゴリも含む）
_lock = threading.Lock()

_TYPE_LABELS = {
    "text": "テキスト",
    "news": "アナウンス",
    "voice": "ボイス",
    "stage_voice": "ステージ",
    "forum": "フォーラム",
    "media": "メディア",
    "category": "カテゴリ",
}

# 権限の日本語名。ここに無いものは英語名のまま書き出す
_PERMISSION_LABELS = {
    "administrator": "管理者",
    "view_channel": "チャンネルを見る",
    "read_messages": "チャンネルを見る",
    "send_messages": "メッセージを送る（フォーラムは投稿を作る）",
    "send_messages_in_threads": "スレッドでメッセージを送る",
    "create_public_threads": "公開スレッドを作る",
    "create_private_threads": "プライベートスレッドを作る",
    "manage_threads": "スレッドの管理",
    "read_message_history": "メッセージ履歴を読む",
    "embed_links": "埋め込みリンク",
    "attach_files": "ファイルを添付",
    "add_reactions": "リアクションを付ける",
    "mention_everyone": "@everyoneなどへのメンション",
    "manage_messages": "メッセージの管理",
    "manage_channels": "チャンネルの管理",
    "manage_roles": "ロール（権限）の管理",
    "manage_guild": "サーバーの管理",
    "manage_webhooks": "ウェブフックの管理",
    "manage_nicknames": "ニックネームの管理",
    "view_audit_log": "監査ログを見る",
    "kick_members": "メンバーをキック",
    "ban_members": "メンバーをBAN",
    "moderate_members": "メンバーをタイムアウト",
    "create_instant_invite": "招待を作る",
    "connect": "ボイスに接続",
    "speak": "ボイスで発言",
    "use_application_commands": "アプリコマンドを使う",
}

# 「ロール」シートに出す、影響の大きい権限
_STRONG_PERMISSIONS = [
    "administrator", "manage_guild", "manage_roles", "manage_channels", "manage_webhooks", "manage_messages",
    "manage_threads", "manage_nicknames", "kick_members", "ban_members", "moderate_members", "view_audit_log",
    "mention_everyone",
]


class NotSharedError(RuntimeError):
    """書き出し先のスプレッドシートが、botのサービスアカウントに共有されていない。"""

    def __init__(self, email: str):
        super().__init__(f"構成のスプレッドシートが {email} に編集者として共有されていません。")
        self.email = email


def is_configured() -> bool:
    return bool(STRUCTURE_SPREADSHEET_ID and os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON"))


def sheet_url() -> str:
    return f"https://docs.google.com/spreadsheets/d/{STRUCTURE_SPREADSHEET_ID}/edit"


# ---------------------------------------------------------------------------
# Discordから構成を読み取る（botのイベントループの中で呼ぶ。通信はしない）
# ---------------------------------------------------------------------------

def _label(permission: str) -> str:
    return _PERMISSION_LABELS.get(permission, permission)


def _roles_high_to_low(guild) -> list:
    return sorted(guild.roles, key=lambda r: r.position, reverse=True)


def _split_overwrites(channel) -> tuple[list, list]:
    """個別の権限設定を（ロールの設定, 人の設定）に分ける。botと、削除済みのロールは人に数えない。"""
    guild = channel.guild
    roles, people = [], []
    for target, overwrite in channel.overwrites.items():
        role = guild.get_role(target.id)
        if role is not None:
            roles.append((role, overwrite))
        elif not getattr(target, "bot", False) and getattr(getattr(target, "type", None), "__name__", "") != "Role":
            people.append((target, overwrite))
    roles.sort(key=lambda item: item[0].position, reverse=True)
    return roles, people


def _is_personal_room(channel) -> bool:
    """@everyoneには見えず、ロールではなく個人だけが見られる部屋（以前の方式のマッチングルームなど）か。"""
    guild = channel.guild
    if channel.permissions_for(guild.default_role).view_channel:
        return False
    roles, people = _split_overwrites(channel)
    if not any(overwrite.view_channel is True for _, overwrite in people):
        return False
    return not any(
        overwrite.view_channel is True and not role.managed and not role.permissions.administrator
        for role, overwrite in roles
    )


def _who_can(channel, *permissions: str) -> str:
    """
    指定した権限をすべて持つロールを文章にする。
    @everyoneができるときは「全員」とし、できないロールがあれば（除く：〇〇）を付ける。
    """
    guild = channel.guild

    def allowed(role) -> bool:
        resolved = channel.permissions_for(role)
        return all(getattr(resolved, p) for p in permissions)

    roles = [r for r in _roles_high_to_low(guild) if r != guild.default_role and not r.managed]
    if allowed(guild.default_role):
        excluded = [r.name for r in roles if not allowed(r)]
        return f"全員（除く：{'、'.join(excluded)}）" if excluded else "全員"
    return "、".join(r.name for r in roles if allowed(r)) or "（ロールでは誰もできない）"


def _type_label(channel) -> str:
    name = str(channel.type)
    return _TYPE_LABELS.get(name, name)


def build_tables(guild, is_match_category=lambda category: False) -> dict[str, list[list]]:
    """シート名 → 書き込む表（1行目が見出し）。"""
    channel_rows = [[
        "カテゴリ", "チャンネル", "種類", "見える人", "書き込める人", "スレッドで返信できる人",
        "個人への権限（人数）", "権限はカテゴリと同じ", "説明", "チャンネルID",
    ]]
    permission_rows = [["カテゴリ", "チャンネル", "対象", "許可", "禁止"]]
    type_counts: dict[str, int] = {}
    personal_rooms = 0

    def add_permissions(category_name: str, channel_name: str, channel):
        roles, people = _split_overwrites(channel)
        entries = [(role.name, overwrite) for role, overwrite in roles]
        # 個人は名前を出さず、同じ設定の人数でまとめる
        grouped: dict[tuple, int] = {}
        for _, overwrite in people:
            key = tuple((name, value) for name, value in overwrite if value is not None)
            grouped[key] = grouped.get(key, 0) + 1
        entries += [(f"（個人 {count}人）", key) for key, count in grouped.items()]
        for target_name, overwrite in entries:
            allow = [_label(name) for name, value in overwrite if value is True]
            deny = [_label(name) for name, value in overwrite if value is False]
            if allow or deny:
                permission_rows.append([category_name, channel_name, target_name, "、".join(allow), "、".join(deny)])

    for category, channels in guild.by_category():
        category_name = category.name if category is not None else "（カテゴリなし）"
        if category is not None:
            type_counts["カテゴリ"] = type_counts.get("カテゴリ", 0) + 1
            add_permissions(category_name, "（カテゴリ全体）", category)
        in_match_category = category is not None and is_match_category(category)
        for channel in channels:
            label = _type_label(channel)
            type_counts[label] = type_counts.get(label, 0) + 1
            if _is_personal_room(channel):
                personal_rooms += 1
                continue
            _, people = _split_overwrites(channel)
            # マッチングルーム用のカテゴリは、判定から漏れた部屋の名前も出さないようにする
            if in_match_category and people:
                personal_rooms += 1
                continue
            topic = getattr(channel, "topic", None) or ""
            if topic and people:
                topic = "（主など個人の権限があるチャンネルのため省略）"
            elif len(topic) > _TOPIC_LIMIT:
                topic = topic[:_TOPIC_LIMIT] + "…"
            is_voice = str(channel.type) in ("voice", "stage_voice")
            channel_rows.append([
                category_name,
                channel.name,
                label,
                _who_can(channel, "view_channel"),
                _who_can(channel, "view_channel", "send_messages"),
                "" if is_voice else _who_can(channel, "view_channel", "send_messages_in_threads"),
                len(people) or "",
                "" if category is None else ("はい" if channel.permissions_synced else "いいえ"),
                topic,
                str(channel.id),
            ])
            if category is None or not channel.permissions_synced:
                add_permissions(category_name, channel.name, channel)

    role_rows = [["順位（上ほど強い）", "ロール", "人数", "強い権限", "botなどの自動管理", "別枠で表示", "ロールID"]]
    for rank, role in enumerate(_roles_high_to_low(guild), start=1):
        strong = [_label(p) for p in _STRONG_PERMISSIONS if getattr(role.permissions, p, False)]
        role_rows.append([
            rank,
            role.name,
            len(role.members),
            "、".join(strong),
            "はい" if role.managed else "",
            "はい" if role.hoist else "",
            str(role.id),
        ])

    bots = sum(1 for m in guild.members if m.bot)
    overview = [
        ["項目", "内容"],
        ["サーバー名", guild.name],
        ["更新日時", datetime.now(JST).strftime("%Y-%m-%d %H:%M")],
        ["メンバー数（bot以外）", len(guild.members) - bots],
        ["botの数", bots],
        ["チャンネル数（カテゴリ含む）", f"{len(guild.channels)} / {_CHANNEL_LIMIT}"],
        *[[f"　{label}", count] for label, count in type_counts.items()],
        ["個人だけに見える部屋（名前は書き出さない）", personal_rooms],
        ["ロール数", len(guild.roles)],
        ["見方", "「見える人」などは、そのロールを1つだけ持つ人の場合。複数のロールを持つ人は結果が変わることがある"],
        ["注意", "botが毎回まるごと書き直すため、このファイルに手で書いた内容は残りません"],
    ]
    return {"概要": overview, "チャンネル": channel_rows, "ロール": role_rows, "権限の設定": permission_rows}


# ---------------------------------------------------------------------------
# スプレッドシートに書き込む（通信するので asyncio.to_thread から呼ぶ）
# ---------------------------------------------------------------------------

def _is_forbidden(error: Exception) -> bool:
    if isinstance(error, (PermissionError, gspread.exceptions.SpreadsheetNotFound)):
        return True
    response = getattr(error, "response", None)
    return isinstance(error, gspread.exceptions.APIError) and getattr(response, "status_code", None) in (403, 404)


def _write_table(spreadsheet, name: str, table: list[list]):
    width = len(table[0])
    # 見出しの行を固定しているシートは、最低でも2行必要
    values = table if len(table) >= 2 else table + [[""] * width]
    try:
        sheet = spreadsheet.worksheet(name)
    except gspread.exceptions.WorksheetNotFound:
        sheet = spreadsheet.add_worksheet(title=name, rows=len(values), cols=width)
        sheet.freeze(rows=1)
    else:
        sheet.resize(rows=len(values), cols=width)  # 前回より減ったときに、古い行を残さない
    sheet.update(range_name="A1", values=values, value_input_option="RAW")


def write_tables(tables: dict[str, list[list]]):
    raw_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not raw_json or not STRUCTURE_SPREADSHEET_ID:
        raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON / STRUCTURE_SPREADSHEET_ID が設定されていません。")
    info = json.loads(raw_json, strict=False)
    with _lock:
        try:
            creds = Credentials.from_service_account_info(info, scopes=_SCOPES)
            spreadsheet = gspread.authorize(creds).open_by_key(STRUCTURE_SPREADSHEET_ID)
            for name, table in tables.items():
                _write_table(spreadsheet, name, table)
        except Exception as error:
            if _is_forbidden(error):
                raise NotSharedError(info.get("client_email", "サービスアカウント")) from error
            raise
