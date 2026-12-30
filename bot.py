from __future__ import annotations

import os
import asyncio
import io
import re
import threading
import typing
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks

import match_views
import match_store
import match_records
import forum_request
import channel_billing
import referral
import sales
import server_structure
import payment_failures
import unpaid_members
import referral_views
import inquiry
import guide
import member_archive
import profile_edit
import profile_sheet
import sheet_sync
import sheets_client
import web_app

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)

# Botのイベントループへの参照。on_ready で確定させる。
bot_loop: asyncio.AbstractEventLoop | None = None

# デプロイされているコードが最新かを確認するための目印（!id同期 の最初のメッセージに表示）
BOT_VERSION = "2026-11-07 枠リクエスト版"

# 会員向けの固定URL（会員情報の確認・マッチング申請ページ）を投稿するチャンネル名
# 会員一覧ページ（マッチング申請ページ）のURLを投稿するチャンネル（以前の名前は「マッチングルーム」）
MATCHING_ROOM_CHANNEL_NAME = os.getenv("MATCHING_ROOM_CHANNEL_NAME", "マッチング申請")
WEB_APP_URL = os.getenv("WEB_APP_URL")

# 新規メンバー参加時に「id同期」の結果を投稿するチャンネル名
ID_SYNC_LOG_CHANNEL_NAME = os.getenv("ID_SYNC_LOG_CHANNEL_NAME", "id同期ログ")

# DMではなく、名前登録チャンネル内でメンション付きで通知するために使うチャンネル名
NAME_REGISTER_CHANNEL_NAME = os.getenv("NAME_REGISTER_CHANNEL_NAME", "名前登録")

# 名前登録（プロフィール入力）が完了した新規会員のプロフィールを自動投稿するチャンネル名
NEW_MEMBER_PROFILE_CHANNEL_NAME = os.getenv("NEW_MEMBER_PROFILE_CHANNEL_NAME", "新規会員プロフィール")


def find_id_sync_log_channel(guild: discord.Guild) -> discord.TextChannel | None:
    """
    「id同期ログ」チャンネルを探す。
    名前が完全に一致するものを優先し、なければ「id同期ログ」で始まる名前のチャンネルを使う。
    （「id同期ログ🔒」のように後ろに絵文字などを付けても、そのまま見つけられるようにするため）
    """
    exact = discord.utils.get(guild.text_channels, name=ID_SYNC_LOG_CHANNEL_NAME)
    if exact is not None:
        return exact
    return next(
        (ch for ch in guild.text_channels if ch.name.startswith(ID_SYNC_LOG_CHANNEL_NAME)),
        None,
    )


# プロフィール編集の変更内容も id同期ログ に通知する
profile_edit.find_log_channel = find_id_sync_log_channel

# 参加直後に自動付与し、本名登録が終わったら自動で外すロール名
# （名前登録チャンネルも含め、すべてのチャンネルをこのロールから見えなくする想定。
#   名前登録チャンネルだけは、本人にのみ個別の閲覧権限を一時的に付与する）
UNVERIFIED_ROLE_NAME = os.getenv("UNVERIFIED_ROLE_NAME", "未登録")

# id同期の結果に「候補が複数」「未一致」がある場合にメンションするロール名
ADMIN_ROLE_NAME = os.getenv("ADMIN_ROLE_NAME", "管理者")

# 本名登録が完了したら自動付与するロール名。
# マッチングルーム・承認チャンネルなど「登録済みの会員だけに見せたい」チャンネルは、
# このロールを持つ人だけが見られる「許可リスト方式」（@everyoneは非表示、このロールだけ許可）に統一する。
# 「未登録ロールを禁止する」方式（deny方式）は設定漏れがあると素通しで見えてしまうため、
# こちらのより確実な方式に切り替える。
MEMBER_ROLE_NAME = os.getenv("MEMBER_ROLE_NAME", "会員")

# Botが自分で投稿・管理するチャンネル（承認・マッチングルーム・名前登録）に付けるBot用の権限
BOT_CHANNEL_PERMISSIONS = dict(
    view_channel=True,
    send_messages=True,
    read_message_history=True,
    embed_links=True,
    manage_messages=True,
)

# 「会員」ロールを持つ人だけに表示するチャンネル名（カンマ区切りで環境変数からも追加できる）
MEMBER_ONLY_CHANNEL_NAMES = [
    name.strip()
    for name in os.getenv(
        "MEMBER_ONLY_CHANNEL_NAMES",
        f"{MATCHING_ROOM_CHANNEL_NAME},{match_views.APPROVAL_CHANNEL_NAME}",
    ).split(",")
    if name.strip()
]


async def _remove_unverified_role(member: discord.Member):
    """本名登録が完了したメンバーから「未登録」ロールを外す。"""
    role = discord.utils.get(member.guild.roles, name=UNVERIFIED_ROLE_NAME)
    if role is None:
        return
    if role in member.roles:
        try:
            await member.remove_roles(role, reason="本名登録が完了したため")
        except discord.Forbidden:
            print(f"「{UNVERIFIED_ROLE_NAME}」ロールを外す権限がBotにありません。")


async def _grant_member_role(member: discord.Member):
    """本名登録が完了したメンバーに「会員」ロールを付与する（許可リスト方式のチャンネル閲覧用）。"""
    role = discord.utils.get(member.guild.roles, name=MEMBER_ROLE_NAME)
    if role is None:
        print(f"「{MEMBER_ROLE_NAME}」という名前のロールが見つかりませんでした。先にロールを作成してください。")
        return
    if role not in member.roles:
        try:
            await member.add_roles(role, reason="本名登録が完了したため")
        except discord.Forbidden:
            print(f"「{MEMBER_ROLE_NAME}」ロールを付与する権限がBotにありません。")


async def _grant_member_role_to_linked(guild: discord.Guild, linked_ids: list[str] | None = None) -> dict:
    """
    スプレッドシートとDiscordの紐づけが完了している人（DiscordIDが入っている人）全員に
    「会員」ロールを付与する。id同期のたびに呼び出すことで、
    今回新たに一致した人だけでなく、以前から紐づけ済みだった人
    （本番移行時にすでに参加している何十人もの既存会員など）にも
    もれなくロールが行き渡るようにする。
    あわせて「未登録」ロールが残っていれば外す
    （ニックネーム変更による自動同期で紐づいた人が、一般チャンネルを見られないままになるのを防ぐ）。

    戻り値：
      role_missing  … 「会員」ロールがサーバーに存在しない（先に作成が必要）
      granted       … 新たにロールを付与した人数
      failed        … 権限不足等で付与に失敗した人数
        （Botに「ロールの管理」権限が無い、またはBotの最上位ロールが
          「会員」ロールより下にある場合に発生する。Discordの仕様上、
          Botは自分より上位のロールを付与できないため）
    """
    result = {
        "role_missing": False,
        "targets": 0,         # 付与対象（サーバー内にいて紐づけ済み）の人数
        "granted": 0,         # 今回新たに付与した人数
        "already": 0,         # すでにロールを持っていた人数
        "failed": 0,          # 付与に失敗した人数
        "error": None,        # 失敗時のエラー内容（最初の1件）
    }

    role = discord.utils.get(guild.roles, name=MEMBER_ROLE_NAME)
    if role is None:
        print(f"「{MEMBER_ROLE_NAME}」という名前のロールが見つかりませんでした。先にロールを作成してください。")
        result["role_missing"] = True
        return result

    if linked_ids is None:
        # 対象IDが渡されなかった場合はシートから取得する
        try:
            members_data = await asyncio.to_thread(sheets_client.get_members, True)
        except Exception as error:  # noqa: BLE001 - 呼び出し元でエラー内容を表示する
            result["error"] = f"スプレッドシート取得エラー：{error}"
            return result
        linked_ids = [m["discord_id"] for m in members_data if m.get("discord_id")]

    for discord_id in set(linked_ids):
        try:
            discord_id_int = int(str(discord_id).strip())
        except ValueError:
            continue

        member = guild.get_member(discord_id_int)
        if member is None:
            try:
                member = await guild.fetch_member(discord_id_int)
            except discord.HTTPException:
                continue  # このサーバーにいない人

        if member.bot:
            continue

        result["targets"] += 1

        # 紐づけが済んでいる人に「未登録」ロールが残っていれば外す
        await _remove_unverified_role(member)

        if role in member.roles:
            result["already"] += 1
            continue

        try:
            await member.add_roles(role, reason="スプレッドシートとの紐づけが完了しているため")
            result["granted"] += 1
        except discord.HTTPException as error:
            result["failed"] += 1
            if result["error"] is None:
                result["error"] = f"{member.display_name}：{error}"
            print(f"「{MEMBER_ROLE_NAME}」ロールを {member}（{member.id}）に付与できませんでした：{error}")

    return result


def _format_role_result(role_result: dict) -> list[str]:
    """会員ロール付与の結果を、id同期の結果メッセージ用の行に整形する（常に1行以上出す）。"""
    if role_result["role_missing"]:
        return [
            f"⚠️「{MEMBER_ROLE_NAME}」という名前のロールが見つからないため、"
            "ロール付与をスキップしました。先にDiscord側でロールを作成してください。"
        ]

    lines = [
        f"🎫 「{MEMBER_ROLE_NAME}」ロール：対象{role_result['targets']}人 / "
        f"今回付与{role_result['granted']}人 / 付与済み{role_result['already']}人 / "
        f"失敗{role_result['failed']}人"
    ]
    if role_result["error"]:
        lines.append(f"⚠️ エラー内容：{role_result['error']}")
        lines.append(
            f"（Botの「ロールの管理」権限、Botのロールが「{MEMBER_ROLE_NAME}」より上にあるかを確認してください）"
        )
    return lines


def find_new_member_profile_channel(guild: discord.Guild) -> discord.TextChannel | None:
    """
    「新規会員プロフィール」チャンネルを探す。
    名前が完全に一致するものを優先し、なければその名前で始まるチャンネル（後ろに絵文字付きなど）を使う。
    """
    exact = discord.utils.get(guild.text_channels, name=NEW_MEMBER_PROFILE_CHANNEL_NAME)
    if exact is not None:
        return exact
    return next(
        (ch for ch in guild.text_channels if ch.name.startswith(NEW_MEMBER_PROFILE_CHANNEL_NAME)),
        None,
    )


def build_new_member_profile_embed(member: discord.Member, profile: dict) -> discord.Embed:
    """スプレッドシートのプロフィール（sheets_client.find_member の戻り値）を、紹介用の埋め込みにする。"""
    embed = discord.Embed(
        title=f"🌱 新規会員：{profile.get('name') or member.display_name} さん",
        color=discord.Color.green(),
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="年齢", value=profile.get("age") or "未入力", inline=True)
    embed.add_field(name="性別", value=profile.get("gender") or "未入力", inline=True)
    embed.add_field(
        name="活動地域",
        value=sheets_client.format_locations(profile.get("locations") or [], separator="\n") or "未入力",
        inline=False,
    )

    businesses = profile.get("businesses") or []
    if businesses:
        text = "\n".join(
            f"・【{biz.get('type') or '業種未入力'}】{biz.get('content') or ''}" for biz in businesses
        )
    else:
        text = "未入力"
    embed.add_field(name="業種 / 事業・活動内容", value=text[:1024], inline=False)
    return embed


async def _post_new_member_profile(member: discord.Member):
    """
    登録が完了した新規会員のプロフィールを「新規会員プロフィール」チャンネルに自動投稿する。
    ここで失敗しても登録自体は完了させたいので、エラーはログに出すだけにする。
    """
    channel = find_new_member_profile_channel(member.guild)
    if channel is None:
        print(f"「{NEW_MEMBER_PROFILE_CHANNEL_NAME}」チャンネルが見つからないため、プロフィールを投稿できませんでした。")
        return

    try:
        profile = await asyncio.to_thread(sheets_client.find_member, str(member.id), True)
    except Exception as error:  # noqa: BLE001
        print(f"新規会員プロフィールの取得に失敗しました（{member}）：{error}")
        return
    if profile is None:
        print(f"{member}（{member.id}）のプロフィールがスプレッドシートに見つからないため、投稿をスキップしました。")
        return

    try:
        await channel.send(
            content=f"{member.mention} さんが新しく参加しました！よろしくお願いします🎉",
            embed=build_new_member_profile_embed(member, profile),
            allowed_mentions=discord.AllowedMentions(users=False),  # 本人に通知が飛ばないようにする
        )
    except discord.HTTPException as error:
        print(f"「{channel.name}」へのプロフィール投稿に失敗しました：{error}")


async def _finish_registration(member: discord.Member):
    """
    本名登録が完了したメンバーの制限を解除する。
    「未登録」ロールを外して「会員」ロールを付与し、名前登録チャンネルに
    一時的に付与していた本人専用の閲覧権限も片付ける。
    最後に「新規会員プロフィール」チャンネルへプロフィールを自動投稿する。
    """
    await _remove_unverified_role(member)
    await _grant_member_role(member)
    await _post_new_member_profile(member)

    register_channel = discord.utils.get(member.guild.text_channels, name=NAME_REGISTER_CHANNEL_NAME)
    if register_channel is not None:
        # 本人宛ての「ようこそ！名前を登録してください」メッセージは、登録が終わったら不要なので削除する
        await _delete_welcome_messages(register_channel, member)
        try:
            await register_channel.set_permissions(member, overwrite=None)
        except discord.Forbidden:
            pass


async def _delete_welcome_messages(channel: discord.TextChannel, member: discord.Member):
    """名前登録チャンネルにある、Botがこのメンバー宛てに送った案内メッセージを削除する。"""
    try:
        async for message in channel.history(limit=200):
            if message.author.id == channel.guild.me.id and member in message.mentions:
                try:
                    await message.delete()
                except discord.HTTPException:
                    pass
    except discord.HTTPException:
        pass


def is_admin():
    """
    管理者コマンドを実行できるかのチェック。
    Discordの「管理者」権限を持っている人に加えて、「管理者」ロール（ADMIN_ROLE_NAME）を
    持っている人も実行できるようにする。
    （「管理者」権限を持つと他人のマッチングルームまで全部見えてしまうため、
      権限は外してロールだけで管理者扱いにする運用に対応するため）
    """

    async def predicate(ctx: commands.Context) -> bool:
        if ctx.guild is None:
            return False
        author = ctx.author
        if author.guild_permissions.administrator:
            return True
        return any(role.name == ADMIN_ROLE_NAME for role in getattr(author, "roles", []))

    return commands.check(predicate)


def run_coro(coro, timeout: int = 15):
    """
    Flask（別スレッド）からBotの非同期処理を呼び出すためのヘルパー。
    Bot側の処理が終わるまでブロックして結果を返す。
    """
    if bot_loop is None:
        raise RuntimeError("Botがまだ起動していません。")
    future = asyncio.run_coroutine_threadsafe(coro, bot_loop)
    return future.result(timeout=timeout)


# --- 旧来の「!setup」コマンド（チャンネル内でボタンを押して即マッチング）も引き続き利用可能 ---
class MatchView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="マッチングする",
        style=discord.ButtonStyle.primary,
        custom_id="persistent_match_button",
    )
    async def match_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)

        guild = interaction.guild
        message = interaction.message
        user = interaction.user

        if guild is None or message is None:
            await interaction.followup.send("サーバー内で実行してください。", ephemeral=True)
            return

        if not message.mentions:
            await interaction.followup.send(
                "募集を作成した会員が確認できません。もう一度 !setup を実行してください。",
                ephemeral=True,
            )
            return

        owner = message.mentions[0]

        if user.id == owner.id:
            await interaction.followup.send("自分のボタンは押せません。", ephemeral=True)
            return

        try:
            channel = await match_views.create_match_room(guild, owner, user)
            await interaction.followup.send(
                f"マッチングルームを作成しました：{channel.mention}", ephemeral=True
            )
        except discord.Forbidden:
            await interaction.followup.send(
                "Botに「チャンネルを管理」の権限がありません。", ephemeral=True
            )
        except discord.HTTPException as error:
            await interaction.followup.send(f"チャンネル作成に失敗しました：{error}", ephemeral=True)


@bot.command()
async def setup(ctx: commands.Context):
    await ctx.send(f"{ctx.author.mention} のマッチング募集👇", view=MatchView())


async def run_id_sync(guild: discord.Guild, send):
    """
    サーバーメンバーのDiscordニックネームとスプレッドシートの「名前（本名）」を
    自動で突き合わせ、一致した分だけDiscordIDをシートに書き込む。

    send: 結果メッセージを送るための非同期関数（ctx.send や channel.send を渡す）。
    「!id同期」コマンドと、新規メンバー参加時の自動実行の両方から呼び出される。
    """
    guild_members = [(str(m.id), m.display_name) for m in guild.members if not m.bot]

    try:
        result = await asyncio.to_thread(sheet_sync.sync_discord_ids, guild_members)
    except Exception as error:  # noqa: BLE001 - 管理者にそのままエラー内容を見せる
        await send(f"エラーが発生しました：{error}")
        return

    lines = [f"✅ {result['matched']}件、DiscordIDを自動入力しました。"]

    if result["ambiguous_names"]:
        lines.append("")
        lines.append("⚠️ 同名のDiscordメンバーが複数いたため、自動判定をスキップしました（手動確認してください）：")
        lines.append("、".join(result["ambiguous_names"]))

    if result["unmatched_sheet_names"]:
        lines.append("")
        lines.append("📋 シートにあるがDiscordで一致しなかった名前：")
        lines.append("、".join(result["unmatched_sheet_names"]))

    if result["unmatched_discord_names"]:
        lines.append("")
        lines.append("👤 Discordにいるがシートで一致しなかった表示名：")
        lines.append("、".join(result["unmatched_discord_names"]))

    # 紐づけが完了している人（今回一致した人＋以前から紐づけ済みだった人）全員に
    # 「会員」ロールを付与する（本番移行時の既存会員への一括付与もここで行われる）
    # 同期処理が特定した「サーバー内にいて紐づけ済み」のメンバーIDをそのまま使う
    role_result = await _grant_member_role_to_linked(guild, result.get("linked_discord_ids"))
    lines.append("")
    lines.extend(_format_role_result(role_result))

    body = "\n".join(lines)
    message = body

    if len(message) <= 1900:
        await send(message)
    else:
        # Discordの1メッセージ2000文字制限を超える場合はテキストファイルで送る
        buffer = io.StringIO(body)
        await send(
            "結果が長くなったのでファイルに出力しました。",
            file=discord.File(fp=buffer, filename="id同期結果.txt"),
        )


@bot.command(name="id同期")
@is_admin()
async def sync_ids(ctx: commands.Context):
    """管理者がチャンネルで「!id同期」と打った時に手動で実行するコマンド。"""
    await ctx.send(
        f"Discordメンバーとスプレッドシートを突き合わせています…（少し時間がかかります）\n"
        f"（bot バージョン：{BOT_VERSION}）"
    )
    await run_id_sync(ctx.guild, ctx.send)


@bot.command(name="未登録ロール設定")
@is_admin()
async def setup_unverified_role(ctx: commands.Context):
    """
    「未登録」ロールから、サーバー内のすべてのチャンネルを見えなくする権限設定を
    まとめて適用する管理者向けコマンド。
    名前登録チャンネルは、本人にだけ参加時に個別で閲覧権限を付与する方式にしているため、
    ロールとしての例外は設けない（＝未登録の人には何も見えない状態になる）。
    チャンネル構成を変えた時は、このコマンドを再実行してください。
    """
    role = discord.utils.get(ctx.guild.roles, name=UNVERIFIED_ROLE_NAME)
    if role is None:
        await ctx.send(f"「{UNVERIFIED_ROLE_NAME}」という名前のロールが見つかりませんでした。先にロールを作成してください。")
        return

    await ctx.send("チャンネル権限を設定しています…（少し時間がかかります）")

    count = 0
    failed = 0
    guide_channel = guide.find_guide_channel(ctx.guild)
    for channel in ctx.guild.channels:
        if channel == guide_channel:
            continue  # ご利用ガイドは、入会直後の人にも読んでもらうため見えるままにする
        try:
            await channel.set_permissions(role, view_channel=False)
            count += 1
        except discord.Forbidden:
            failed += 1

    message = f"✅ {count}件のチャンネルを「{UNVERIFIED_ROLE_NAME}」ロールから見えないようにしました。"
    if guide_channel is not None:
        message += f"\n（{guide_channel.mention} は、入会直後の人にも読んでもらうため見えるままにしています）"
    if failed:
        message += f"\n⚠️ {failed}件は権限不足のため設定できませんでした。"
    await ctx.send(message)


@bot.command(name="未登録ロール一括付与")
@is_admin()
async def bulk_assign_unverified(ctx: commands.Context):
    """
    「会員」ロールが無い既存メンバーに「未登録」ロールをまとめて付ける管理者向けコマンド。
    本番移行時に、すでにサーバーにいるが名前登録が済んでいない人を、
    新規参加者と同じ「名前登録・お知らせだけ見える」状態にそろえるためのもの。
    運営が締め出されないよう、「管理者」ロールや管理者権限を持つ人は対象外にする。
    """
    unverified = discord.utils.get(ctx.guild.roles, name=UNVERIFIED_ROLE_NAME)
    member_role = discord.utils.get(ctx.guild.roles, name=MEMBER_ROLE_NAME)
    if unverified is None or member_role is None:
        await ctx.send(f"「{UNVERIFIED_ROLE_NAME}」または「{MEMBER_ROLE_NAME}」ロールが見つかりません。")
        return

    await ctx.send("会員ロールが無い人に未登録ロールを付けています…（少し時間がかかります）")

    granted = skipped = failed = 0
    for m in ctx.guild.members:
        if m.bot or member_role in m.roles or unverified in m.roles:
            continue
        # 運営は締め出さないよう対象外
        if m.guild_permissions.administrator or any(r.name == ADMIN_ROLE_NAME for r in m.roles):
            skipped += 1
            continue
        try:
            await m.add_roles(unverified, reason="既存メンバーの名前登録誘導のため")
            granted += 1
        except discord.HTTPException:
            failed += 1

    await ctx.send(f"✅ 付与{granted}人 / 運営のため対象外{skipped}人 / 失敗{failed}人")


@bot.command(name="会員ロール設定")
@is_admin()
async def setup_member_role(ctx: commands.Context):
    """
    「会員」ロールを持つ人だけが見られるように、マッチングルーム・承認チャンネル
    （環境変数 MEMBER_ONLY_CHANNEL_NAMES で追加可）の権限をまとめて設定する管理者向けコマンド
    （許可リスト方式：@everyoneを非表示にし、「会員」ロールにだけ閲覧を許可する）。

    あわせて「名前登録」チャンネルも@everyoneから見えないようにする
    （新規参加者には参加時に本人にだけ個別で閲覧権限を付与しているため、
      @everyoneを非表示にしておかないと登録前の人にも全員に見えてしまう）。

    さらに、スプレッドシートと連携済み（＝すでに本名登録済み）の既存会員にも
    「会員」ロールを一括付与する（このロールがないと、切り替え後にマッチングルーム等が
    見えなくなってしまうため）。

    「会員」ロール自体は先にDiscord側で作成しておいてください。
    チャンネル構成を変えた時は、このコマンドを再実行してください。
    """
    role = discord.utils.get(ctx.guild.roles, name=MEMBER_ROLE_NAME)
    if role is None:
        await ctx.send(f"「{MEMBER_ROLE_NAME}」という名前のロールが見つかりませんでした。先にロールを作成してください。")
        return

    await ctx.send("チャンネル権限を設定しています…（少し時間がかかります）")

    count = 0
    failed = 0

    # マッチングルーム・承認などは「会員」ロールだけが見られるようにする
    for channel_name in MEMBER_ONLY_CHANNEL_NAMES:
        if channel_name == match_views.APPROVAL_CHANNEL_NAME:
            # 承認チャンネルは申請ごとのプライベートスレッド方式なので、専用の設定にする
            try:
                await match_views.setup_approval_channel(ctx.guild, role)
                count += 1
            except (RuntimeError, discord.HTTPException):
                failed += 1
            continue
        channel = discord.utils.get(ctx.guild.text_channels, name=channel_name)
        if channel is None:
            print(f"「{channel_name}」という名前のテキストチャンネルが見つかりませんでした。")
            failed += 1
            continue
        try:
            # 先にBot自身の閲覧・投稿を許可しておく（@everyoneを非表示にした瞬間に
            # Bot自身も見えなくなり、承認メッセージの投稿などが403エラーになるのを防ぐ）
            await channel.set_permissions(ctx.guild.me, **BOT_CHANNEL_PERMISSIONS)
            await channel.set_permissions(ctx.guild.default_role, view_channel=False)
            # 投稿制限など、ほかの設定を消さないよう、閲覧の許可だけを足す
            role_overwrite = channel.overwrites_for(role)
            role_overwrite.view_channel = True
            await channel.set_permissions(role, overwrite=role_overwrite)
            count += 1
        except discord.HTTPException:
            failed += 1

    # 名前登録チャンネルは@everyoneから見えないようにする
    # （参加時に本人にだけ個別で閲覧権限を付与する方式のため）
    register_channel = discord.utils.get(ctx.guild.text_channels, name=NAME_REGISTER_CHANNEL_NAME)
    if register_channel is not None:
        try:
            await register_channel.set_permissions(ctx.guild.me, **BOT_CHANNEL_PERMISSIONS)
            await register_channel.set_permissions(ctx.guild.default_role, view_channel=False)
            count += 1
        except discord.Forbidden:
            failed += 1
    else:
        print(f"「{NAME_REGISTER_CHANNEL_NAME}」という名前のテキストチャンネルが見つかりませんでした。")
        failed += 1

    await ctx.send("既存の会員（スプレッドシート連携済み）に「会員」ロールを付与しています…")

    role_result = await _grant_member_role_to_linked(ctx.guild)

    message = f"✅ {count}件のチャンネルに権限を設定しました。"
    if failed:
        message += f"\n⚠️ {failed}件のチャンネルは見つからない、または権限不足のため設定できませんでした。"
    message += "\n" + "\n".join(_format_role_result(role_result))
    await ctx.send(message)


@bot.command(name="承認チャンネル設定")
@is_admin()
async def setup_approval_channel_command(ctx: commands.Context):
    """
    承認チャンネルを「申請ごとのプライベートスレッド」方式に切り替える管理者向けコマンド。
    1. チャンネルの権限を設定する（会員は見えるが投稿できない。自分宛ての申請スレッドだけが見える）
    2. 以前の方式でチャンネルに直接投稿されている承認待ちの申請を、スレッドに移す
    3. チャンネルに残っている、終わった申請などのbotのメッセージを削除する
    """
    role = discord.utils.get(ctx.guild.roles, name=MEMBER_ROLE_NAME)
    if role is None:
        await ctx.send(f"「{MEMBER_ROLE_NAME}」ロールが見つかりませんでした。")
        return
    await ctx.send("承認チャンネルを設定しています…（承認待ちの申請が多いと少し時間がかかります）")
    try:
        channel = await match_views.setup_approval_channel(ctx.guild, role)
    except (RuntimeError, discord.HTTPException) as error:
        await ctx.send(f"権限の設定に失敗しました：{error}")
        return
    try:
        result = await match_views.migrate_approval_channel(bot, channel)
    except discord.HTTPException as error:
        await ctx.send(f"権限は設定しましたが、申請の移行中にエラーが起きました：{error}")
        return
    message = (
        f"✅ {channel.mention} を設定しました。\n"
        f"・承認待ちの申請をスレッドに移した件数：{result['moved']}件\n"
        f"・削除した古いメッセージ：{result['deleted']}件"
    )
    if result["failed"]:
        message += f"\n⚠️ 移せなかった申請が {result['failed']} 件あります（元のメッセージは残しています）。"
    await ctx.send(message)


@bot.command(name="問い合わせ設置")
@is_admin()
async def post_inquiry_panel(ctx: commands.Context):
    """
    打ったチャンネルを「問い合わせ」チャンネルにする管理者向けコマンド（#問い合わせ で打つ想定）。
    1. 権限を設定する（会員は見えるが投稿できない。自分の問い合わせスレッドの中では返信できる）
    2. 「📩 運営に問い合わせる」ボタンを設置する
    問い合わせは、問い合わせた会員と運営（サーバーオーナー）だけが入れるプライベートスレッドで届く。
    """
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass
    role = discord.utils.get(ctx.guild.roles, name=MEMBER_ROLE_NAME)
    try:
        await inquiry.setup_inquiry_channel(ctx.channel, role)
    except discord.HTTPException as error:
        await ctx.send(f"⚠️ 権限の設定に失敗しました：{error}（このメッセージは1分後に消えます）", delete_after=60)
    await ctx.send(inquiry.PANEL_TEXT, view=inquiry.InquiryPanel())


async def _guide_channel_for(ctx: commands.Context) -> discord.TextChannel | None:
    """コマンドを打ったチャンネルがご利用ガイドならそこ、違えばサーバー内のご利用ガイドのチャンネル。"""
    if isinstance(ctx.channel, discord.TextChannel) and guide.GUIDE_CHANNEL_NAME in ctx.channel.name:
        return ctx.channel
    channel = guide.find_guide_channel(ctx.guild)
    if channel is None:
        await ctx.send(f"名前に「{guide.GUIDE_CHANNEL_NAME}」が入ったテキストチャンネルが見つかりません。先にチャンネルを作ってください。")
    return channel


@bot.command(name="ガイド設置")
@is_admin()
async def post_guide(ctx: commands.Context, mode: str = ""):
    """
    「🔰ご利用ガイド」チャンネルに、使い方の案内を投稿する管理者向けコマンド（どのチャンネルで打ってもOK）。
    ・すでに投稿してあれば、文章だけ最新の内容に書き換える（付けた画像は残る）
    ・あわせて、だれでも見られて書き込みはできない権限にする（入会直後の「未登録」の人にも見える）
    ・「!ガイド設置 作り直し」で、今あるガイドを消して投稿し直す（自分で付けた画像は、用意してある画像に戻る）
    ・画像が付いていないガイドには、guide_images フォルダに用意してある画像を自動で付ける
    文章は guide.py の SECTIONS で変更できる。
    """
    channel = await _guide_channel_for(ctx)
    if channel is None:
        return
    if ctx.channel == channel:
        try:
            await ctx.message.delete()
        except discord.HTTPException:
            pass
    problems = await guide.setup_permissions(
        channel,
        discord.utils.get(ctx.guild.roles, name=MEMBER_ROLE_NAME),
        discord.utils.get(ctx.guild.roles, name=UNVERIFIED_ROLE_NAME),
    )
    try:
        result = await guide.post_or_update(channel, rebuild=(mode == "作り直し"))
    except discord.HTTPException as error:
        await ctx.send(f"⚠️ ガイドを投稿できませんでした：{error}", delete_after=60 if ctx.channel == channel else None)
        return
    text = (
        f"✅ {channel.mention} のガイドを更新しました"
        f"（新しく投稿 {result['posted']}件／書き換え {result['edited']}件／削除 {result['removed']}件）\n"
        "画像を付けるときは、画像を添付して `!ガイド画像 番号` と打ってください。\n"
        + guide.section_list_text()
    )
    if problems:
        text += "\n⚠️ " + "\n".join(problems)
    await ctx.send(text, delete_after=60 if ctx.channel == channel else None)


@bot.command(name="ガイド削除")
@is_admin()
async def delete_guide(ctx: commands.Context):
    """ご利用ガイドのチャンネルから、botが投稿したガイドをすべて消す管理者向けコマンド（どのチャンネルで打ってもOK）。"""
    channel = await _guide_channel_for(ctx)
    if channel is None:
        return
    in_guide = ctx.channel == channel
    if in_guide:
        try:
            await ctx.message.delete()
        except discord.HTTPException:
            pass
    deleted = await guide.delete_all(channel)
    await ctx.send(
        f"🗑️ {channel.mention} のガイドを {deleted}件 消しました。もう一度出すときは `!ガイド設置` と打ってください。",
        delete_after=60 if in_guide else None,
    )


@bot.command(name="ガイド画像")
@is_admin()
async def set_guide_image(ctx: commands.Context, number: int, action: str = ""):
    """
    ご利用ガイドの number 番目に画像を付ける管理者向けコマンド（どのチャンネルで打ってもOK）。
    使い方：画像を添付して「!ガイド画像 2」（すでに画像があれば差し替え）
    　　　　画像を外すときは「!ガイド画像 2 削除」
    """
    channel = await _guide_channel_for(ctx)
    if channel is None:
        return
    in_guide = ctx.channel == channel
    if not 1 <= number <= len(guide.SECTIONS):
        await ctx.send(f"番号は 1〜{len(guide.SECTIONS)} で指定してください。\n" + guide.section_list_text(),
                       delete_after=60 if in_guide else None)
        return

    attachment = None
    if action != "削除":
        attachment = next((a for a in ctx.message.attachments if guide.is_image(a)), None)
        if attachment is None:
            await ctx.send("画像を添付して打ってください。例：画像を選んでから `!ガイド画像 2`",
                           delete_after=60 if in_guide else None)
            return
    try:
        await guide.set_image(channel, number, attachment)
    except LookupError as error:
        await ctx.send(str(error), delete_after=60 if in_guide else None)
        return
    except discord.HTTPException as error:
        await ctx.send(f"⚠️ 画像を設定できませんでした：{error}", delete_after=60 if in_guide else None)
        return

    title = guide.SECTIONS[number - 1]["title"]
    done = "外しました" if attachment is None else "設定しました"
    if in_guide:
        try:
            await ctx.message.delete()  # ガイドの中にコマンドが残らないように消す（画像はコピー済み）
        except discord.HTTPException:
            pass
    await ctx.send(f"✅ {number}番「{title}」の画像を{done}。", delete_after=60 if in_guide else None)


@bot.command(name="マッチング解除")
@is_admin()
async def unmatch(ctx: commands.Context, member_a: discord.Member, member_b: discord.Member):
    """
    2人のマッチング成立記録を取り消す（テストのやり直し用）管理者向けコマンド。
    使い方: !マッチング解除 @ユーザー1 @ユーザー2
    ※作成済みのプライベートなマッチングルーム自体は削除されないので、
      不要であれば手動でチャンネルを削除してください。
    """
    match_store.unmark_matched(str(member_a.id), str(member_b.id))

    try:
        removed = await asyncio.to_thread(
            match_records.remove_match, str(member_a.id), str(member_b.id)
        )
    except Exception as error:  # noqa: BLE001 - 管理者にそのままエラー内容を見せる
        await ctx.send(f"エラーが発生しました：{error}")
        return

    if removed:
        await ctx.send(f"✅ {member_a.mention} と {member_b.mention} のマッチング記録を削除しました。")
    else:
        await ctx.send(
            f"ℹ️ 履歴シートには記録が見つかりませんでしたが、"
            f"メモリ上の「マッチング中」の記録は削除しました（{member_a.mention} と {member_b.mention}）。"
        )


@bot.command(name="マッチング復元")
@is_admin()
async def restore_matches(ctx: commands.Context):
    """
    既存の「2人だけが見えるプライベートなテキストチャンネル」をスキャンして、
    マッチング履歴（match_records）にまだ記録されていないペアを書き戻す管理者向けコマンド。
    今回の仕組みを導入する前に成立していたマッチングを拾い直すためのもの。
    """
    await ctx.send("既存のマッチングルームをスキャンしています…（少し時間がかかります）")

    guild = ctx.guild
    found_pairs: set[frozenset] = set()
    found_rooms: list[tuple] = []

    for channel in guild.text_channels:
        member_ids = []
        default_denied = False

        for target, overwrite in channel.overwrites.items():
            if target == guild.default_role:
                if overwrite.view_channel is False:
                    default_denied = True
                continue
            if isinstance(target, discord.Member) and not target.bot:
                if overwrite.view_channel is True:
                    member_ids.append(str(target.id))

        # 「@everyoneは見えない」かつ「個人が明示的に2人だけ見える」チャンネルを
        # プライベートなマッチングルームとみなす
        if default_denied and len(member_ids) == 2:
            found_pairs.add(frozenset(member_ids))
            found_rooms.append((member_ids[0], member_ids[1], channel.id))

    if not found_pairs:
        await ctx.send("それらしいプライベートルームは見つかりませんでした。")
        return

    try:
        # 1件ずつ書き込むとSheets APIの回数制限（429）に引っかかるため、まとめて1回で書き込む
        added = await asyncio.to_thread(
            match_records.append_matches, found_rooms
        )
    except Exception as error:  # noqa: BLE001 - 管理者にそのままエラー内容を見せる
        await ctx.send(f"エラーが発生しました：{error}")
        return

    await ctx.send(
        f"✅ プライベートルームを{len(found_pairs)}件検出し、"
        f"うち{added}件を新たにマッチング履歴へ追加しました。"
    )


@bot.command(name="マッチングルーム整理")
@is_admin()
async def organize_match_rooms(ctx: commands.Context):
    """
    既存のマッチングルーム（2人だけが見えるプライベートチャンネル）を、
    専用カテゴリ（MATCH_CATEGORY_NAME）の中へまとめて移動する管理者向けコマンド。
    新しく作られるマッチングルームは最初から専用カテゴリに入るので、実行は最初の1回でOK。
    各ルームの閲覧権限（2人だけが見える設定）はそのまま維持される。
    """
    await ctx.send("既存のマッチングルームを専用カテゴリへ移動しています…（少し時間がかかります）")

    moved = 0
    failed = 0
    for channel in list(ctx.guild.text_channels):
        if channel.category is not None and match_views._is_match_category(channel.category):
            continue  # すでに専用カテゴリ内
        if match_views.is_private_match_room(channel) is None:
            continue  # マッチングルームではない

        try:
            category = await match_views.get_match_category(ctx.guild)
            # sync_permissions=False：カテゴリの権限に上書きされず、2人だけが見える設定を維持する
            await channel.edit(category=category, sync_permissions=False)
            moved += 1
        except discord.HTTPException as error:
            failed += 1
            print(f"「{channel.name}」の移動に失敗しました：{error}")

    message = f"✅ {moved}件のマッチングルームを「{match_views.MATCH_CATEGORY_NAME}」へ移動しました。"
    if failed:
        message += f"\n⚠️ {failed}件は移動に失敗しました（Botの「チャンネルの管理」権限を確認してください）。"
    await ctx.send(message)


class RoomBulkDeleteView(discord.ui.View):
    """「!ルーム一括削除」の確認ボタン（コマンドを打った管理者だけが押せる）。"""

    def __init__(self, author_id: int, room_ids: list[int]):
        super().__init__(timeout=600)
        self.author_id = author_id
        self.room_ids = room_ids

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("コマンドを打った管理者だけが押せます。", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="削除する", style=discord.ButtonStyle.danger)
    async def delete_rooms(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            content=interaction.message.content + "\n\n⏳ 削除しています…", view=None
        )
        deleted, failed = 0, 0
        for room_id in self.room_ids:
            room = await _get_room(interaction.guild, room_id)
            if room is None:
                continue
            try:
                # 削除すると on_guild_channel_delete / on_raw_thread_delete でマッチング履歴も消える
                await room.delete(reason=f"!ルーム一括削除（{interaction.user}）")
                deleted += 1
            except discord.HTTPException as error:
                failed += 1
                print(f"「{room.name}」の削除に失敗しました：{error}")

        message = (
            f"✅ マッチングルームを {deleted} 件削除しました。"
            "マッチング履歴からも削除したので、会員一覧ページで「申請可能」に戻ります。"
        )
        if failed:
            message += f"\n⚠️ {failed} 件は削除できませんでした（botの権限を確認してください）。"
        await interaction.followup.send(message)

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content=interaction.message.content + "\n\n取りやめました。", view=None)


async def _get_room(guild: discord.Guild, room_id: int):
    """チャンネルまたはスレッドをIDで取り出す（アーカイブ中のスレッドも取りに行く）。"""
    room = guild.get_channel_or_thread(int(room_id))
    if room is not None:
        return room
    try:
        return await bot.fetch_channel(int(room_id))
    except discord.HTTPException:
        return None


async def _all_room_threads(guild: discord.Guild) -> list[discord.Thread]:
    """「マッチングルーム」チャンネルの中のスレッド（アーカイブ中も含む）。"""
    parent = match_views.find_room_parent(guild)
    if parent is None:
        return []
    threads = list(parent.threads)
    known = {t.id for t in threads}
    try:
        async for thread in parent.archived_threads(private=True, limit=None):
            if thread.id not in known:
                threads.append(thread)
    except discord.HTTPException:
        pass
    return threads


async def _departed_rooms(guild: discord.Guild) -> list[tuple[discord.TextChannel, int]]:
    """
    マッチングルームのカテゴリにあるチャンネルのうち、入れる会員（個別に権限が付いていて、
    今もサーバーにいる人。botは除く）が1人以下のもの＝相手が退会したルーム。
    退会すると、その人の権限の設定ごと消えることがあるため、「残っている人数」で判断する。
    戻り値は (チャンネル, 残っている会員の人数)。
    """
    rooms = []
    for channel in guild.text_channels:
        if channel.category is None or not match_views._is_match_category(channel.category):
            continue
        if match_views.is_room_parent(channel):
            continue
        present = 0
        for target, overwrite in channel.overwrites.items():
            if isinstance(target, discord.Role) or overwrite.view_channel is not True:
                continue
            if target.id == guild.me.id or getattr(target, "bot", False):
                continue
            member = guild.get_member(target.id)
            if member is None:
                # botの手元に情報が無いだけの可能性もあるので、Discordに問い合わせて確かめる
                try:
                    member = await guild.fetch_member(target.id)
                except discord.NotFound:
                    member = None
                except discord.HTTPException:
                    present += 1  # 確かめられないときは「いる」とみなして、消さない側に倒す
                    continue
            if member is not None and not member.bot:
                present += 1
        if present <= 1:
            rooms.append((channel, present))
    return rooms


@bot.command(name="退会者ルーム削除")
@is_admin()
async def delete_departed_rooms(ctx: commands.Context):
    """
    相手が退会して、入れる会員が1人以下になったマッチングルーム（チャンネル）をまとめて削除する管理者向けコマンド。
    （退会者がいるため !ルーム移行 で移せなかったチャンネルの片付け用。スレッドは対象外）
    まず対象の一覧を出し、ボタンを押したときだけ削除する。
    """
    await ctx.send("相手が退会したマッチングルームを探しています…")
    rooms = await _departed_rooms(ctx.guild)
    if not rooms:
        await ctx.send("入れる会員が1人以下になっているマッチングルームのチャンネルは見つかりませんでした。")
        return
    listing = "\n".join(f"・{channel.name}（残っている会員：{count}人）" for channel, count in rooms)
    head = (
        f"相手が退会して、入れる会員が1人以下になっているマッチングルームが {len(rooms)} 件あります。\n"
        "削除したチャンネルは元に戻せません。内容を確認して、ボタンを押してください。"
    )
    view = RoomBulkDeleteView(ctx.author.id, [channel.id for channel, _ in rooms])
    if len(head) + len(listing) > 1800:
        await ctx.send(
            head + "\n（一覧が長いのでファイルにしました）",
            file=discord.File(io.BytesIO(listing.encode("utf-8")), filename="削除するルーム.txt"),
            view=view,
        )
    else:
        await ctx.send(f"{head}\n\n{listing}", view=view)


@bot.command(name="ルーム一括削除")
@is_admin()
async def bulk_delete_rooms(ctx: commands.Context, *, keyword: str):
    """
    マッチングルーム（カテゴリ内のチャンネルと「マッチングルーム」チャンネル内のスレッド）のうち、
    名前に keyword を含むものをまとめて削除する管理者向けコマンド。
    例：!ルーム一括削除 冨樫惟新運営
    まず対象の一覧を出し、ボタンを押したときだけ削除する。2人のマッチング履歴も消える。
    """
    keyword = keyword.strip()
    if not keyword:
        await ctx.send("使い方：`!ルーム一括削除 冨樫惟新運営` のように、名前に含まれる文字を入れてください。")
        return

    targets = [
        channel
        for channel in ctx.guild.text_channels
        if channel.category is not None
        and match_views._is_match_category(channel.category)
        and not match_views.is_room_parent(channel)
        and keyword in channel.name
    ]
    targets += [thread for thread in await _all_room_threads(ctx.guild) if keyword in thread.name]
    if not targets:
        await ctx.send(f"名前に「{keyword}」を含むマッチングルームは見つかりませんでした。")
        return

    listing = "\n".join(
        f"・{room.name}（{'スレッド' if isinstance(room, discord.Thread) else 'チャンネル'}）" for room in targets
    )
    head = (
        f"名前に「{keyword}」を含むマッチングルームが {len(targets)} 件あります。\n"
        "削除したルームは元に戻せません。2人のマッチング履歴も消えます。内容を確認して、ボタンを押してください。"
    )
    view = RoomBulkDeleteView(ctx.author.id, [room.id for room in targets])
    if len(head) + len(listing) > 1800:
        await ctx.send(
            head + "\n（一覧が長いのでファイルにしました）",
            file=discord.File(io.BytesIO(listing.encode("utf-8")), filename="削除するルーム.txt"),
            view=view,
        )
    else:
        await ctx.send(f"{head}\n\n{listing}", view=view)


ROOM_GUIDE_MARK = "📌 **マッチングルームの使い方**"


class MyRoomsView(discord.ui.View):
    """「自分のマッチングルーム一覧」ボタン（再起動しても押せるよう custom_id を固定）。"""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="自分のマッチングルーム一覧", emoji="📋", style=discord.ButtonStyle.primary, custom_id="my_rooms_list")
    async def show(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        member_id = str(interaction.user.id)
        try:
            records = await asyncio.to_thread(match_records.rooms_for_member, member_id)
        except Exception as error:  # noqa: BLE001 - 本人にはエラーとだけ伝える
            print(f"マッチングルーム一覧の取得に失敗しました：{error}")
            await interaction.followup.send("一覧を読み込めませんでした。少し待ってからもう一度押してください。", ephemeral=True)
            return

        lines = []
        for record in records:
            try:
                room = await _get_room(guild, int(record["room_id"]))
            except ValueError:
                room = None
            if room is None:
                continue
            if isinstance(room, discord.Thread) and room.archived and not room.locked:
                try:
                    await room.edit(archived=False)  # 隠れていたら戻してから案内する
                except discord.HTTPException:
                    pass
            other_id = record["b"] if record["a"] == member_id else record["a"]
            other = guild.get_member(int(other_id)) if other_id.isdigit() else None
            name = other.display_name if other else "退会した方"
            lines.append(f"・{name} さん：{room.mention}")

        if not lines:
            await interaction.followup.send("今入っているマッチングルームはありません。", ephemeral=True)
            return
        head = f"📋 **あなたのマッチングルーム（{len(lines)}件）**\nリンクを押すと、そのルームが開きます。\n"
        chunks, current = [], head
        for line in lines:
            if len(current) + len(line) + 1 > 1900:
                chunks.append(current)
                current = ""
            current += line + "\n"
        chunks.append(current)
        for chunk in chunks:
            await interaction.followup.send(chunk, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


class MyRequestsView(discord.ui.View):
    """承認チャンネルの「自分への申請一覧」ボタン（再起動しても押せるよう custom_id を固定）。"""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="自分への申請一覧", emoji="📋", style=discord.ButtonStyle.primary, custom_id="my_requests_list")
    async def show(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        member_id = str(interaction.user.id)
        try:
            pending = await asyncio.to_thread(match_store.pending_requests)
        except Exception as error:  # noqa: BLE001 - 本人にはエラーとだけ伝える
            print(f"申請一覧の取得に失敗しました：{error}")
            await interaction.followup.send("一覧を読み込めませんでした。少し待ってからもう一度押してください。", ephemeral=True)
            return

        lines = []
        for request in sorted(pending, key=lambda r: r.get("created_at") or 0):
            if request.get("target_id") != member_id or not request.get("channel_id"):
                continue
            try:
                thread = await _get_room(guild, int(request["channel_id"]))
            except ValueError:
                thread = None
            if thread is None:
                continue
            if isinstance(thread, discord.Thread) and thread.archived and not thread.locked:
                try:
                    await thread.edit(archived=False)  # 隠れていたら戻してから案内する
                except discord.HTTPException:
                    pass
            requester = guild.get_member(int(request["requester_id"])) if str(request.get("requester_id", "")).isdigit() else None
            name = requester.display_name if requester else "退会した方"
            lines.append(f"・{name} さんから：{thread.mention}")

        if not lines:
            await interaction.followup.send("今、あなたへの承認待ちの申請はありません。", ephemeral=True)
            return
        head = f"📋 **あなたへの承認待ちの申請（{len(lines)}件）**\nリンクを押すと、その申請が開きます（承認する・断るはその中のボタンから）。\n"
        chunks, current = [], head
        for line in lines:
            if len(current) + len(line) + 1 > 1900:
                chunks.append(current)
                current = ""
            current += line + "\n"
        chunks.append(current)
        for chunk in chunks:
            await interaction.followup.send(chunk, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


async def _post_approval_guide(channel: discord.TextChannel):
    """承認チャンネルに使い方の案内と一覧ボタンを投稿する（すでにあれば書き換える）。"""
    text = (
        f"{match_views.APPROVAL_GUIDE_MARK}\n"
        "あなたにマッチング申請が届くと、このチャンネルの中に**あなただけが見られるスレッド**が作られます。\n"
        "スレッドの中のボタンから、承認する・断るを選んでください。\n\n"
        "**🔍 届いた申請の探し方**\n"
        "・下の「📋 自分への申請一覧」ボタンを押すと、承認待ちの申請へのリンクが並びます（いちばん確実です）\n"
        "・パソコン：右上のスレッドのマーク（🧵）から一覧を開く\n"
        "・スマホ：チャンネル名をタップすると、スレッドの一覧が出ます"
    )
    async for message in channel.history(limit=50):
        if message.author.id == channel.guild.me.id and message.content.startswith(match_views.APPROVAL_GUIDE_MARK):
            if message.content != text or not message.components:
                await message.edit(content=text, view=MyRequestsView())
            return
    message = await channel.send(text, view=MyRequestsView())
    try:
        await message.pin()
    except discord.HTTPException:
        pass


async def _post_room_guide(channel: discord.TextChannel):
    """「マッチングルーム」チャンネルに使い方の案内と一覧ボタンを投稿する（すでにあれば書き換える）。"""
    apply_channel = next(
        (c for c in channel.guild.text_channels if c.name == MATCHING_ROOM_CHANNEL_NAME and not match_views.is_room_parent(c)),
        None,
    )
    apply_text = apply_channel.mention if apply_channel else f"#{MATCHING_ROOM_CHANNEL_NAME}"
    text = (
        f"{ROOM_GUIDE_MARK}\n"
        "マッチングが成立すると、このチャンネルの中に**2人だけのスレッド**が作られます。\n\n"
        "**🔍 自分のマッチングルームの探し方**\n"
        "・下の「📋 自分のマッチングルーム一覧」ボタンを押すと、あなたのルームへのリンクが並びます（いちばん確実です）\n"
        "・パソコン：右上のスレッドのマーク（🧵）から一覧を開く\n"
        "・スマホ：チャンネル名をタップすると、スレッドの一覧が出ます\n\n"
        "**📝 知っておいてほしいこと**\n"
        "・スレッドは、マッチングした2人にだけ表示されます\n"
        "・相手からメッセージが届くと、DMでお知らせが届きます\n"
        "・このチャンネル自体には書き込めません。やり取りは各スレッドの中でどうぞ\n\n"
        f"気になる会員へのマッチング申請は、{apply_text} のページからできます。"
    )
    async for message in channel.history(limit=50):
        if message.author.id == channel.guild.me.id and message.content.startswith(ROOM_GUIDE_MARK):
            if message.content != text or not message.components:
                await message.edit(content=text, view=MyRoomsView())
            return
    message = await channel.send(text, view=MyRoomsView())
    try:
        await message.pin()
    except discord.HTTPException:
        pass


def _read_only_channel_names() -> list[str]:
    """会員が直接書き込めないようにするチャンネル（カンマ区切りで環境変数 READ_ONLY_CHANNEL_NAMES から変更できる）。"""
    default = ",".join([
        match_views.MATCH_ROOM_CHANNEL_NAME,
        MATCHING_ROOM_CHANNEL_NAME,
        match_views.APPROVAL_CHANNEL_NAME,
        "お知らせ",
        PROFILE_EDIT_CHANNEL_NAME,
        inquiry.INQUIRY_CHANNEL_NAME,
    ])
    return [name.strip() for name in os.getenv("READ_ONLY_CHANNEL_NAMES", default).split(",") if name.strip()]


def _thread_reply_channel_names() -> set[str]:
    """チャンネルには書き込めないが、中のスレッド（自分のマッチングルーム・自分の問い合わせ）では発言できるチャンネル。"""
    return {match_views.MATCH_ROOM_CHANNEL_NAME, inquiry.INQUIRY_CHANNEL_NAME}


@bot.command(name="投稿制限設定")
@is_admin()
async def setup_read_only_channels(ctx: commands.Context):
    """
    マッチングルーム・マッチング申請・承認・お知らせ・プロフィール編集・問い合わせのチャンネルに、
    会員がメッセージを書き込めない制限を付ける管理者向けコマンド（見える・見えないの設定は変えない）。
    マッチングルームと問い合わせは、自分が入っているスレッドの中でだけ発言できるようにする。
    """
    targets = [
        role
        for role in (
            ctx.guild.default_role,
            discord.utils.get(ctx.guild.roles, name=MEMBER_ROLE_NAME),
            discord.utils.get(ctx.guild.roles, name=UNVERIFIED_ROLE_NAME),
        )
        if role is not None
    ]
    done, missing, warnings = [], [], []
    for name in _read_only_channel_names():
        channels = [c for c in ctx.guild.text_channels if c.name == name]
        if not channels:
            missing.append(name)
            continue
        thread_reply = name in _thread_reply_channel_names()
        for channel in channels:
            try:
                # bot自身は書き込めるようにしておく
                bot_overwrite = channel.overwrites_for(ctx.guild.me)
                bot_overwrite.update(
                    view_channel=True, send_messages=True, send_messages_in_threads=True, read_message_history=True
                )
                await channel.set_permissions(ctx.guild.me, overwrite=bot_overwrite)
                for role in targets:
                    overwrite = channel.overwrites_for(role)
                    overwrite.update(
                        send_messages=False,
                        create_public_threads=False,
                        create_private_threads=False,
                        send_messages_in_threads=True if thread_reply else False,
                    )
                    await channel.set_permissions(role, overwrite=overwrite)
                done.append(channel.mention)
            except discord.HTTPException as error:
                warnings.append(f"・{channel.mention}：設定できませんでした（{error}）")
                continue
            # ほかのロールで書き込みを許可していると、そちらが優先されるので知らせる
            allowed = [
                target.name
                for target, ow in channel.overwrites.items()
                if isinstance(target, discord.Role) and target not in targets and ow.send_messages is True
                and not target.permissions.administrator and target != ctx.guild.me.top_role
            ]
            if allowed:
                warnings.append(f"・{channel.mention}：「{'」「'.join(allowed)}」ロールには書き込みが許可されたままです")

    message = "✅ 会員が書き込めないように設定しました：" + ("、".join(done) if done else "なし")
    message += "\n（マッチングルーム・問い合わせは、自分のスレッドの中では発言できます）"
    if missing:
        message += "\n⚠️ 見つからなかったチャンネル：" + "、".join(missing)
    if warnings:
        message += "\n" + "\n".join(warnings)
    await ctx.send(message[:1900])


@bot.command(name="マッチングルーム設定")
@is_admin()
async def setup_room_parent_command(ctx: commands.Context):
    """
    マッチングルームをスレッドで作るための「マッチングルーム」チャンネルの権限を設定する管理者向けコマンド。
    （「マッチングルーム」チャンネルを先に作っておく。カテゴリはどこでもよい）
    """
    role = discord.utils.get(ctx.guild.roles, name=MEMBER_ROLE_NAME)
    try:
        channel = await match_views.setup_room_parent(ctx.guild, role)
        await channel.edit(
            topic="あなたのマッチングルームは、このチャンネルの中のスレッドにあります（相手とあなたにだけ表示されます）。"
        )
    except (RuntimeError, discord.HTTPException) as error:
        await ctx.send(f"設定できませんでした：{error}")
        return
    try:
        await _post_room_guide(channel)
    except discord.HTTPException as error:
        await ctx.send(f"⚠️ 使い方の案内を投稿できませんでした：{error}")
    mode = {
        "admin": "テスト中：どちらかが管理者のマッチングだけスレッドで作ります",
        "all": "すべてのマッチングをスレッドで作ります",
        "off": "スレッドは使わず、今までどおりチャンネルで作ります",
    }.get(match_views.MATCH_ROOM_MODE, match_views.MATCH_ROOM_MODE)
    await ctx.send(f"✅ {channel.mention} を設定しました。\n・今の設定：{mode}（環境変数 MATCH_ROOM_MODE）")


class RoomMigrateView(discord.ui.View):
    """「!ルーム移行 すべて／管理者」の確認ボタン。"""

    def __init__(self, author_id: int, channel_ids: list[int]):
        super().__init__(timeout=600)
        self.author_id = author_id
        self.channel_ids = channel_ids

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("コマンドを打った管理者だけが押せます。", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="移行する", style=discord.ButtonStyle.primary)
    async def run(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            content=interaction.message.content + "\n\n⏳ 移行しています…（1件あたり数分かかることがあります）", view=None
        )
        await _migrate_channels(interaction.channel, interaction.guild, self.channel_ids)

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content=interaction.message.content + "\n\n取りやめました。", view=None)


async def _migrate_channels(report_channel, guild: discord.Guild, channel_ids: list[int]):
    done, failed = 0, []
    for channel_id in channel_ids:
        channel = guild.get_channel(channel_id)
        if channel is None:
            continue
        try:
            thread, copied = await match_views.migrate_room_channel(channel)
            done += 1
            await report_channel.send(f"✅ 「{channel.name}」→ {thread.mention}（{copied}件のメッセージを書き写しました）")
        except Exception as error:  # noqa: BLE001 - 1件失敗しても続ける
            failed.append(f"・{channel.name}：{error}")
    message = f"移行が終わりました。成功：{done}件"
    if failed:
        message += f"／失敗：{len(failed)}件（失敗したチャンネルは消していません）\n" + "\n".join(failed)
    await report_channel.send(message[:1900])


@bot.command(name="ルーム移行")
@is_admin()
async def migrate_rooms(ctx: commands.Context, *, target: str):
    """
    今までのマッチングルーム（チャンネル）を、「マッチングルーム」チャンネルの中のスレッドへ移す管理者向けコマンド。
    過去のメッセージを、発言した人の名前とアイコンでスレッドに書き写してから、古いチャンネルを削除する。
      !ルーム移行 #チャンネル … そのルームだけ（テスト用）
      !ルーム移行 管理者      … 管理者が入っているルームだけ
      !ルーム移行 すべて      … すべてのルーム
    """
    target = target.strip()
    if match_views.find_room_parent(ctx.guild) is None:
        await ctx.send(f"先に「{match_views.MATCH_ROOM_CHANNEL_NAME}」チャンネルを作り、`!マッチングルーム設定` を打ってください。")
        return

    if ctx.message.channel_mentions:
        channel = ctx.message.channel_mentions[0]
        await ctx.send(f"「{channel.name}」を移行しています…")
        await _migrate_channels(ctx.channel, ctx.guild, [channel.id])
        return

    rooms = [
        channel
        for channel in ctx.guild.text_channels
        if channel.category is not None
        and match_views._is_match_category(channel.category)
        and not match_views.is_room_parent(channel)
        and match_views.is_private_match_room(channel)
    ]
    if target == "管理者":
        def has_admin(channel):
            return any(
                isinstance(t, discord.Member) and match_views._is_admin(t)
                for t, o in channel.overwrites.items()
                if o.view_channel is True and not getattr(t, "bot", False)
            )
        rooms = [c for c in rooms if has_admin(c)]
    elif target != "すべて":
        await ctx.send("使い方：`!ルーム移行 #チャンネル`／`!ルーム移行 管理者`／`!ルーム移行 すべて`")
        return

    if not rooms:
        await ctx.send("移行するマッチングルームは見つかりませんでした。")
        return
    listing = "\n".join(f"・{c.name}" for c in rooms)
    head = (
        f"マッチングルームを {len(rooms)} 件、スレッドに移行します。\n"
        "移行すると、古いチャンネルは削除されます（失敗したものは残します）。2人には新しいスレッドでメンションが届きます。"
    )
    view = RoomMigrateView(ctx.author.id, [c.id for c in rooms])
    if len(head) + len(listing) > 1800:
        await ctx.send(
            head, file=discord.File(io.BytesIO(listing.encode("utf-8")), filename="移行するルーム.txt"), view=view
        )
    else:
        await ctx.send(f"{head}\n\n{listing}", view=view)


async def _stale_history(guild: discord.Guild) -> list[dict]:
    """マッチングルームがもう無いのに、マッチング履歴に残っている記録。"""
    records = await asyncio.to_thread(match_records.get_all_records, True)
    channel_pairs = set()
    for channel in guild.text_channels:
        if channel.category is not None and match_views._is_match_category(channel.category):
            pair = match_views.is_private_match_room(channel)
            if pair:
                channel_pairs.add(frozenset(pair))
    stale = []
    for record in records:
        if record["room_id"]:
            try:
                room = await _get_room(guild, int(record["room_id"]))
            except ValueError:
                room = None
            if room is None:
                stale.append(record)
        elif frozenset({record["a"], record["b"]}) not in channel_pairs:
            stale.append(record)
    return stale


class HistoryCleanupView(discord.ui.View):
    def __init__(self, author_id: int):
        super().__init__(timeout=600)
        self.author_id = author_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("コマンドを打った管理者だけが押せます。", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="この内容で削除する", style=discord.ButtonStyle.danger)
    async def run(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content=interaction.message.content + "\n\n⏳ 削除しています…", view=None)
        # 押した時点でもう一度調べ直してから消す（その間にルームが作られた場合に備える）
        stale = await _stale_history(interaction.guild)
        await asyncio.to_thread(match_records.remove_rows, [r["row"] for r in stale])
        for r in stale:
            match_store.unmark_matched(r["a"], r["b"])
        await interaction.followup.send(f"✅ マッチング履歴から {len(stale)} 件削除しました。")

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content=interaction.message.content + "\n\n取りやめました。", view=None)


@bot.command(name="マッチング履歴整理")
@is_admin()
async def cleanup_history(ctx: commands.Context):
    """
    マッチングルームが削除済みなのに、マッチング履歴に残っている記録を消す管理者向けコマンド。
    （この仕組みを入れる前に、手でマッチングルームを消した場合など）
    """
    await ctx.send("マッチング履歴と、今あるマッチングルームを照らし合わせています…")
    stale = await _stale_history(ctx.guild)
    if not stale:
        await ctx.send("消す必要のある記録はありませんでした。")
        return

    def name(member_id):
        member = ctx.guild.get_member(int(member_id)) if member_id.isdigit() else None
        return member.display_name if member else f"ID {member_id}"

    listing = "\n".join(f"・{name(r['a'])} × {name(r['b'])}" for r in stale)
    head = f"マッチングルームが無いのに履歴に残っている記録が {len(stale)} 件あります。消すと、会員一覧ページで「申請可能」に戻ります。"
    view = HistoryCleanupView(ctx.author.id)
    if len(head) + len(listing) > 1800:
        await ctx.send(
            head, file=discord.File(io.BytesIO(listing.encode("utf-8")), filename="消す履歴.txt"), view=view
        )
    else:
        await ctx.send(f"{head}\n\n{listing}", view=view)


@bot.command(name="枠リクエスト設置")
@is_admin()
async def setup_forum_requests(ctx: commands.Context):
    """
    作成リクエストのボタンを、打ったチャンネルに置く管理者向けコマンド。
    打ったチャンネルのカテゴリで、置くボタンが変わる。
      「コミュニティ」カテゴリ   … 趣味・在宅ワークなどのフォーラムに「枠」（投稿）を作るリクエスト
      「発信チャンネル」カテゴリ … 主が発信する新しいフォーラムチャンネルを作るリクエスト
    あわせて、そのカテゴリのフォーラムで、会員が直接新しい投稿を作れないようにする（返信はできる。主はこれまでどおり投稿できる）。
    """
    kind = forum_request.kind_for_category(ctx.channel.category)
    if kind is None:
        await ctx.send(
            f"「{forum_request.COMMUNITY_CATEGORY_NAME}」か「{forum_request.OWNER_FORUM_CATEGORY_NAME}」カテゴリの中のチャンネルで打ってください。"
        )
        return
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass

    if kind == forum_request.KIND_POST:
        forums = forum_request.community_forums(ctx.guild)
        await ctx.send(forum_request.POST_PANEL_TEXT, view=forum_request.PostRequestPanel())
    else:
        forums = forum_request.owner_forums(ctx.guild)
        await ctx.send(forum_request.CHANNEL_PANEL_TEXT, view=forum_request.ChannelRequestPanel())

    done, failed = await forum_request.restrict_new_posts(ctx.guild, forums)
    notes = ["・会員が直接新しい投稿を作れないようにしたフォーラム：" + ("、".join(done) if done else "なし")]
    if failed:
        notes.append("・設定できなかったフォーラム：" + "、".join(failed))
    admin_channel = forum_request._admin_channel(ctx.guild)
    if admin_channel is None:
        notes.append(f"⚠️ リクエストが届く「{forum_request.REQUEST_ADMIN_CHANNEL_NAME}」チャンネルが見つかりません")
    if forum_request._premium_role(ctx.guild) is None:
        notes.append(f"⚠️ 「{forum_request.PREMIUM_ROLE_NAME}」ロールが見つかりません（環境変数 PREMIUM_ROLE_NAME）")
    target = admin_channel or ctx.channel
    await target.send(f"✅ {ctx.channel.mention} に作成リクエストのボタンを置きました\n" + "\n".join(notes))


@bot.command(name="発信チャンネル権限更新")
@is_admin()
async def grant_owner_manage(ctx: commands.Context):
    """
    すでにある発信チャンネルの主に「チャンネル管理」を付ける管理者向けコマンド。
    （これから承認して作る発信チャンネルには、最初から付く）
    """
    done, failed = await forum_request.grant_owner_manage_channels(ctx.guild)
    lines = ["✅ 発信チャンネルの主に「チャンネル管理」を付けました：" + ("、".join(done) if done else "なし（付ける必要のあるチャンネルはありませんでした）")]
    if failed:
        lines.append("⚠️ 付けられなかったチャンネル：" + "、".join(failed))
    await ctx.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())


@bot.command(name="ルーム復元")
@is_admin()
async def restore_room_threads(ctx: commands.Context):
    """
    一覧から隠れてしまった（アーカイブされた）マッチングルームのスレッドを、今すぐ元に戻す管理者向けコマンド。
    ふだんは30分ごとの定期処理で自動で戻している。
    """
    await ctx.send("隠れているマッチングルームを探しています…")
    result = await match_views.keep_room_threads_open(ctx.guild)
    if result["error"]:
        await ctx.send(f"⚠️ {result['error']}")
        return
    lines = [f"✅ 隠れていたマッチングルームを {result['restored']} 件、一覧に戻しました。"]
    if result["failed"]:
        lines.append(f"⚠️ 戻せなかったルーム：{len(result['failed'])}件（" + "、".join(result["failed"][:20]) + "）")
    lines.append(f"・定期処理（30分ごと）：{'動いています' if check_match_requests.is_running() else '⚠️ 止まっています'}")
    await ctx.send("\n".join(lines)[:1900], allowed_mentions=discord.AllowedMentions.none())


@bot.command(name="ルーム診断")
@is_admin()
async def diagnose_rooms(ctx: commands.Context, member: discord.Member | None = None):
    """
    マッチングルームが見えなくなったときの原因を調べる管理者向けコマンド（何も変更しない）。
      !ルーム診断        … 全体の件数（表示中・隠れている・見つからないルーム）
      !ルーム診断 @会員  … その会員のマッチングルーム1つずつの状態（本人がルームに入っているか など）
    """
    await ctx.send("マッチングルームの状態を調べています…")
    guild = ctx.guild
    parent = match_views.find_room_parent(guild)
    records = await asyncio.to_thread(match_records.get_all_records, True)

    active: dict[int, discord.Thread] = {}
    archived: dict[int, discord.Thread] = {}
    archive_error = None
    if parent is not None:
        try:
            for thread in await guild.active_threads():
                if thread.parent_id == parent.id:
                    active[thread.id] = thread
        except discord.HTTPException as error:
            archive_error = f"表示中のスレッドの一覧を取れませんでした：{error}"
        try:
            async for thread in parent.archived_threads(private=True, limit=None):
                archived[thread.id] = thread
        except discord.HTTPException as error:
            archive_error = f"隠れているスレッドの一覧を取れませんでした：{error}"
    channel_ids = {c.id for c in guild.text_channels}

    def status_of(room_id: str) -> str:
        if not room_id:
            return "ルームIDの記録なし"
        try:
            rid = int(room_id)
        except ValueError:
            return f"ルームIDがおかしい（{room_id}）"
        if rid in active:
            return "表示中のスレッド"
        if rid in archived:
            return "隠れているスレッド（ロック中）" if archived[rid].locked else "隠れているスレッド"
        if rid in channel_ids:
            return "チャンネル（旧方式）"
        return "見つからない（削除済み？）"

    if member is None:
        counts: dict[str, int] = {}
        for record in records:
            key = status_of(record["room_id"])
            counts[key] = counts.get(key, 0) + 1
        recorded = {r["room_id"] for r in records}
        lines = [
            "📊 **マッチングルーム診断**",
            f"・「{match_views.MATCH_ROOM_CHANNEL_NAME}」チャンネル：{parent.mention if parent else '⚠️ 見つかりません'}",
            f"・チャンネル内のスレッド：表示中 {len(active)} 件／隠れている {len(archived)} 件"
            f"（うちロック中 {sum(1 for t in archived.values() if t.locked)} 件）",
            f"・履歴に無いスレッド：{sum(1 for i in [*active, *archived] if str(i) not in recorded)} 件",
            f"・マッチング履歴：{len(records)} 件",
        ]
        lines += [f"　・{key}：{count} 件" for key, count in sorted(counts.items(), key=lambda kv: -kv[1])]
        lines.append(f"・定期処理（30分ごと）：{'動いています' if check_match_requests.is_running() else '⚠️ 止まっています'}")
        if archive_error:
            lines.append(f"⚠️ {archive_error}")
        lines.append("（会員ごとに調べるときは `!ルーム診断 @会員`）")
        await ctx.send("\n".join(lines)[:1900], allowed_mentions=discord.AllowedMentions.none())
        return

    mine = [r for r in records if member.id and str(member.id) in (r["a"], r["b"])]
    lines = [f"📊 **{member.display_name} さんのマッチングルーム**（履歴 {len(mine)} 件）"]
    for record in mine:
        other_id = record["b"] if record["a"] == str(member.id) else record["a"]
        other = guild.get_member(int(other_id)) if other_id.isdigit() else None
        other_name = other.display_name if other else f"サーバーにいない（{other_id}）"
        status = status_of(record["room_id"])
        joined = ""
        rid = int(record["room_id"]) if record["room_id"].isdigit() else None
        thread = active.get(rid) or archived.get(rid) if rid else None
        if thread is not None:
            try:
                ids = {m.id for m in await thread.fetch_members()}
                joined = "／本人：" + ("入っている" if member.id in ids else "⚠️ 入っていない")
                joined += "／相手：" + ("入っている" if other and other.id in ids else "入っていない")
            except discord.HTTPException as error:
                joined = f"／参加者を確認できませんでした：{error}"
        lines.append(f"・{other_name}：{status}{joined}")
    if not mine:
        lines.append("・マッチング履歴にこの会員の記録がありません")
    text = "\n".join(lines)
    if len(text) > 1900:
        await ctx.send(
            "結果が長いのでファイルにしました。",
            file=discord.File(io.BytesIO(text.encode("utf-8")), filename="ルーム診断.txt"),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    else:
        await ctx.send(text, allowed_mentions=discord.AllowedMentions.none())


# ---------------------------------------------------------------------------
# 紹介制度（Stripe 連携。仕組みは referral.py、ボタンは referral_views.py）
# ---------------------------------------------------------------------------

@tasks.loop(hours=6)
async def grant_referral_rewards():
    """付与予定日（紹介された人が支払った月の翌月末）が来た紹介特典を、紹介者の会費から差し引く形で付与する。"""
    try:
        result = await asyncio.to_thread(referral.grant_due_rewards)
    except Exception as error:  # noqa: BLE001 - 定期処理が止まらないようにログだけ残す
        print(f"紹介特典の付与でエラー：{error}")
        return
    if result["granted"] or result["excluded"] or result["errors"]:
        print(
            f"紹介特典：付与{result['granted']}件（{result['amount']}円、うち振込{result['transfer']}円）"
            f"／対象外{result['excluded']}件／エラー{len(result['errors'])}件"
        )
    try:  # 「月別売上」も一緒に計算し直す（振込の紹介報酬・解約などを反映）
        await asyncio.to_thread(sales.rebuild_monthly)
    except Exception as error:  # noqa: BLE001
        print(f"月別売上の更新でエラー：{error}")
    try:  # 「決済失敗」の未払いの行の状態（再試行で払われた・解約になった など）を読み直す
        await asyncio.to_thread(payment_failures.refresh_unpaid)
    except Exception as error:  # noqa: BLE001
        print(f"決済失敗の更新でエラー：{error}")


@bot.command(name="紹介パネル設置")
@is_admin()
async def post_referral_panel(ctx: commands.Context):
    """打ったチャンネルに「🎁 紹介リンクを発行・確認」ボタンを置く管理者向けコマンド。"""
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass
    await ctx.send(referral_views.PANEL_TEXT, view=referral_views.ReferralPanel())
    if not referral.is_configured():
        await ctx.send("⚠️ RailwayのVariablesに STRIPE_API_KEY が無いため、まだ紹介リンクを発行できません。", delete_after=60)


async def sync_plan_roles(discord_id: str, plan: str, alive: bool):
    """
    Stripeの契約に合わせて、プランのロールを付け外しする。
      アフィリエイトプラン → ⭐️、プレミアムプラン → 🌟、スタンダード・解約 → どちらも外す
    """
    guild_id = os.getenv("GUILD_ID")
    guild = bot.get_guild(int(guild_id)) if guild_id else None
    if guild is None:
        return
    member = guild.get_member(int(discord_id))
    if member is None:
        try:
            member = await guild.fetch_member(int(discord_id))
        except discord.HTTPException:
            return  # まだサーバーにいない（参加したときに付ける）
    wanted_name = referral.role_for_plan(plan) if alive else ""
    plan_roles = [
        role for role in guild.roles
        if forum_request._norm(role.name) in {
            forum_request._norm(referral.AFFILIATE_ROLE_NAME), forum_request._norm(referral.PREMIUM_ROLE_NAME)
        }
    ]
    wanted = next((r for r in plan_roles if forum_request._norm(r.name) == forum_request._norm(wanted_name)), None)
    remove = [r for r in plan_roles if r in member.roles and r != wanted]
    try:
        if remove:
            await member.remove_roles(*remove, reason=f"Stripeの契約：{plan}（{'契約中' if alive else '解約'}）")
        if wanted is not None and wanted not in member.roles:
            await member.add_roles(wanted, reason=f"Stripeの契約：{plan}")
    except discord.Forbidden:
        print(f"プランのロールを付け外しする権限がありません（botのロールを⭐️・🌟より上にしてください）：{member}")
    if wanted_name and wanted is None:
        print(f"「{wanted_name}」という名前のロールが見つかりませんでした。")


async def join_member_with_plan(discord_id: str, access_token: str, plan: str) -> str:
    """
    決済した人を、Discordのログイン（guilds.join）でサーバーに参加させ、プランのロールを付ける。
    戻り値："joined"（参加させた）／"already"（もともと参加していた）
    """
    from discord.http import Route

    guild_id = int(os.getenv("GUILD_ID"))
    guild = bot.get_guild(guild_id)
    role_name = referral.role_for_plan(plan)
    role = next(
        (r for r in guild.roles if forum_request._norm(r.name) == forum_request._norm(role_name)), None
    ) if guild and role_name else None
    payload = {"access_token": access_token}
    if role is not None:
        payload["roles"] = [str(role.id)]
    result = await bot.http.request(
        Route("PUT", "/guilds/{guild_id}/members/{user_id}", guild_id=guild_id, user_id=int(discord_id)),
        json=payload,
    )
    joined = bool(result)  # 新しく参加したときはメンバー情報が返り、もともといたときは空が返る
    if not joined:
        await sync_plan_roles(discord_id, plan, True)  # もともといた人には、ここでロールを付ける
    return "joined" if joined else "already"


bot.join_member_with_plan = join_member_with_plan  # Webページ（web_app.py）から使う


@bot.command(name="プラン変更設置")
@is_admin()
async def post_plan_change_panel(ctx: commands.Context):
    """打ったチャンネルに、プランの説明と「プランを変更する」ボタンを置く管理者向けコマンド。"""
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass
    await ctx.send(referral_views.PLAN_TEXT, view=referral_views.PlanChangePanel())
    if not referral.is_configured():
        await ctx.send("⚠️ RailwayのVariablesに STRIPE_API_KEY が無いため、まだプラン変更の画面を開けません。", delete_after=60)


# ---------------------------------------------------------------------------
# コミュニティ枠・発信チャンネルの追加料金（仕組みは channel_billing.py）
# ---------------------------------------------------------------------------

async def _forget_owned_channel(guild: discord.Guild, channel_id: int):
    """持ち主のいるチャンネル・枠が削除されたら記録を消し、追加料金を数に合わせて減らす。"""
    try:
        owner_id = await asyncio.to_thread(channel_billing.mark_deleted, channel_id)
        if owner_id is None:
            return
        result = await asyncio.to_thread(channel_billing.sync, owner_id)
    except Exception as error:  # noqa: BLE001
        print(f"削除したチャンネルの追加料金の更新に失敗しました：{error}")
        return
    log = find_id_sync_log_channel(guild)
    if log is not None:
        await log.send(
            f"🗑️ <@{owner_id}> さんのチャンネル・枠が削除されました。{channel_billing.describe(result)}",
            allowed_mentions=discord.AllowedMentions.none(),
        )


# ---------------------------------------------------------------------------
# プレミアムプランでなくなったら、持っているチャンネル・枠を停止 → 猶予後に削除（仕組みは channel_billing.py）
# ---------------------------------------------------------------------------

_premium_channel_lock = asyncio.Lock()


async def _fetch_owned(guild: discord.Guild, channel_id: str):
    """記録のチャンネル・枠を探す（見つからなければ None）。"""
    channel = guild.get_channel_or_thread(int(channel_id))
    if channel is not None:
        return channel
    try:
        return await guild.fetch_channel(int(channel_id))
    except discord.HTTPException:
        return None


def _is_admin_role(role: discord.Role) -> bool:
    return forum_request._norm(role.name) == forum_request._norm(forum_request.ADMIN_ROLE_NAME)


async def _suspend_owned(guild: discord.Guild, row: dict, reason: str) -> str:
    """1つ停止する。戻り値はお知らせ用の文。"""
    channel = await _fetch_owned(guild, row["チャンネルID"])
    if channel is None:
        await asyncio.to_thread(channel_billing.mark_suspended, row["チャンネルID"], None)
        return f"・「{row['名前']}」（見つからないため記録だけ停止）"
    saved = None
    if isinstance(channel, discord.Thread):
        await channel.edit(locked=True, archived=True, reason=reason)
    else:
        # 発信チャンネル：管理者とbot以外から見えなくする。元に戻すため、今の「見る」の設定を覚えておく
        overwrites = dict(channel.overwrites)
        overwrites.setdefault(guild.default_role, discord.PermissionOverwrite())
        saved = {}
        for target, overwrite in overwrites.items():
            if target == guild.me or (isinstance(target, discord.Role) and _is_admin_role(target)):
                continue
            saved[str(target.id)] = {"t": "r" if isinstance(target, discord.Role) else "m", "v": overwrite.view_channel}
            overwrite.update(view_channel=False)
        await channel.edit(overwrites=overwrites, reason=reason)
    await asyncio.to_thread(channel_billing.mark_suspended, row["チャンネルID"], saved)
    return f"・{channel.mention}（{row['種類']}）"


async def _restore_owned(guild: discord.Guild, row: dict, reason: str) -> str:
    """停止中のものを1つ元に戻す。"""
    channel = await _fetch_owned(guild, row["チャンネルID"])
    if channel is None:
        await asyncio.to_thread(channel_billing.mark_removed, row["チャンネルID"], f"{referral._now_text()} 見つからないため削除済み扱い")
        return ""
    if isinstance(channel, discord.Thread):
        await channel.edit(archived=False, locked=False, reason=reason)
    else:
        overwrites = dict(channel.overwrites)
        for target_id, item in channel_billing.saved_settings(row).items():
            target = guild.get_role(int(target_id)) if item.get("t") == "r" else guild.get_member(int(target_id))
            if target is None:
                continue
            overwrite = overwrites.get(target, discord.PermissionOverwrite())
            overwrite.update(view_channel=item.get("v"))
            overwrites[target] = overwrite
        await channel.edit(overwrites=overwrites, reason=reason)
    await asyncio.to_thread(channel_billing.mark_restored, row["チャンネルID"])
    return f"・{channel.mention}（{row['種類']}）"


async def sync_premium_channels(discord_id: str) -> str:
    """
    この人がプレミアムプランかどうかに合わせて、持っているチャンネル・枠を停止・再開する。
    Stripeの契約が変わるたびに呼ばれる（何度呼んでも結果は同じ）。戻り値は管理者向けの結果の文。
    """
    guild_id = os.getenv("GUILD_ID")
    guild = bot.get_guild(int(guild_id)) if guild_id else None
    if guild is None or not referral.is_configured():
        return "設定（GUILD_ID／STRIPE_API_KEY）が無いため、何もしませんでした。"
    async with _premium_channel_lock:
        active = await asyncio.to_thread(channel_billing.rows_of, discord_id, channel_billing.STATUS_ACTIVE)
        suspended = await asyncio.to_thread(channel_billing.rows_of, discord_id, channel_billing.STATUS_SUSPENDED)
        if not active and not suspended:
            return "持っているチャンネル・枠はありません。"
        try:
            # Webhookのプラン名だけで決めず、続いている契約を確かめ直す（古い契約の通知で消さないため）
            premium = await asyncio.to_thread(referral.has_alive_premium, discord_id)
        except Exception as error:  # noqa: BLE001 - 確かめられないときは何もしない（誤って停止しないため）
            print(f"プレミアムプランの確認に失敗したので、チャンネルの停止・再開をしませんでした（{discord_id}）：{error}")
            return f"⚠️ Stripeの契約を確認できなかったため、何もしませんでした：{error}"

        targets = suspended if premium else active
        if not targets:
            return "プレミアムプランの契約中です。停止中のものはありません。" if premium else "すでに停止中です。"
        done, failed = [], []
        for row in targets:
            try:
                if premium:
                    text = await _restore_owned(guild, row, "プレミアムプランに戻ったため再開")
                else:
                    text = await _suspend_owned(guild, row, "プレミアムプランでなくなったため停止")
                if text:
                    done.append(text)
            except Exception as error:  # noqa: BLE001 - 1つ失敗しても残りは続ける
                failed.append(f"・「{row['名前']}」：{error}")
        try:  # 停止中のものは追加料金の数に入れないので、数に合わせて直す
            billing = channel_billing.describe(await asyncio.to_thread(channel_billing.sync, discord_id))
        except Exception as error:  # noqa: BLE001
            billing = f"⚠️ 追加料金の反映に失敗しました：{error}（`!追加料金同期 @会員` でやり直せます）"

    if premium:
        member_text = "プレミアムプランに戻ったため、停止していた次のチャンネル・枠を元に戻しました。\n" + "\n".join(done)
        log_text = f"♻️ <@{discord_id}> さんがプレミアムプランに戻ったため、チャンネル・枠を再開しました。\n"
    else:
        member_text = (
            "プレミアムプランではなくなったため、お持ちの次のチャンネル・枠を停止しました"
            "（発信チャンネルは非表示、コミュニティ枠は書き込み不可）。\n" + "\n".join(done) + "\n\n"
            f"**{channel_billing.removal_date_text()} までにプレミアムプランに戻すと、元どおりに戻ります。**\n"
            "それを過ぎると、チャンネル・枠は投稿ごと削除され、元に戻せません。"
        )
        log_text = (
            f"⏸️ <@{discord_id}> さんがプレミアムプランでなくなったため、チャンネル・枠を停止しました"
            f"（{channel_billing.removal_date_text()} に削除予定）。\n"
        )
    log_text += "\n".join(done + failed) + f"\n{billing}"
    if done:
        member = guild.get_member(int(discord_id))
        if member is not None:
            try:
                await member.send(member_text)
            except discord.HTTPException:
                pass
    log = find_id_sync_log_channel(guild)
    if log is not None:
        await log.send(log_text[:2000], allowed_mentions=discord.AllowedMentions.none())
    return log_text


async def on_plan_changed(discord_id: str, plan: str, alive: bool):
    """Stripeの契約が変わったとき：ロールの付け外しと、チャンネル・枠の停止・再開。"""
    await sync_plan_roles(discord_id, plan, alive)
    try:
        await sync_premium_channels(discord_id)
    except Exception as error:  # noqa: BLE001
        print(f"チャンネル・枠の停止・再開でエラー（{discord_id}）：{error}")


@tasks.loop(hours=1)
async def remove_expired_channels():
    """停止してから猶予（CHANNEL_GRACE_DAYS日）が過ぎたチャンネル・枠を削除する。"""
    guild_id = os.getenv("GUILD_ID")
    guild = bot.get_guild(int(guild_id)) if guild_id else None
    if guild is None:
        return
    try:
        due = await asyncio.to_thread(channel_billing.due_for_removal)
    except Exception as error:  # noqa: BLE001 - 定期処理が止まらないようにログだけ残す
        print(f"削除予定のチャンネル・枠の確認でエラー：{error}")
        return
    for owner_id in {row["持ち主DiscordID"] for row in due}:
        try:  # 消す直前にもう一度確かめる（プレミアムに戻っていたら再開する）
            premium = await asyncio.to_thread(referral.has_alive_premium, owner_id)
        except Exception as error:  # noqa: BLE001 - 確かめられないときは消さず、次の回にやり直す
            print(f"プレミアムプランの確認に失敗したので、削除を見送りました（{owner_id}）：{error}")
            continue
        if premium:
            await sync_premium_channels(owner_id)
            continue
        removed = []
        for row in (r for r in due if r["持ち主DiscordID"] == owner_id):
            channel = await _fetch_owned(guild, row["チャンネルID"])
            try:
                await asyncio.to_thread(
                    channel_billing.mark_removed, row["チャンネルID"],
                    f"{referral._now_text()} に猶予が過ぎたため削除（プレミアムプランでなくなったため）",
                )
                if channel is not None:
                    await channel.delete(reason="プレミアムプランでなくなり、猶予が過ぎたため削除")
                removed.append(f"・「{row['名前']}」（{row['種類']}）")
            except Exception as error:  # noqa: BLE001
                print(f"チャンネル・枠の削除に失敗しました（{row['名前']}）：{error}")
        if not removed:
            continue
        member = guild.get_member(int(owner_id))
        if member is not None:
            try:
                await member.send(
                    "プレミアムプランに戻されなかったため、停止していた次のチャンネル・枠を削除しました。\n" + "\n".join(removed)
                )
            except discord.HTTPException:
                pass
        log = find_id_sync_log_channel(guild)
        if log is not None:
            await log.send(
                (f"🗑️ <@{owner_id}> さんの停止中のチャンネル・枠を、猶予が過ぎたため削除しました。\n" + "\n".join(removed))[:2000],
                allowed_mentions=discord.AllowedMentions.none(),
            )


@bot.command(name="プラン確認チャンネル")
@is_admin()
async def check_premium_channels(ctx: commands.Context, member: discord.Member):
    """
    その会員のプランを確かめて、持っているチャンネル・枠を停止・再開し直す管理者向けコマンド。
    使い方：!プラン確認チャンネル @会員
    """
    await ctx.send((await sync_premium_channels(str(member.id)))[:2000], allowed_mentions=discord.AllowedMentions.none())


def _name_keys(text: str) -> set[str]:
    """
    名前を照らし合わせるための形にそろえる（全角半角・大文字小文字・空白・記号の違いを無視）。
    「怜 大湯」と「大湯怜」のように、姓と名の順番が逆でも同じになるよう、両方の順番を返す。
    """
    import unicodedata

    text = unicodedata.normalize("NFKC", str(text or "")).lower()
    text = "".join(ch for ch in text if ch.isalnum() or ch.isspace())
    tokens = text.split()
    if not tokens:
        return set()
    return {"".join(tokens), "".join(reversed(tokens))}


# まとめて結び付けるとき、1件ごとに空ける秒数。
# 1件につきスプレッドシートを何回も読む（Stripeからの知らせの分も含む）ので、1分60回の上限を超えないようにする
BULK_LINK_INTERVAL_SECONDS = 8


class BulkLinkView(discord.ui.View):
    """「!契約一括紐付け」の確認ボタン（コマンドを打った管理者だけが押せる）。"""

    def __init__(self, author_id: int, pairs: list[tuple[dict, discord.Member]]):
        super().__init__(timeout=900)
        self.author_id = author_id
        self.pairs = pairs

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("コマンドを打った管理者だけが押せます。", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="結び付ける", style=discord.ButtonStyle.primary)
    async def run(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            content=interaction.message.content
            + f"\n\n⏳ 結び付けています…（{len(self.pairs)}件。1件あたり10秒ほどかかります）",
            view=None,
        )
        done, failed = 0, []
        for number, (row, member) in enumerate(self.pairs):
            if number:
                await asyncio.sleep(BULK_LINK_INTERVAL_SECONDS)
            try:
                await asyncio.to_thread(
                    referral.link_discord, row["StripeサブスクリプションID"], str(member.id), False
                )
                done += 1
            except Exception as error:  # noqa: BLE001 - 1件失敗しても続ける
                failed.append(f"・{row['名前']}：{error}")
        try:  # 入力シートへは最後にまとめて書き写す
            await asyncio.to_thread(referral.mirror_to_input_sheet)
        except Exception as error:  # noqa: BLE001
            failed.append(f"・入力シートへの書き写し：{error}")
        message = f"✅ {done}件の契約をDiscordと結び付けました。プランのロールも合わせ、入力シートにも契約の情報を書きました。"
        if failed:
            message += (
                f"\n⚠️ 失敗：{len(failed)}件（少し待って、もう一度 `!契約一括紐付け` を打つと残りをやり直せます）\n"
                + "\n".join(failed)
            )
        # 件数が多いと15分を超えてボタンへの返信ができなくなるので、チャンネルに直接送る
        await interaction.channel.send(message[:1900], allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content=interaction.message.content + "\n\n取りやめました。", view=None)


@bot.command(name="契約一括紐付け")
@is_admin()
async def bulk_link_contracts(ctx: commands.Context):
    """
    Discordと結び付いていないStripeの契約を、名前でDiscordのメンバーと照らし合わせて、まとめて結び付ける管理者向けコマンド。
    Stripeの名前と、Discordの表示名・ユーザー名・会員シートの名前が（空白や姓名の順番を除いて）一致し、
    相手が1人に決まるものだけを候補にする。一覧を確認して、ボタンを押したときだけ結び付ける。
    見つからなかった人は、一覧のメールアドレスで !契約紐付け @会員 メールアドレス を打つ。
    """
    if not referral.is_configured():
        await ctx.send("RailwayのVariablesに STRIPE_API_KEY が設定されていません。")
        return
    await ctx.send("結び付いていない契約を、Discordのメンバーと照らし合わせています…")
    try:
        rows = await asyncio.to_thread(referral.unlinked_subscribers)
        sheet_members = await asyncio.to_thread(sheets_client.get_members)
    except Exception as error:  # noqa: BLE001
        await ctx.send(f"⚠️ エラーが発生しました：{error}")
        return

    # 名前 → Discordのメンバー（同じ名前が複数いる場合は、取り違えないよう候補にしない）
    sheet_names = {m["discord_id"]: m["name"] for m in sheet_members if m.get("discord_id")}
    index: dict[str, set[int]] = {}
    for member in ctx.guild.members:
        if member.bot:
            continue
        names = {member.display_name, member.name, member.global_name or "", sheet_names.get(str(member.id), "")}
        for name in names:
            for key in _name_keys(name):
                index.setdefault(key, set()).add(member.id)

    pairs, unmatched = [], []
    for row in rows:
        found = set()
        for key in _name_keys(row["名前"]):
            found |= index.get(key, set())
        member = ctx.guild.get_member(next(iter(found))) if len(found) == 1 else None
        if member is not None:
            pairs.append((row, member))
        else:
            unmatched.append((row, len(found)))

    if not rows:
        await ctx.send("結び付いていない契約はありません。")
        return
    lines = [f"結び付いていない契約：{len(rows)}件"]
    lines.append(f"\n**名前で見つかった（{len(pairs)}件）**")
    lines += [f"・{r['名前']}（{r['プラン']}・{r['メールアドレス']}）→ {m.display_name}（@{m.name}）" for r, m in pairs] or ["・なし"]
    lines.append(f"\n**見つからなかった（{len(unmatched)}件）** … `!契約紐付け @会員 メールアドレス` で結び付けてください")
    lines += [
        f"・{r['名前']}（{r['プラン']}・{r['メールアドレス']}）" + ("　※同じ名前が複数います" if n > 1 else "")
        for r, n in unmatched
    ] or ["・なし"]
    text = "\n".join(lines)
    view = BulkLinkView(ctx.author.id, pairs) if pairs else None
    if len(text) > 1900:
        await ctx.send(
            f"結び付いていない契約：{len(rows)}件（名前で見つかった {len(pairs)}件／見つからなかった {len(unmatched)}件）"
            "\n一覧が長いのでファイルにしました。内容を確認して、ボタンを押してください。",
            file=discord.File(io.BytesIO(text.encode("utf-8")), filename="契約の結び付け.txt"),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    else:
        await ctx.send(
            text + ("\n\n内容を確認して、問題なければ「結び付ける」を押してください。" if pairs else ""),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


def _parse_link_line(line: str) -> tuple[str, str]:
    """「@会員 メールアドレス」の1行を（会員, メールアドレス）に分ける（順番は逆でもよい）。読めなければ空文字を返す。"""
    words = line.split()
    emails = [w for w in words if re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", w)]
    if len(emails) != 1:
        return "", ""
    return " ".join(w for w in words if w != emails[0]), emails[0]


@bot.command(name="契約紐付け")
@is_admin()
async def link_contract(ctx: commands.Context, *, text: str = ""):
    """
    前からいる会員のDiscordアカウントと、Stripeの契約を結び付ける管理者向けコマンド。
    結び付けると、プランのロールの自動切り替え・プラン変更ボタン・退出時の解約・チャンネルの追加料金が効く。
    使い方：!契約紐付け @会員 メールアドレス（Stripeに登録したもの）
    改行して1行に1人ずつ書くと、まとめて結び付ける。
    """
    if not referral.is_configured():
        await ctx.send("RailwayのVariablesに STRIPE_API_KEY が設定されていません。")
        return
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        await ctx.send(
            "1行に1人ずつ、会員とStripeのメールアドレスを書いてください。\n"
            "```\n!契約紐付け\n@会員A a@example.com\n@会員B b@example.com\n```"
        )
        return

    pairs, failed, seen = [], [], {}
    for line in lines:
        name, email = _parse_link_line(line)
        if not name:
            failed.append(f"・{line}：「@会員 メールアドレス」の形で、1行に1人だけ書いてください")
            continue
        try:
            member = await commands.MemberConverter().convert(ctx, name)
        except commands.BadArgument:
            failed.append(f"・{line}：Discordのメンバーが見つかりませんでした")
            continue
        owner = seen.setdefault(email.lower(), member.id)
        if owner != member.id:  # 取り違えのおそれがあるので、2人目は結び付けない
            failed.append(f"・{line}：同じメールアドレスが、上の行の別の人にも書かれています")
            continue
        pairs.append((member, email))

    none = discord.AllowedMentions.none()
    if len(pairs) > 1:
        await ctx.send(f"⏳ {len(pairs)}人の契約を結び付けています…（1人あたり10秒ほどかかります）")
    done = []
    for number, (member, email) in enumerate(pairs):
        if number:
            await asyncio.sleep(BULK_LINK_INTERVAL_SECONDS)
        try:
            plans = await asyncio.to_thread(referral.link_by_email, str(member.id), email, False)
        except Exception as error:  # noqa: BLE001 - 1人失敗しても残りは続ける
            failed.append(f"・{member.mention} {email}：エラー（{str(error)[:150]}）")
            continue
        if plans:
            done.append(f"・{member.mention}（{'、'.join(plans)}）")
        else:
            failed.append(f"・{member.mention} {email}：続いているStripeの契約が見つかりませんでした")
    if done:
        try:  # 入力シートへは最後にまとめて書き写す
            await asyncio.to_thread(referral.mirror_to_input_sheet)
        except Exception as error:  # noqa: BLE001
            failed.append(f"・入力シートへの書き写し：エラー（{str(error)[:150]}）")

    result = []
    if done:
        result += [f"✅ {len(done)}人の契約を結び付けました。プランのロールも合わせました。", *done]
    if failed:
        result += [f"⚠️ 結び付けられなかったもの：{len(failed)}件", *failed]
    message = ""
    for line in result:  # Discordの1メッセージ2000文字の上限に合わせて分けて送る
        line = line[:1900]
        if message and len(message) + len(line) + 1 > 1900:
            await ctx.send(message, allowed_mentions=none)
            message = ""
        message += ("\n" if message else "") + line
    await ctx.send(message, allowed_mentions=none)


@bot.command(name="チャンネル登録")
@is_admin()
async def register_owned_channel(
    ctx: commands.Context, channel: typing.Union[discord.Thread, discord.ForumChannel], member: discord.Member
):
    """
    前からあるコミュニティの枠・発信チャンネルを、持ち主と一緒に「チャンネル管理」に登録する管理者向けコマンド。
    使い方：!チャンネル登録 #チャンネルか枠 @持ち主
    （登録したあと、持ち主の追加料金を数に合わせて反映する）
    """
    if isinstance(channel, discord.Thread) and isinstance(channel.parent, discord.ForumChannel):
        category = channel.parent.category
    elif isinstance(channel, discord.ForumChannel):
        category = channel.category
    else:
        await ctx.send("コミュニティの枠（フォーラムの投稿）か、発信チャンネル（フォーラム）を指定してください。")
        return
    kind = forum_request.kind_for_category(category)
    if kind is None:
        await ctx.send(
            f"「{forum_request.COMMUNITY_CATEGORY_NAME}」か「{forum_request.OWNER_FORUM_CATEGORY_NAME}」カテゴリの"
            "チャンネル・枠を指定してください。"
        )
        return
    if kind == forum_request.KIND_POST and not isinstance(channel, discord.Thread):
        await ctx.send("コミュニティは、フォーラムではなく、その中の枠（投稿）を指定してください。")
        return
    try:
        await asyncio.to_thread(
            channel_billing.register, kind, channel.id, channel.name, member.id, member.display_name, "!チャンネル登録"
        )
        result = await asyncio.to_thread(channel_billing.sync, str(member.id))
    except Exception as error:  # noqa: BLE001
        await ctx.send(f"⚠️ エラーが発生しました：{error}")
        return
    await ctx.send(
        f"✅ {channel.mention} を {member.mention} さんの{channel_billing.KIND_LABEL[kind]}として登録しました。\n"
        f"{channel_billing.describe(result)}",
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.command(name="追加料金同期")
@is_admin()
async def sync_channel_fees(ctx: commands.Context, member: discord.Member):
    """その会員の追加料金を、持っているチャンネル・枠の数に合わせてStripeに反映し直す管理者向けコマンド。"""
    try:
        result = await asyncio.to_thread(channel_billing.sync, str(member.id))
    except Exception as error:  # noqa: BLE001
        await ctx.send(f"⚠️ エラーが発生しました：{error}")
        return
    await ctx.send(
        f"{member.mention} さん：{channel_billing.describe(result)}",
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.command(name="紹介特典付与")
@is_admin()
async def run_referral_rewards(ctx: commands.Context):
    """付与予定日が来た紹介特典を、今すぐ付与する管理者向けコマンド（ふだんは6時間ごとに自動で行う）。"""
    if not referral.is_configured():
        await ctx.send("RailwayのVariablesに STRIPE_API_KEY が設定されていません。")
        return
    await ctx.send("紹介特典を確認しています…")
    try:
        result = await asyncio.to_thread(referral.grant_due_rewards)
    except Exception as error:  # noqa: BLE001 - 管理者にそのままエラー内容を見せる
        await ctx.send(f"⚠️ エラーが発生しました：{error}")
        return
    lines = [
        f"✅ 紹介特典を {result['granted']} 件（合計 {result['amount']:,} 円）付与しました。",
        f"・会費から差し引き：{result['credit']:,} 円／会費を超えた分（振込）：{result['transfer']:,} 円"
        f"（振込の合計はスプレッドシートの「{referral.SHEET_TRANSFERS}」）",
        f"・対象外にしたもの：{result['excluded']} 件（理由はスプレッドシートの「{referral.SHEET_REWARDS}」のメモ欄）",
    ]
    if result["errors"]:
        lines.append(f"⚠️ エラー {len(result['errors'])} 件（次回また試します）：" + "／".join(result["errors"][:5]))
    await ctx.send("\n".join(lines)[:1900])


@bot.command(name="契約者同期")
@is_admin()
async def sync_subscribers(ctx: commands.Context):
    """Stripe のすべての契約を、スプレッドシートの「契約者一覧」に反映する管理者向けコマンド。"""
    if not referral.is_configured():
        await ctx.send("RailwayのVariablesに STRIPE_API_KEY が設定されていません。")
        return
    await ctx.send("Stripeの契約を読み込んでいます…（1件あたり1秒ほどかかります）")
    try:
        count = await asyncio.to_thread(referral.sync_all_subscriptions)
    except Exception as error:  # noqa: BLE001
        await ctx.send(f"⚠️ エラーが発生しました：{error}")
        return
    await ctx.send(f"✅ {count} 件の契約を「{referral.SHEET_SUBSCRIBERS}」シートに反映しました。")


@bot.command(name="売上同期")
@is_admin()
async def sync_sales(ctx: commands.Context, since: str = ""):
    """
    Stripe の支払い済みの請求書を「売上明細」に取り込み、「月別売上」を作り直す管理者向けコマンド。
    使い方：!売上同期（すべて）／!売上同期 2026-01（その月から）
    ふだんは支払いのたびに自動で記録されるので、最初の1回と、記録が漏れたときに使う。
    """
    if not referral.is_configured():
        await ctx.send("RailwayのVariablesに STRIPE_API_KEY が設定されていません。")
        return
    start = None
    if since:
        try:
            start = datetime.strptime(since.strip(), "%Y-%m").replace(tzinfo=referral.JST)
        except ValueError:
            await ctx.send("月は `2026-01` の形で指定してください（例：`!売上同期 2026-01`）。")
            return
    await ctx.send("Stripeの請求書を読み込んでいます…（新しく記録する1件あたり1秒ほどかかります）")
    try:
        result = await asyncio.to_thread(sales.sync_invoices, start)
    except Exception as error:  # noqa: BLE001
        await ctx.send(f"⚠️ エラーが発生しました：{error}")
        return
    await ctx.send(
        f"✅ 請求書 {result['checked']} 件を確認し、{result['added']} 件を「{sales.SHEET_SALES}」に記録しました"
        f"（返金額の更新 {result['refunds']} 件）。「{sales.SHEET_MONTHLY}」も作り直しました。"
    )


@bot.command(name="売上集計")
@is_admin()
async def show_sales(ctx: commands.Context, month: str = ""):
    """
    「月別売上」を作り直して、今月と先月（または指定した月）の売上を表示する管理者向けコマンド。
    使い方：!売上集計／!売上集計 2026-11
    """
    try:
        months = await asyncio.to_thread(sales.rebuild_monthly)
    except Exception as error:  # noqa: BLE001
        await ctx.send(f"⚠️ エラーが発生しました：{error}")
        return
    if month:
        targets = [months.get(month.strip()) or sales._blank_month(month.strip())]
    else:
        targets = sales.this_and_last_month(months)
    text = "💴 **リジェの売上**\n" + "\n\n".join(sales.describe_month(m) for m in targets)
    text += f"\n\n（くわしくはスプレッドシートの「{sales.SHEET_MONTHLY}」「{sales.SHEET_SALES}」。Stripeの手数料は含みません）"
    await ctx.send(text[:1900])


@bot.command(name="決済失敗同期")
@is_admin()
async def sync_payment_failures(ctx: commands.Context, since: str = ""):
    """
    Stripe の請求書を読み直して、2ヶ月目以降の支払いで決済できなかった人の一覧
    （スプレッドシートの「決済失敗」）を作り直す管理者向けコマンド。
    使い方：!決済失敗同期（すべて）／!決済失敗同期 2026-01（その月からの請求書だけ読み直す）
    ふだんは決済に失敗するたびに自動で記録されるので、最初の1回と、記録が漏れたときに使う。
    """
    if not referral.is_configured():
        await ctx.send("RailwayのVariablesに STRIPE_API_KEY が設定されていません。")
        return
    start = None
    if since:
        try:
            start = datetime.strptime(since.strip(), "%Y-%m").replace(tzinfo=referral.JST)
        except ValueError:
            await ctx.send("月は `2026-01` の形で指定してください（例：`!決済失敗同期 2026-01`）。")
            return
    await ctx.send("Stripeの請求書を読み込んでいます…（請求書が多いと数分かかります）")
    try:
        result = await asyncio.to_thread(payment_failures.sync_all, start)
    except Exception as error:  # noqa: BLE001
        await ctx.send(f"⚠️ エラーが発生しました：{error}")
        return
    await ctx.send(
        f"✅ 請求書 {result['checked']} 件を確認し、「{payment_failures.SHEET_FAILURES}」シートを作り直しました"
        f"（決済失敗 {result['rows']} 件、うちいま未払い {result['unpaid']} 件）。"
    )


@bot.command(name="決済失敗")
@is_admin()
async def show_payment_failures(ctx: commands.Context):
    """いま未払い（Stripeが再試行中）の人を表示する管理者向けコマンド。使い方：!決済失敗"""
    try:
        await asyncio.to_thread(payment_failures.refresh_unpaid)
        rows = await asyncio.to_thread(payment_failures.unpaid_rows)
    except Exception as error:  # noqa: BLE001
        await ctx.send(f"⚠️ エラーが発生しました：{error}")
        return
    text = "💳 **2ヶ月目以降の支払いで、決済できていない人**\n" + payment_failures.describe_unpaid(rows)
    text += f"\n\n（くわしい理由や、払われた人も含めた履歴はスプレッドシートの「{payment_failures.SHEET_FAILURES}」）"
    await ctx.send(text[:1900], allowed_mentions=discord.AllowedMentions.none())


async def _update_unpaid_members(guild: discord.Guild) -> dict:
    """「会員」ロールの人とStripeの契約を照らし合わせて、「未決済者」シートを作り直す。"""
    role = discord.utils.get(guild.roles, name=MEMBER_ROLE_NAME)
    if role is None:
        raise RuntimeError(f"「{MEMBER_ROLE_NAME}」という名前のロールが見つかりませんでした。")
    if not guild.chunked:
        await guild.chunk()  # 全員を読み込んでから照らし合わせる
    sheet_members = await asyncio.to_thread(sheets_client.get_members)
    sheet_names = {m["discord_id"]: m["name"] for m in sheet_members}
    members = []
    for member in role.members:
        if member.bot:
            continue
        sheet_name = sheet_names.get(str(member.id), "")
        members.append({
            "id": str(member.id),
            "name": sheet_name or member.display_name,
            "display_name": member.display_name,
            "username": member.name,
            "names": [n for n in (sheet_name, member.display_name, member.global_name, member.name) if n],
        })
    return await asyncio.to_thread(unpaid_members.update, members, _name_keys)


@tasks.loop(hours=6)
async def refresh_unpaid_members():
    """6時間ごと（とbotの起動時）に、「未決済者」シートを作り直す。"""
    guild_id = os.getenv("GUILD_ID")
    guild = bot.get_guild(int(guild_id)) if guild_id else None
    if guild is None:
        return
    try:
        await _update_unpaid_members(guild)
    except Exception as error:  # noqa: BLE001 - 定期処理が止まらないようにログだけ残す
        print(f"未決済者の更新でエラー：{error}")


@bot.command(name="未決済者")
@is_admin()
async def show_unpaid_members(ctx: commands.Context):
    """
    「会員」ロールがあるのにStripeの決済が確認できない人を、スプレッドシートの「未決済者」にまとめる管理者向けコマンド。
    ふだんは6時間ごとに自動で更新されるので、今すぐ最新にしたいときに使う。
    """
    if not referral.is_configured():
        await ctx.send("RailwayのVariablesに STRIPE_API_KEY が設定されていません。")
        return
    await ctx.send("「会員」ロールの人と、Stripeの契約を照らし合わせています…")
    try:
        result = await _update_unpaid_members(ctx.guild)
    except Exception as error:  # noqa: BLE001
        await ctx.send(f"⚠️ エラーが発生しました：{error}")
        return
    await ctx.send(unpaid_members.describe(result)[:1900], allowed_mentions=discord.AllowedMentions.none())


@bot.command(name="チャンネル数")
@is_admin()
async def count_channels(ctx: commands.Context):
    """
    マッチングルーム一覧（カテゴリごと）のチャンネル数と、サーバー全体のチャンネル数を表示する管理者向けコマンド。
    Discordは「1カテゴリ50チャンネルまで」「1サーバー500チャンネルまで（カテゴリも含む）」が上限。
    """
    guild = ctx.guild
    categories = sorted(
        (c for c in guild.categories if match_views._is_match_category(c)), key=lambda c: c.position
    )

    lines = ["📊 チャンネル数"]
    room_total = 0
    if categories:
        for category in categories:
            count = len(category.channels)
            room_total += count
            lines.append(f"・{category.name}：{count} / 50")
    else:
        lines.append(f"・「{match_views.MATCH_CATEGORY_NAME}」カテゴリはまだありません")
    lines.append(f"→ マッチングルーム合計：{room_total}件")

    server_total = len(guild.channels)  # テキスト・ボイス・フォーラム・カテゴリを含む（スレッドは含まない）
    remaining = 500 - server_total
    lines.append("")
    lines.append(f"サーバー全体：{server_total} / 500（あと{remaining}個作れます）")
    if remaining <= 50:
        lines.append("⚠️ 上限が近づいています。不要なマッチングルームの整理を検討してください。")

    await ctx.send("\n".join(lines))


# ---------------------------------------------------------------------------
# サーバー構成の書き出し（カテゴリ・チャンネル・ロール・権限。仕組みは server_structure.py）
# ---------------------------------------------------------------------------

async def _export_server_structure(guild: discord.Guild) -> dict[str, list[list]]:
    tables = server_structure.build_tables(guild, match_views._is_match_category)
    await asyncio.to_thread(server_structure.write_tables, tables)
    return tables


@tasks.loop(hours=24)
async def export_server_structure():
    """1日1回（とbotの起動時）、サーバーの構成を専用のスプレッドシートに書き出す。"""
    guild_id = os.getenv("GUILD_ID")
    guild = bot.get_guild(int(guild_id)) if guild_id else None
    if guild is None:
        return
    try:
        await _export_server_structure(guild)
    except Exception as error:  # noqa: BLE001 - 定期処理が止まらないようにログだけ残す
        print(f"サーバー構成の書き出しでエラー：{error}")


@bot.command(name="構成出力")
@is_admin()
async def export_structure_command(ctx: commands.Context):
    """サーバーの構成（チャンネル・ロール・権限）を、今すぐスプレッドシートに書き出す管理者向けコマンド。"""
    if os.getenv("GUILD_ID") and str(ctx.guild.id) != os.getenv("GUILD_ID"):
        await ctx.send("⚠️ このサーバーは書き出しの対象ではありません（GUILD_ID と違うサーバーです）。")
        return
    try:
        tables = await _export_server_structure(ctx.guild)
    except server_structure.NotSharedError as error:
        await ctx.send(
            "⚠️ 書き出し先のスプレッドシートが、botに共有されていません。\n"
            f"次のメールアドレスを「編集者」で共有してから、もう一度 `!構成出力` を実行してください。\n`{error.email}`"
        )
        return
    except Exception as error:  # noqa: BLE001
        await ctx.send(f"⚠️ サーバー構成の書き出しに失敗しました：{str(error)[:1500]}")
        return
    await ctx.send(
        f"✅ サーバー構成を書き出しました（チャンネル{len(tables['チャンネル']) - 1}件・ロール{len(tables['ロール']) - 1}件）"
    )


class NameModal(discord.ui.Modal, title="名前を登録"):
    """
    「名前を登録する」ボタンを押すと開くフォーム。姓・名を入力してもらい、
    サーバー上のニックネームに反映させたうえでid同期を実行する。
    """

    # 本名・ニックネームのどちらでも登録できるよう、1つの入力欄にまとめている
    # （Discordのサーバーニックネームは最大32文字のため、それに合わせる）
    display_name = discord.ui.TextInput(
        label="名前（本名またはニックネーム）",
        placeholder="例：山田太郎、やまちゃん",
        min_length=1,
        max_length=32,
    )

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        guild_id = os.getenv("GUILD_ID")
        if not guild_id:
            await interaction.followup.send(
                "サーバー設定（GUILD_ID）が未設定のため、登録できませんでした。管理者に連絡してください。",
                ephemeral=True,
            )
            return

        guild = bot.get_guild(int(guild_id))
        if guild is None:
            await interaction.followup.send(
                "サーバー情報が取得できませんでした。管理者に連絡してください。",
                ephemeral=True,
            )
            return

        try:
            member = await guild.fetch_member(interaction.user.id)
        except discord.NotFound:
            await interaction.followup.send(
                "サーバーのメンバーとして確認できませんでした。サーバーに参加してから再度お試しください。",
                ephemeral=True,
            )
            return

        # ニックネームの表記は姓名の間に空白を入れない
        full_name = " ".join(self.display_name.value.split())  # 前後と連続した空白を整える
        if not full_name:
            await interaction.followup.send("名前を入力してください。", ephemeral=True)
            return

        try:
            await member.edit(nick=full_name)
        except discord.Forbidden:
            await interaction.followup.send(
                "Botに「ニックネームの管理」権限がないため、名前を変更できませんでした。管理者に連絡してください。",
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            f"「{full_name}」として登録しました！会員情報を確認しています…",
            ephemeral=True,
        )

        # すでにスプレッドシートに同名の行があるか、その場で同期を試みる
        channel = find_id_sync_log_channel(guild)

        async def send(*args, **kwargs):
            if channel is not None:
                await channel.send(*args, **kwargs)

        await run_id_sync(guild, send)

        profile = sheets_client.find_member(str(member.id), force_refresh=True)

        if profile is not None:
            # 既存の行と連携できたので、これで登録完了
            await _finish_registration(member)
            await interaction.followup.send(
                "既存の会員情報と連携できました！登録は完了です。", ephemeral=True
            )
            return

        # 業種のプルダウン選択肢を取得できないと次のフォームが作れないので、先に確認する
        try:
            business_type_options = sheets_client.get_business_type_options()
        except Exception as error:  # noqa: BLE001 - 本人にそのままエラー内容を見せる
            await interaction.followup.send(
                f"業種の選択肢の取得に失敗しました：{error}\n管理者に連絡してください。",
                ephemeral=True,
            )
            return

        if not business_type_options:
            await interaction.followup.send(
                "業種の選択肢が設定されていないようです。管理者に連絡してください。",
                ephemeral=True,
            )
            return

        # 既存の行が見つからなかった新規会員には、続けてプロフィールを入力してもらう
        basics_view = ProfileBasicsView(
            member_id=member.id, name=full_name, business_type_options=business_type_options
        )
        await interaction.followup.send(basics_view.summary_text(), ephemeral=True, view=basics_view)


AGE_OPTIONS = ["10代", "20代", "30代", "40代", "50代", "60代", "70代以上"]
GENDER_OPTIONS = ["男性", "女性", "その他"]


class ProfileBasicsView(discord.ui.View):
    """
    新規会員のプロフィール入力（1/3）。年齢・性別・都道府県をプルダウンで選んでもらい、
    「次へ」で市町村の入力フォーム（2/3）に進む。
    都道府県は東日本・西日本の2つのプルダウンから、5つまで選べる（最初に選んだものが①＝主な地域）。
    """

    def __init__(self, member_id: int, name: str, business_type_options: list[str]):
        super().__init__(timeout=900)
        self.member_id = member_id
        self.name = name
        self.business_type_options = business_type_options
        self.selected_age: str | None = None
        self.selected_gender: str | None = None

        self.age_select = discord.ui.Select(
            placeholder="年齢を選択",
            options=[discord.SelectOption(label=age) for age in AGE_OPTIONS],
            row=0,
        )
        self.age_select.callback = self._on_age
        self.gender_select = discord.ui.Select(
            placeholder="性別を選択",
            options=[discord.SelectOption(label=gender) for gender in GENDER_OPTIONS],
            row=1,
        )
        self.gender_select.callback = self._on_gender
        self.add_item(self.age_select)
        self.add_item(self.gender_select)

        self.picker = profile_edit.MultiPrefecturePicker([], self._on_prefecture)
        for row, select in enumerate(self.picker.selects, start=2):
            select.row = row
            self.add_item(select)

    def summary_text(self) -> str:
        return (
            "会員情報が見つからなかったため、続けてプロフィールを入力してください。\n"
            "年齢・性別と、活動している都道府県を選んで「次へ」を押してください。\n"
            f"都道府県は東日本・西日本のプルダウンから{profile_edit.MAX_LOCATIONS}つまで選べます"
            "（最初に選んだものが①＝主な地域になります）。\n\n"
            f"年齢：{self.selected_age or '未選択'}　性別：{self.selected_gender or '未選択'}\n"
            f"都道府県：{self.picker.summary()}"
        )

    async def _check_owner(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.member_id:
            await interaction.response.send_message(
                "この登録フォームはあなた宛てではありません。", ephemeral=True
            )
            return False
        return True

    async def _refresh(self, interaction: discord.Interaction):
        # 選んだものに印を付け直してから表示し直す（表示し直すと選択が消えて見えるのを防ぐ）
        profile_edit.mark_defaults(self.age_select, self.selected_age)
        profile_edit.mark_defaults(self.gender_select, self.selected_gender)
        self.picker.mark()
        await interaction.response.edit_message(content=self.summary_text(), view=self)

    async def _on_age(self, interaction: discord.Interaction):
        if not await self._check_owner(interaction):
            return
        self.selected_age = self.age_select.values[0]
        await self._refresh(interaction)

    async def _on_gender(self, interaction: discord.Interaction):
        if not await self._check_owner(interaction):
            return
        self.selected_gender = self.gender_select.values[0]
        await self._refresh(interaction)

    async def _on_prefecture(self, interaction: discord.Interaction):
        if not await self._check_owner(interaction):
            return
        await self._refresh(interaction)

    @discord.ui.button(label="次へ", style=discord.ButtonStyle.primary, row=4)
    async def next_step(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_owner(interaction):
            return

        if not self.selected_age or not self.selected_gender:
            await interaction.response.send_message(
                "年齢と性別を選択してから「次へ」を押してください。", ephemeral=True
            )
            return
        problem = self.picker.problem()
        if problem:
            await interaction.response.send_message(problem, ephemeral=True)
            return

        async def on_done(modal_interaction: discord.Interaction, locations: list[dict]):
            base_profile = {
                "name": self.name,
                "discord_id": str(self.member_id),
                "age": self.selected_age,
                "gender": self.selected_gender,
                "locations": locations,
            }
            view = BusinessEntryView(
                member_id=self.member_id,
                base_profile=base_profile,
                business_type_options=self.business_type_options,
            )
            await modal_interaction.response.edit_message(content=view.summary_text(), view=view)

        await interaction.response.send_modal(
            profile_edit.LocationCityModal(
                list(self.picker.selected), {}, on_done, title="プロフィール入力（続き）"
            )
        )


class BusinessEntryView(discord.ui.View):
    """
    新規会員のプロフィール入力（3/3）。
    「業種と事業内容を追加」を押すと、業種（プルダウン）と事業/活動内容（文章）を
    1つのフォームでセットで入力できる。複数ある場合は同じボタンで何件でも追加でき、
    「登録を完了する」でスプレッドシートに書き込む（追加した件数だけ行が分かれる）。
    """

    def __init__(self, member_id: int, base_profile: dict, business_type_options: list[str]):
        super().__init__(timeout=900)
        self.member_id = member_id
        self.base_profile = base_profile
        self.business_type_options = business_type_options
        self.businesses: list[dict] = []
        self._refresh_buttons()

    def _refresh_buttons(self):
        # 1件目は「追加」、2件目以降は「もう1件追加」と表示を変えて分かりやすくする
        self.add_business.label = (
            "業種と事業内容を追加する" if not self.businesses else "もう1件、業種と事業内容を追加する"
        )
        self.remove_last.disabled = not self.businesses
        self.finish.disabled = not self.businesses

    def summary_text(self) -> str:
        if not self.businesses:
            listing = "（まだありません）"
        else:
            listing = "\n".join(
                f"{i + 1}. 【{biz['type']}】{biz['content']}" for i, biz in enumerate(self.businesses)
            )
        return (
            "最後に、業種と事業/活動内容を登録します。\n"
            "「業種と事業内容を追加する」を押すと、業種の選択と事業/活動内容の入力を"
            "1つのフォームでまとめて行えます。\n"
            "複数ある場合は、同じように1件ずつ追加してください。\n"
            "すべて入力したら「登録を完了する」を押してください。\n\n"
            f"【登録する業種と事業内容】\n{listing}"
        )

    async def _check_owner(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.member_id:
            await interaction.response.send_message(
                "この登録フォームはあなた宛てではありません。", ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="業種と事業内容を追加する", style=discord.ButtonStyle.success, row=0)
    async def add_business(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_owner(interaction):
            return
        await interaction.response.send_modal(BusinessPairModal(parent_view=self))

    @discord.ui.button(label="最後の1件を取り消す", style=discord.ButtonStyle.secondary, row=0)
    async def remove_last(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_owner(interaction):
            return
        if self.businesses:
            self.businesses.pop()
        self._refresh_buttons()
        await interaction.response.edit_message(content=self.summary_text(), view=self)

    @discord.ui.button(label="登録を完了する", style=discord.ButtonStyle.primary, row=1)
    async def finish(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_owner(interaction):
            return

        if not self.businesses:
            await interaction.response.send_message(
                "業種と事業内容を1件も追加していません。少なくとも1件追加してください。",
                ephemeral=True,
            )
            return

        await interaction.response.defer()

        # 二重登録防止：この間に別の経路ですでに登録が完了していないか念のため確認する
        existing = sheets_client.find_member(str(self.member_id), force_refresh=True)
        if existing is not None:
            await interaction.edit_original_response(
                content="すでに会員情報が登録されているようです。登録は完了しています。", view=None
            )
            return

        try:
            await asyncio.to_thread(
                profile_sheet.append_new_member_rows, self.base_profile, self.businesses
            )
        except Exception as error:  # noqa: BLE001 - 本人にそのままエラー内容を見せる
            await interaction.edit_original_response(
                content=f"スプレッドシートへの登録に失敗しました：{error}", view=None
            )
            return

        # 直接書き込んだ内容を、キャッシュを待たずにすぐ一覧へ反映させる
        sheets_client.get_members(force_refresh=True)

        guild_id = os.getenv("GUILD_ID")
        if guild_id:
            guild = bot.get_guild(int(guild_id))
            if guild is not None:
                try:
                    member = await guild.fetch_member(self.member_id)
                    await _finish_registration(member)
                except discord.NotFound:
                    pass

        await interaction.edit_original_response(
            content="プロフィールの登録が完了しました！ありがとうございます。", view=None
        )


class BusinessPairModal(discord.ui.Modal, title="業種と事業/活動内容を追加"):
    """
    業種（プルダウン）と事業/活動内容（文章）を1つのフォームでセットで入力してもらう。
    業種の選択肢はスプレッドシートの「設定用」シート「業種1」列から取得した値
    （Discordのプルダウンは最大25個までのため、超える分は先頭25個に絞る）。
    """

    def __init__(self, parent_view: BusinessEntryView):
        super().__init__()
        self.parent_view = parent_view

        self.type_select = discord.ui.Select(
            placeholder="業種を選択してください",
            options=[
                discord.SelectOption(label=option[:100], value=option[:100])
                # 同じ業種が重複しているとDiscord側でエラーになるため重複を除く
                for option in list(dict.fromkeys(o[:100] for o in parent_view.business_type_options))[:25]
            ],
            min_values=1,
            max_values=1,
        )
        self.content_input = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder="例：カフェの経営",
            max_length=200,
        )
        self.add_item(discord.ui.Label(text="業種", component=self.type_select))
        self.add_item(
            discord.ui.Label(
                text="事業/活動内容",
                description="上で選んだ業種で、どんな事業・活動をしているか",
                component=self.content_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction):
        business_type = self.type_select.values[0] if self.type_select.values else ""
        self.parent_view.businesses.append(
            {"type": business_type, "content": self.content_input.value.strip()}
        )
        self.parent_view._refresh_buttons()
        await interaction.response.edit_message(
            content=self.parent_view.summary_text(), view=self.parent_view
        )


class NameRegisterView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="名前を登録する",
        style=discord.ButtonStyle.primary,
        custom_id="persistent_name_register_button",
    )
    async def register(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(NameModal())


async def _report_interaction_error(interaction: discord.Interaction, error: Exception):
    """登録フォーム・ボタンで想定外のエラーが起きた時に、黙って止まらず本人に知らせる。"""
    import traceback

    traceback.print_exception(type(error), error, error.__traceback__)
    message = f"処理中にエラーが発生しました：{error}\nお手数ですが管理者に連絡してください。"
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        pass


async def _modal_on_error(self, interaction: discord.Interaction, error: Exception):
    await _report_interaction_error(interaction, error)


async def _view_on_error(self, interaction: discord.Interaction, error: Exception, item):
    await _report_interaction_error(interaction, error)


for _modal_cls in (NameModal, BusinessPairModal):
    _modal_cls.on_error = _modal_on_error
for _view_cls in (ProfileBasicsView, BusinessEntryView, NameRegisterView):
    _view_cls.on_error = _view_on_error


PROFILE_EDIT_CHANNEL_NAME = os.getenv("PROFILE_EDIT_CHANNEL_NAME", "プロフィール編集")


@bot.command(name="プロフィール編集設置")
@is_admin()
async def post_profile_edit_button(ctx: commands.Context):
    """
    打ったチャンネルに「プロフィールを編集する」ボタンを設置する管理者向けコマンド
    （「プロフィール編集」チャンネルで打つ想定）。
    あわせてチャンネルの権限を「会員」ロールだけが見られて、メッセージは送れない形にする。
    ボタンは永続化されているので、Botが再起動しても反応し続ける。
    """
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass

    notes = []
    role = discord.utils.get(ctx.guild.roles, name=MEMBER_ROLE_NAME)
    try:
        await ctx.channel.set_permissions(ctx.guild.me, **BOT_CHANNEL_PERMISSIONS)
        await ctx.channel.set_permissions(ctx.guild.default_role, view_channel=False)
        if role is not None:
            await ctx.channel.set_permissions(
                role, view_channel=True, send_messages=False, read_message_history=True
            )
        else:
            notes.append(f"「{MEMBER_ROLE_NAME}」ロールが見つからないため、会員への閲覧許可は設定していません。")
    except discord.HTTPException:
        notes.append("チャンネルの権限を設定できませんでした（botの権限不足）。手動で設定してください。")

    await ctx.send(
        "✏️ **プロフィール編集**\n"
        "下のボタンを押すと、あなたのプロフィールを編集できます（編集画面はあなたにだけ表示されます）。\n"
        "・名前／年齢・性別／都道府県・市町村の変更\n"
        "・業種と事業内容の追加・修正・削除\n"
        "変更した内容は、会員一覧ページにもすぐ反映されます。",
        view=profile_edit.ProfileEditPanel(),
    )
    if notes:
        await ctx.send("⚠️ " + "\n".join(notes) + "\n（このメッセージは1分後に消えます）", delete_after=60)


class PrefectureFixConfirmView(discord.ui.View):
    """「!都道府県統一」の確認ボタン（コマンドを打った管理者だけが押せる）。"""

    def __init__(self, author_id: int, changes: list):
        super().__init__(timeout=600)
        self.author_id = author_id
        self.changes = changes

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("コマンドを打った管理者だけが押せます。", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="この内容で書き換える", style=discord.ButtonStyle.danger)
    async def apply(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content=interaction.message.content + "\n\n⏳ 書き換えています…", view=None)
        try:
            count = await asyncio.to_thread(profile_sheet.apply_prefecture_fix, self.changes)
        except Exception as error:  # noqa: BLE001
            await interaction.followup.send(f"書き換えに失敗しました：{error}")
            return
        await asyncio.to_thread(sheets_client.get_members, True)
        skipped = len(self.changes) - count
        message = f"✅ 都道府県を {count} 件書き換えました。"
        if skipped:
            message += f"\n（{skipped} 件は、確認中にシートが変更されていたため書き換えていません。もう一度コマンドを打ってください）"
        await interaction.followup.send(message)

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content=interaction.message.content + "\n\n取りやめました。", view=None)


@bot.command(name="都道府県統一")
@is_admin()
async def unify_prefectures(ctx: commands.Context):
    """
    入力シートの都道府県の表記ゆれ（「大阪」「東京」など）を「大阪府」「東京都」にそろえる管理者向けコマンド。
    まず変更予定の一覧を出し、「この内容で書き換える」を押したときだけ書き換える。
    都道府県と判断できないもの（「札幌」など）は書き換えずに一覧で知らせる。
    """
    await ctx.send("入力シートの都道府県を確認しています…")
    try:
        plan = await asyncio.to_thread(profile_sheet.plan_prefecture_fix)
    except Exception as error:  # noqa: BLE001
        await ctx.send(f"シートの読み込みに失敗しました：{error}")
        return

    changes, unresolved = plan["changes"], plan["unresolved"]

    # 同じ人・同じ変更は1行にまとめて見やすくする
    summary: dict[tuple[str, str, str], int] = {}
    for _row, name, current, fixed, *_ in changes:
        summary[(name, current, fixed)] = summary.get((name, current, fixed), 0) + 1
    unresolved_summary: dict[tuple[str, str], list[int]] = {}
    for row, name, current in unresolved:
        unresolved_summary.setdefault((name, current), []).append(row)

    lines = ["【書き換える予定】"]
    lines += [f"・{name}：{current} → {fixed}（{n}行）" for (name, current, fixed), n in summary.items()] or ["・なし"]
    lines.append("")
    lines.append("【都道府県と判断できなかったもの（書き換えません。スプシで直接直してください）】")
    lines += [
        f"・{name}：{current}（{', '.join(str(r) for r in rows)}行目）"
        for (name, current), rows in unresolved_summary.items()
    ] or ["・なし"]
    body = "\n".join(lines)

    if not changes:
        head = "書き換えが必要な都道府県はありませんでした。"
        if len(body) > 1800:
            await ctx.send(head, file=discord.File(io.BytesIO(body.encode("utf-8")), filename="都道府県チェック.txt"))
        else:
            await ctx.send(f"{head}\n\n{body}")
        return

    head = f"都道府県を {len(changes)} 行ぶん書き換えます。内容を確認して、よければ「この内容で書き換える」を押してください。"
    view = PrefectureFixConfirmView(ctx.author.id, changes)
    if len(body) > 1700:
        await ctx.send(
            head + "\n（一覧が長いのでファイルにしました）",
            file=discord.File(io.BytesIO(body.encode("utf-8")), filename="都道府県の書き換え予定.txt"),
            view=view,
        )
    else:
        await ctx.send(f"{head}\n\n{body}", view=view)


@bot.command(name="登録ボタン設置")
@is_admin()
async def post_register_button(ctx: commands.Context):
    """
    打ったチャンネルに「名前を登録する」ボタンを設置する管理者向けコマンド
    （既存メンバーの名前登録誘導用。名前登録チャンネルで打つ想定）。
    ボタンは永続化されているので、Botが再起動しても反応し続ける。
    """
    try:
        await ctx.message.delete()  # コマンドのメッセージ自体は消す
    except discord.HTTPException:
        pass
    await ctx.send(
        "📝 名前の登録がまだの方は、下のボタンから登録してください（本名・ニックネームどちらでもOKです）。\n"
        "登録が終わると「会員」ロールが付き、マッチング機能が使えるようになります。",
        view=NameRegisterView(),
    )


@bot.event
async def on_member_join(member: discord.Member):
    """
    新しいメンバーがサーバーに参加したら、
    1. 「未登録」ロールを付与する
    2. 「名前登録」チャンネルへの閲覧権限を本人にだけ一時的に付与し、
       そのチャンネル内でメンション付きの案内メッセージを送る（DMは使わない）

    参加直後の自動id同期は行わない（id同期ログが毎回動いてしまうのを避けるため）。
    自動同期は、ニックネームを変更した時（on_member_update）にのみ実行される。
    """
    guild = member.guild

    unverified_role = discord.utils.get(guild.roles, name=UNVERIFIED_ROLE_NAME)
    if unverified_role is not None:
        try:
            await member.add_roles(unverified_role, reason="本名登録が完了するまでの制限用")
        except discord.Forbidden:
            print(f"「{UNVERIFIED_ROLE_NAME}」ロールを付与する権限がBotにありません。")
    else:
        print(f"「{UNVERIFIED_ROLE_NAME}」という名前のロールが見つかりませんでした。")

    register_channel = discord.utils.get(guild.text_channels, name=NAME_REGISTER_CHANNEL_NAME)
    if register_channel is not None:
        try:
            await register_channel.set_permissions(
                member, view_channel=True, send_messages=True, read_message_history=True
            )
        except discord.Forbidden:
            print(f"「{NAME_REGISTER_CHANNEL_NAME}」チャンネルの権限設定に失敗しました。")

        guide_channel = guide.find_guide_channel(guild)
        guide_line = f"\n使い方は {guide_channel.mention} にまとめています。ぜひご覧ください。" if guide_channel else ""
        await register_channel.send(
            f"🎉 {member.mention} さん、ようこそ！\n"
            "会員情報と連携するために、まずは名前を登録してください（本名・ニックネームどちらでもOKです）。"
            + guide_line,
            view=NameRegisterView(),
        )
    else:
        print(f"「{NAME_REGISTER_CHANNEL_NAME}」という名前のテキストチャンネルが見つかりませんでした。")


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    """
    メンバーのニックネームが変更されたら、自動で「id同期」を実行する。
    名前登録フォーム経由の変更・本人がDiscordの設定から手動で変更した場合の
    どちらも検知する（ロールの変更など、ニックネーム以外の更新は対象外）。
    """
    if before.nick == after.nick:
        return

    # サーバーに入った直後の人（名前登録がまだの人）は対象外にする。
    # 参加直後に他のbotやDiscordの機能でニックネームが変わっても、id同期ログが動かないようにするため。
    # 名前登録フォームから登録した場合は、フォーム側で1回だけ同期するので、ここで二重に動かす必要もない。
    if any(role.name == UNVERIFIED_ROLE_NAME for role in after.roles):
        return
    if after.joined_at and datetime.now(timezone.utc) - after.joined_at < timedelta(minutes=10):
        return

    guild = after.guild
    channel = find_id_sync_log_channel(guild)

    async def send(*args, **kwargs):
        if channel is not None:
            await channel.send(*args, **kwargs)
        else:
            print(f"「{ID_SYNC_LOG_CHANNEL_NAME}」チャンネルが見つからないため、id同期の結果を送信できませんでした。")

    if channel is not None:
        await channel.send(
            f"✏️ {after.mention} さんのニックネームが変更されました。DiscordIDの自動突き合わせを行います…"
        )

    await run_id_sync(guild, send)


async def run_member_archive(
    guild: discord.Guild, discord_id: str, display_name: str, reason: str, label: str = "🚪"
):
    """
    退会者の行を「入力シート」から「退会者」シートへ移し、結果を id同期ログ に通知する。
    on_member_remove（キック・自主退会）と、手動の「!退会処理」の両方から呼び出す。
    """
    channel = find_id_sync_log_channel(guild)

    async def send(text: str):
        if channel is not None:
            await channel.send(text)
        else:
            print(text)

    try:
        result = await asyncio.to_thread(member_archive.archive_member, discord_id)
    except Exception as error:  # noqa: BLE001 - 管理者にそのままエラー内容を見せる
        await send(
            f"⚠️ {display_name}（ID：{discord_id}）の退会処理に失敗しました：{error}\n"
            "スプレッドシートを確認し、必要なら手動で移してください。"
        )
        return

    if not result["found"]:
        await send(
            f"{label} {display_name}（ID：{discord_id}）が{reason}。\n"
            "入力シートにこのDiscordIDの行が無いため、シートは変更していません。"
        )
        return

    await send(
        f"{label} {display_name}（ID：{discord_id}）が{reason}。\n"
        f"「{result['name']}」の{result['moved']}行を、入力シートから退会者シートへ移しました。"
    )


# ---------------------------------------------------------------------------
# マッチングルームの後片付け
#
# - 会員が退会したら、その人が入っていたマッチングルーム（チャンネル・スレッド）をすぐに削除する
# - マッチングルームが削除されたら（退会・管理者の手動削除のどちらでも）、マッチング履歴からも消す
#   → 会員一覧ページで、2人とも「申請可能」に戻る
# 以前の仕組みで「[delete_at:...]」の削除予定が書かれたチャンネルは、定期処理ですぐに削除する。
# ---------------------------------------------------------------------------

_DELETE_MARK_PREFIX = "[delete_at:"


def _rooms_with_member(guild: discord.Guild, member_id: int) -> list[discord.TextChannel]:
    """マッチングルームのカテゴリにあり、権限にこの人が個別に入っているチャンネル。"""
    rooms = []
    for channel in guild.text_channels:
        if channel.category is None or not match_views._is_match_category(channel.category):
            continue
        for target, overwrite in channel.overwrites.items():
            if target.id == member_id and overwrite.view_channel is True:
                rooms.append(channel)
                break
    return rooms


async def delete_rooms_of_member(guild: discord.Guild, member_id: int, display_name: str) -> int:
    """退会した人が入っていたマッチングルームを削除する。削除した数を返す。"""
    rooms = list(_rooms_with_member(guild, member_id))
    try:
        records = await asyncio.to_thread(match_records.rooms_for_member, str(member_id))
    except Exception as error:  # noqa: BLE001
        print(f"マッチング履歴の読み込みに失敗しました：{error}")
        records = []
    known = {room.id for room in rooms}
    for record in records:
        try:
            room_id = int(record["room_id"])
        except ValueError:
            continue
        if room_id in known:
            continue
        room = await _get_room(guild, room_id)
        if room is not None:
            rooms.append(room)
            known.add(room_id)

    deleted = 0
    for room in rooms:
        try:
            await room.delete(reason=f"{display_name} さんの退会によるマッチングルームの削除")
            deleted += 1
        except discord.HTTPException as error:
            print(f"「{room.name}」の削除に失敗しました：{error}")
    return deleted


async def delete_marked_rooms(guild: discord.Guild) -> int:
    """以前の仕組みで削除予定（[delete_at:...]）が書かれたマッチングルームを削除する。"""
    deleted = 0
    for channel in list(guild.text_channels):
        if channel.category is None or not match_views._is_match_category(channel.category):
            continue
        if _DELETE_MARK_PREFIX not in (channel.topic or ""):
            continue
        try:
            await channel.delete(reason="退会した会員がいるマッチングルームの削除")
            deleted += 1
        except discord.HTTPException as error:
            print(f"「{channel.name}」の削除に失敗しました：{error}")
    return deleted


async def _forget_deleted_room(room_id: int, pair: list[str] | None):
    """削除されたマッチングルームの記録を、マッチング履歴とメモリから消す。"""
    try:
        removed = await asyncio.to_thread(match_records.remove_for_deleted_room, room_id, pair)
    except Exception as error:  # noqa: BLE001
        print(f"マッチング履歴の削除に失敗しました（ルームID {room_id}）：{error}")
        return
    pairs = removed or ([pair] if pair else [])
    for a, b in pairs:
        match_store.unmark_matched(a, b)


@bot.event
async def on_guild_channel_delete(channel):
    """マッチングルーム（チャンネル）が削除されたら、マッチング履歴からも消す。"""
    if isinstance(channel, discord.ForumChannel) and forum_request.kind_for_category(channel.category):
        await _forget_owned_channel(channel.guild, channel.id)  # 発信チャンネルなら追加料金を減らす
        return
    if not isinstance(channel, discord.TextChannel) or channel.category is None:
        return
    if not match_views._is_match_category(channel.category) or match_views.is_room_parent(channel):
        return
    pair = match_views.is_private_match_room(channel)
    await _forget_deleted_room(channel.id, pair)


@bot.event
async def on_raw_thread_delete(payload: discord.RawThreadDeleteEvent):
    """マッチングルーム（スレッド）が削除されたら、マッチング履歴からも消す。"""
    parent = bot.get_channel(payload.parent_id)
    if isinstance(parent, discord.ForumChannel) and forum_request.kind_for_category(parent.category):
        await _forget_owned_channel(parent.guild, payload.thread_id)  # コミュニティの枠なら追加料金を減らす
        return
    if not match_views.is_room_parent(parent):
        return
    await _forget_deleted_room(payload.thread_id, None)


@bot.event
async def on_member_remove(member: discord.Member):
    """
    メンバーがサーバーからいなくなったら（キック・自主退会・BANのどれでも）、
    その人が入っていたマッチングルームをすぐに削除し、入力シートの行を退会者シートへ移す。
    """
    if member.bot:
        return
    if os.getenv("GUILD_ID") and str(member.guild.id) != os.getenv("GUILD_ID"):
        return  # 本番サーバー以外（テストサーバー等）では何もしない

    try:
        await delete_rooms_of_member(member.guild, member.id, member.display_name)
    except Exception as error:  # noqa: BLE001 - ルームの処理に失敗しても退会処理は続ける
        print(f"退会した人のマッチングルームの削除でエラー：{error}")

    label, reason = await _leave_reason(member)
    await run_member_archive(member.guild, str(member.id), member.display_name, reason, label)
    await cancel_stripe_on_leave(member.guild, str(member.id), member.display_name)


async def _leave_reason(member: discord.Member) -> tuple[str, str]:
    """
    サーバーからいなくなった理由を、監査ログから調べる（キック・BAN・自分から退出）。
    戻り値：(先頭の目印, 「〇〇が」に続く文)
    """
    guild = member.guild
    await asyncio.sleep(2)  # 監査ログに記録されるまで少し待つ
    since = datetime.now(timezone.utc) - timedelta(seconds=60)
    try:
        for action, label, verb in (
            (discord.AuditLogAction.ban, "🔨【BAN】", "BANされました"),
            (discord.AuditLogAction.kick, "👢【キック】", "キックされました"),
        ):
            async for entry in guild.audit_logs(limit=10, action=action, after=since):
                if entry.target is not None and entry.target.id == member.id:
                    by = entry.user.display_name if entry.user else "不明"
                    note = f"（理由：{entry.reason}）" if entry.reason else ""
                    return label, f"{by} さんに{verb}{note}"
    except discord.Forbidden:
        return "🚪【退出・理由不明】", (
            "サーバーからいなくなりました"
            "（キックか自分から退出かを調べるには、botに「監査ログを表示」の権限が必要です）"
        )
    except discord.HTTPException as error:
        print(f"監査ログを確認できませんでした：{error}")
        return "🚪【退出・理由不明】", "サーバーからいなくなりました（監査ログを確認できませんでした）"
    return "🚪【自主退会】", "自分でサーバーから退出しました"


async def cancel_stripe_on_leave(guild: discord.Guild, discord_id: str, name: str):
    """退出した人のStripeの契約を「今の支払い期間の終わりで解約」にして、id同期ログに知らせる。"""
    if not referral.is_configured():
        return
    log = find_id_sync_log_channel(guild)
    try:
        results = await asyncio.to_thread(referral.cancel_on_leave, discord_id)
    except Exception as error:  # noqa: BLE001 - 運営に知らせて、手で解約してもらう
        print(f"退出した人のStripeの解約でエラー：{name}（{discord_id}）：{error}")
        if log is not None:
            await log.send(
                f"⚠️ {name}（ID：{discord_id}）のStripeの契約を自動で解約できませんでした：{error}\n"
                "Stripeの管理画面で契約を確認し、必要なら解約してください。",
                allowed_mentions=discord.AllowedMentions.none(),
            )
        return
    if not results or log is None:
        return  # Discordと結び付いた契約が無い（前からいる会員など）
    lines = [f"💳 {name}（ID：{discord_id}）のStripeの契約を、支払い期間の終わりで解約するよう設定しました。"]
    lines += [f"・{r['plan']}：{r['end']} で終了（それまでの分の返金はありません）" for r in results]
    await log.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())


@bot.command(name="退会処理")
@is_admin()
async def manual_archive(ctx: commands.Context, discord_id: str):
    """
    指定したDiscordIDの会員を、手動で退会者シートへ移す管理者向けコマンド
    （botが止まっていた間に抜けた人の処理用）。
    使い方: !退会処理 123456789012345678
    """
    discord_id = discord_id.strip()
    if not discord_id.isdigit():
        await ctx.send("DiscordID（数字）を指定してください。例：`!退会処理 123456789012345678`")
        return

    if ctx.guild.get_member(int(discord_id)) is not None:
        await ctx.send("この人はまだサーバーに参加しています。退会処理はサーバーを抜けた人にだけ行えます。")
        return

    await ctx.send("退会処理をしています…")
    await run_member_archive(ctx.guild, discord_id, f"ID {discord_id} の会員", "手動で退会処理されました")


@tasks.loop(minutes=30)
async def check_match_requests():
    """
    30分ごとに、マッチング申請のリマインドと期限切れの処理を行う。
    3日たっても未対応なら相手に1回リマインドし、7日たったら期限切れにして申請者に再申請を案内する。
    """
    try:
        await match_views.process_pending_requests(bot)
    except Exception as error:  # noqa: BLE001 - 定期処理が止まらないようにログだけ残す
        print(f"申請のリマインド・期限切れ処理でエラー：{error}")

    guild_id = os.getenv("GUILD_ID")
    guild = bot.get_guild(int(guild_id)) if guild_id else None
    if guild is not None:
        # 以前の仕組みで削除予定が書かれた（退会者がいる）マッチングルームを削除する
        try:
            await delete_marked_rooms(guild)
        except Exception as error:  # noqa: BLE001
            print(f"マッチングルームの削除でエラー：{error}")
        # マッチングルームのスレッドが、7日間の無操作で一覧から隠れないように戻す
        try:
            await match_views.keep_room_threads_open(guild)
        except Exception as error:  # noqa: BLE001
            print(f"マッチングルームのスレッドのアーカイブ解除でエラー：{error}")


# ---------------------------------------------------------------------------
# 新しいコミュニティ（フォーラムチャンネル）のお知らせ
#
# 「コミュニティ」カテゴリに新しいフォーラムチャンネルが作られ、
#   ・チャンネルの権限に「主」となるメンバーが追加されている
#   ・投稿ガイドライン（概要）が入力されている
# の2つがそろった時点で、同じカテゴリの「お知らせ」チャンネルに自動で告知する。
# 作成 → 主の追加 → 概要の入力 の順番は問わない（どれかが変わるたびに確認する）。
# ---------------------------------------------------------------------------

COMMUNITY_CATEGORY_NAME = os.getenv("COMMUNITY_CATEGORY_NAME", "コミュニティ")
COMMUNITY_NOTICE_CHANNEL_NAME = os.getenv("COMMUNITY_NOTICE_CHANNEL_NAME", "お知らせ")

# コミュニティID → 「お知らせ」チャンネルに投稿した告知メッセージのID
_community_announcements: dict[int, int] = {}
_community_announce_lock = asyncio.Lock()


def _is_community_forum(channel) -> bool:
    """主がいるフォーラム（「発信チャンネル」カテゴリのフォーラム）か。チャンネル紹介への告知の対象。"""
    return (
        isinstance(channel, discord.ForumChannel)
        and forum_request.kind_for_category(channel.category) == forum_request.KIND_CHANNEL
    )


async def _community_owners(channel: discord.ForumChannel) -> list[discord.Member]:
    """チャンネルの権限に個別に追加されているメンバー（bot以外）＝コミュニティの主。"""
    owners = []
    for target, _overwrite in channel.overwrites.items():
        if isinstance(target, discord.Role) or getattr(target, "type", None) is discord.Role:
            continue
        member = target if isinstance(target, discord.Member) else channel.guild.get_member(target.id)
        if member is None:
            try:
                member = await channel.guild.fetch_member(target.id)
            except discord.HTTPException:
                continue
        if not member.bot:
            owners.append(member)
    return owners


async def _find_announcement(
    notice_channel: discord.TextChannel, community: discord.ForumChannel
) -> discord.Message | None:
    """
    お知らせチャンネルにある、このコミュニティの告知メッセージを探す（無ければ None）。
    告知を手で削除した場合も None になるので、次に概要を保存したときに投稿し直される。
    """
    message_id = _community_announcements.get(community.id)
    if message_id:
        try:
            return await notice_channel.fetch_message(message_id)
        except discord.NotFound:
            _community_announcements.pop(community.id, None)
        except discord.HTTPException:
            pass
    async for message in notice_channel.history(limit=500):
        if message.author.id == bot.user.id and community.mention in message.content:
            _community_announcements[community.id] = message.id
            return message
    return None


def _community_announcement_text(community: discord.ForumChannel, owners: list[discord.Member], topic: str) -> str:
    owner_text = "・".join(owner.mention for owner in owners)
    return (
        f"🎉 {owner_text}さんが新しいコミュニティを作成しました！\n"
        f"「{community.mention}」\n\n"
        f"**概要**\n{topic}"
    )


async def try_announce_community(channel) -> str:
    """
    条件（概要と主の両方がそろっている）を満たしていれば、コミュニティを「お知らせ」チャンネルに告知する。
    すでに告知済みなら、新しく投稿せずに今ある告知メッセージを書き換える
    （概要の誤字を直したときや、主を追加・変更したときに、告知も自動で直るようにするため）。
    戻り値：「posted」「edited」「unchanged」「skipped」のどれか（管理者コマンドの結果表示用）。
    """
    if not _is_community_forum(channel):
        return "skipped"
    topic = (channel.topic or "").strip()
    if not topic:
        return "skipped"  # 概要（投稿ガイドライン）がまだ入力されていない
    if len(topic) > 1500:
        topic = topic[:1500] + "…"  # Discordの1メッセージ2000文字の上限に収める

    owners = await _community_owners(channel)
    if not owners:
        return "skipped"  # 主がまだ追加されていない

    notice_channel = forum_request._notice_channel(channel.category)
    if notice_channel is None:
        print(f"「{channel.category.name}」カテゴリに「{forum_request.NOTICE_CHANNEL_NAME}」チャンネルが見つかりません。")
        return "skipped"

    text = _community_announcement_text(channel, owners, topic)

    async with _community_announce_lock:
        existing = await _find_announcement(notice_channel, channel)
        if existing is not None:
            if existing.content == text:
                return "unchanged"
            # 書き換えではメンション通知は飛ばない（主にもう一度通知が行くことはない）
            await existing.edit(content=text, allowed_mentions=discord.AllowedMentions.none())
            return "edited"

        message = await notice_channel.send(
            text,
            allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
        )
        _community_announcements[channel.id] = message.id
        return "posted"


@bot.command(name="コミュニティ告知")
@is_admin()
async def announce_community_command(ctx: commands.Context, community: discord.ForumChannel):
    """
    コミュニティの告知を、今の概要と主の内容で投稿（告知が無い場合）または書き換える管理者向けコマンド。
    例：!コミュニティ告知 #シーシャ
    告知メッセージを間違えて消してしまったときや、概要を保存しても告知が直らないときに使う。
    """
    if not _is_community_forum(community):
        await ctx.send(f"{community.mention} は「{forum_request.OWNER_FORUM_CATEGORY_NAME}」カテゴリのフォーラムではありません。")
        return
    try:
        result = await try_announce_community(community)
    except discord.HTTPException as error:
        await ctx.send(f"告知できませんでした：{error}")
        return
    messages = {
        "posted": f"✅ {community.mention} の告知を新しく投稿しました（主にメンション通知が届きます）。",
        "edited": f"✅ {community.mention} の告知を、今の概要の内容に書き換えました。",
        "unchanged": f"{community.mention} の告知は、すでに今の概要と同じ内容です。",
        "skipped": f"{community.mention} は、概要（投稿ガイドライン）か主（権限に追加したメンバー）がまだ設定されていないため告知できません。",
    }
    await ctx.send(messages[result])


@bot.event
async def on_guild_channel_create(channel):
    await try_announce_community(channel)


@bot.event
async def on_guild_channel_update(before, after):
    """
    概要（投稿ガイドライン）の保存・主の追加・コミュニティカテゴリへの移動があったときだけ確認する。
    以前からあるコミュニティ（シーシャ・在宅ワークなど）も、概要を保存し直したタイミングで告知される。
    それ以外の変更（名前の変更や並べ替えなど）では告知しない。
    """
    topic_changed = getattr(before, "topic", None) != getattr(after, "topic", None)
    overwrites_changed = before.overwrites != after.overwrites
    moved_into_category = getattr(before, "category_id", None) != getattr(after, "category_id", None)
    if topic_changed or overwrites_changed or moved_into_category:
        await try_announce_community(after)


# ---------------------------------------------------------------------------
# マッチングルームの新着メッセージをDMで知らせる
#
# マッチングルーム（2人だけが見えるチャンネル）で片方が発言したら、もう片方にbotからDMを送る。
# ルームの中には何も投稿しないので、会話の邪魔にならない。
# 通知が多くなりすぎないよう、同じルームの同じ相手へは ROOM_DM_INTERVAL_MINUTES 分に1回だけ送る。
# 相手がそのルームで直近 ROOM_ACTIVE_MINUTES 分以内に発言していれば（会話中なので）送らない。
# ---------------------------------------------------------------------------

ROOM_DM_INTERVAL_MINUTES = int(os.getenv("ROOM_DM_INTERVAL_MINUTES", "30"))
ROOM_ACTIVE_MINUTES = int(os.getenv("ROOM_ACTIVE_MINUTES", "5"))

_room_last_dm: dict[tuple[int, int], datetime] = {}  # (チャンネルID, 受け取る人のID) -> 最後にDMした時刻
_room_last_post: dict[tuple[int, int], datetime] = {}  # (チャンネルID, 発言した人のID) -> 最後に発言した時刻


@bot.listen("on_message")
async def notify_match_room_message(message: discord.Message):
    """マッチングルームで発言があったら、相手にDMで知らせる（bot.listen なのでコマンド処理には影響しない）。"""
    if message.author.bot or message.guild is None:
        return
    channel = message.channel
    if isinstance(channel, discord.Thread):
        if not match_views.is_room_parent(channel.parent):
            return
    elif not isinstance(channel, discord.TextChannel) or channel.category is None:
        return
    elif not match_views._is_match_category(channel.category):
        return

    member_ids = await match_views.room_pair(channel)
    if not member_ids or str(message.author.id) not in member_ids:
        return  # マッチングルームではない、または運営など2人以外の発言

    now = datetime.now(timezone.utc)
    _room_last_post[(channel.id, message.author.id)] = now

    other_id = int(next(uid for uid in member_ids if uid != str(message.author.id)))
    key = (channel.id, other_id)

    # 相手もさっきまでこのルームで話していた（会話中）なら送らない
    other_last_post = _room_last_post.get(key)
    if other_last_post and now - other_last_post < timedelta(minutes=ROOM_ACTIVE_MINUTES):
        return

    # 前回のDMから間がなければ送らない（連続で送られて通知だらけになるのを防ぐ）
    last_dm = _room_last_dm.get(key)
    if last_dm and now - last_dm < timedelta(minutes=ROOM_DM_INTERVAL_MINUTES):
        return

    other = message.guild.get_member(other_id)
    if other is None:
        return  # 相手が退会済み

    _room_last_dm[key] = now
    try:
        await other.send(
            f"💬 {message.author.display_name} さんから、マッチングルームにメッセージが届きました。\n"
            f"{message.jump_url}\n"
            f"（{ROOM_DM_INTERVAL_MINUTES}分以内に続けて届いたメッセージは、まとめて1回だけお知らせします）"
        )
    except discord.HTTPException:
        # DMを受け取らない設定の人には送れない
        print(f"マッチングルームのDM通知を送れませんでした：{other}（{other.id}）")


async def post_matching_room_link():
    """
    「マッチング申請」チャンネル（MATCHING_ROOM_CHANNEL_NAME）に、会員情報確認・マッチング申請ページの
    固定URLを投稿する。すでに投稿済み（直近の履歴にBot自身の同じURL投稿がある）
    場合は再投稿しない（Railway再起動のたびにスパムしないため）。
    """
    guild_id = os.getenv("GUILD_ID")

    if not guild_id or not WEB_APP_URL:
        print("GUILD_ID または WEB_APP_URL が未設定のため、リンク投稿をスキップしました。")
        return

    guild = bot.get_guild(int(guild_id))
    if guild is None:
        print("マッチングルームへの投稿に失敗：Botが指定サーバーに参加していません。")
        return

    # スレッド方式のマッチングルームの親チャンネル（同じ名前になり得る）には投稿しない
    channel = next(
        (
            c
            for c in guild.text_channels
            if c.name == MATCHING_ROOM_CHANNEL_NAME and not match_views.is_room_parent(c)
        ),
        None,
    )
    if channel is None:
        print(f"「{MATCHING_ROOM_CHANNEL_NAME}」という名前のテキストチャンネルが見つかりませんでした。")
        return

    async for message in channel.history(limit=20):
        if message.author.id == bot.user.id and WEB_APP_URL in message.content:
            return  # すでに投稿済み

    await channel.send(f"🔗 会員情報の確認・マッチング申請はこちらから！\n{WEB_APP_URL}")


@bot.event
async def on_ready():
    global bot_loop
    bot_loop = asyncio.get_running_loop()

    # Railway再起動後も既存ボタンを反応させる
    bot.add_view(MatchView())
    bot.add_view(NameRegisterView())
    bot.add_view(MyRoomsView())
    bot.add_view(MyRequestsView())
    bot.add_view(referral_views.ReferralPanel())
    bot.add_view(referral_views.PlanChangePanel())
    # Stripeの契約が変わったら（Webhook＝Flaskのスレッド）、botのループでロールを付け外しする
    referral.set_role_hook(
        lambda discord_id, plan, alive: asyncio.run_coroutine_threadsafe(
            on_plan_changed(discord_id, plan, alive), bot_loop
        )
    )
    bot.add_view(profile_edit.ProfileEditPanel())
    bot.add_view(inquiry.InquiryPanel())
    bot.add_view(inquiry.InquiryResolveView())
    for view_class in forum_request.PERSISTENT_VIEWS:
        bot.add_view(view_class())
    bot.add_dynamic_items(*forum_request.DYNAMIC_ITEMS)
    # 承認チャンネルの申請ボタン（承認する・断る・プロフィール）を、再起動後も反応させる
    bot.add_dynamic_items(*match_views.REQUEST_BUTTONS)
    print(f"ログインしました: {bot.user}")

    # 承認待ちの申請をスプレッドシートから読み込み、リマインド・期限切れの定期処理を始める
    try:
        await asyncio.to_thread(match_store.preload)
    except Exception as error:  # noqa: BLE001 - 読み込みに失敗しても、最初の操作時に読み直す
        print(f"マッチング申請の読み込みに失敗しました：{error}")
    if not check_match_requests.is_running():
        check_match_requests.start()
    if referral.is_configured() and not grant_referral_rewards.is_running():
        grant_referral_rewards.start()
    if referral.is_configured() and not remove_expired_channels.is_running():
        remove_expired_channels.start()
    if referral.is_configured() and not refresh_unpaid_members.is_running():
        refresh_unpaid_members.start()
    if server_structure.is_configured() and not export_server_structure.is_running():
        export_server_structure.start()

    # 「マッチングルーム」チャンネルの使い方の案内に、一覧ボタンを付ける（すでに付いていれば何もしない）
    guild_id = os.getenv("GUILD_ID")
    guild = bot.get_guild(int(guild_id)) if guild_id else None
    room_parent = match_views.find_room_parent(guild) if guild else None
    if room_parent is not None:
        try:
            await _post_room_guide(room_parent)
        except discord.HTTPException as error:
            print(f"マッチングルームの案内（一覧ボタン）を更新できませんでした：{error}")
    approval_channel = discord.utils.get(guild.text_channels, name=match_views.APPROVAL_CHANNEL_NAME) if guild else None
    if approval_channel is not None:
        try:
            await _post_approval_guide(approval_channel)
        except discord.HTTPException as error:
            print(f"承認チャンネルの案内（一覧ボタン）を更新できませんでした：{error}")

    await post_matching_room_link()


def start_web_server():
    app = web_app.create_app(bot, run_coro)
    port = int(os.getenv("PORT", 5000))
    app.run(host="0.0.0.0", port=port)


token = os.getenv("TOKEN")

if not token:
    raise RuntimeError("RailwayのVariablesにTOKENが設定されていません。")

# WebサーバーはBotとは別スレッドで動かす（Botのループはメインスレッドで動かし続ける）
web_thread = threading.Thread(target=start_web_server, daemon=True)
web_thread.start()

bot.run(token)
