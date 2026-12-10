import asyncio
import json
import logging
import os
import re
import discord
from discord import app_commands
from discord.ext import commands
from google.genai import types
import config

log = logging.getLogger("watcher")

# --- Groq watcher (ưu tiên) ---
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GROQ_BASE_URL = os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1")
GROQ_MODEL_ID = os.getenv("GROQ_WATCHER_MODEL", "openai/gpt-oss-120b")

# Fallback Gemma 4 trên Google AI Studio (nếu không có GROQ_API_KEY)
GEMMA_MODEL_ID = "gemma-4-26b-a4b-it"

# Dict lưu trạng thái Watcher theo channel_id - mặc định tắt (False)
watcher_status: dict[int, bool] = {}

# Mute per channel+user khi user bảo "đừng rep t" -> bot rep "ok k rep" 1 lần rồi im
# key: (channel_id, user_id) -> True
watcher_muted: set[tuple[int, int]] = set()

_MUTE_PAT = re.compile(r"đừng\s*rep|đừng\s*trả\s*lời|im\s*đi|câm\s*mồm|câm\s*đi|đừng\s*nói\s*nữa|stop\s*rep", re.IGNORECASE)
_UNMUTE_PAT = re.compile(r"rep\s*đi|rep\s*lại|rep\s*tiếp|nói\s*lại\s*đi|được\s*rep\s*rồi", re.IGNORECASE)

# Regex để trích JSON từ response Gemma (hỗ trợ ```json block)
_JSON_RE = re.compile(r"\{[^{}]*\"should_reply\"[^{}]*\}", re.IGNORECASE | re.DOTALL)


def _extract_json(raw: str) -> dict | None:
    """Trích JSON đầu tiên chứa should_reply từ raw text của Gemma."""
    if not raw:
        return None
    # Thử parse trực tiếp nếu raw là JSON thuần
    raw_stripped = raw.strip()
    # Loại bỏ code block ```json ... ```
    if "```" in raw_stripped:
        # Lấy nội dung trong ```json ... ``` hoặc ``` ... ```
        m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw_stripped, re.IGNORECASE | re.DOTALL)
        if m:
            raw_stripped = m.group(1).strip()
    try:
        obj = json.loads(raw_stripped)
        if isinstance(obj, dict) and "should_reply" in obj:
            return obj
    except:
        pass
    # Fallback: tìm regex JSON
    for m in _JSON_RE.finditer(raw):
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict) and "should_reply" in obj:
                return obj
        except:
            continue
    # Thử tìm bất kỳ JSON object nào
    try:
        # Tìm block { ... } đầu tiên
        m2 = re.search(r"\{.*\}", raw, re.DOTALL)
        if m2:
            obj = json.loads(m2.group(0))
            if isinstance(obj, dict):
                return obj
    except:
        pass
    return None


def _build_selector_prompt(text: str, guild_chars: dict) -> str:
    """Build prompt chung cho cả Groq và Gemma."""
    if guild_chars:
        char_lines = []
        for role_id_str, c in guild_chars.items():
            short_prompt = (c.get("system_prompt") or "")[:150].replace("\n", " ").strip()
            if len(c.get("system_prompt", "")) > 150:
                short_prompt += "..."
            char_lines.append(f'- ID:{role_id_str} | Tên:"{c.get("name","")}" | Prompt:{short_prompt}')
        character_list_str = "\n".join(char_lines)
    else:
        character_list_str = "(Hiện chưa có character custom nào - chỉ có DEFAULT)"
    return (
        "Bạn là hệ thống Character Selector cho Discord bot.\n"
        "Nhiệm vụ: Phân tích tin nhắn Discord và quyết định:\n"
        "1) User có đang muốn nói chuyện / gọi / hỏi bot hoặc 1 character không? (chat giữa user với nhau thì false)\n"
        "2) Nếu có, chọn character phù hợp nhất để trả lời.\n\n"
        f"Danh sách character trong server:\n{character_list_str}\n"
        f'- DEFAULT: GenA-Bot (bot chính, vibe GenZ nhây, teencode)\n\n'
        f'Tin nhắn cần phân tích: "{text.strip()[:500]}"\n\n'
        "Quy tắc chọn:\n"
        "- Nếu tin nhắn nhắc tên character cụ thể (VD: Miku, Rem...) -> chọn ID của character đó\n"
        "- Nếu chung chung / không rõ / hỏi bot -> chọn \"DEFAULT\"\n"
        "- Nếu là chat giữa user với nhau, không gọi bot -> should_reply=false\n"
        "- Vibe/hài hước: nếu tin nhắn hợp vibe 1 character (vd tsundere, yandere...) có thể chọn character đó cho thú vị, nhưng ưu tiên nhắc tên trực tiếp\n\n"
        "CHỈ trả về JSON duy nhất, không giải thích, không markdown, format chính xác:\n"
        '{"should_reply": true/false, "character_id": "ROLE_ID hoặc DEFAULT hoặc null"}\n'
        "Ví dụ: {\"should_reply\": true, \"character_id\": \"123456789\"} hoặc {\"should_reply\": false, \"character_id\": null} hoặc {\"should_reply\": true, \"character_id\": \"DEFAULT\"}"
    )


async def _call_groq_selector(prompt: str) -> str:
    """Gọi Groq OpenAI-compatible API. Trả về raw text. Dùng shared session (tối ưu)."""
    if not GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY chưa set")
    payload = {
        "model": GROQ_MODEL_ID,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "max_tokens": 200,
        "response_format": {"type": "json_object"},
    }
    session = await config.get_http_session()
    async with session.post(
        f"{GROQ_BASE_URL}/chat/completions",
        headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
        json=payload,
    ) as resp:
        data = await resp.json()
        if resp.status != 200:
            raise RuntimeError(f"Groq API {resp.status}: {data}")
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError(f"Groq empty choices: {data}")
        content = choices[0].get("message", {}).get("content") or ""
        return content


async def select_character_with_gemma3(text: str, guild_id: int) -> tuple[bool, dict | None]:
    """Dùng Groq gpt-oss-120b (ưu tiên) fallback Gemma 4 26B để quyết định có reply không và chọn character nào.

    Returns:
        (should_reply: bool, character: dict|None)
        - should_reply False -> không reply
        - should_reply True, character None -> reply bằng GenA-Bot mặc định
        - should_reply True, character dict -> reply bằng webhook character đó
    """
    if not text or not text.strip():
        return False, None
    try:
        guild_chars = config.get_guild_characters(guild_id) if guild_id else {}
        selector_prompt = _build_selector_prompt(text, guild_chars)

        raw = ""
        _elapsed = 0
        import time
        _t0 = time.time()
        # Ưu tiên Groq nếu có key
        if GROQ_API_KEY:
            try:
                log.debug("Gọi Groq %s selector | guild=%s | chars=%s | text=%r", GROQ_MODEL_ID, guild_id, len(guild_chars), text[:80])
                raw = await asyncio.wait_for(_call_groq_selector(selector_prompt), timeout=8.0)
                _elapsed = time.time() - _t0
                log.debug("Groq raw (%.2fs): %r", _elapsed, raw[:400])
            except Exception as e_groq:
                log.warning("⚠️ [Watcher] Groq lỗi, fallback Gemma: %s", e_groq)
                # Fallback Gemma
                cfg = types.GenerateContentConfig(temperature=0.0, max_output_tokens=512)
                _t0 = time.time()
                log.debug("Fallback Gemma 4 selector | guild=%s", guild_id)
                response = await asyncio.wait_for(
                    config._async_client.models.generate_content(model=GEMMA_MODEL_ID, contents=[selector_prompt], config=cfg),
                    timeout=15.0,
                )
                _elapsed = time.time() - _t0
                raw = config.config.extract_response_text(response) if hasattr(config.config, "extract_response_text") else (getattr(response, "text", "") or "")
                if not raw:
                    try:
                        raw = response.text or ""
                    except Exception:
                        raw = ""
                log.debug("Gemma fallback raw (%.2fs): %r", _elapsed, raw[:400])
        else:
            # Không có Groq key -> dùng Gemma
            cfg = types.GenerateContentConfig(temperature=0.0, max_output_tokens=512)
            log.debug("Gọi Gemma 4 selector (không có GROQ_API_KEY) | guild=%s | chars=%s | text=%r", guild_id, len(guild_chars), text[:80])
            response = await asyncio.wait_for(
                config._async_client.models.generate_content(model=GEMMA_MODEL_ID, contents=[selector_prompt], config=cfg),
                timeout=15.0,
            )
            _elapsed = time.time() - _t0
            raw = config.config.extract_response_text(response) if hasattr(config.config, "extract_response_text") else (getattr(response, "text", "") or "")
            if not raw:
                try:
                    raw = response.text or ""
                except Exception:
                    raw = ""
            log.debug("Gemma raw (%.2fs): %r", _elapsed, raw[:400])

        obj = _extract_json(raw)
        if not obj:
            # Fallback: nếu không parse được JSON, thử logic cũ true/false
            normalized = raw.strip().lower()
            if "true" in normalized and "false" not in normalized:
                # Không xác định được character -> default
                log.warning("[Selector] không parse JSON, fallback true/DEFAULT, raw: %s", raw[:100])
                return True, None
            log.warning("[Selector] không parse được JSON, coi như false. raw: %s", raw[:200])
            return False, None

        should_reply = bool(obj.get("should_reply"))
        if not should_reply:
            return False, None

        char_id_raw = obj.get("character_id")
        if char_id_raw is None:
            return True, None
        char_id_str = str(char_id_raw).strip()
        if not char_id_str or char_id_str.lower() in ("null", "none", "default", "gena-bot", "genabot"):
            return True, None

        # Tìm character trong guild
        # Cho phép Gemma trả về tên thay vì ID -> thử match tên
        char_data = guild_chars.get(char_id_str)
        if char_data:
            return True, char_data
        # Thử match theo tên (case-insensitive)
        for c in guild_chars.values():
            if c["name"].lower() == char_id_str.lower():
                return True, c
        # Thử match chứa
        for c in guild_chars.values():
            if char_id_str.lower() in c["name"].lower() or c["name"].lower() in char_id_str.lower():
                return True, c

        # ID không tồn tại -> fallback DEFAULT để vẫn reply
        log.warning("[Selector] character_id %s không tồn tại, fallback DEFAULT", char_id_str)
        return True, None

    except asyncio.TimeoutError:
        log.warning("[Selector] timeout với text: %s | chars=%s -> fallback check keyword 'bot ơi'", text[:80], len(guild_chars))
        # Fallback: nếu timeout mà tin nhắn chứa từ khóa gọi bot thì vẫn rep DEFAULT để không im lặng
        low = text.lower()
        if any(k in low for k in ["bot ơi", "bot oi", "ê bot", "gena", "gema", "bot " ]):
            log.info("🔁 [Watcher Fallback] timeout nhưng chứa keyword bot -> cho rep DEFAULT")
            return True, None
        return False, None
    except Exception as e:
        log.error("[Selector] lỗi: %s", e, exc_info=True)
        # Fallback tương tự nếu lỗi bất ngờ mà có keyword bot
        low = text.lower() if text else ""
        if any(k in low for k in ["bot ơi", "bot oi"]):
            return True, None
        return False, None


# Giữ hàm cũ để backward compat (không dùng nữa nhưng để tránh break nếu chỗ khác import)
async def check_intent_with_gemma3(text: str) -> bool:
    should, _ = await select_character_with_gemma3(text, 0)
    return should


async def _get_or_create_webhook(channel, bot_user) -> discord.Webhook | None:
    """Tạo/tái sử dụng webhook cho character - hỗ trợ Thread (dùng parent)."""
    target_channel = channel.parent if isinstance(channel, discord.Thread) and channel.parent else channel
    if not hasattr(target_channel, 'webhooks') or not hasattr(target_channel, 'create_webhook'):
        return None
    try:
        if not target_channel.permissions_for(target_channel.guild.me).manage_webhooks:
            return None
    except Exception:
        pass
    try:
        webhooks = await target_channel.webhooks()
        for wh in webhooks:
            if wh.user and wh.user.id == bot_user.id:
                return wh
            if wh.name == "GenA-Character":
                return wh
        wh = await target_channel.create_webhook(name="GenA-Character", reason="Watcher character selector")
        return wh
    except Exception as e:
        log.warning("webhook lỗi: %s", e)
        return None


class Watcher(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    # ---- Slash Command /watcher ----
    @app_commands.command(name="watcher", description="Bật/tắt Watcher Mode - Groq gpt-oss-120b tự chọn character")
    async def watcher(self, interaction: discord.Interaction):
        if not interaction.guild:
            await interaction.response.send_message("❌ Lệnh chỉ dùng trong server!", ephemeral=True)
            return
        channel_id = interaction.channel.id
        current = watcher_status.get(channel_id, False)
        new_state = not current
        watcher_status[channel_id] = new_state

        status_text = "🟢 **BẬT**" if new_state else "🔴 **TẮT**"
        desc = f"Watcher Mode đã {status_text} cho <#{channel_id}>"
        if new_state:
            guild_chars = config.get_guild_characters(interaction.guild.id)
            if guild_chars:
                char_names = ", ".join([f"`{c['name']}`" for c in guild_chars.values()])
                model_name = GROQ_MODEL_ID if GROQ_API_KEY else GEMMA_MODEL_ID
                desc += f"\nBot sẽ dùng **{model_name}** để tự chọn character phù hợp khi không mention.\n**Characters:** {char_names}\n+ `DEFAULT` (GenA-Bot)"
            else:
                model_name = GROQ_MODEL_ID if GROQ_API_KEY else GEMMA_MODEL_ID
                desc += f"\nBot sẽ dùng **{model_name}** để nhận diện ý định chat khi không mention.\n(Chưa có character custom - sẽ rep bằng GenA-Bot)"
            desc += "\n*Gemma sẽ chọn character thú vị nhất dựa trên nội dung tin nhắn* ✨"
        else:
            desc += "\nBot chỉ trả lời khi được @mention trực tiếp."

        embed = discord.Embed(
            title="👁️ Watcher Mode",
            description=desc,
            color=0x00F0FF if new_state else 0xFF0040,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    # ---- Event on_message ----
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        # 1. Bỏ qua bot (tránh loop vô tận)
        if message.author.bot:
            return

        # Chỉ xử lý trong guild text channel / thread có thể reply
        if not message.guild:
            return
        # Tôn trọng chat_enabled (global + guild)
        if not config.config.is_chat_enabled:
            return
        gs_check = config.GUILD_SETTINGS.get(str(message.guild.id), {})
        if gs_check.get("chat_enabled") is False:
            return

        should_reply = False
        selected_character: dict | None = None

        _watcher_enabled = watcher_status.get(message.channel.id, False)
        _mentions_bot = self.bot.user in message.mentions if self.bot.user else False
        log.debug("on_message guild=%s channel=%s watcher=%s content=%r mentions_bot=%s", message.guild.id, message.channel.id, _watcher_enabled, message.content[:100], _mentions_bot)

        # FIX double-rep: Khi mention bot, để event.py (handler chính) rep 1 lần, watcher bỏ qua để tránh rep 2 lần
        if _mentions_bot:
            log.debug("Mention bot -> bỏ qua watcher (nhường event.py, tránh double)")
            return
        # Trường hợp duy nhất watcher xử lý: Watcher BẬT và KHÔNG mention -> qua AI selector
        if _watcher_enabled:
            content = message.content or ""
            # --- MUTE LOGIC: "bot ơi đừng rep t" -> rep "ok k rep" 1 lần rồi im ---
            low = content.lower()
            mute_key = (message.channel.id, message.author.id)
            if _MUTE_PAT.search(low):
                if mute_key not in watcher_muted:
                    watcher_muted.add(mute_key)
                    log.info("🔇 User %s mute tại #%s do: %r", message.author, message.channel.id, content[:80])
                    try:
                        await message.reply("ok k rep 🥀", mention_author=False)
                    except Exception as e:
                        log.warning("mute ack fail: %s", e)
                return
            if _UNMUTE_PAT.search(low) and mute_key in watcher_muted:
                watcher_muted.remove(mute_key)
                log.info("🔊 User %s unmute tại #%s", message.author, message.channel.id)
                try:
                    await message.reply("ok rep lại nè 🥀", mention_author=False)
                except:
                    pass
                return
            # Nếu đã mute trước đó -> im lặng, không gọi AI
            if mute_key in watcher_muted:
                log.debug("Bỏ qua do user đã mute: %r", content[:60])
                return
            if content.strip():
                log.debug("Watcher BẬT -> gọi AI selector...")
                should_reply, selected_character = await select_character_with_gemma3(content, message.guild.id)
                if should_reply and selected_character:
                    log.info("👁️ Selector chọn character: %s (%s) cho: %s", selected_character['name'], selected_character['role_id'], content[:80])
                elif should_reply:
                    log.info("👁️ Selector chọn DEFAULT (GenA-Bot) cho: %s", content[:80])
                else:
                    log.debug("Selector quyết định KHÔNG rep cho: %s", content[:80])
                    return
            else:
                log.debug("Bỏ qua do content rỗng/attachment")
                return
        else:
            return

        if not should_reply:
            return

        # Thực thi phản hồi - phân nhánh character vs default
        try:
            async with message.channel.typing():
                guild_id = str(message.guild.id)
                gs = config.GUILD_SETTINGS.get(guild_id, {})
                g_max = gs.get("max_tokens", config.DEFAULT_MAX_TOKENS)
                g_temp = gs.get("temperature", config.DEFAULT_TEMPERATURE)
                model = config.get_model_for_guild(g_max, g_temp, guild_id)

                # Chuẩn bị prompt + attachments
                image_parts = []
                for att in message.attachments:
                    if att.content_type and att.content_type.startswith("image/") and att.size <= 5 * 1024 * 1024:
                        try:
                            data = await att.read()
                            image_parts.append({"mime_type": att.content_type, "data": data})
                        except Exception:
                            pass

                # === NHÁNH 1: Có character được chọn -> webhook style (tự do emoji/phong cách) ===
                if selected_character:
                    system_instruction = (
                        f"Bạn là Character \"{selected_character['name']}\" trong Discord server.\n"
                        f"System Prompt của bạn (TUÂN THỦ TUYỆT ĐỐI, được tự do emoji/phong cách theo prompt này):\n{selected_character['system_prompt']}\n\n"
                        f"⚠️ Bạn là webhook phụ được Watcher gọi, KHÔNG bị giới hạn 8 emoji như GenA-Bot chính. Hãy tự do dùng mọi emoji, slang, phong cách đúng như system prompt đã cho.\n"
                        f"{config.META_ROLEPLAY_PROMPT}"
                    )
                    # GIF instruction nếu bật
                    if config.GIPHY_ENABLED and gs.get("send_gif", True):
                        gif_instr = ""
                        # reuse logic từ event.py
                        try:
                            from event import _get_gif_instruction
                            gif_instr = _get_gif_instruction()
                        except:
                            gif_instr = ""
                        if gif_instr and "GIF" not in system_instruction:
                            system_instruction += "\n" + gif_instr

                    clean_content = message.content or ""
                    # Xóa mention bot nếu có lẫn
                    clean_content = config.strip_bot_mention(clean_content, self.bot.user.id if self.bot.user else None).strip()
                    if not clean_content and not image_parts:
                        clean_content = "Chào"

                    # Lấy channel context ngắn gọn (tùy chọn, để thú vị hơn)
                    try:
                        from event import get_channel_context
                        channel_context = get_channel_context(message.channel.id, max_messages=8)
                    except:
                        channel_context = ""

                    prompt_parts = [system_instruction]
                    if channel_context:
                        prompt_parts.append("\n--- LỊCH SỬ CHAT GẦN ĐÂY ---\n" + channel_context)
                    prompt_parts.append(f"\n--- TIN NHẮN CỦA {message.author.display_name}: ---\n{clean_content}")
                    prompt_parts.append("\nTrả lời ngắn gọn, đúng tính cách character đã giao, thú vị, GenZ nếu hợp.")
                    if image_parts:
                        prompt_parts.extend(image_parts)

                    response = await asyncio.wait_for(model.generate_content_async(prompt_parts), timeout=45)
                    reply_text = config.config.extract_response_text(response)
                    if not reply_text:
                        reply_text = "T bị lag xíu, nói lại đi 🥀"
                    reply_text = reply_text[:2000].strip()

                    # Xử lý GIF tương tự event
                    gif_urls = []
                    try:
                        from event import extract_gif_requests
                        if config.GIPHY_ENABLED and gs.get("send_gif", True):
                            clean_text, gif_queries = extract_gif_requests(reply_text)
                            if gif_queries:
                                for search_term, limit in gif_queries:
                                    try:
                                        urls = await asyncio.to_thread(config.search_gifs, search_term, limit)
                                        if urls:
                                            gif_urls.extend(urls)
                                    except Exception as e:
                                        log.warning("GIF lỗi: %s", e)
                                reply_text = clean_text.strip()[:2000] if clean_text.strip() else reply_text
                    except Exception:
                        pass

                    # Gửi qua webhook
                    webhook = await _get_or_create_webhook(message.channel, self.bot.user)
                    if webhook is None:
                        # Fallback embed nếu không có quyền webhook
                        embed = discord.Embed(color=0x00F0FF, description=reply_text)
                        embed.set_author(name=selected_character["name"], icon_url=selected_character.get("avatar_url") or None)
                        if selected_character.get("avatar_url"):
                            embed.set_thumbnail(url=selected_character["avatar_url"])
                        embed.set_footer(text="⚠️ Thiếu quyền Manage Webhooks — fallback embed | Watcher")
                        await message.reply(embed=embed, mention_author=False)
                        for url in gif_urls:
                            try:
                                await message.channel.send(url)
                            except:
                                pass
                    else:
                        webhook_name = selected_character["name"][:80]
                        webhook_avatar = selected_character.get("avatar_url") or None
                        is_thread = isinstance(message.channel, discord.Thread)
                        try:
                            if is_thread:
                                await webhook.send(content=reply_text or "🥀", username=webhook_name, avatar_url=webhook_avatar, allowed_mentions=discord.AllowedMentions.none(), wait=True, thread=message.channel)
                            else:
                                await webhook.send(content=reply_text or "🥀", username=webhook_name, avatar_url=webhook_avatar, allowed_mentions=discord.AllowedMentions.none(), wait=True)
                        except discord.HTTPException:
                            # Thử lại không avatar
                            try:
                                if is_thread:
                                    await webhook.send(content=reply_text or "🥀", username=webhook_name, allowed_mentions=discord.AllowedMentions.none(), wait=True, thread=message.channel)
                                else:
                                    await webhook.send(content=reply_text or "🥀", username=webhook_name, allowed_mentions=discord.AllowedMentions.none(), wait=True)
                            except Exception as e2:
                                log.warning("webhook fallback fail: %s", e2)
                                await message.reply(reply_text or "🥀", mention_author=False)
                        # GIFs qua webhook
                        for url in gif_urls:
                            try:
                                if is_thread:
                                    await webhook.send(content=url, username=webhook_name, avatar_url=webhook_avatar, allowed_mentions=discord.AllowedMentions.none(), thread=message.channel)
                                else:
                                    await webhook.send(content=url, username=webhook_name, avatar_url=webhook_avatar, allowed_mentions=discord.AllowedMentions.none())
                            except:
                                try:
                                    await message.channel.send(url)
                                except:
                                    pass
                        # Lưu vào chat_history để bot nhớ (optional)
                        ctx_key = config.get_context_key(message)
                        if ctx_key not in config.chat_history:
                            config.chat_history[ctx_key] = []
                        config.chat_history[ctx_key].append({"role": "user", "parts": [clean_content], "user_id": message.author.id, "display_name": message.author.display_name, "character": selected_character["name"]})
                        config.chat_history[ctx_key].append({"role": "model", "parts": [reply_text], "character": selected_character["name"]})
                        if len(config.chat_history[ctx_key]) > 15:
                            config.chat_history[ctx_key] = config.chat_history[ctx_key][-15:]

                    if hasattr(model, "model_name") and config.config.is_flash_model(model.model_name):
                        config.config.increment_flash_rpd()
                    return  # Đã xử lý xong nhánh character

                # === NHÁNH 2: DEFAULT GenA-Bot (mention hoặc watcher chọn DEFAULT) ===
                system = getattr(config, "BASE_SYSTEM_PROMPT", "Bạn là bot AI thân thiện.")
                # Nếu đang roleplay? watcher ưu tiên GenA-Bot mặc định, không lấy roleplay state
                # Nhưng vẫn tôn trọng nếu muốn giữ style GenA
                prompt_parts = [system, f"\nUser {message.author.display_name}: {message.content}"]
                if image_parts:
                    prompt_parts.extend(image_parts)

                response = await asyncio.wait_for(model.generate_content_async(prompt_parts), timeout=45)
                reply_text = config.config.extract_response_text(response)
                if not reply_text:
                    reply_text = "T bị lag xíu, nói lại đi 🥀"
                # Ép đúng 8 emoji cho phép (GenA-Bot chính)
                reply_text = config.enforce_allowed_emojis(reply_text)
                reply_text = reply_text[:2000]

                # GIF handling cho default (strip JSON nhưng không gửi nếu tắt)
                try:
                    from event import extract_gif_requests
                    if not gs.get("send_gif", True):
                        tmp_clean, tmp_q = extract_gif_requests(reply_text)
                        if tmp_q:
                            reply_text = tmp_clean.strip()[:2000] if tmp_clean.strip() else reply_text
                    else:
                        clean_text, gif_queries = extract_gif_requests(reply_text)
                        gif_urls = []
                        if gif_queries:
                            for search_term, limit in gif_queries:
                                try:
                                    urls = await asyncio.to_thread(config.search_gifs, search_term, limit)
                                    if urls:
                                        gif_urls.extend(urls)
                                except:
                                    pass
                            reply_text = clean_text.strip()[:2000] if clean_text.strip() else reply_text
                            for url in gif_urls:
                                try:
                                    await message.channel.send(url)
                                except:
                                    pass
                except:
                    pass

                await message.reply(reply_text, mention_author=False)

                if hasattr(model, "model_name") and config.config.is_flash_model(model.model_name):
                    config.config.increment_flash_rpd()

        except Exception as e:
            log.error("lỗi khi reply: %s", e, exc_info=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Watcher(bot))
