"""運営の操作: 困ったサーバーから抜ける（断る）手段と、そのための設定。公開の BOT を持ち主ひとりで見るためのもの

OwnerConfig    .env の OWNER_USER_ID・ADMIN_GUILD_ID・TERMS_URL・PRIVACY_URL・SUPPORT_URL（load_owner_config）。どれも省ける
GuildGate      いつも読み込む。断るサーバーに入れられたら、何も投稿せずに抜ける（入ったとき・起動したとき）。
               入る・外れるたびに、サーバーの数だけをログに出す（ID・名前は出さない）
OwnerCommands  /運営（断る・断るのをやめる・断る一覧）。OWNER_USER_ID と ADMIN_GUILD_ID の両方があるときだけ、
               ADMIN_GUILD_ID のサーバーにだけ登録する。返事は本人にだけ見える。サブクラスでサブコマンドを足せる

使う側は、DB の MIGRATIONS の末尾に BLOCKED_GUILDS_SQL を足し、store に OwnerStore を混ぜる
（GuildGate と OwnerCommands は bot.store を使う）。
"""
import logging
from collections.abc import Collection, Mapping
from contextlib import closing
from dataclasses import dataclass

import discord
from discord import app_commands
from discord.ext import commands

from .store import NOW_SQL, BaseStore, threaded

log = logging.getLogger(__name__)

NOT_ALLOWED = "⚠️ このコマンドは使えません。"

# 断るサーバー。BOT がサーバーから外されても行を消さない（以後の招待を断り続けるため）
BLOCKED_GUILDS_SQL = """CREATE TABLE blocked_guilds (
        guild_id   INTEGER PRIMARY KEY,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    )"""


# ---- 設定 ----

@dataclass(frozen=True)
class OwnerConfig:
    owner_user_id: int | None = None
    admin_guild_id: int | None = None
    terms_url: str | None = None
    privacy_url: str | None = None
    support_url: str | None = None

    @property
    def enabled(self) -> bool:
        """/運営 を登録するか（運営の ID と運営用のサーバーの ID が両方あるときだけ）"""
        return self.owner_user_id is not None and self.admin_guild_id is not None

    def links(self) -> list[tuple[str, str]]:
        """（表示名, URL）。設定してあるものだけ"""
        pairs = (("利用規約", self.terms_url), ("プライバシーポリシー", self.privacy_url), ("問い合わせ先", self.support_url))
        return [(name, url) for name, url in pairs if url]


def _id(env: Mapping[str, str], name: str) -> int | None:
    raw = (env.get(name) or "").strip()
    if not raw:
        return None
    if not raw.isascii() or not raw.isdigit():
        raise SystemExit(f"環境変数の値が正しくありません: {name}")
    return int(raw)


def _url(env: Mapping[str, str], name: str) -> str | None:
    raw = (env.get(name) or "").strip()
    if not raw:
        return None
    if not raw.startswith("https://"):
        log.warning("ignored %s (not https)", name)  # 値は出さない
        return None
    return raw


def load_owner_config(env: Mapping[str, str]) -> OwnerConfig:
    return OwnerConfig(
        owner_user_id=_id(env, "OWNER_USER_ID"),
        admin_guild_id=_id(env, "ADMIN_GUILD_ID"),
        terms_url=_url(env, "TERMS_URL"),
        privacy_url=_url(env, "PRIVACY_URL"),
        support_url=_url(env, "SUPPORT_URL"))


def links_text(config: OwnerConfig) -> str:
    """ヘルプの埋め込みに入れる、規約などへのリンク（1 行に 1 つ）。何もなければ空文字"""
    return "\n".join(f"・[{name}]({url})" for name, url in config.links())


# ---- 判定 ----

def is_owner(user_id: int, owner_id: int | None) -> bool:
    return owner_id is not None and user_id == owner_id


def parse_guild_id(text: str, admin_guild_id: int | None) -> int:
    """サーバー ID（文字列で受ける。Discord の整数の引数は大きな ID で不便なため）。誤りは ValueError（本人に見せる文）"""
    t = text.strip()
    if not t.isascii() or not t.isdigit() or int(t) == 0:
        raise ValueError("⚠️ サーバー ID は数字で書いてください。")
    gid = int(t)
    if gid == admin_guild_id:
        raise ValueError("⚠️ 運営用のサーバーは断れません。")
    return gid


def should_leave(guild_id: int, blocked: Collection[int], admin_guild_id: int | None) -> bool:
    return guild_id in blocked and guild_id != admin_guild_id


# ---- DB ----

class OwnerStore(BaseStore):
    """断るサーバー（blocked_guilds）の読み書き"""

    @threaded
    def block_guild(self, guild_id: int) -> None:
        with closing(self._connect()) as con, con:
            con.execute(f"INSERT OR IGNORE INTO blocked_guilds (guild_id, created_at) VALUES (?, {NOW_SQL})", (guild_id,))

    @threaded
    def unblock_guild(self, guild_id: int) -> bool:
        with closing(self._connect()) as con, con:
            return con.execute("DELETE FROM blocked_guilds WHERE guild_id = ?", (guild_id,)).rowcount > 0

    @threaded
    def list_blocked(self) -> list[tuple[int, str]]:
        """（サーバー ID, 足した日）。足した順"""
        with closing(self._connect()) as con:
            return [(r["guild_id"], r["created_at"][:10]) for r in
                    con.execute("SELECT guild_id, created_at FROM blocked_guilds ORDER BY created_at, guild_id")]

    async def blocked_ids(self) -> set[int]:
        return {gid for gid, _ in await self.list_blocked()}


# ---- cog ----

class GuildGate(commands.Cog):
    def __init__(self, bot: commands.Bot, config: OwnerConfig):
        self.bot = bot
        self.config = config

    async def leave_blocked(self, guild: discord.Guild) -> bool:
        blocked = await self.bot.store.blocked_ids()
        if not should_leave(guild.id, blocked, self.config.admin_guild_id):
            return False
        try:
            await guild.leave()
        except discord.HTTPException as e:
            log.warning("cannot leave a blocked guild: %s", type(e).__name__)
            return False
        log.info("left a blocked guild")
        return True

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild):
        if await self.leave_blocked(guild):
            return  # 何も投稿しない
        log.info("joined a guild (total %d)", len(self.bot.guilds))

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild):
        log.info("left a guild (total %d)", len(self.bot.guilds))

    @commands.Cog.listener()
    async def on_ready(self):
        # 再接続でも呼ばれる。止まっている間に入れられたものも拾う
        for guild in list(self.bot.guilds):
            await self.leave_blocked(guild)


@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
class OwnerCommands(commands.GroupCog, name="運営", description="運営の操作（運営用のサーバーだけ）"):
    """サブコマンドを足すときは継承する（グループ名は「運営」のまま、親のサブコマンドも残る）"""

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        # discord.py は name= のないサブクラスの名前をクラス名にするので、親の名前と説明に戻す
        for attr in ("__cog_name__", "__cog_group_name__", "__cog_description__", "__cog_group_description__"):
            setattr(cls, attr, getattr(OwnerCommands, attr))

    def __init__(self, bot: commands.Bot, config: OwnerConfig):
        self.bot = bot
        self.config = config
        self.store = bot.store
        super().__init__()

    async def interaction_check(self, inter: discord.Interaction) -> bool:
        if is_owner(inter.user.id, self.config.owner_user_id):
            return True
        await inter.response.send_message(NOT_ALLOWED, ephemeral=True)
        return False

    @app_commands.command(name="断る", description="サーバーから抜けて、以後の招待を断ります")
    @app_commands.rename(guild_id="サーバーid")
    @app_commands.describe(guild_id="断るサーバーの ID（数字）")
    async def block(self, inter: discord.Interaction, guild_id: str):
        try:
            gid = parse_guild_id(guild_id, self.config.admin_guild_id)
        except ValueError as e:
            await inter.response.send_message(str(e), ephemeral=True)
            return
        await inter.response.defer(ephemeral=True, thinking=True)
        await self.store.block_guild(gid)
        guild = self.bot.get_guild(gid)
        if guild is None:
            msg = "入っていませんが、以後の招待を断ります。"
        else:
            name = guild.name
            try:
                await guild.leave()
                msg = f"{name} から抜けました。以後の招待を断ります。"
            except discord.HTTPException as e:
                log.warning("owner: cannot leave: %s", type(e).__name__)
                msg = f"断る一覧には足しましたが、{name} から抜けられませんでした。もう一度試してください。"
        log.info("owner: blocked a guild")
        await inter.followup.send(msg, ephemeral=True)

    @app_commands.command(name="断るのをやめる", description="断るサーバーから外します")
    @app_commands.rename(guild_id="サーバーid")
    @app_commands.describe(guild_id="断るのをやめるサーバーの ID（数字）")
    async def unblock(self, inter: discord.Interaction, guild_id: str):
        try:
            gid = parse_guild_id(guild_id, None)
        except ValueError as e:
            await inter.response.send_message(str(e), ephemeral=True)
            return
        removed = await self.store.unblock_guild(gid)
        log.info("owner: unblocked a guild (%s)", "removed" if removed else "not listed")
        await inter.response.send_message("断るのをやめました。" if removed else "断るサーバーには入っていません。",
                                          ephemeral=True)

    @app_commands.command(name="断る一覧", description="断るサーバーの一覧")
    async def blocked_list(self, inter: discord.Interaction):
        rows = await self.store.list_blocked()
        text = "\n".join(f"{gid}（{day}）" for gid, day in rows) or "（なし）"
        await inter.response.send_message(f"断るサーバー（{len(rows)}）:\n{text}", ephemeral=True)


# ---- BOT につなぐ ----

async def add_owner_cogs(bot: commands.Bot, config: OwnerConfig, commands_cls: type[OwnerCommands] = OwnerCommands) -> None:
    """GuildGate はいつも足す。/運営 は config.enabled のときだけ、運営用のサーバーにだけ足す"""
    await bot.add_cog(GuildGate(bot, config))
    if config.enabled:
        # 全体のコマンドには入れない（ほかのサーバーのコマンド一覧には出ない）
        await bot.add_cog(commands_cls(bot, config), guild=discord.Object(config.admin_guild_id))


async def sync_admin_guild(bot: commands.Bot, config: OwnerConfig) -> int | None:
    """運営用のサーバーのコマンドを登録して、その数を返す（BaseBot.after_sync から呼ぶ）。
    ID が片方だけのときも呼ぶ（空で登録して、前に登録した /運営 を消す）。
    BOT がそのサーバーにいない・ID が違うと 403。BOT 全体は止めず、/運営 だけを諦める"""
    if not config.admin_guild_id:
        return None
    try:
        synced = await bot.tree.sync(guild=discord.Object(config.admin_guild_id))
    except discord.HTTPException as e:
        log.warning("cannot sync the commands of the admin guild: %s %s (is the bot in that guild?)",
                    type(e).__name__, getattr(e, "code", ""))
        return None
    log.info("synced %d guild commands", len(synced))
    return len(synced)


def admin_guild_command_names(bot: commands.Bot, config: OwnerConfig) -> list[str]:
    """--check で出す、運営用のサーバーにだけ出るコマンドの名前（BaseBot.check_names に足す）"""
    if not config.admin_guild_id:
        return []
    return [f"{c.name}（運営用のサーバー）" for c in bot.tree.get_commands(guild=discord.Object(config.admin_guild_id))]


async def notify_owner(bot: commands.Bot, config: OwnerConfig, text: str) -> bool:
    """運営の人に DM で text を送る。送れたら True。メンションは BOT の allowed_mentions のまま"""
    if config.owner_user_id is None:
        return False
    try:
        user = bot.get_user(config.owner_user_id) or await bot.fetch_user(config.owner_user_id)
        await user.send(text)
    except discord.HTTPException as e:   # NotFound・Forbidden も含む
        log.warning("cannot notify the owner: %s", type(e).__name__)
        return False
    return True
