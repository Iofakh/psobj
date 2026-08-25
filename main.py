import os
import json
import uuid
import asyncio
import logging

import discord
from discord.ui import Button, View, Modal, Select
from discord import Interaction
from datetime import datetime, timedelta, timezone

# Для загрузки токена из .env (опционально). Файл .env в .gitignore!
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# Актуальный список Black Zone локаций Albion Online
from locations import LOCATIONS

# --- Конфигурация ---
TOKEN = os.getenv("DISCORD_TOKEN")
if not TOKEN:
    raise SystemExit(
        "❌ Токен не задан. Создайте файл .env со строкой: DISCORD_TOKEN=ваш_токен"
    )

DATA_FILE = "data.json"
UPDATE_INTERVAL = 300  # 5 минут

# --- Глобальные данные ---
# Ключ: channel_id (int)
# Значение: {
#   "message_id": int | None,
#   "objects": [ {id, type, subtype, color_or_tier, time: datetime(UTC), location} ]
# }
channel_data = {}

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("bot")


# --- Вспомогательные функции ---
def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def format_time(dt: datetime) -> str:
    """Форматирует datetime в ДД.ММ ЧЧ:ММ по UTC."""
    return dt.strftime("%d.%m %H:%M")


def _clean_int(value):
    """Безопасно приводит строку к целому числу. None при нечисловом вводе."""
    if value is None:
        return None
    try:
        return int(str(value).strip())
    except (ValueError, TypeError):
        return None


def split_hours_minutes(target: datetime):
    """Возвращает (часы, минуты) до открытия из абсолютного времени (для предзаполнения)."""
    remaining = max(target - now_utc(), timedelta(0))
    total_min = int(remaining.total_seconds() // 60)
    h, m = divmod(total_min, 60)
    return str(h), f"{m:02d}"


SEPARATOR = "➖➖➖➖➖➖➖➖➖➖➖"


def make_display(obj: dict) -> str:
    """Формат объекта: тип - тир: open ЧЧ:ММ UTC / локация — автор."""
    label = obj["subtype"]
    if obj.get("color_or_tier"):
        label += f" - {obj['color_or_tier']}"
    time_str = obj["time"].strftime("%H:%M")
    line1 = f"{label}: open {time_str} UTC"
    line2 = obj["location"]
    author = obj.get("author")
    if author:
        line2 += f" — автор {author}"
    return f"{line1}\n{line2}\n{SEPARATOR}"


def build_content(objects) -> str:
    """Формирует текст сообщения: список объектов + строка последнего обновления по UTC."""
    if objects:
        lines = "\n".join(make_display(o) for o in objects)
        body = f"**Объекты:**\n{SEPARATOR}\n{lines}"
    else:
        body = f"**Объекты:** (список пуст)\n{SEPARATOR}"
    footer = f"\n*Обновлено: {now_utc().strftime('%d.%m %H:%M:%S')} UTC*"
    return body + footer


def filter_locations(fragment) -> list:
    """Возвращает Black Zone локации, в названии которых есть фрагмент (без учёта регистра)."""
    f = (fragment or "").strip().lower()
    if not f:
        return []
    return [loc for loc in LOCATIONS if f in loc.lower()]


def sort_objects(objects):
    return sorted(objects, key=lambda x: x["time"])


def filter_expired(objects):
    n = now_utc()
    return [obj for obj in objects if obj["time"] > n]


def find_object(channel_id: int, object_id: str):
    for obj in channel_data.get(channel_id, {}).get("objects", []):
        if obj.get("id") == object_id:
            return obj
    return None


def get_objects(channel_id: int):
    data = channel_data.setdefault(channel_id, {"message_id": None, "objects": []})
    data["objects"] = sort_objects(filter_expired(data["objects"]))
    return data["objects"]


# --- Персистентность ---
def save_data():
    serializable = {}
    for ch_id, data in channel_data.items():
        serializable[str(ch_id)] = {
            "message_id": data.get("message_id"),
            "objects": [
                {
                    "id": o.get("id"),
                    "type": o["type"],
                    "subtype": o["subtype"],
                    "color_or_tier": o.get("color_or_tier"),
                    "time": o["time"].isoformat(),
                    "location": o["location"],
                    "author": o.get("author"),
                }
                for o in data.get("objects", [])
            ],
        }
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(serializable, f, ensure_ascii=False, indent=2)


def load_data():
    if not os.path.exists(DATA_FILE):
        return
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        for ch_id, data in raw.items():
            objects = []
            for o in data.get("objects", []):
                try:
                    t = datetime.fromisoformat(o["time"])
                    if t.tzinfo is None:
                        t = t.replace(tzinfo=timezone.utc)
                    o = dict(o)
                    o["time"] = t
                    if not o.get("id"):
                        o["id"] = uuid.uuid4().hex
                    objects.append(o)
                except (ValueError, KeyError, TypeError):
                    continue
            channel_data[int(ch_id)] = {
                "message_id": data.get("message_id"),
                "objects": filter_expired(objects),
            }
        logger.info("Данные восстановлены из %s", DATA_FILE)
    except Exception as e:
        logger.error("Не удалось загрузить данные: %s", e)


# --- UI: единое модальное окно добавления ---
class AddObjectModal(Modal):
    """Принимает время ДО открытия (часы и минуты отдельно) и локацию."""

    def __init__(self, object_type, subtype, color_or_tier, original_message,
                 default_hours=None, default_minutes=None):
        super().__init__(title=f"Добавить {object_type}")
        self.object_type = object_type
        self.subtype = subtype
        self.color_or_tier = color_or_tier
        self.original_message = original_message

        self.hours_input = discord.ui.TextInput(
            label="Часы (необязательно)",
            placeholder="например: 2 или 02 (пусто = 0)",
            default=default_hours or "",
            required=False,
        )
        self.add_item(self.hours_input)

        self.minutes_input = discord.ui.TextInput(
            label="Минуты (число, м или мм)",
            placeholder="например: 30 или 5",
            default=default_minutes or "",
            required=True,
        )
        self.add_item(self.minutes_input)

        self.location_input = discord.ui.TextInput(
            label="Название локации (фрагмент)",
            placeholder="Начните вводить название Black Zone локации",
            required=True,
        )
        self.add_item(self.location_input)

    async def on_submit(self, interaction: Interaction):
        # Часы необязательны: пустое поле равно 0
        raw_h = self.hours_input.value
        hours = _clean_int(raw_h) if raw_h and raw_h.strip() else 0
        if hours is None or hours < 0:
            keep_m = self.minutes_input.value.strip() if _clean_int(self.minutes_input.value) is not None else None
            modal = AddObjectModal(
                self.object_type, self.subtype, self.color_or_tier,
                self.original_message, default_hours="", default_minutes=keep_m,
            )
            await interaction.response.send_modal(modal)
            return

        # Минуты: сброс поля при ошибке, часы сохраняем
        minutes = _clean_int(self.minutes_input.value)
        if minutes is None or minutes < 0 or minutes > 59:
            modal = AddObjectModal(
                self.object_type, self.subtype, self.color_or_tier,
                self.original_message, default_hours=str(hours), default_minutes="",
            )
            await interaction.response.send_modal(modal)
            return

        # Открытие через ноль времени бессмысленно
        if hours == 0 and minutes == 0:
            modal = AddObjectModal(
                self.object_type, self.subtype, self.color_or_tier,
                self.original_message, default_hours=str(hours), default_minutes="",
            )
            await interaction.response.send_modal(modal)
            return

        target_time = now_utc() + timedelta(hours=hours, minutes=minutes)
        author = interaction.user.display_name or str(interaction.user)

        # Локация обязательно выбирается из предопределённого списка
        matches = filter_locations(self.location_input.value)
        if not matches:
            modal = AddObjectModal(
                self.object_type, self.subtype, self.color_or_tier,
                self.original_message,
                default_hours=str(hours), default_minutes=str(minutes),
            )
            await interaction.response.send_modal(modal)
            return

        truncated = len(matches) > 25
        content = "Выберите локацию из списка:"
        if truncated:
            content += " (много совпадений — показаны первые 25, сузьте запрос)"
        view = LocationSelectView(
            matches[:25], self.object_type, self.subtype, self.color_or_tier,
            target_time, author, None, self.original_message, content,
        )
        await interaction.response.send_message(content, view=view, ephemeral=True)


# --- UI: выбор подтипа ресурса (кнопки) ---
class SubtypeSelectView(View):
    def __init__(self, main_type, original_message):
        super().__init__(timeout=120)
        self.main_type = main_type
        self.original_message = original_message

    async def _pick(self, interaction: Interaction, subtype: str):
        view = TierSelectView(self.main_type, subtype, self.original_message)
        await interaction.response.edit_message(content="Выберите тир ресурса:", view=view)

    @discord.ui.button(label="🌳 Wood", style=discord.ButtonStyle.secondary)
    async def tree(self, interaction: Interaction, button: Button):
        await self._pick(interaction, "Wood")

    @discord.ui.button(label="⛏️ Ore", style=discord.ButtonStyle.secondary)
    async def ore(self, interaction: Interaction, button: Button):
        await self._pick(interaction, "Ore")

    @discord.ui.button(label="🐾 Hide", style=discord.ButtonStyle.secondary)
    async def hide(self, interaction: Interaction, button: Button):
        await self._pick(interaction, "Hide")

    @discord.ui.button(label="🌿 Fiber", style=discord.ButtonStyle.secondary)
    async def fiber(self, interaction: Interaction, button: Button):
        await self._pick(interaction, "Fiber")

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: Interaction, button: Button):
        await update_channel_message(interaction.channel, self.original_message)
        await interaction.response.defer()


# --- UI: выбор тира ресурса (кнопки) ---
class TierSelectView(View):
    def __init__(self, main_type, subtype, original_message):
        super().__init__(timeout=120)
        self.main_type = main_type
        self.subtype = subtype
        self.original_message = original_message
 
    async def _pick(self, interaction: Interaction, tier: str):
        modal = AddObjectModal(self.main_type, self.subtype, tier, self.original_message)
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="🔸4.4", style=discord.ButtonStyle.secondary)
    async def t44(self, interaction: Interaction, button: Button):
        await self._pick(interaction, "4.4")

    @discord.ui.button(label="🔸 5.4", style=discord.ButtonStyle.secondary)
    async def t54(self, interaction: Interaction, button: Button):
        await self._pick(interaction, "5.4")

    @discord.ui.button(label="🔸 6.4", style=discord.ButtonStyle.secondary)
    async def t64(self, interaction: Interaction, button: Button):
        await self._pick(interaction, "6.4")

    @discord.ui.button(label="🔸 7.4", style=discord.ButtonStyle.secondary)
    async def t74(self, interaction: Interaction, button: Button):
        await self._pick(interaction, "7.4")

    @discord.ui.button(label="🔸 8.4", style=discord.ButtonStyle.secondary)
    async def t84(self, interaction: Interaction, button: Button):
        await self._pick(interaction, "8.4")

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: Interaction, button: Button):
        await update_channel_message(interaction.channel, self.original_message)
        await interaction.response.defer()


# --- UI: выбор цвета сферы/вихря (кнопки) ---
class ColorSelectView(View):
    def __init__(self, object_type, original_message):
        super().__init__(timeout=120)
        self.object_type = object_type
        self.original_message = original_message

    async def _pick(self, interaction: Interaction, color: str):
        modal = AddObjectModal(self.object_type, self.object_type, color, self.original_message)
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="🟢 Green", style=discord.ButtonStyle.secondary)
    async def green(self, interaction: Interaction, button: Button):
        await self._pick(interaction, "Green")

    @discord.ui.button(label="🔵 Blue", style=discord.ButtonStyle.secondary)
    async def blue(self, interaction: Interaction, button: Button):
        await self._pick(interaction, "Blue")

    @discord.ui.button(label="🟣 Purple", style=discord.ButtonStyle.secondary)
    async def purple(self, interaction: Interaction, button: Button):
        await self._pick(interaction, "Purple")

    @discord.ui.button(label="🟡 Gold", style=discord.ButtonStyle.secondary)
    async def gold(self, interaction: Interaction, button: Button):
        await self._pick(interaction, "Gold")

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: Interaction, button: Button):
        await update_channel_message(interaction.channel, self.original_message)
        await interaction.response.defer()


# --- UI: выбор локации из предопределённого списка ---
class LocationSelectView(View):
    """Выпадающий список локаций с подтверждением через кнопку «Принять»."""

    def __init__(self, matches, object_type, subtype, color_or_tier,
                 target_time, author, edit_object_id, original_message,
                 prompt="Выберите локацию из списка:"):
        super().__init__(timeout=120)
        self.object_type = object_type
        self.subtype = subtype
        self.color_or_tier = color_or_tier
        self.target_time = target_time
        self.author = author
        self.edit_object_id = edit_object_id
        self.original_message = original_message
        self.prompt = prompt
        self.selected_location = None

        select = Select(
            placeholder="Выберите локацию",
            options=[discord.SelectOption(label=name, value=name) for name in matches],
        )
        select.callback = self.select_callback
        self.add_item(select)

    async def select_callback(self, interaction: Interaction):
        # Только запоминаем выбор — подтверждается кнопкой «Принять», можно перевыбрать
        self.selected_location = interaction.data["values"][0]
        await interaction.response.edit_message(
            content=f"{self.prompt}\n**Выбрано:** {self.selected_location}",
            view=self,
        )

    async def _commit(self, location: str, interaction: Interaction):
        channel_id = interaction.channel_id
        if self.edit_object_id is not None:
            obj = find_object(channel_id, self.edit_object_id)
            if obj is None:
                await interaction.response.edit_message(content="❌ Объект не найден.", view=None)
                return
            obj["time"] = self.target_time
            obj["location"] = location
            save_data()
        else:
            new_obj = {
                "id": uuid.uuid4().hex,
                "type": self.object_type,
                "subtype": self.subtype,
                "color_or_tier": self.color_or_tier,
                "time": self.target_time,
                "location": location,
                "author": self.author,
            }
            channel_data.setdefault(channel_id, {"message_id": None, "objects": []})
            channel_data[channel_id]["objects"].append(new_obj)
            save_data()

        # Молча подтверждаем и сразу удаляем эфемерное окно выбора локации
        await interaction.response.defer()
        try:
            await interaction.delete_original_response()
        except Exception:
            pass
        await update_channel_message(interaction.channel, self.original_message)

    @discord.ui.button(label="✅ Принять", style=discord.ButtonStyle.success)
    async def accept(self, interaction: Interaction, button: Button):
        if not self.selected_location:
            await interaction.response.send_message(
                "⚠️ Сначала выберите локацию из списка.",
                ephemeral=True,
            )
            return
        await self._commit(self.selected_location, interaction)

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: Interaction, button: Button):
        await interaction.response.defer()


# --- UI: модальное окно редактирования ---
class EditObjectModal(Modal):
    def __init__(self, object_id, obj, original_message,
                 default_hours=None, default_minutes=30):
        super().__init__(title="Изменить объект")
        self.object_id = object_id
        self.obj = obj
        self.original_message = original_message

        self.hours_input = discord.ui.TextInput(
            label="Часы",
            placeholder="",
            default=default_hours or "",
            required=False,
        )
        self.add_item(self.hours_input)

        self.minutes_input = discord.ui.TextInput(
            label="Минуты",
            placeholder="",
            default=default_minutes or "",
            required=True,
        )
        self.add_item(self.minutes_input)

        self.location_input = discord.ui.TextInput(
            label="Название локации",
            default=obj["location"],
            required=True,
        )
        self.add_item(self.location_input)

    async def on_submit(self, interaction: Interaction):
        # Часы необязательны: пустое поле равно 0
        raw_h = self.hours_input.value
        hours = _clean_int(raw_h) if raw_h and raw_h.strip() else 0
        if hours is None or hours < 0:
            keep_m = self.minutes_input.value.strip() if _clean_int(self.minutes_input.value) is not None else None
            modal = EditObjectModal(
                self.object_id, self.obj, self.original_message,
                default_hours="", default_minutes=keep_m,
            )
            await interaction.response.send_modal(modal)
            return

        # Минуты: сброс поля при ошибке, часы сохраняем
        minutes = _clean_int(self.minutes_input.value)
        if minutes is None or minutes < 0 or minutes > 59:
            modal = EditObjectModal(
                self.object_id, self.obj, self.original_message,
                default_hours=str(hours), default_minutes="",
            )
            await interaction.response.send_modal(modal)
            return

        # Открытие через ноль времени бессмысленно
        if hours == 0 and minutes == 0:
            modal = EditObjectModal(
                self.object_id, self.obj, self.original_message,
                default_hours=str(hours), default_minutes="",
            )
            await interaction.response.send_modal(modal)
            return

        obj = find_object(interaction.channel_id, self.object_id)
        if obj is None:
            await interaction.response.send_message("❌ Объект не найден.", ephemeral=True)
            return

        target_time = now_utc() + timedelta(hours=hours, minutes=minutes)
        matches = filter_locations(self.location_input.value)
        if not matches:
            modal = EditObjectModal(
                self.object_id, self.obj, self.original_message,
                default_hours=str(hours), default_minutes=str(minutes),
            )
            await interaction.response.send_modal(modal)
            return

        truncated = len(matches) > 25
        content = "Выберите новую локацию из списка:"
        if truncated:
            content += " (много совпадений — показаны первые 25, сузьте запрос)"
        view = LocationSelectView(
            matches[:25], obj.get("type"), obj.get("subtype"),
            obj.get("color_or_tier"), target_time, None, self.object_id,
            self.original_message, content,
        )
        await interaction.response.send_message(content, view=view, ephemeral=True)


# --- UI: действия над выбранным объектом ---
class ManageActionsView(View):
    def __init__(self, original_message, object_id):
        super().__init__(timeout=120)
        self.original_message = original_message
        self.object_id = object_id

    @discord.ui.button(label="✏️ Изменить", style=discord.ButtonStyle.primary)
    async def edit(self, interaction: Interaction, button: Button):
        obj = find_object(interaction.channel_id, self.object_id)
        if obj is None:
            await interaction.response.send_message("❌ Объект не найден.", ephemeral=True)
            return
        h, m = split_hours_minutes(obj["time"])
        modal = EditObjectModal(self.object_id, obj, self.original_message, h, m)
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="🗑️ Удалить", style=discord.ButtonStyle.danger)
    async def delete(self, interaction: Interaction, button: Button):
        channel_id = interaction.channel_id
        objects = channel_data.get(channel_id, {}).get("objects", [])
        channel_data[channel_id]["objects"] = [o for o in objects if o.get("id") != self.object_id]
        save_data()
        # Молча подтверждаем удаление и обновляем сообщение
        await interaction.response.defer()
        await update_channel_message(interaction.channel, self.original_message)

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: Interaction, button: Button):
        await update_channel_message(interaction.channel, self.original_message)
        await interaction.response.defer()


# --- UI: выбор объекта для управления ---
class ManageObjectsView(View):
    def __init__(self, original_message, objects):
        super().__init__(timeout=120)
        self.original_message = original_message
        self.objects = objects

        options = [
            discord.SelectOption(
                label=(make_display(o)[:100]),
                value=o["id"],
            )
            for o in objects
        ]
        select = Select(placeholder="Выберите объект", options=options)
        select.callback = self.select_callback
        self.add_item(select)

    async def select_callback(self, interaction: Interaction):
        object_id = interaction.data["values"][0]
        view = ManageActionsView(self.original_message, object_id)
        await interaction.response.edit_message(content="Что сделать с объектом?", view=view)

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: Interaction, button: Button):
        await update_channel_message(interaction.channel, self.original_message)
        await interaction.response.defer()


# --- UI: главное меню ---
class ObjectTypeView(View):
    def __init__(self, original_message):
        super().__init__(timeout=None)
        self.original_message = original_message

    @discord.ui.button(label="Ресурс", style=discord.ButtonStyle.primary)
    async def resource_button(self, interaction: Interaction, button: Button):
        view = SubtypeSelectView("Ресурс", self.original_message)
        await interaction.response.edit_message(content="Выберите тип ресурса:", view=view)

    @discord.ui.button(label="Сфера", style=discord.ButtonStyle.success)
    async def sphere_button(self, interaction: Interaction, button: Button):
        view = ColorSelectView("Сфера", self.original_message)
        await interaction.response.edit_message(content="Выберите цвет сферы:", view=view)

    @discord.ui.button(label="Вихрь", style=discord.ButtonStyle.danger)
    async def vortex_button(self, interaction: Interaction, button: Button):
        view = ColorSelectView("Вихрь", self.original_message)
        await interaction.response.edit_message(content="Выберите цвет вихря:", view=view)

    @discord.ui.button(label="⚙️ Изменить/Удалить", style=discord.ButtonStyle.secondary)
    async def manage_button(self, interaction: Interaction, button: Button):
        objects = get_objects(interaction.channel_id)
        if not objects:
            await interaction.response.send_message(
                "Список объектов пуст — добавлять/редактировать нечего.",
                ephemeral=True,
            )
            return
        view = ManageObjectsView(self.original_message, objects)
        await interaction.response.edit_message(content="Выберите объект:", view=view)


# --- Обновление сообщения ---
async def update_channel_message(channel, original_message):
    channel_id = channel.id
    objects = get_objects(channel_id)
    channel_data[channel_id]["objects"] = objects

    content = build_content(objects)

    view = ObjectTypeView(original_message)
    try:
        await original_message.edit(content=content, view=view)
    except discord.NotFound:
        channel_data[channel_id]["message_id"] = None
        save_data()
        return


# --- Фоновый цикл обновления раз в 5 минут ---
async def background_updater():
    await client.wait_until_ready()
    while not client.is_closed():
        await asyncio.sleep(UPDATE_INTERVAL)
        for channel_id, data in list(channel_data.items()):
            message_id = data.get("message_id")
            if message_id is None:
                continue
            channel = client.get_channel(channel_id)
            if channel is None:
                continue
            try:
                message = await channel.fetch_message(message_id)
                await update_channel_message(channel, message)
            except discord.NotFound:
                data["message_id"] = None
                save_data()
            except Exception as e:
                logger.warning("Ошибка обновления канала %s: %s", channel_id, e)


# --- Бот ---
intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)


@client.event
async def on_ready():
    logger.info("Бот %s запущен!", client.user)
    load_data()
    client.loop.create_task(background_updater())


@client.event
async def on_message(message):
    if message.author == client.user:
        return

    if client.user in message.mentions or message.content.startswith("!start"):
        channel_id = message.channel.id
        existing = channel_data.get(channel_id)

        # Если уже есть активное сообщение бота в канале — просто игнорируем
        if existing and existing.get("message_id") is not None:
            try:
                await message.delete()
            except discord.Forbidden:
                pass
            return

        sent = await message.channel.send(build_content([]))
        await sent.edit(view=ObjectTypeView(sent))
        channel_data[channel_id] = {"message_id": sent.id, "objects": []}
        save_data()


# --- Запуск ---
if __name__ == "__main__":
    logger.info("Запуск бота...")
    client.run(TOKEN, reconnect=True)
