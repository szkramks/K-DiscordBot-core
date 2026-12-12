"""core/owner.py: 運営の操作の設定・判定・断るサーバー・cog・BOT へのつなぎ方"""
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from discord import app_commands

from discordbot_core.client import BaseBot
from discordbot_core.owner import (
    BLOCKED_GUILDS_SQL, NOT_ALLOWED, GuildGate, OwnerCommands, OwnerConfig, OwnerStore, add_owner_cogs,
    admin_guild_command_names, is_owner, links_text, load_owner_config, notify_owner, parse_guild_id, should_leave,
    sync_admin_guild,
)

from .fakes import arun, http_error

BOTH = OwnerConfig(owner_user_id=1, admin_guild_id=7)


class Store(OwnerStore):
    MIGRATIONS = [BLOCKED_GUILDS_SQL]


def make_bot(store=None):
    features = SimpleNamespace(__name__="feats", __path__=[])
    return BaseBot(features=features, store=store)


# ---- 設定 ----

def test_config_defaults():
    c = load_owner_config({})
    assert c == OwnerConfig()
    assert not c.enabled and c.links() == [] and links_text(c) == ""


def test_config_needs_both_ids():
    assert not load_owner_config({"OWNER_USER_ID": "1"}).enabled
    assert not load_owner_config({"ADMIN_GUILD_ID": "2"}).enabled
    assert load_owner_config({"OWNER_USER_ID": " 1 ", "ADMIN_GUILD_ID": "2"}) == OwnerConfig(owner_user_id=1, admin_guild_id=2)


@pytest.mark.parametrize("name", ["OWNER_USER_ID", "ADMIN_GUILD_ID"])
@pytest.mark.parametrize("value", ["abc", "-1", "1.5", "１２"])
def test_config_not_a_number_stops(name, value):
    with pytest.raises(SystemExit, match=f"環境変数の値が正しくありません: {name}"):
        load_owner_config({name: value})


def test_config_urls_must_be_https(caplog):
    with caplog.at_level(logging.WARNING):
        c = load_owner_config({"TERMS_URL": "http://example.invalid/terms", "PRIVACY_URL": "https://example.invalid/privacy",
                               "SUPPORT_URL": ""})
    assert c.terms_url is None and c.support_url is None and c.privacy_url == "https://example.invalid/privacy"
    assert "ignored TERMS_URL (not https)" in caplog.text and "example.invalid/terms" not in caplog.text
    assert c.links() == [("プライバシーポリシー", "https://example.invalid/privacy")]


def test_links_order_and_text():
    c = OwnerConfig(terms_url="https://example.invalid/t", privacy_url="https://example.invalid/p",
                    support_url="https://example.invalid/s")
    assert [n for n, _ in c.links()] == ["利用規約", "プライバシーポリシー", "問い合わせ先"]
    assert links_text(c) == ("・[利用規約](https://example.invalid/t)\n・[プライバシーポリシー](https://example.invalid/p)\n"
                             "・[問い合わせ先](https://example.invalid/s)")


# ---- 判定 ----

def test_is_owner():
    assert is_owner(1, 1)
    assert not is_owner(2, 1)
    assert not is_owner(1, None)        # OWNER_USER_ID がなければ誰も運営ではない


def test_parse_guild_id():
    assert parse_guild_id(" 1234567 ", None) == 1234567
    for bad in ("", "abc", "-5", "0", "1.5", "１２３"):
        with pytest.raises(ValueError, match="数字"):
            parse_guild_id(bad, None)
    with pytest.raises(ValueError, match="運営用のサーバー"):
        parse_guild_id("7", 7)
    assert parse_guild_id("8", 7) == 8


def test_should_leave():
    assert should_leave(1, {1, 2}, None)
    assert not should_leave(3, {1, 2}, None)
    assert not should_leave(1, {1}, 1)  # 運営用のサーバーからは抜けない


# ---- DB ----

def test_blocked_guilds(tmp_path):
    st = Store(tmp_path / "t.db")
    assert arun(st.list_blocked()) == []
    arun(st.block_guild(5))
    arun(st.block_guild(5))                                  # 2 回足しても 1 つ
    arun(st.block_guild(6))
    assert arun(st.blocked_ids()) == {5, 6}
    assert [g for g, _ in arun(st.list_blocked())] == [5, 6] and len(arun(st.list_blocked())[0][1]) == 10
    assert arun(st.unblock_guild(5)) is True
    assert arun(st.unblock_guild(5)) is False
    assert arun(st.blocked_ids()) == {6}


# ---- cog ----

def inter(user_id=1):
    return SimpleNamespace(user=SimpleNamespace(id=user_id),
                           response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                           followup=SimpleNamespace(send=AsyncMock()))


def test_interaction_check_allows_only_the_owner():
    cog = OwnerCommands(SimpleNamespace(store=None), BOTH)
    mine, other = inter(1), inter(2)
    assert arun(cog.interaction_check(mine)) is True
    mine.response.send_message.assert_not_awaited()
    assert arun(cog.interaction_check(other)) is False
    other.response.send_message.assert_awaited_once_with(NOT_ALLOWED, ephemeral=True)


def test_block_unblock_and_list(tmp_path):
    guild = SimpleNamespace(name="g", leave=AsyncMock())
    st = Store(tmp_path / "t.db")
    cog = OwnerCommands(SimpleNamespace(store=st, get_guild={5: guild}.get), BOTH)
    i = inter()
    arun(cog.block.callback(cog, i, "5"))
    guild.leave.assert_awaited_once()
    i.followup.send.assert_awaited_once_with("g から抜けました。以後の招待を断ります。", ephemeral=True)
    i = inter()
    arun(cog.block.callback(cog, i, "6"))
    i.followup.send.assert_awaited_once_with("入っていませんが、以後の招待を断ります。", ephemeral=True)
    i = inter()
    arun(cog.block.callback(cog, i, "7"))                    # 運営用のサーバーは断れない
    assert "運営用のサーバー" in i.response.send_message.await_args.args[0]
    i = inter()
    arun(cog.blocked_list.callback(cog, i))
    assert i.response.send_message.await_args.args[0].startswith("断るサーバー（2）:\n5（")
    i = inter()
    arun(cog.unblock.callback(cog, i, "6"))
    i.response.send_message.assert_awaited_once_with("断るのをやめました。", ephemeral=True)
    assert arun(st.blocked_ids()) == {5}


def gate_bot(tmp_path, guilds=()):
    st = Store(tmp_path / "t.db")
    arun(st.block_guild(5))
    return SimpleNamespace(store=st, guilds=list(guilds))


def test_guild_gate_leaves_blocked_guild_silently(tmp_path, caplog):
    blocked = SimpleNamespace(id=5, leave=AsyncMock())       # 投稿の口を持たない: 何か投稿すれば落ちる
    other = SimpleNamespace(id=6, leave=AsyncMock())
    gate = GuildGate(gate_bot(tmp_path, [other]), BOTH)
    with caplog.at_level(logging.INFO, logger="discordbot_core.owner"):
        arun(gate.on_guild_join(blocked))
        arun(gate.on_guild_join(other))
        arun(gate.on_guild_remove(other))
    blocked.leave.assert_awaited_once()
    other.leave.assert_not_awaited()
    assert [r.getMessage() for r in caplog.records] == [
        "left a blocked guild", "joined a guild (total 1)", "left a guild (total 1)"]


def test_guild_gate_on_ready_picks_up_blocked_guilds(tmp_path, caplog):
    blocked = SimpleNamespace(id=5, leave=AsyncMock(side_effect=http_error()))
    gate = GuildGate(gate_bot(tmp_path, [blocked]), BOTH)
    with caplog.at_level(logging.WARNING, logger="discordbot_core.owner"):
        arun(gate.on_ready())                                # 抜けられなくても例外を外に出さない
    assert "cannot leave a blocked guild: HTTPException" in caplog.text


def assert_owner_group(cog, names):
    group = cog.app_command
    assert group.name == "運営" and cog.qualified_name == "運営"
    assert group.description == "運営の操作（運営用のサーバーだけ）"
    assert sorted(c.name for c in group.commands) == sorted(names)
    assert group.guild_only and group.default_permissions.administrator


BASE_NAMES = ["断る", "断るのをやめる", "断る一覧"]


class WithStatus(OwnerCommands):
    @app_commands.command(name="状況", description="x")
    async def status(self, inter: discord.Interaction):
        pass


def test_owner_commands_group():
    assert_owner_group(OwnerCommands(SimpleNamespace(store=None), BOTH), BASE_NAMES)


def test_subclass_adds_a_subcommand_and_keeps_the_group():
    assert_owner_group(WithStatus(SimpleNamespace(store=None), BOTH), BASE_NAMES + ["状況"])
    assert_owner_group(OwnerCommands(SimpleNamespace(store=None), BOTH), BASE_NAMES)   # 親は変わらない


# ---- BOT につなぐ ----

@pytest.mark.parametrize("config", [OwnerConfig(), OwnerConfig(owner_user_id=1), OwnerConfig(admin_guild_id=7)])
def test_add_owner_cogs_without_both_ids_adds_only_the_gate(config):
    bot = make_bot()
    arun(add_owner_cogs(bot, config))
    assert list(bot.cogs) == ["GuildGate"]
    assert admin_guild_command_names(bot, config) == []


def test_add_owner_cogs_registers_only_in_the_admin_guild():
    bot = make_bot()
    arun(add_owner_cogs(bot, BOTH, WithStatus))
    assert sorted(bot.cogs) == ["GuildGate", "運営"]
    assert bot.tree.get_commands() == []
    assert [c.name for c in bot.tree.get_commands(guild=discord.Object(7))] == ["運営"]
    assert admin_guild_command_names(bot, BOTH) == ["運営（運営用のサーバー）"]


def test_sync_admin_guild(caplog):
    bot = SimpleNamespace(tree=SimpleNamespace(sync=AsyncMock(return_value=[1, 2])))
    with caplog.at_level(logging.INFO, logger="discordbot_core.owner"):
        assert arun(sync_admin_guild(bot, BOTH)) == 2
        assert arun(sync_admin_guild(bot, OwnerConfig(admin_guild_id=7))) == 2   # 片方だけでも同期して /運営 を消せる
        assert arun(sync_admin_guild(bot, OwnerConfig(owner_user_id=1))) is None
    assert bot.tree.sync.await_count == 2
    assert "synced 2 guild commands" in caplog.text


def test_sync_admin_guild_failure_does_not_raise(caplog):
    bot = SimpleNamespace(tree=SimpleNamespace(sync=AsyncMock(side_effect=http_error())))
    with caplog.at_level(logging.WARNING, logger="discordbot_core.owner"):
        assert arun(sync_admin_guild(bot, BOTH)) is None
    assert "cannot sync the commands of the admin guild: HTTPException" in caplog.text


def test_notify_owner():
    user = SimpleNamespace(send=AsyncMock())
    bot = SimpleNamespace(get_user=lambda uid: user, fetch_user=AsyncMock())
    assert arun(notify_owner(bot, OwnerConfig(), "hi")) is False
    assert arun(notify_owner(bot, BOTH, "hi")) is True
    user.send.assert_awaited_once_with("hi")
    bot.fetch_user.assert_not_awaited()


def test_notify_owner_failure_is_false(caplog):
    bot = SimpleNamespace(get_user=lambda uid: None, fetch_user=AsyncMock(side_effect=http_error(404)))
    with caplog.at_level(logging.WARNING, logger="discordbot_core.owner"):
        assert arun(notify_owner(bot, BOTH, "secret text")) is False
    assert "cannot notify the owner: HTTPException" in caplog.text and "secret text" not in caplog.text
