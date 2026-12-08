"""
会員一覧＋マッチング申請ボタンを表示するWebページ。

ログインは「Discordでログイン」のOAuth2を使用し、
ログインしたユーザー自身のDiscordIDを申請者として扱います
（＝なりすまし防止のため、ページ上でユーザーを選択させるのではなく、
Discordログインで本人確認をしています）。
"""

import os
import secrets

import requests
from flask import Flask, redirect, render_template, request, session, url_for, flash

import sheets_client
import known_store
import match_store
import referral

DISCORD_API_BASE = "https://discord.com/api"

CLIENT_ID = os.getenv("DISCORD_CLIENT_ID")
CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET")
REDIRECT_URI = os.getenv("DISCORD_REDIRECT_URI")  # 例: https://xxxx.up.railway.app/callback
GUILD_ID = os.getenv("GUILD_ID")


# 都道府県の並び順（全国地方公共団体コード順＝北海道から沖縄まで）
PREFECTURE_ORDER = [
    "北海道", "青森県", "岩手県", "宮城県", "秋田県", "山形県", "福島県",
    "茨城県", "栃木県", "群馬県", "埼玉県", "千葉県", "東京都", "神奈川県",
    "新潟県", "富山県", "石川県", "福井県", "山梨県", "長野県", "岐阜県", "静岡県", "愛知県",
    "三重県", "滋賀県", "京都府", "大阪府", "兵庫県", "奈良県", "和歌山県",
    "鳥取県", "島根県", "岡山県", "広島県", "山口県",
    "徳島県", "香川県", "愛媛県", "高知県",
    "福岡県", "佐賀県", "長崎県", "熊本県", "大分県", "宮崎県", "鹿児島県", "沖縄県",
]


def _prefecture_sort_key(name: str):
    """「北海道」「東京」「東京都」のように「都・府・県」の有無がばらばらでも、正しい順番に並べる。"""
    text = name.strip()
    for index, prefecture in enumerate(PREFECTURE_ORDER):
        short = prefecture if prefecture == "北海道" else prefecture[:-1]
        if text in (prefecture, short):
            return (0, index, text)
    return (1, 0, text)  # 都道府県名として読めないものは最後


def create_app(bot, run_coro):
    """
    bot: discord.ext.commands.Bot のインスタンス（承認チャンネルへの投稿などに使う）
    run_coro: Botのイベントループ上でコルーチンを実行し、結果を返すヘルパー関数
              （Flaskは別スレッドで動いているため、Bot側の処理はこれ経由で呼び出す）
    """
    app = Flask(__name__)
    app.secret_key = os.getenv("FLASK_SECRET_KEY", secrets.token_hex(32))
    # 決済後の参加では、どの申し込みかを Discord ログインの state に署名して入れて運ぶ。
    # スマホでブラウザ → Discordアプリ → 別のブラウザ と切り替わり、Cookie が無くなっても参加できるようにするため
    from itsdangerous import BadSignature, URLSafeTimedSerializer

    join_signer = URLSafeTimedSerializer(app.secret_key, salt="join-oauth-state")
    JOIN_STATE_MAX_AGE = 60 * 60  # 1時間以内にログインを終えてもらう

    def _missing_config():
        problems = []
        if not CLIENT_ID:
            problems.append("DISCORD_CLIENT_ID")
        if not CLIENT_SECRET:
            problems.append("DISCORD_CLIENT_SECRET")
        if not REDIRECT_URI:
            problems.append("DISCORD_REDIRECT_URI")
        if not GUILD_ID:
            problems.append("GUILD_ID")
        return problems

    @app.route("/")
    def index():
        missing = _missing_config()
        if missing:
            return render_template("error.html", message=f"未設定の環境変数があります: {', '.join(missing)}")

        if "discord_id" not in session:
            return render_template("login.html")

        my_id = session["discord_id"]
        my_name = session.get("discord_name", "")

        try:
            members = sheets_client.get_members()
        except Exception as error:  # noqa: BLE001 - ユーザーにそのままエラー内容を見せる
            return render_template("error.html", message=f"会員一覧の取得に失敗しました：{error}")

        pending = match_store.pending_targets_for(my_id)
        matched = match_store.matched_targets_for(my_id)
        try:
            known = known_store.known_targets_for(my_id)
        except Exception as error:  # noqa: BLE001 - チェックが読めなくても一覧ページ自体は表示する
            print(f"知り合いチェックの読み込みに失敗しました：{error}")
            known = set()

        other_members = [m for m in members if m["discord_id"] != str(my_id)]

        # クライアント側での検索・絞り込み用に、名前＋業種＋事業内容をまとめた
        # 検索用テキストを各会員に持たせておく
        for member in other_members:
            business_text = " ".join(
                f"{biz.get('type', '')} {biz.get('content', '')}"
                for biz in member.get("businesses", [])
            )
            location_text = " ".join(
                f"{loc['prefecture']} {loc['city']}" for loc in member.get("locations", [])
            )
            member["search_blob"] = f"{member['name']} {business_text} {location_text}".strip().lower()
            # 絞り込み用：活動地域の都道府県すべて（| 区切り）と、カードに出す地域の文字
            member["prefecture_list"] = [
                loc["prefecture"] for loc in member.get("locations", []) if loc.get("prefecture")
            ]
            member["location_text"] = sheets_client.format_locations(member.get("locations", []))

        # Discordで設定しているアイコン画像のURLを付ける（未設定・サーバーにいない人は名前の1文字目を表示）
        try:
            avatar_urls = run_coro(_avatar_urls(bot, [m["discord_id"] for m in other_members]))
        except Exception:  # noqa: BLE001 - アイコンが取れなくても一覧自体は表示する
            avatar_urls = {}
        for member in other_members:
            member["avatar_url"] = avatar_urls.get(member["discord_id"])

        ages = sorted({m["age"] for m in other_members if m.get("age")})
        genders = sorted({m["gender"] for m in other_members if m.get("gender")})
        # 都道府県は北から順（北海道→沖縄）に並べる。一覧にない書き方（「札幌」など）は最後に回す
        prefectures = sorted(
            {p for m in other_members for p in m.get("prefecture_list", [])},
            key=_prefecture_sort_key,
        )

        return render_template(
            "index.html",
            my_id=str(my_id),
            my_name=my_name,
            members=other_members,
            pending=pending,
            matched=matched,
            known=known,
            ages=ages,
            genders=genders,
            prefectures=prefectures,
        )

    @app.route("/login")
    def login():
        state = secrets.token_urlsafe(16)
        session["oauth_state"] = state

        # 「別のアカウントでログインし直す」から来た場合は、Discordの確認画面を必ず表示する
        # （確認画面に今のアカウントが表示され、「あなたではありませんか？」から切り替えられる）
        switch_account = request.args.get("switch") == "1"

        params = {
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": "identify",
            "state": state,
            "prompt": "consent" if switch_account else "none",
        }
        query = "&".join(f"{k}={requests.utils.quote(str(v))}" for k, v in params.items())
        return redirect(f"{DISCORD_API_BASE}/oauth2/authorize?{query}")

    # ------------------------------------------------------------------
    # 決済後の「Discordに参加」（Stripe の料金表の確認ページからここへ移動させる）
    #   /join?session_id={CHECKOUT_SESSION_ID}
    #   → 「Discordでログインして参加」→ サーバーに参加させ、プランのロールを付ける
    # ------------------------------------------------------------------
    @app.route("/join")
    def join():
        session_id = request.args.get("session_id", "")
        try:
            info = referral.checkout_join_info(session_id)
        except referral.ReferralError as error:
            return render_template("error.html", message=str(error))
        except Exception as error:  # noqa: BLE001
            print(f"[参加ページ] 申し込みの確認に失敗：{error}")
            return render_template("error.html", message="お申し込みの確認に失敗しました。少し待ってから、もう一度開いてください。")
        role = referral.role_for_plan(info["plan"])
        return render_template(
            "error.html",
            eyebrow="Welcome",
            title="お申し込みありがとうございます",
            message=f"{info['plan']}のお申し込みが完了しました。下のボタンからDiscordにログインすると、リジェコミュニティのサーバーに参加できます。",
            hints=[
                "Discordのアカウントをお持ちでない方は、ログインの画面から新しく作成できます。",
                "いつもDiscordのアプリで使っているアカウントでログインしてください。",
            ] + ([f"参加すると「{role}」のロールが自動で付きます。"] if role else []),
            actions=[{
                "label": "Discordでログインして参加する",
                "href": url_for("join_login", session_id=session_id),
                "primary": True,
            }],
        )

    @app.route("/reje/trial")
    def reje_trial():
        """
        HPの「7日間無料で試す」ボタンの行き先。Stripe の決済画面（お試し版）を作って移動させる。
        /reje/trial?plan=affiliate|premium&ref=紹介コード
        """
        base = (REDIRECT_URI or "").rsplit("/callback", 1)[0] or request.url_root
        try:
            url = referral.create_trial_checkout(request.args.get("plan", ""), request.args.get("ref", ""), base)
        except referral.ReferralError as error:
            return render_template("error.html", message=str(error))
        except Exception as error:  # noqa: BLE001
            print(f"[お試し申し込み] 決済画面を作れませんでした：{error}")
            return render_template("error.html", message="お申し込みの画面を開けませんでした。少し待ってから、もう一度お試しください。")
        return redirect(url, code=303)

    @app.route("/join/login")
    def join_login():
        session_id = request.args.get("session_id", "")
        if not session_id.startswith("cs_"):
            return render_template("error.html", message="お申し込みの情報が見つかりません。決済完了の画面からもう一度お進みください。")
        state = join_signer.dumps({"sid": session_id, "n": secrets.token_urlsafe(8)})
        params = {
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": "identify guilds.join",
            "state": state,
            "prompt": "consent",
        }
        query = "&".join(f"{k}={requests.utils.quote(str(v))}" for k, v in params.items())
        return redirect(f"{DISCORD_API_BASE}/oauth2/authorize?{query}")

    def _join_session_from_state(state: str) -> str:
        """state が参加用の署名付きのものなら、申し込み（Checkout）のIDを返す。違えば空文字。"""
        try:
            data = join_signer.loads(state or "", max_age=JOIN_STATE_MAX_AGE)
        except BadSignature:  # 期限切れ（SignatureExpired）も含む
            return ""
        return data.get("sid", "") if isinstance(data, dict) else ""

    def _finish_join(session_id: str, discord_id: str, discord_name: str, access_token: str):
        try:
            info = referral.checkout_join_info(session_id)
        except referral.ReferralError as error:
            return render_template("error.html", message=str(error))
        if info["discord_id"] and info["discord_id"] != discord_id:
            return render_template(
                "error.html",
                message="このお申し込みは、すでに別のDiscordアカウントで参加済みです。心当たりがない場合は運営にお問い合わせください。",
            )
        try:
            result = run_coro(_join_member(bot, discord_id, access_token, info["plan"]))
        except Exception as error:  # noqa: BLE001
            print(f"[参加ページ] サーバーへの参加に失敗：{discord_name}（{discord_id}）：{error}")
            return render_template("error.html", message="サーバーへの参加に失敗しました。少し待ってから、もう一度お試しください。")
        try:
            referral.link_discord(info["subscription_id"], discord_id)
        except Exception as error:  # noqa: BLE001 - 参加はできているので、記録の失敗はログだけ
            print(f"[参加ページ] 契約とDiscordの結び付けに失敗：{discord_id}：{error}")
        print(f"[参加ページ] {discord_name}（{discord_id}）：{info['plan']}・{result}")
        return render_template(
            "error.html",
            eyebrow="Welcome",
            title="参加が完了しました",
            message="リジェコミュニティのサーバーに参加しました。下のボタンからDiscordを開いて、最初に「名前登録」をお願いします。",
            actions=[{"label": "Discordを開く", "href": f"https://discord.com/channels/{GUILD_ID}", "primary": True}],
        )

    @app.route("/callback")
    def callback():
        error = request.args.get("error")
        if error:
            return render_template("error.html", message="ログインがキャンセルされました。")

        code = request.args.get("code")
        state = request.args.get("state")

        join_session_id = _join_session_from_state(state)
        if not code or not state or (not join_session_id and state != session.get("oauth_state")):
            return render_template("error.html", message="ログインに失敗しました（state不一致）。もう一度お試しください。")

        token_res = requests.post(
            f"{DISCORD_API_BASE}/oauth2/token",
            data={
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=10,
        )

        if token_res.status_code != 200:
            return render_template("error.html", message="Discordとの認証に失敗しました。")

        access_token = token_res.json().get("access_token")

        user_res = requests.get(
            f"{DISCORD_API_BASE}/users/@me",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=10,
        )

        if user_res.status_code != 200:
            return render_template("error.html", message="ユーザー情報の取得に失敗しました。")

        user_json = user_res.json()
        discord_id = user_json["id"]
        discord_name = user_json.get("global_name") or user_json.get("username")

        if join_session_id:
            return _finish_join(join_session_id, discord_id, discord_name, access_token)

        # 対象サーバーのメンバーかどうかをBot経由で確認する
        try:
            membership = run_coro(_check_guild_membership(bot, discord_id))
        except Exception:  # noqa: BLE001 - botの起動中・応答なしなど
            membership = "unavailable"

        if membership == "unavailable":
            return render_template(
                "error.html",
                message="ただいまシステムの準備中です。1〜2分ほど待ってから、もう一度お試しください。",
                actions=[{"label": "もう一度ログインする", "href": url_for("login"), "primary": True}],
            )

        if membership == "not_member":
            # 運営がRailwayのログで確認できるように記録しておく
            print(f"[ログイン拒否] サーバーにいないアカウント：{discord_name}（ID：{discord_id}）")

            avatar_hash = user_json.get("avatar")
            avatar_url = (
                f"https://cdn.discordapp.com/avatars/{discord_id}/{avatar_hash}.png?size=96"
                if avatar_hash
                else None
            )
            return render_template(
                "error.html",
                message="このDiscordアカウントは、リジェのサーバーに参加していません。",
                account={
                    "name": discord_name,
                    "username": user_json.get("username", ""),
                    "id": discord_id,
                    "avatar_url": avatar_url,
                },
                hints=[
                    "Discordのアプリと、このブラウザでは、ログインしているアカウントが別々です。",
                    "上のアカウントが、いつもアプリで使っているアカウントと違う場合は、下のボタンから切り替えてください。",
                    "切り替えの画面で「あなたではありませんか？」を押すと、別のアカウントでログインできます。",
                ],
                actions=[
                    {"label": "別のアカウントでログインし直す", "href": url_for("login", switch=1), "primary": True},
                ],
            )

        session["discord_id"] = discord_id
        session["discord_name"] = discord_name
        return redirect(url_for("index"))

    @app.route("/stripe/webhook", methods=["POST"])
    def stripe_webhook():
        """Stripe からの知らせ（申し込み・支払い・契約の変更）を受け取る。紹介制度と契約者一覧に使う。"""
        body, status = referral.handle_webhook(request.get_data(), request.headers.get("Stripe-Signature", ""))
        return body, status

    @app.route("/logout")
    def logout():
        session.clear()
        return redirect(url_for("index"))

    @app.route("/request/<target_id>", methods=["POST"])
    def create_request(target_id):
        if "discord_id" not in session:
            return {"ok": False, "message": "ログインしてください。"}, 401

        my_id = session["discord_id"]

        if str(my_id) == str(target_id):
            return {"ok": False, "message": "自分自身には申請できません。"}, 400

        request_id = match_store.create_request(my_id, target_id)
        if request_id is None:
            return {"ok": False, "message": "この相手にはすでに申請中です。"}, 409

        created = match_store.get_request(request_id)
        if created and created["status"] == match_store.STATUS_REJECTED:
            # 見送られて間もない相手への申請し直し：相手には届けず、申請した人には「送信しました」と見せる
            return {"ok": True, "message": "マッチング申請を送信しました！"}

        try:
            run_coro(_notify_match_request(bot, my_id, target_id, request_id))
        except Exception as error:  # noqa: BLE001
            match_store.resolve_request(request_id)
            return {"ok": False, "message": f"申請の送信に失敗しました：{error}"}, 500

        return {"ok": True, "message": "マッチング申請を送信しました！"}

    @app.route("/known/<target_id>", methods=["POST"])
    def set_known(target_id):
        if "discord_id" not in session:
            return {"ok": False, "message": "ログインしてください。"}, 401

        data = request.get_json(silent=True) or {}
        want = bool(data.get("known"))
        if want and match_store.find_pending_request(session["discord_id"], target_id):
            return {
                "ok": False,
                "known": False,
                "message": "マッチング申請中の人にはチェックを付けられません。付けたい場合は、先に「申請を取り消す」を押してください。",
            }, 409
        try:
            known = known_store.set_known(session["discord_id"], target_id, want)
        except Exception as error:  # noqa: BLE001
            return {"ok": False, "message": f"チェックの保存に失敗しました：{error}"}, 500

        message = "知り合いとしてチェックしました" if known else "チェックを外しました"
        return {"ok": True, "known": known, "message": message}

    @app.route("/request/<target_id>/cancel", methods=["POST"])
    def cancel_request(target_id):
        if "discord_id" not in session:
            return {"ok": False, "message": "ログインしてください。"}, 401

        my_id = session["discord_id"]

        pending_req = match_store.find_pending_request(my_id, target_id)
        if pending_req is None:
            if str(target_id) in match_store.matched_targets_for(my_id):
                return {"ok": False, "state": "matched", "message": "相手がすでに承認しているため、取り消せませんでした。"}, 409
            return {"ok": False, "state": "open", "message": "取り消せる申請がありません（すでに断られたか、期限が切れています）。"}, 409

        if pending_req["status"] == match_store.STATUS_REJECTED:
            # 見送り済み（申請中に見えているだけ）の申請：相手への通知はもう無いので、記録だけ変える
            match_store.withdraw_request(pending_req["request_id"])
            return {"ok": True, "state": "open", "message": "マッチング申請を取り消しました。"}

        # 先に「取消」にしておくことで、削除中に相手が承認ボタンを押しても承認されないようにする
        if match_store.resolve_request(pending_req["request_id"], match_store.STATUS_CANCELLED) is None:
            return {"ok": False, "state": "matched", "message": "相手がちょうど返事をしたため、取り消せませんでした。"}, 409

        try:
            run_coro(_delete_request_notice(bot, pending_req))
        except Exception as error:  # noqa: BLE001 - 申請の取り消し自体は済んでいる
            print(f"取り消した申請のメッセージ削除に失敗しました：{error}")

        return {"ok": True, "state": "open", "message": "マッチング申請を取り消しました。"}

    return app


async def _avatar_urls(bot, discord_ids: list[str]) -> dict[str, str]:
    """
    会員のDiscordアイコン画像のURLを返す（botが持っているサーバーのメンバー情報から取るので、通信は発生しない）。
    サーバー用のアイコンがあればそれを、なければ普段のアイコンを使う。
    アイコンを設定していない人と、サーバーにいない人は含めない。
    """
    guild = bot.get_guild(int(GUILD_ID))
    if guild is None:
        return {}
    urls: dict[str, str] = {}
    for discord_id in discord_ids:
        try:
            member = guild.get_member(int(discord_id))
        except (TypeError, ValueError):
            continue
        if member is None or (member.guild_avatar is None and member.avatar is None):
            continue
        urls[str(discord_id)] = member.display_avatar.replace(size=128, static_format="png").url
    return urls


async def _join_member(bot, discord_id: str, access_token: str, plan: str) -> str:
    """bot.py の join_member_with_plan を呼ぶ（bot.py が bot に持たせている）。"""
    return await bot.join_member_with_plan(discord_id, access_token, plan)


async def _check_guild_membership(bot, discord_id: str) -> str:
    """
    対象サーバーのメンバーかどうかを確認する。
      "member"      … サーバーにいる
      "not_member"  … サーバーにいない（別アカウントでログインしている可能性が高い）
      "unavailable" … botの起動直後などで確認できなかった（時間をおけば通る）
    """
    import discord

    guild = bot.get_guild(int(GUILD_ID))
    if guild is None:
        return "unavailable"
    if guild.get_member(int(discord_id)) is not None:
        return "member"
    try:
        await guild.fetch_member(int(discord_id))
        return "member"
    except discord.NotFound:
        return "not_member"
    except Exception:  # noqa: BLE001 - 通信エラーなど
        return "unavailable"


async def _notify_match_request(bot, requester_id: str, target_id: str, request_id: str):
    import match_views

    await match_views.send_match_request_to_channel(bot, requester_id, target_id, request_id)


async def _delete_request_notice(bot, request: dict):
    import match_views

    await match_views.delete_cancelled_request_message(bot, request)
