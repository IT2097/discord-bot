"""
「🔰ご利用ガイド」チャンネルに、サーバーの使い方を文章と画像で投稿するためのモジュール。

・ガイドは STEP ごとに1つのメッセージ（埋め込み）に分けて投稿する。
  STEP ごとに画像を1枚付けられる（!ガイド画像 番号 に画像を添付して打つ）。
・最初から用意してある画像（guide_images フォルダ）は、!ガイド設置 のときに自動で付く。
・文章を直したいときは、このファイルの SECTIONS を書き換えて、!ガイド設置 を打ち直す。
  付けてある画像はそのまま残る。
・入会したばかりの「未登録」の人にも見えるようにする（ほかのチャンネルは見えないため、
  最初にここを読んでもらう）。会員は読むだけで、書き込みはできない。
"""

from __future__ import annotations

import os

import discord

# チャンネル名にこの文字が入っていれば、ご利用ガイドのチャンネルとして扱う
# （「🔰ご利用ガイド」のように前に絵文字が付いていても見つけられるようにするため）
GUIDE_CHANNEL_NAME = os.getenv("GUIDE_CHANNEL_NAME", "ご利用ガイド")

# ガイドのメッセージを見分けるための目印（埋め込みの一番下に「🔰 ご利用ガイド 1」のように入る）
_FOOTER_PREFIX = "🔰 ご利用ガイド "

_COLOR = discord.Color.from_rgb(46, 160, 220)

# 最初から用意してある画像を置いているフォルダ
_IMAGE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "guide_images")

# 文章の中の {名前登録} などは、そのチャンネルへのリンクに置き換わる
SECTIONS: list[dict] = [
    {
        "title": "🌸 リジェコミュニティへようこそ！",
        "image": "1_welcome.png",
        "body": (
            "ご入会ありがとうございます。\n"
            "このチャンネルでは、リジェコミュニティの使い方をご案内します。\n"
            "**はじめに、STEP 1 から順番にお読みください。**"
        ),
    },
    {
        "title": "STEP 1｜名前を登録する",
        "image": "2_step1.png",
        "body": (
            "{名前登録} の「**名前を登録する**」ボタンを押してください。\n"
            "フォームが開くので、お名前（本名・ニックネームどちらでもOK）やプロフィールを入力します。\n\n"
            "✅ 登録が終わると、ほかのチャンネルが見られるようになります。\n"
            "✅ あなたのプロフィールが {新規会員プロフィール} で紹介されます。"
        ),
    },
    {
        "title": "STEP 2｜気になる会員にマッチングを申請する",
        "image": "3_step2.png",
        "body": (
            "{マッチング申請} に貼ってあるリンクから、会員一覧のページを開きます。\n"
            "気になる会員がいたら、そのページから申請してください。"
        ),
    },
    {
        "title": "STEP 3｜届いた申請に答える",
        "image": "4_step3.png",
        "body": (
            "あなたに申請が届くと、{承認} の中に**あなただけが見られるスレッド**が作られます。\n"
            "スレッドの中のボタンから「承認する」か「断る」を選んでください。\n\n"
            "・{承認} の「📋 自分への申請一覧」ボタンを押すと、届いた申請がすぐ見つかります\n"
            "・7日間お返事がないと、申請は期限切れになります"
        ),
    },
    {
        "title": "STEP 4｜マッチングルームでやり取りする",
        "image": "5_step4.png",
        "body": (
            "マッチングが成立すると、{マッチングルーム} の中に**2人だけのスレッド**が作られます。\n"
            "あとは、そのスレッドの中で自由にやり取りしてください。\n\n"
            "・相手からメッセージが届くと、DMでお知らせします\n"
            "・「📋 自分のマッチングルーム一覧」ボタンから、自分のルームをすぐ開けます"
        ),
    },
    {
        "title": "💡 困ったときは",
        "image": "6_help.png",
        "body": (
            "・プロフィールを直したい → {プロフィール編集}\n"
            "・プランを変えたい → {プラン変更}\n"
            "・お友だちを紹介したい → {紹介リンク}\n"
            "・わからないことがある → {問い合わせ}\n\n"
            "問い合わせの内容は、あなたと運営だけが見られます。お気軽にどうぞ。"
        ),
    },
    {
        "title": "⚠️ 守っていただきたいこと",
        "body": (
            "・ほかの会員さんへの悪口や、しつこい連絡はおやめください\n"
            "・みんなが見るチャンネルに、連絡先（LINE ID・電話番号など）を書かないでください\n"
            "・運営が許可していない勧誘や宣伝はおやめください\n"
            "・守っていただけない場合は、退会していただくことがあります\n\n"
            "素敵なご縁がありますように🍀"
        ),
    },
]


def _default_image(number: int) -> discord.File | None:
    """number 番目のガイドに最初から用意してある画像（無ければ None）。"""
    name = SECTIONS[number - 1].get("image")
    if not name:
        return None
    path = os.path.join(_IMAGE_DIR, name)
    if not os.path.exists(path):
        return None
    return discord.File(path, filename=f"guide_{number}{os.path.splitext(name)[1]}")


def find_guide_channel(guild: discord.Guild) -> discord.TextChannel | None:
    """ご利用ガイドのチャンネルを探す（名前に GUIDE_CHANNEL_NAME が入っているテキストチャンネル）。"""
    return next((c for c in guild.text_channels if GUIDE_CHANNEL_NAME in c.name), None)


def _channel_link(guild: discord.Guild, name: str) -> str:
    """名前が一致する（または名前にその文字が入っている）チャンネルへのリンク。無ければ「#名前」の文字のまま。"""
    channel = discord.utils.get(guild.text_channels, name=name) or next(
        (c for c in guild.text_channels if name in c.name), None
    )
    return channel.mention if channel else f"#{name}"


def _fill_links(guild: discord.Guild, text: str) -> str:
    """文章の中の {チャンネル名} を、チャンネルへのリンクに置き換える。"""
    out, rest = "", text
    while "{" in rest and "}" in rest.split("{", 1)[1]:
        head, tail = rest.split("{", 1)
        name, rest = tail.split("}", 1)
        out += head + _channel_link(guild, name)
    return out + rest


def build_embed(guild: discord.Guild, number: int, image_filename: str | None = None) -> discord.Embed:
    """number 番目（1始まり）のガイドの埋め込みを作る。"""
    section = SECTIONS[number - 1]
    embed = discord.Embed(
        title=section["title"], description=_fill_links(guild, section["body"]), color=_COLOR
    )
    embed.set_footer(text=f"{_FOOTER_PREFIX}{number}")
    if image_filename:
        embed.set_image(url=f"attachment://{image_filename}")
    return embed


def _section_number(message: discord.Message, bot_id: int) -> int | None:
    """botが投稿したガイドのメッセージなら、その番号を返す（違えば None）。"""
    if message.author.id != bot_id or not message.embeds:
        return None
    footer = message.embeds[0].footer.text or ""
    if not footer.startswith(_FOOTER_PREFIX):
        return None
    number = footer[len(_FOOTER_PREFIX):].strip()
    return int(number) if number.isdigit() else None


async def guide_messages(channel: discord.TextChannel) -> dict[int, discord.Message]:
    """チャンネルにあるガイドのメッセージを {番号: メッセージ} で返す。"""
    found: dict[int, discord.Message] = {}
    async for message in channel.history(limit=200, oldest_first=True):
        number = _section_number(message, channel.guild.me.id)
        if number is not None and number not in found:
            found[number] = message
    return found


async def setup_permissions(channel: discord.TextChannel, member_role, unverified_role) -> list[str]:
    """
    だれでも見られるが、書き込めるのは運営（とbot）だけにする。
    入会直後の「未登録」の人にも見えるようにする。
    うまく設定できなかったものを文章のリストで返す。
    """
    problems = []
    try:
        await channel.set_permissions(
            channel.guild.me,
            view_channel=True, send_messages=True, embed_links=True, attach_files=True,
            read_message_history=True, manage_messages=True,
        )
        for role in (channel.guild.default_role, member_role, unverified_role):
            if role is None:
                continue
            await channel.set_permissions(
                role,
                view_channel=True, read_message_history=True, send_messages=False,
                create_public_threads=False, create_private_threads=False, add_reactions=False,
            )
    except discord.HTTPException as error:
        problems.append(f"チャンネルの権限を設定できませんでした（{error}）。手動で設定してください。")
    return problems


async def post_or_update(channel: discord.TextChannel, rebuild: bool = False) -> dict:
    """
    ガイドを投稿する。すでに投稿してあれば、文章だけ書き換える（画像はそのまま残す）。
    rebuild=True のときは、今あるガイドを消してから投稿し直す（自分で付けた画像は、用意してある画像に戻る）。
    """
    existing = await guide_messages(channel)
    if rebuild:
        for message in existing.values():
            try:
                await message.delete()
            except discord.HTTPException:
                pass
        existing = {}

    posted = edited = 0
    for number in range(1, len(SECTIONS) + 1):
        message = existing.get(number)
        if message is None:
            file = _default_image(number)
            embed = build_embed(channel.guild, number, file.filename if file else None)
            message = await (channel.send(embed=embed, file=file) if file else channel.send(embed=embed))
            posted += 1
            if number == 1:
                try:
                    await message.pin()
                except discord.HTTPException:
                    pass
            continue
        if not message.attachments and (file := _default_image(number)) is not None:
            # 画像が付いていないガイドには、用意してある画像を付ける
            await message.edit(embed=build_embed(channel.guild, number, file.filename), attachments=[file])
            edited += 1
            continue
        image = message.attachments[0].filename if message.attachments else None
        embed = build_embed(channel.guild, number, image)
        old = message.embeds[0]
        if old.title != embed.title or old.description != embed.description:
            await message.edit(embed=embed, attachments=message.attachments)
            edited += 1

    # 文章から STEP を減らした場合、余ったガイドは消す
    removed = 0
    for number, message in existing.items():
        if number > len(SECTIONS):
            try:
                await message.delete()
                removed += 1
            except discord.HTTPException:
                pass
    return {"posted": posted, "edited": edited, "removed": removed}


async def delete_all(channel: discord.TextChannel) -> int:
    """チャンネルにあるガイドのメッセージをすべて消す。消した数を返す。"""
    deleted = 0
    for message in (await guide_messages(channel)).values():
        try:
            await message.delete()
            deleted += 1
        except discord.HTTPException:
            pass
    return deleted


async def set_image(channel: discord.TextChannel, number: int, attachment: discord.Attachment | None) -> None:
    """
    number 番目のガイドに画像を付ける（すでにあれば差し替える）。
    attachment が None のときは画像を外す。
    """
    message = (await guide_messages(channel)).get(number)
    if message is None:
        raise LookupError(f"{number}番のガイドが見つかりません。先に !ガイド設置 を打ってください。")
    if attachment is None:
        await message.edit(embed=build_embed(channel.guild, number), attachments=[])
        return
    extension = os.path.splitext(attachment.filename)[1].lower() or ".png"
    filename = f"guide_{number}{extension}"
    file = await attachment.to_file(filename=filename)
    await message.edit(embed=build_embed(channel.guild, number, filename), attachments=[file])


def is_image(attachment: discord.Attachment) -> bool:
    if attachment.content_type:
        return attachment.content_type.startswith("image/")
    return os.path.splitext(attachment.filename)[1].lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp"}


def section_list_text() -> str:
    """管理者向け：番号とタイトルの一覧。"""
    return "\n".join(f"{i}. {s['title']}" for i, s in enumerate(SECTIONS, start=1))
