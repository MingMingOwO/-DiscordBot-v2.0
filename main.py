import asyncio
import io
import json
import math
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv
from google import genai
from google.genai import types

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from db import (  # noqa: E402
    DEFAULT_SETTINGS,
    get_db,
    get_guild_settings,
    init_db,
    log_operation,
    update_guild_settings,
)

ENV_PATH = BASE_DIR / ".env"
load_dotenv(dotenv_path=ENV_PATH)

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
DEFAULT_GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

if not DISCORD_TOKEN:
    raise RuntimeError(f"讀取不到 DISCORD_TOKEN，請確認 {ENV_PATH} 檔案存在且已存檔。")
if not GEMINI_API_KEY:
    raise RuntimeError(f"讀取不到 GEMINI_API_KEY，請確認 {ENV_PATH} 檔案存在且已存檔。")

gemini_client = genai.Client(api_key=GEMINI_API_KEY)

# 使用者 AI 冷卻記錄 {(guild_id, user_id): timestamp}
ai_cooldowns: dict[tuple[int, int], float] = {}
MAX_IMAGE_BYTES = 8 * 1024 * 1024  # 單張圖片上限 8MB


# ================= 通用工具函式 =================
class SafeDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def safe_format(template: str, **kwargs) -> str:
    return (template or "").format_map(SafeDict(**kwargs))


def parse_hex_color(hex_str: Optional[str], fallback: int = 0x5865F2) -> discord.Color:
    if not hex_str:
        return discord.Color(fallback)
    cleaned = hex_str.strip().lstrip("#")
    if len(cleaned) == 6:
        try:
            return discord.Color(int(cleaned, 16))
        except ValueError:
            pass
    return discord.Color(fallback)


def is_guild_staff(member: discord.Member, staff_role_id: Optional[int] = None) -> bool:
    if member.guild_permissions.administrator or member.guild_permissions.manage_guild:
        return True
    if staff_role_id and any(r.id == staff_role_id for r in member.roles):
        return True
    return False


def split_discord_message(text: str, limit: int = 1900) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, limit)
        if split_at == -1 or split_at < limit // 2:
            split_at = limit
        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:].lstrip("\n")
    return chunks


def build_welcome_embed(
    member_mention: str,
    member_name: str,
    avatar_url: Optional[str],
    guild_name: str,
    member_count: int,
    template: str,
    color_hex: str,
    is_test: bool = False,
) -> discord.Embed:
    text = safe_format(
        template,
        user=member_mention,
        mention=member_mention,
        name=member_name,
        server=guild_name,
        count=member_count,
    )
    title = "🧪 [測試] 👋 新成員加入" if is_test else "👋 新成員加入"
    embed = discord.Embed(
        title=title,
        description=text,
        color=parse_hex_color(color_hex, 0x57F287),
        timestamp=datetime.now(),
    )
    if avatar_url:
        embed.set_thumbnail(url=avatar_url)
    embed.set_footer(text=f"{guild_name} • 目前第 {member_count} 位成員")
    return embed


def build_goodbye_embed(
    member_name: str,
    avatar_url: Optional[str],
    guild_name: str,
    member_count: int,
    template: str,
    color_hex: str,
    is_test: bool = False,
) -> discord.Embed:
    text = safe_format(
        template,
        user=member_name,
        mention=member_name,
        name=member_name,
        server=guild_name,
        count=member_count,
    )
    title = "🧪 [測試] 🚪 成員離開" if is_test else "🚪 成員離開"
    embed = discord.Embed(
        title=title,
        description=text,
        color=parse_hex_color(color_hex, 0xFEE75C),
        timestamp=datetime.now(),
    )
    if avatar_url:
        embed.set_thumbnail(url=avatar_url)
    embed.set_footer(text=f"{guild_name} • 目前剩下 {member_count} 位成員")
    return embed


def build_gemini_contents(
    history_rows: list[dict],
    current_user_label: str,
    current_text: str,
    image_parts: list[types.Part],
) -> list[types.Content]:
    grouped: list[tuple[str, list[types.Part]]] = []
    for row in history_rows:
        role = "model" if row["role"] == "model" else "user"
        text = row["content"]
        if role == "user" and row.get("user_name"):
            text = f"[{row['user_name']}] {text}"
        part = types.Part.from_text(text=text)
        if grouped and grouped[-1][0] == role:
            grouped[-1][1].append(part)
        else:
            grouped.append((role, [part]))

    while grouped and grouped[0][0] == "model":
        grouped.pop(0)

    current_parts: list[types.Part] = []
    prompt_body = current_text if current_text else "請詳細說明這張圖片的內容。"
    current_parts.append(types.Part.from_text(text=f"[{current_user_label}] {prompt_body}"))
    current_parts.extend(image_parts)

    if grouped and grouped[-1][0] == "user":
        grouped[-1][1].extend(current_parts)
    else:
        grouped.append(("user", current_parts))

    return [types.Content(role=r, parts=p) for r, p in grouped]


# ================= 工單核心流程（按鈕與網頁遠端任務共用） =================
async def create_ticket_channel(
    guild: discord.Guild,
    user: discord.Member,
    category_label: str,
    fallback_category: Optional[discord.CategoryChannel] = None,
) -> tuple[Optional[discord.TextChannel], str]:
    settings = await get_guild_settings(guild.id)

    db = await get_db()
    try:
        cur = await db.execute(
            "SELECT id, channel_id FROM tickets WHERE guild_id = ? AND opener_id = ? AND status = '開啟中'",
            (guild.id, user.id),
        )
        open_row = await cur.fetchone()
        if open_row:
            existing_ch = guild.get_channel(open_row["channel_id"])
            if existing_ch:
                return None, f"⚠️ 你已經有一個開啟中的工單：{existing_ch.mention}，請先處理完畢後再建立新工單。"
            await db.execute(
                "UPDATE tickets SET status = '已關閉', closed_at = datetime('now', 'localtime'), closed_by = '頻道已被移除' WHERE id = ?",
                (open_row["id"],),
            )
            await db.commit()
    finally:
        await db.close()

    staff_role_id = settings.get("ticket_staff_role_id")
    overwrites: dict = {
        guild.default_role: discord.PermissionOverwrite(read_messages=False),
        user: discord.PermissionOverwrite(read_messages=True, send_messages=True, attach_files=True, read_message_history=True),
        guild.me: discord.PermissionOverwrite(read_messages=True, send_messages=True, manage_channels=True, read_message_history=True),
    }

    staff_role = guild.get_role(staff_role_id) if staff_role_id else None
    if staff_role:
        overwrites[staff_role] = discord.PermissionOverwrite(read_messages=True, send_messages=True, attach_files=True, read_message_history=True)
    else:
        for role in guild.roles:
            if (role.permissions.manage_guild or role.permissions.administrator) and not role.is_bot_managed():
                overwrites[role] = discord.PermissionOverwrite(read_messages=True, send_messages=True, read_message_history=True)

    target_cat = None
    if settings.get("ticket_category_id"):
        ch = guild.get_channel(settings["ticket_category_id"])
        if isinstance(ch, discord.CategoryChannel):
            target_cat = ch
    if not target_cat:
        target_cat = fallback_category

    safe_name = "".join(c for c in user.name.lower() if c.isalnum() or c in "-_")[:18] or str(user.id)[-6:]
    channel_name = f"ticket-{safe_name}"

    try:
        channel = await guild.create_text_channel(
            name=channel_name,
            category=target_cat,
            overwrites=overwrites,
            topic=f"工單類別：{category_label} | 開單者：{user} ({user.id})",
            reason=f"建立支援工單（{category_label}）",
        )
    except discord.Forbidden:
        return None, "❌ 開單失敗：機器人權限不足！請確認機器人具備 **管理者 (Administrator)** 權限。"
    except Exception as e:
        return None, f"❌ 開單發生錯誤：`{e}`"

    db = await get_db()
    try:
        await db.execute(
            """
            INSERT INTO tickets (guild_id, channel_id, opener_id, opener_name, category, status, created_at)
            VALUES (?, ?, ?, ?, ?, '開啟中', datetime('now', 'localtime'))
            """,
            (guild.id, channel.id, user.id, str(user), category_label),
        )
        await db.commit()
    finally:
        await db.close()

    await log_operation(
        guild.id,
        "Discord按鈕",
        str(user),
        "建立客服工單",
        f"建立私人工單 #{channel.name}（類別：{category_label}）",
    )

    mention_staff = staff_role.mention if staff_role else "管理員團隊"
    embed = discord.Embed(
        title=f"🎫 專屬支援工單｜{category_label}",
        description=(
            f"嗨 {user.mention}！你的工單已建立，請在此詳細說明你的問題或附上截圖。\n"
            f"負責團隊：{mention_staff}\n\n"
            "• 處理完畢後可點擊 **🔒 關閉並存檔**，系統會自動保存完整對話紀錄。"
        ),
        color=discord.Color.blurple(),
        timestamp=datetime.now(),
    )
    embed.set_footer(text=f"開單者 ID：{user.id}")
    await channel.send(content=f"{user.mention}" + (f" {staff_role.mention}" if staff_role else ""), embed=embed, view=TicketActionsView())
    return channel, f"✅ 已為你建立專屬工單頻道：{channel.mention}"


async def archive_and_close_ticket(
    guild: discord.Guild,
    channel: discord.TextChannel,
    closed_by: str,
    bot_ref: commands.Bot,
) -> tuple[bool, str]:
    db = await get_db()
    try:
        cur = await db.execute("SELECT * FROM tickets WHERE channel_id = ?", (channel.id,))
        ticket_row = await cur.fetchone()
    finally:
        await db.close()

    lines = [
        f"=== 工單對話紀錄（#{channel.name}）===",
        f"伺服器：{guild.name} ({guild.id})",
        f"關閉者：{closed_by}",
        f"匯出時間：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
    ]
    if ticket_row:
        lines.append(f"工單類別：{ticket_row['category']} | 開單者：{ticket_row['opener_name']}")
        if ticket_row["claimed_by_name"]:
            lines.append(f"認領處理：{ticket_row['claimed_by_name']}")
    lines.append("=" * 45)
    lines.append("")

    try:
        async for msg in channel.history(limit=500, oldest_first=True):
            ts = msg.created_at.astimezone().strftime("%Y-%m-%d %H:%M:%S")
            content = msg.content or ""
            if msg.attachments:
                att_str = ", ".join(a.url for a in msg.attachments)
                content = f"{content} [附件: {att_str}]".strip()
            if msg.embeds and not content:
                emb_title = msg.embeds[0].title or "嵌入訊息"
                content = f"[Embed: {emb_title}]"
            lines.append(f"[{ts}] {msg.author.display_name} ({msg.author}): {content}")
    except Exception as e:
        lines.append(f"[紀錄抓取失敗：{e}]")

    transcript_text = "\n".join(lines)

    db = await get_db()
    try:
        if ticket_row:
            await db.execute(
                """
                UPDATE tickets
                SET status = '已關閉', transcript = ?, closed_at = datetime('now', 'localtime'), closed_by = ?
                WHERE id = ?
                """,
                (transcript_text, closed_by, ticket_row["id"]),
            )
        else:
            await db.execute(
                """
                INSERT INTO tickets (guild_id, channel_id, opener_id, opener_name, category, status, transcript, closed_at, closed_by)
                VALUES (?, ?, 0, '歷史工單', '未分類', '已關閉', ?, datetime('now', 'localtime'), ?)
                """,
                (guild.id, channel.id, transcript_text, closed_by),
            )
        await db.commit()
    finally:
        await db.close()

    if ticket_row and ticket_row["opener_id"]:
        try:
            opener = bot_ref.get_user(ticket_row["opener_id"]) or await bot_ref.fetch_user(ticket_row["opener_id"])
            if opener:
                file_bytes = io.BytesIO(transcript_text.encode("utf-8"))
                await opener.send(
                    content=f"📁 你在 **{guild.name}** 的工單 `#{channel.name}` 已由 **{closed_by}** 關閉，附上完整對話紀錄副本。",
                    file=discord.File(file_bytes, filename=f"ticket-{ticket_row['id']}-transcript.txt"),
                )
        except (discord.Forbidden, discord.HTTPException):
            pass

    await log_operation(
        guild.id,
        "Discord按鈕" if "Web" not in closed_by else "網頁後台",
        closed_by,
        "關閉並存檔工單",
        f"已匯出並刪除頻道 #{channel.name}（共 {max(0, len(lines) - 6)} 則紀錄）",
    )

    try:
        await channel.delete(reason=f"由 {closed_by} 關閉並存檔工單")
        return True, f"已關閉並存檔 #{channel.name}"
    except discord.Forbidden:
        return False, f"對話紀錄已保存，但缺少刪除 #{channel.name} 的權限"


# ================= UI Modals & Persistent Views =================
class FeedbackModal(discord.ui.Modal, title="群內人員意見回饋表單"):
    category = discord.ui.TextInput(
        label="意見類別（活動建議 / Bug回報 / 頻道規劃 / 其他）",
        placeholder="例如：活動建議",
        max_length=30,
    )
    content = discord.ui.TextInput(
        label="詳細意見內容",
        style=discord.TextStyle.paragraph,
        placeholder="請詳細描述你的想法或遇到的問題...",
        max_length=1000,
    )

    async def on_submit(self, interaction: discord.Interaction):
        cat_clean = self.category.value.strip() or "其他"
        content_clean = self.content.value.strip()
        db = await get_db()
        try:
            cursor = await db.execute(
                """
                INSERT INTO feedback_logs (guild_id, user_id, user_name, category, content, status, admin_note, created_at)
                VALUES (?, ?, ?, ?, ?, '待處理', '', datetime('now', 'localtime'))
                """,
                (interaction.guild_id, interaction.user.id, str(interaction.user), cat_clean, content_clean),
            )
            fb_id = cursor.lastrowid
            await db.commit()
        finally:
            await db.close()

        preview = content_clean[:40] + ("..." if len(content_clean) > 40 else "")
        await log_operation(
            interaction.guild_id,
            "Discord表單",
            str(interaction.user),
            "提交意見回饋",
            f"#{fb_id}【{cat_clean}】{preview}",
        )
        await interaction.response.send_message(
            f"✅ 感謝你的回饋！編號 **#{fb_id}**（類別：**{cat_clean}**）已記錄至後台，管理員審閱後可透過私訊通知你。",
            ephemeral=True,
        )


class SupportPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.select(
        placeholder="🎫 選擇工單類別以建立專屬支援工單...",
        custom_id="panel:ticket_category",
        min_values=1,
        max_values=1,
        row=0,
        options=[
            discord.SelectOption(label="一般諮詢", value="一般諮詢", emoji="💬", description="伺服器使用與一般問題詢問"),
            discord.SelectOption(label="Bug 回報", value="Bug回報", emoji="🐛", description="機器人異常或頻道權限問題"),
            discord.SelectOption(label="檢舉申訴", value="檢舉申訴", emoji="🛡️", description="違規檢舉或處分申訴（私密對話）"),
            discord.SelectOption(label="合作洽談", value="合作洽談", emoji="🤝", description="活動合作、宣傳與其他專案聯繫"),
        ],
    )
    async def select_ticket(self, interaction: discord.Interaction, select: discord.ui.Select):
        await interaction.response.defer(ephemeral=True)
        chosen = select.values[0]
        _, reply_msg = await create_ticket_channel(
            interaction.guild,
            interaction.user,
            chosen,
            interaction.channel.category,
        )
        try:
            await interaction.message.edit(view=SupportPanelView())
        except discord.HTTPException:
            pass
        await interaction.followup.send(reply_msg, ephemeral=True)

    @discord.ui.button(
        label="📩 快速開單（一般諮詢）",
        style=discord.ButtonStyle.primary,
        custom_id="panel:create_ticket",
        row=1,
    )
    async def create_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        _, reply_msg = await create_ticket_channel(
            interaction.guild,
            interaction.user,
            "一般諮詢",
            interaction.channel.category,
        )
        await interaction.followup.send(reply_msg, ephemeral=True)

    @discord.ui.button(
        label="📝 填寫意見回饋表單",
        style=discord.ButtonStyle.success,
        custom_id="panel:open_feedback",
        row=1,
    )
    async def open_feedback(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(FeedbackModal())


class TicketActionsView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="🙋 認領處理此工單",
        style=discord.ButtonStyle.secondary,
        custom_id="ticket:claim",
    )
    async def claim_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        settings = await get_guild_settings(interaction.guild_id)
        if not is_guild_staff(interaction.user, settings.get("ticket_staff_role_id")):
            await interaction.response.send_message("❌ 僅管理員或指定客服身分組可以認領工單。", ephemeral=True)
            return

        db = await get_db()
        try:
            await db.execute(
                "UPDATE tickets SET claimed_by_id = ?, claimed_by_name = ? WHERE channel_id = ?",
                (interaction.user.id, str(interaction.user), interaction.channel.id),
            )
            await db.commit()
        finally:
            await db.close()

        await log_operation(
            interaction.guild_id,
            "Discord按鈕",
            str(interaction.user),
            "認領客服工單",
            f"認領處理工單 #{interaction.channel.name}",
        )
        embed = discord.Embed(
            description=f"🙋 此工單已由 {interaction.user.mention} 認領處理！",
            color=discord.Color.green(),
        )
        await interaction.response.send_message(embed=embed)

    @discord.ui.button(
        label="🔒 關閉並存檔",
        style=discord.ButtonStyle.danger,
        custom_id="ticket:close",
    )
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        settings = await get_guild_settings(interaction.guild_id)
        db = await get_db()
        try:
            cur = await db.execute("SELECT opener_id FROM tickets WHERE channel_id = ?", (interaction.channel.id,))
            row = await cur.fetchone()
        finally:
            await db.close()

        is_opener = row and row["opener_id"] == interaction.user.id
        if not (is_opener or is_guild_staff(interaction.user, settings.get("ticket_staff_role_id"))):
            await interaction.response.send_message("❌ 僅開單者或管理員可以關閉此工單。", ephemeral=True)
            return

        await interaction.response.send_message("📁 正在匯出對話紀錄並將於 3 秒後關閉工單...")
        await asyncio.sleep(3)
        await archive_and_close_ticket(interaction.guild, interaction.channel, str(interaction.user), bot)


# ---------- 動態語音控制 Modal 與 View ----------
class VoiceLimitModal(discord.ui.Modal, title="調整語音房人數上限"):
    limit_input = discord.ui.TextInput(
        label="請輸入人數上限（0 代表無限制，範圍 0～99）",
        placeholder="例如：4",
        max_length=2,
    )

    def __init__(self, vc_id: int):
        super().__init__()
        self.vc_id = vc_id

    async def on_submit(self, interaction: discord.Interaction):
        raw = self.limit_input.value.strip()
        if not raw.isdigit() or not (0 <= int(raw) <= 99):
            await interaction.response.send_message("❌ 請輸入 0～99 之間的整數！", ephemeral=True)
            return
        vc = interaction.guild.get_channel(self.vc_id)
        if not isinstance(vc, discord.VoiceChannel):
            await interaction.response.send_message("❌ 找不到該語音頻道。", ephemeral=True)
            return
        limit = int(raw)
        await vc.edit(user_limit=limit)
        await log_operation(
            interaction.guild_id,
            "Discord按鈕",
            str(interaction.user),
            "調整語音房人數",
            f"將「{vc.name}」人數上限設為 {limit} 人",
        )
        desc = "無限制" if limit == 0 else f"{limit} 人"
        await interaction.response.send_message(f"👥 已將人數上限調整為 **{desc}**。", ephemeral=True)


class VoiceRenameModal(discord.ui.Modal, title="更改語音房名稱"):
    name_input = discord.ui.TextInput(
        label="新的語音房名稱",
        placeholder="例如：深夜自習室",
        max_length=60,
    )

    def __init__(self, vc_id: int):
        super().__init__()
        self.vc_id = vc_id

    async def on_submit(self, interaction: discord.Interaction):
        new_name = self.name_input.value.strip()
        if not new_name:
            await interaction.response.send_message("❌ 名稱不可為空白。", ephemeral=True)
            return
        vc = interaction.guild.get_channel(self.vc_id)
        if not isinstance(vc, discord.VoiceChannel):
            await interaction.response.send_message("❌ 找不到該語音頻道。", ephemeral=True)
            return
        old_name = vc.name
        try:
            await vc.edit(name=new_name)
        except discord.HTTPException as e:
            await interaction.response.send_message(f"⚠️ 修改過於頻繁或失敗：`{e}`", ephemeral=True)
            return
        await log_operation(
            interaction.guild_id,
            "Discord按鈕",
            str(interaction.user),
            "更改語音房名稱",
            f"將「{old_name}」改名為「{new_name}」",
        )
        await interaction.response.send_message(f"✏️ 已將房間名稱更改為 **{new_name}**。", ephemeral=True)


async def get_managed_vc_or_error(
    interaction: discord.Interaction, require_owner: bool = True
) -> tuple[Optional[discord.VoiceChannel], Optional[dict], Optional[str]]:
    if not isinstance(interaction.channel, discord.VoiceChannel):
        return None, None, "❌ 請在動態語音頻道內的文字聊天室使用此控制面板。"
    vc = interaction.channel
    db = await get_db()
    try:
        cur = await db.execute("SELECT * FROM temp_voice_channels WHERE channel_id = ?", (vc.id,))
        row = await cur.fetchone()
    finally:
        await db.close()
    if not row:
        return None, None, "❌ 此頻道不是系統管理的動態語音房。"
    data = dict(row)
    if require_owner:
        is_owner = interaction.user.id == data["owner_id"]
        is_admin = interaction.user.guild_permissions.manage_channels or interaction.user.guild_permissions.administrator
        if not (is_owner or is_admin):
            return None, data, "❌ 只有房主或管理員可以調整此房間設定。若原房主已離開，可按「👑 認領房主」。"
    return vc, data, None


class VoiceControlView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🔒 上鎖 / 解鎖", style=discord.ButtonStyle.secondary, custom_id="vc:toggle_lock", row=0)
    async def toggle_lock(self, interaction: discord.Interaction, button: discord.ui.Button):
        vc, data, err = await get_managed_vc_or_error(interaction, require_owner=True)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        new_locked = 0 if data["is_locked"] else 1
        overwrite = vc.overwrites_for(vc.guild.default_role)
        overwrite.connect = False if new_locked else None
        await vc.set_permissions(vc.guild.default_role, overwrite=overwrite)
        db = await get_db()
        try:
            await db.execute("UPDATE temp_voice_channels SET is_locked = ? WHERE channel_id = ?", (new_locked, vc.id))
            await db.commit()
        finally:
            await db.close()
        state = "已上鎖（其他人無法進入）" if new_locked else "已解鎖（開放進入）"
        await log_operation(interaction.guild_id, "Discord按鈕", str(interaction.user), "切換語音房鎖定", f"「{vc.name}」{state}")
        await interaction.response.send_message(f"🔒 語音房 **{state}**。", ephemeral=True)

    @discord.ui.button(label="👁️ 隱藏 / 顯示", style=discord.ButtonStyle.secondary, custom_id="vc:toggle_hide", row=0)
    async def toggle_hide(self, interaction: discord.Interaction, button: discord.ui.Button):
        vc, data, err = await get_managed_vc_or_error(interaction, require_owner=True)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        new_hidden = 0 if data["is_hidden"] else 1
        overwrite = vc.overwrites_for(vc.guild.default_role)
        overwrite.view_channel = False if new_hidden else None
        await vc.set_permissions(vc.guild.default_role, overwrite=overwrite)
        db = await get_db()
        try:
            await db.execute("UPDATE temp_voice_channels SET is_hidden = ? WHERE channel_id = ?", (new_hidden, vc.id))
            await db.commit()
        finally:
            await db.close()
        state = "已隱藏（對一般成員不可見）" if new_hidden else "已恢復顯示"
        await log_operation(interaction.guild_id, "Discord按鈕", str(interaction.user), "切換語音房可見度", f"「{vc.name}」{state}")
        await interaction.response.send_message(f"👁️ 語音房 **{state}**。", ephemeral=True)

    @discord.ui.button(label="👥 人數上限", style=discord.ButtonStyle.primary, custom_id="vc:set_limit", row=0)
    async def set_limit(self, interaction: discord.Interaction, button: discord.ui.Button):
        vc, _, err = await get_managed_vc_or_error(interaction, require_owner=True)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        await interaction.response.send_modal(VoiceLimitModal(vc.id))

    @discord.ui.button(label="✏️ 更改房名", style=discord.ButtonStyle.primary, custom_id="vc:rename", row=1)
    async def rename(self, interaction: discord.Interaction, button: discord.ui.Button):
        vc, _, err = await get_managed_vc_or_error(interaction, require_owner=True)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        await interaction.response.send_modal(VoiceRenameModal(vc.id))

    @discord.ui.button(label="👑 認領房主", style=discord.ButtonStyle.success, custom_id="vc:claim", row=1)
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        vc, data, err = await get_managed_vc_or_error(interaction, require_owner=False)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        if interaction.user not in vc.members:
            await interaction.response.send_message("❌ 你必須待在該語音頻道內才能認領房主。", ephemeral=True)
            return
        if any(m.id == data["owner_id"] for m in vc.members):
            await interaction.response.send_message("❌ 原房主仍在房內，無法認領。", ephemeral=True)
            return
        old_owner = vc.guild.get_member(data["owner_id"])
        if old_owner:
            await vc.set_permissions(old_owner, overwrite=None)
        await vc.set_permissions(
            interaction.user,
            overwrite=discord.PermissionOverwrite(view_channel=True, connect=True, speak=True, manage_channels=True, move_members=True),
        )
        db = await get_db()
        try:
            await db.execute(
                "UPDATE temp_voice_channels SET owner_id = ?, owner_name = ? WHERE channel_id = ?",
                (interaction.user.id, str(interaction.user), vc.id),
            )
            await db.commit()
        finally:
            await db.close()
        await log_operation(interaction.guild_id, "Discord按鈕", str(interaction.user), "認領語音房主", f"接管「{vc.name}」房主權限")
        await interaction.response.send_message(f"👑 {interaction.user.mention} 已成為此語音房的新房主！")


# ================= 機器人主體與背景任務 =================
class MEE6CloneBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True
        intents.message_content = True
        intents.voice_states = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        await init_db()
        self.add_view(SupportPanelView())
        self.add_view(TicketActionsView())
        self.add_view(VoiceControlView())
        await self.tree.sync()

        if not self.heartbeat_loop.is_running():
            self.heartbeat_loop.start()
        if not self.task_worker_loop.is_running():
            self.task_worker_loop.start()

    @tasks.loop(seconds=15)
    async def heartbeat_loop(self):
        latency_ms = int(self.latency * 1000) if math.isfinite(self.latency) else 0
        db = await get_db()
        try:
            await db.execute(
                """
                INSERT INTO bot_heartbeat (id, last_seen, bot_name, guild_count, latency_ms)
                VALUES (1, datetime('now', 'localtime'), ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    last_seen = excluded.last_seen,
                    bot_name = excluded.bot_name,
                    guild_count = excluded.guild_count,
                    latency_ms = excluded.latency_ms
                """,
                (str(self.user) if self.user else "Bot", len(self.guilds), latency_ms),
            )
            await db.commit()
        finally:
            await db.close()

    @heartbeat_loop.before_loop
    async def before_heartbeat(self):
        await self.wait_until_ready()

    @tasks.loop(seconds=3)
    async def task_worker_loop(self):
        db = await get_db()
        try:
            cur = await db.execute("SELECT * FROM bot_tasks WHERE status = 'pending' ORDER BY id ASC LIMIT 10")
            pending_tasks = [dict(r) for r in await cur.fetchall()]
        finally:
            await db.close()

        for task in pending_tasks:
            task_id = task["id"]
            guild = self.get_guild(task["guild_id"])
            status = "done"
            result_msg = "執行成功"
            try:
                payload = json.loads(task["payload"] or "{}")
                if not guild:
                    raise RuntimeError("機器人目前不在該伺服器內")

                t_type = task["task_type"]
                if t_type == "send_panel":
                    ch = guild.get_channel(int(payload["channel_id"]))
                    if not isinstance(ch, discord.TextChannel):
                        raise RuntimeError("找不到指定文字頻道")
                    embed = discord.Embed(
                        title=payload.get("title") or "📌 伺服器服務中心",
                        description=payload.get("description") or "請從下方選單選擇類別建立私人客服工單，或點擊按鈕填寫意見回饋表單。",
                        color=parse_hex_color(payload.get("color"), 0x5865F2),
                    )
                    await ch.send(embed=embed, view=SupportPanelView())
                    await log_operation(guild.id, "網頁後台", task["operator"], "遠端發送服務面板", f"於 #{ch.name} 發送開單與意見表單面板")

                elif t_type == "send_announcement":
                    ch = guild.get_channel(int(payload["channel_id"]))
                    if not isinstance(ch, discord.TextChannel):
                        raise RuntimeError("找不到指定文字頻道")
                    embed = discord.Embed(
                        title=payload.get("title") or "📢 伺服器公告",
                        description=payload.get("description") or "",
                        color=parse_hex_color(payload.get("color"), 0x5865F2),
                        timestamp=datetime.now(),
                    )
                    embed.set_footer(text=f"由 {task['operator']} 透過管理後台發布")
                    await ch.send(embed=embed)
                    await log_operation(guild.id, "網頁後台", task["operator"], "遠端發布公告", f"於 #{ch.name} 發布「{embed.title}」")

                elif t_type == "test_welcome":
                    settings = await get_guild_settings(guild.id)
                    ch_id = settings.get("welcome_channel_id")
                    ch = guild.get_channel(ch_id) if ch_id else None
                    if not isinstance(ch, discord.TextChannel):
                        raise RuntimeError("尚未設定歡迎頻道")
                    embed = build_welcome_embed(
                        member_mention="@測試成員",
                        member_name="測試成員",
                        avatar_url=guild.icon.url if guild.icon else None,
                        guild_name=guild.name,
                        member_count=guild.member_count or 1,
                        template=settings["welcome_msg"],
                        color_hex=settings["welcome_color"],
                        is_test=True,
                    )
                    await ch.send(embed=embed)
                    await log_operation(guild.id, "網頁後台", task["operator"], "發送測試歡迎訊息", f"發送至 #{ch.name}")

                elif t_type == "test_goodbye":
                    settings = await get_guild_settings(guild.id)
                    ch_id = settings.get("goodbye_channel_id")
                    ch = guild.get_channel(ch_id) if ch_id else None
                    if not isinstance(ch, discord.TextChannel):
                        raise RuntimeError("尚未設定退出頻道")
                    embed = build_goodbye_embed(
                        member_name="測試成員",
                        avatar_url=guild.icon.url if guild.icon else None,
                        guild_name=guild.name,
                        member_count=guild.member_count or 1,
                        template=settings["goodbye_msg"],
                        color_hex=settings["goodbye_color"],
                        is_test=True,
                    )
                    await ch.send(embed=embed)
                    await log_operation(guild.id, "網頁後台", task["operator"], "發送測試退出訊息", f"發送至 #{ch.name}")

                elif t_type == "dm_feedback_update":
                    user_id = int(payload["user_id"])
                    user = self.get_user(user_id) or await self.fetch_user(user_id)
                    embed = discord.Embed(
                        title=f"📬 你的意見回饋 #{payload['feedback_id']} 狀態已更新",
                        color=0x57F287 if payload["status"] == "已解決" else 0x5865F2,
                        timestamp=datetime.now(),
                    )
                    embed.add_field(name="伺服器", value=guild.name, inline=True)
                    embed.add_field(name="處理狀態", value=payload["status"], inline=True)
                    if payload.get("admin_note"):
                        embed.add_field(name="管理員回覆", value=payload["admin_note"], inline=False)
                    await user.send(embed=embed)
                    result_msg = f"已私訊通知 {user}"

                elif t_type == "close_vc":
                    vc_id = int(payload["channel_id"])
                    vc = guild.get_channel(vc_id)
                    if isinstance(vc, discord.VoiceChannel):
                        vc_name = vc.name
                        await vc.delete(reason=f"由 {task['operator']} 自網頁後台強制關閉")
                        await log_operation(guild.id, "網頁後台", task["operator"], "強制關閉語音房", f"關閉「{vc_name}」")
                    db_vc = await get_db()
                    try:
                        await db_vc.execute("DELETE FROM temp_voice_channels WHERE channel_id = ?", (vc_id,))
                        await db_vc.commit()
                    finally:
                        await db_vc.close()

                elif t_type == "close_ticket":
                    ch_id = int(payload["channel_id"])
                    ch = guild.get_channel(ch_id)
                    if isinstance(ch, discord.TextChannel):
                        ok, msg = await archive_and_close_ticket(guild, ch, task["operator"], self)
                        if not ok:
                            status = "failed"
                        result_msg = msg
                    else:
                        db_tk = await get_db()
                        try:
                            await db_tk.execute(
                                "UPDATE tickets SET status='已關閉', closed_at=datetime('now','localtime'), closed_by=? WHERE channel_id=?",
                                (task["operator"], ch_id),
                            )
                            await db_tk.commit()
                        finally:
                            await db_tk.close()
                        result_msg = "頻道已不存在，已同步標記關閉"
                else:
                    status = "failed"
                    result_msg = f"未知任務類型：{t_type}"

            except Exception as e:
                status = "failed"
                result_msg = str(e)[:200]

            db_upd = await get_db()
            try:
                await db_upd.execute(
                    "UPDATE bot_tasks SET status = ?, result_msg = ?, executed_at = datetime('now', 'localtime') WHERE id = ?",
                    (status, result_msg, task_id),
                )
                await db_upd.commit()
            finally:
                await db_upd.close()

    @task_worker_loop.before_loop
    async def before_worker(self):
        await self.wait_until_ready()


bot = MEE6CloneBot()


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        msg = "❌ 你沒有足夠的權限執行此指令（需要管理員權限）。"
    elif isinstance(error, app_commands.BotMissingPermissions):
        msg = "❌ 機器人缺少必要權限，請開啟 **管理者 (Administrator)** 權限。"
    elif isinstance(error, app_commands.CommandOnCooldown):
        msg = f"⏳ 指令冷卻中，請在 {error.retry_after:.1f} 秒後再試。"
    else:
        msg = f"⚠️ 指令執行失敗：`{error}`"

    if interaction.response.is_done():
        await interaction.followup.send(msg, ephemeral=True)
    else:
        await interaction.response.send_message(msg, ephemeral=True)


@bot.event
async def on_ready():
    print(f"✅ 機器人已上線：{bot.user} (ID: {bot.user.id})｜所在伺服器：{len(bot.guilds)}")
    db = await get_db()
    try:
        cur = await db.execute("SELECT channel_id, guild_id FROM temp_voice_channels")
        rows = await cur.fetchall()
        for row in rows:
            guild = bot.get_guild(row["guild_id"])
            vc = guild.get_channel(row["channel_id"]) if guild else None
            if not isinstance(vc, discord.VoiceChannel):
                await db.execute("DELETE FROM temp_voice_channels WHERE channel_id = ?", (row["channel_id"],))
            elif len(vc.members) == 0:
                try:
                    await vc.delete(reason="啟動清理空動態語音房")
                except discord.Forbidden:
                    pass
                await db.execute("DELETE FROM temp_voice_channels WHERE channel_id = ?", (row["channel_id"],))
        await db.commit()
    finally:
        await db.close()


# ----------------- 1. 歡迎與再見事件＋自動身分組 -----------------
@bot.event
async def on_member_join(member: discord.Member):
    settings = await get_guild_settings(member.guild.id)

    if settings.get("auto_role_id"):
        role = member.guild.get_role(settings["auto_role_id"])
        if role and role < member.guild.me.top_role:
            try:
                await member.add_roles(role, reason="新成員自動賦予身分組")
                await log_operation(member.guild.id, "系統事件", str(member), "自動賦予身分組", f"已賦予「{role.name}」")
            except discord.Forbidden:
                pass

    if settings.get("welcome_enabled") and settings.get("welcome_channel_id"):
        channel = member.guild.get_channel(settings["welcome_channel_id"])
        if isinstance(channel, discord.TextChannel):
            embed = build_welcome_embed(
                member_mention=member.mention,
                member_name=member.display_name,
                avatar_url=member.display_avatar.url,
                guild_name=member.guild.name,
                member_count=member.guild.member_count or len(member.guild.members),
                template=settings["welcome_msg"],
                color_hex=settings["welcome_color"],
            )
            try:
                await channel.send(embed=embed)
            except discord.Forbidden:
                pass


@bot.event
async def on_member_remove(member: discord.Member):
    settings = await get_guild_settings(member.guild.id)
    if settings.get("goodbye_enabled") and settings.get("goodbye_channel_id"):
        channel = member.guild.get_channel(settings["goodbye_channel_id"])
        if isinstance(channel, discord.TextChannel):
            embed = build_goodbye_embed(
                member_name=member.display_name,
                avatar_url=member.display_avatar.url,
                guild_name=member.guild.name,
                member_count=member.guild.member_count or len(member.guild.members),
                template=settings["goodbye_msg"],
                color_hex=settings["goodbye_color"],
            )
            try:
                await channel.send(embed=embed)
            except discord.Forbidden:
                pass


# ----------------- 2. AI 聊天監聽（結構化多輪記憶＋圖片辨識＋冷卻＋用量記錄） -----------------
@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return
    if message.type not in (discord.MessageType.default, discord.MessageType.reply):
        return

    settings = await get_guild_settings(message.guild.id)
    if not settings.get("ai_enabled", 1):
        await bot.process_commands(message)
        return

    ai_channel_id = settings.get("ai_channel_id")
    is_ai_channel = ai_channel_id is not None and message.channel.id == ai_channel_id
    is_mentioned = bot.user in message.mentions

    if is_ai_channel or is_mentioned:
        clean_prompt = (
            message.content.replace(f"<@{bot.user.id}>", "")
            .replace(f"<@!{bot.user.id}>", "")
            .strip()
        )
        image_attachments = [
            att for att in message.attachments
            if (att.content_type or "").startswith("image/") and att.size <= MAX_IMAGE_BYTES
        ][:3]

        if not clean_prompt and not image_attachments:
            if is_mentioned and not is_ai_channel:
                await message.reply("找我有什麼事嗎？在標註我時輸入文字或附上圖片即可對話！")
            return

        cooldown_sec = int(settings.get("ai_cooldown_sec", 3))
        if cooldown_sec > 0:
            key = (message.guild.id, message.author.id)
            now = time.monotonic()
            last_used = ai_cooldowns.get(key, 0.0)
            if now - last_used < cooldown_sec:
                wait_s = cooldown_sec - (now - last_used)
                await message.reply(f"⏳ 講太快囉，請等 {wait_s:.1f} 秒後再發問。", delete_after=4)
                return
            ai_cooldowns[key] = now

        image_parts: list[types.Part] = []
        for att in image_attachments:
            try:
                data = await att.read()
                image_parts.append(types.Part.from_bytes(data=data, mime_type=att.content_type or "image/png"))
            except Exception:
                pass

        mem_turns = max(1, min(20, int(settings.get("ai_memory_turns", 8))))
        db = await get_db()
        try:
            cur = await db.execute(
                """
                SELECT user_name, role, content FROM ai_chat_history
                WHERE channel_id = ? ORDER BY id DESC LIMIT ?
                """,
                (message.channel.id, mem_turns * 2),
            )
            history_rows = [dict(r) for r in reversed(await cur.fetchall())]
        finally:
            await db.close()

        model_name = (settings.get("ai_model") or DEFAULT_GEMINI_MODEL).strip()
        temperature = float(settings.get("ai_temperature", 0.7))
        sys_prompt = settings.get("ai_system_prompt") or DEFAULT_SETTINGS["ai_system_prompt"]

        contents = build_gemini_contents(history_rows, message.author.display_name, clean_prompt, image_parts)
        t0 = time.monotonic()
        success = 1

        async with message.channel.typing():
            try:
                response = await gemini_client.aio.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=sys_prompt,
                        temperature=temperature,
                        max_output_tokens=1500,
                    ),
                )
                reply_text = (response.text or "（AI 沒有產生文字內容）").strip()
            except Exception as e:
                success = 0
                latency_ms = int((time.monotonic() - t0) * 1000)
                db_err = await get_db()
                try:
                    await db_err.execute(
                        """
                        INSERT INTO ai_usage_logs (guild_id, channel_id, user_id, model, has_image, latency_ms, success, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, 0, datetime('now', 'localtime'))
                        """,
                        (message.guild.id, message.channel.id, message.author.id, model_name, int(bool(image_parts)), latency_ms),
                    )
                    await db_err.commit()
                finally:
                    await db_err.close()
                await message.reply(f"⚠️ AI 回覆時發生錯誤：`{e}`")
                return

        latency_ms = int((time.monotonic() - t0) * 1000)
        stored_user_text = clean_prompt if clean_prompt else "[傳送了圖片]"
        if image_parts and clean_prompt:
            stored_user_text = f"{clean_prompt} [含 {len(image_parts)} 張圖片]"

        db_save = await get_db()
        try:
            await db_save.execute(
                """
                INSERT INTO ai_chat_history (guild_id, channel_id, user_id, user_name, role, content, created_at)
                VALUES (?, ?, ?, ?, 'user', ?, datetime('now', 'localtime'))
                """,
                (message.guild.id, message.channel.id, message.author.id, message.author.display_name, stored_user_text[:1500]),
            )
            await db_save.execute(
                """
                INSERT INTO ai_chat_history (guild_id, channel_id, user_id, user_name, role, content, created_at)
                VALUES (?, ?, ?, ?, 'model', ?, datetime('now', 'localtime'))
                """,
                (message.guild.id, message.channel.id, bot.user.id, bot.user.display_name, reply_text[:2000]),
            )
            await db_save.execute(
                """
                INSERT INTO ai_usage_logs (guild_id, channel_id, user_id, model, has_image, latency_ms, success, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now', 'localtime'))
                """,
                (message.guild.id, message.channel.id, message.author.id, model_name, int(bool(image_parts)), latency_ms, success),
            )
            await db_save.commit()
        finally:
            await db_save.close()

        for i, chunk in enumerate(split_discord_message(reply_text, 1900)):
            if i == 0:
                await message.reply(chunk)
            else:
                await message.channel.send(chunk)

    await bot.process_commands(message)


# ----------------- 3. 動態語音頻道管理（持久化＋自動發送控制面板） -----------------
@bot.event
async def on_voice_state_update(
    member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
):
    if before.channel:
        db = await get_db()
        try:
            cur = await db.execute("SELECT channel_id FROM temp_voice_channels WHERE channel_id = ?", (before.channel.id,))
            is_temp = await cur.fetchone()
        finally:
            await db.close()

        if is_temp and len(before.channel.members) == 0:
            vc_name = before.channel.name
            try:
                await before.channel.delete(reason="動態語音房無人使用，自動清理")
            except discord.Forbidden:
                pass
            db_del = await get_db()
            try:
                await db_del.execute("DELETE FROM temp_voice_channels WHERE channel_id = ?", (before.channel.id,))
                await db_del.commit()
            finally:
                await db_del.close()
            await log_operation(member.guild.id, "系統事件", "System", "清理空語音房", f"「{vc_name}」已無人使用，自動刪除")

    if after.channel:
        settings = await get_guild_settings(member.guild.id)
        if not settings.get("voice_enabled", 1):
            return
        if settings.get("voice_hub_id") == after.channel.id:
            vc_name = safe_format(
                settings.get("voice_name_template") or "🔊 {name} 的語音室",
                user=member.display_name,
                name=member.display_name,
            )[:95]
            default_limit = int(settings.get("voice_default_limit") or 0)
            overwrites = {
                member.guild.me: discord.PermissionOverwrite(view_channel=True, connect=True, manage_channels=True, move_members=True, send_messages=True),
                member: discord.PermissionOverwrite(view_channel=True, connect=True, speak=True, manage_channels=True, move_members=True),
            }
            try:
                new_vc = await member.guild.create_voice_channel(
                    name=vc_name,
                    category=after.channel.category,
                    user_limit=default_limit,
                    overwrites=overwrites,
                )
                db_ins = await get_db()
                try:
                    await db_ins.execute(
                        """
                        INSERT INTO temp_voice_channels (channel_id, guild_id, owner_id, owner_name, is_locked, is_hidden, created_at)
                        VALUES (?, ?, ?, ?, 0, 0, datetime('now', 'localtime'))
                        """,
                        (new_vc.id, member.guild.id, member.id, str(member)),
                    )
                    await db_ins.commit()
                finally:
                    await db_ins.close()

                await member.move_to(new_vc)
                await log_operation(member.guild.id, "系統事件", str(member), "建立動態語音房", f"自動建立「{new_vc.name}」")

                panel = discord.Embed(
                    title="🎛️ 動態語音房控制面板",
                    description=f"房主：{member.mention}\n使用下方按鈕即時上鎖、隱藏、調整人數上限或變更房名；無人使用後房間將自動清除。",
                    color=discord.Color.blurple(),
                )
                try:
                    await new_vc.send(embed=panel, view=VoiceControlView())
                except (discord.Forbidden, discord.HTTPException):
                    pass
            except discord.Forbidden:
                print(f"[權限錯誤] 無法為 {member} 建立動態語音房，請確認機器人具備管理者權限。")


# ================= 斜線指令 =================
@bot.tree.command(name="setup_welcome", description="設定新成員進入的歡迎訊息頻道")
@app_commands.checks.has_permissions(administrator=True)
async def setup_welcome(interaction: discord.Interaction, channel: discord.TextChannel):
    await update_guild_settings(interaction.guild_id, {"welcome_channel_id": channel.id, "welcome_enabled": 1})
    await log_operation(interaction.guild_id, "Discord指令", str(interaction.user), "設定歡迎頻道", f"設為 #{channel.name}")
    await interaction.response.send_message(f"✅ 已將進入歡迎頻道設為 {channel.mention}", ephemeral=True)


@bot.tree.command(name="setup_goodbye", description="設定成員離開的再見訊息頻道")
@app_commands.checks.has_permissions(administrator=True)
async def setup_goodbye(interaction: discord.Interaction, channel: discord.TextChannel):
    await update_guild_settings(interaction.guild_id, {"goodbye_channel_id": channel.id, "goodbye_enabled": 1})
    await log_operation(interaction.guild_id, "Discord指令", str(interaction.user), "設定退出頻道", f"設為 #{channel.name}")
    await interaction.response.send_message(f"✅ 已將成員離開頻道設為 {channel.mention}", ephemeral=True)


@bot.tree.command(name="setup_voice_hub", description="設定自動建立語音房的母頻道")
@app_commands.checks.has_permissions(administrator=True)
async def setup_voice_hub(interaction: discord.Interaction, channel: discord.VoiceChannel):
    await update_guild_settings(interaction.guild_id, {"voice_hub_id": channel.id, "voice_enabled": 1})
    await log_operation(interaction.guild_id, "Discord指令", str(interaction.user), "設定語音母頻道", f"設為「{channel.name}」")
    await interaction.response.send_message(f"✅ 已將動態語音建立中心設為 **{channel.name}**！", ephemeral=True)


@bot.tree.command(name="setup_ai_channel", description="設定專屬 AI 聊天母頻道（免標註自動回覆＋支援圖片）")
@app_commands.checks.has_permissions(administrator=True)
async def setup_ai_channel(interaction: discord.Interaction, channel: discord.TextChannel):
    await update_guild_settings(interaction.guild_id, {"ai_channel_id": channel.id, "ai_enabled": 1})
    await log_operation(interaction.guild_id, "Discord指令", str(interaction.user), "設定 AI 聊天頻道", f"設為 #{channel.name}")
    await interaction.response.send_message(f"✅ 已將 {channel.mention} 設為 **AI 聊天母頻道**！", ephemeral=True)


@bot.tree.command(name="ai_persona", description="快速修改 AI 系統提示詞（人設）")
@app_commands.checks.has_permissions(administrator=True)
async def ai_persona(interaction: discord.Interaction, prompt: str):
    await update_guild_settings(interaction.guild_id, {"ai_system_prompt": prompt})
    await log_operation(interaction.guild_id, "Discord指令", str(interaction.user), "修改 AI 人設", prompt[:80])
    await interaction.response.send_message("✅ AI 系統提示詞已更新並即時生效！", ephemeral=True)


@bot.tree.command(name="ai_clear", description="清除目前頻道的 AI 對話記憶")
@app_commands.checks.has_permissions(manage_messages=True)
async def ai_clear(interaction: discord.Interaction):
    db = await get_db()
    try:
        cur = await db.execute("DELETE FROM ai_chat_history WHERE channel_id = ?", (interaction.channel_id,))
        deleted = cur.rowcount
        await db.commit()
    finally:
        await db.close()
    await log_operation(interaction.guild_id, "Discord指令", str(interaction.user), "清除 AI 對話記憶", f"清除 #{interaction.channel.name} 共 {deleted} 則記憶")
    await interaction.response.send_message(f"🧹 已清除本頻道共 **{deleted}** 則 AI 對話記憶！", ephemeral=True)


@bot.tree.command(name="send_panel", description="發送開單類別選單與意見回饋表單互動面板")
@app_commands.checks.has_permissions(administrator=True)
async def send_panel(interaction: discord.Interaction):
    embed = discord.Embed(
        title="📌 伺服器服務中心",
        description="請從下方選單選擇工單類別以建立私人客服頻道，或點擊按鈕填寫意見回饋表單。",
        color=discord.Color.blurple(),
    )
    await interaction.channel.send(embed=embed, view=SupportPanelView())
    await log_operation(interaction.guild_id, "Discord指令", str(interaction.user), "發送服務面板", f"於 #{interaction.channel.name} 發送面板")
    await interaction.response.send_message("✅ 互動面板已發送！", ephemeral=True)


@bot.tree.command(name="vc_limit", description="設定目前所在動態語音房的人數上限（0 為無限制）")
async def vc_limit(interaction: discord.Interaction, limit: app_commands.Range[int, 0, 99]):
    voice = interaction.user.voice
    if not voice or not voice.channel:
        await interaction.response.send_message("❌ 請先加入你的動態語音房。", ephemeral=True)
        return
    db = await get_db()
    try:
        cur = await db.execute("SELECT owner_id FROM temp_voice_channels WHERE channel_id = ?", (voice.channel.id,))
        row = await cur.fetchone()
    finally:
        await db.close()
    if not row:
        await interaction.response.send_message("❌ 你目前不在系統建立的動態語音房內。", ephemeral=True)
        return
    if row["owner_id"] != interaction.user.id and not interaction.user.guild_permissions.manage_channels:
        await interaction.response.send_message("❌ 僅房主或管理員可修改人數上限。", ephemeral=True)
        return
    await voice.channel.edit(user_limit=limit)
    await log_operation(interaction.guild_id, "Discord指令", str(interaction.user), "調整語音房人數", f"「{voice.channel.name}」設為 {limit} 人")
    await interaction.response.send_message(f"✅ 已將語音房人數上限調整為 **{limit}** 人。", ephemeral=True)


@bot.tree.command(name="bot_status", description="查看機器人連線延遲與系統狀態")
async def bot_status(interaction: discord.Interaction):
    settings = await get_guild_settings(interaction.guild_id)
    db = await get_db()
    try:
        vc_cnt = (await (await db.execute("SELECT COUNT(*) FROM temp_voice_channels WHERE guild_id = ?", (interaction.guild_id,))).fetchone())[0]
        tk_cnt = (await (await db.execute("SELECT COUNT(*) FROM tickets WHERE guild_id = ? AND status = '開啟中'", (interaction.guild_id,))).fetchone())[0]
        fb_cnt = (await (await db.execute("SELECT COUNT(*) FROM feedback_logs WHERE guild_id = ? AND status = '待處理'", (interaction.guild_id,))).fetchone())[0]
    finally:
        await db.close()

    ping_text = f"{int(bot.latency * 1000)} ms" if math.isfinite(bot.latency) else "連線中..."
    embed = discord.Embed(title="📊 系統運作狀態", color=discord.Color.blurple(), timestamp=datetime.now())
    embed.add_field(name="延遲 (Ping)", value=ping_text, inline=True)
    embed.add_field(name="AI 模型", value=f"`{settings['ai_model']}`", inline=True)
    embed.add_field(name="進行中動態語音房", value=f"{vc_cnt} 間", inline=True)
    embed.add_field(name="開啟中客服工單", value=f"{tk_cnt} 件", inline=True)
    embed.add_field(name="待處理意見回饋", value=f"{fb_cnt} 筆", inline=True)
    embed.add_field(name="資料庫", value="SQLite (WAL 模式)", inline=True)
    await interaction.response.send_message(embed=embed, ephemeral=True)


bot.run(DISCORD_TOKEN)
