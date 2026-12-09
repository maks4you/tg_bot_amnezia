from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading
import uuid
from dataclasses import dataclass
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import Any, Iterator

import qrcode
from telegram import Chat, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest


LOGGER = logging.getLogger("amneziawg_bot")
NAME_PATTERN = re.compile(r"^[A-Za-zА-Яа-яЁё0-9_.-]{1,32}$")
CREATE_NAME, CREATE_SERVER, REVOKE_SERVER, REVOKE_CLIENT = range(4)


@dataclass(frozen=True)
class ServerSettings:
    server_id: str
    client_script: Path
    config_path: Path
    endpoint: str


def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Environment variable {name} is required")
    return value


def load_settings() -> tuple[str, set[int], Path, list[ServerSettings]]:
    token = _required_env("TELEGRAM_BOT_TOKEN")
    admin_ids = {
        int(value.strip())
        for value in _required_env("TELEGRAM_ADMIN_IDS").split(",")
        if value.strip()
    }
    if not admin_ids:
        raise RuntimeError("TELEGRAM_ADMIN_IDS must contain at least one numeric Telegram user ID")

    state_dir = Path(os.environ.get("STATE_DIR", "/var/lib/amneziawg-bot")).resolve()
    database_path = state_dir / "clients.sqlite3"
    servers_path = Path(os.environ.get("SERVERS_FILE", "servers.json"))
    if not servers_path.is_absolute():
        servers_path = Path(__file__).resolve().parent / servers_path

    with servers_path.open("r", encoding="utf-8") as file:
        raw_servers = json.load(file)
    if not isinstance(raw_servers, list) or not raw_servers:
        raise RuntimeError("SERVERS_FILE must contain a non-empty JSON list")

    servers: list[ServerSettings] = []
    seen_ids: set[str] = set()
    for raw in raw_servers:
        server_id = str(raw["id"])
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", server_id) or server_id in seen_ids:
            raise RuntimeError(f"Invalid or duplicate server id: {server_id!r}")
        seen_ids.add(server_id)
        servers.append(
            ServerSettings(
                server_id=server_id,
                client_script=Path(raw["client_script"]).resolve(),
                config_path=Path(raw["config_path"]).resolve(),
                endpoint=str(raw["endpoint"]),
            )
        )

    return token, admin_ids, database_path, servers


class ClientStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS clients (
                    client_id TEXT PRIMARY KEY,
                    server_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    address TEXT NOT NULL,
                    config_path TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            connection.execute("CREATE INDEX IF NOT EXISTS clients_active ON clients(active)")
        os.chmod(self.path, 0o600)

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def add(
        self,
        client_id: str,
        server_id: str,
        name: str,
        address: str,
        config_path: Path,
    ) -> None:
        with self.connection() as connection:
            connection.execute(
                """INSERT INTO clients
                   (client_id, server_id, name, address, config_path)
                   VALUES (?, ?, ?, ?, ?)""",
                (client_id, server_id, name, address, str(config_path)),
            )

    def get(self, client_id: str) -> sqlite3.Row | None:
        with self.connection() as connection:
            return connection.execute(
                "SELECT * FROM clients WHERE client_id = ?", (client_id,)
            ).fetchone()

    def active_clients(self, server_id: str | None = None) -> list[sqlite3.Row]:
        with self.connection() as connection:
            if server_id is not None:
                return list(
                    connection.execute(
                        """SELECT client_id, server_id, name, address, created_at
                           FROM clients
                           WHERE active = 1 AND server_id = ?
                           ORDER BY created_at DESC LIMIT 100""",
                        (server_id,),
                    )
                )
            return list(
                connection.execute(
                    """SELECT client_id, server_id, name, address, created_at
                       FROM clients WHERE active = 1 ORDER BY created_at DESC LIMIT 100"""
                )
            )

    def deactivate(self, client_id: str) -> None:
        with self.connection() as connection:
            connection.execute(
                "UPDATE clients SET active = 0 WHERE client_id = ?", (client_id,)
            )


@dataclass(frozen=True)
class CreatedClient:
    client_id: str
    name: str
    address: str
    config_path: Path
    vpnuri: str


def parse_script_response(output: str, command: str) -> dict[str, Any]:
    decoder = json.JSONDecoder()
    responses: list[dict[str, Any]] = []
    for index, character in enumerate(output):
        if character != "{":
            continue
        try:
            value, _ = decoder.raw_decode(output[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and value.get("command") == command:
            responses.append(value)
    if not responses:
        raise RuntimeError(f"Amnezia script returned no JSON response for {command!r}")
    return responses[-1]


class AmneziaWGManager:
    def __init__(self, settings: ServerSettings, store: ClientStore, state_dir: Path) -> None:
        self.settings = settings
        self.store = store
        self.client_output_dir = state_dir / "clients" / settings.server_id
        self.client_output_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.client_output_dir, 0o700)
        self.lock = threading.RLock()

    def _call_script(self, action: str, name: str, confirm: bool = False) -> tuple[int, dict[str, Any]]:
        args = [
            "bash",
            str(self.settings.client_script),
            "--json",
            "--no-color",
            f"--conf-dir={self.client_output_dir}",
            f"--server-conf={self.settings.config_path}",
        ]
        if confirm:
            args.append("--yes")
        args.extend((action, name))
        try:
            completed = subprocess.run(
                args,
                text=True,
                capture_output=True,
                check=False,
                timeout=120,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"Amnezia {action} command timed out") from exc
        output = f"{completed.stdout}\n{completed.stderr}"
        try:
            response = parse_script_response(output, action)
        except RuntimeError as exc:
            details = output.strip()[-1000:]
            raise RuntimeError(
                f"Amnezia {action} command exited {completed.returncode} without JSON output: "
                f"{details or 'no output'}"
            ) from exc
        return completed.returncode, response

    @staticmethod
    def _result_for(response: dict[str, Any], name: str) -> dict[str, Any] | None:
        results = response.get("results")
        if not isinstance(results, list):
            return None
        return next(
            (
                item
                for item in results
                if isinstance(item, dict) and item.get("name") == name
            ),
            None,
        )

    @staticmethod
    def _error_message(response: dict[str, Any], item: dict[str, Any] | None) -> str:
        error = response.get("error")
        if isinstance(error, str) and error:
            return error
        status = item.get("status") if item else None
        return f"Amnezia script reported status {status or 'unknown'}"

    def _check_operation(
        self,
        action: str,
        name: str,
        expected_status: str,
        result: tuple[int, dict[str, Any]],
    ) -> dict[str, Any]:
        return_code, response = result
        item = self._result_for(response, name)
        if (
            return_code != 0
            or response.get("ok") is not True
            or item is None
            or item.get("status") != expected_status
        ):
            raise RuntimeError(
                f"Amnezia {action} failed for {name!r}: "
                f"{self._error_message(response, item)}"
            )
        return item

    def _artifact_path(self, item: dict[str, Any], key: str) -> Path:
        value = item.get(key)
        if not isinstance(value, str) or not value:
            raise RuntimeError(f"Amnezia response is missing the {key!r} file path")
        path = Path(value).resolve()
        try:
            path.relative_to(self.client_output_dir.resolve())
        except ValueError as exc:
            raise RuntimeError(f"Amnezia returned an unexpected {key!r} file path") from exc
        if not path.is_file():
            raise RuntimeError(f"Amnezia {key!r} file does not exist: {path}")
        return path

    @staticmethod
    def _client_address(config_path: Path) -> str:
        section = ""
        try:
            lines = config_path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise RuntimeError(f"Cannot read generated client config {config_path}: {exc}") from exc
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                section = stripped[1:-1].lower()
            elif section == "interface" and "=" in stripped:
                key, value = (part.strip() for part in stripped.split("=", 1))
                if key.lower() == "address":
                    for address in value.split(","):
                        try:
                            parsed = ipaddress.ip_interface(address.strip())
                        except ValueError as exc:
                            raise RuntimeError(
                                f"Invalid client Address in generated config: {address.strip()}"
                            ) from exc
                        if isinstance(parsed, ipaddress.IPv4Interface):
                            return str(parsed)
        raise RuntimeError("Generated client config has no IPv4 Address")

    def _remove_script_client(self, name: str) -> None:
        result = self._call_script("remove", name, confirm=True)
        self._check_operation("remove", name, "removed", result)

    def create_client(self, name: str) -> CreatedClient:
        if not NAME_PATTERN.fullmatch(name):
            raise ValueError("Name must contain 1-32 letters, digits, dot, underscore or hyphen")
        with self.lock:
            result = self._call_script("add", name)
            item = self._result_for(result[1], name)
            if (
                result[0] != 0
                or result[1].get("ok") is not True
                or item is None
                or item.get("status") != "created"
            ):
                error = self._error_message(result[1], item)
                if item is not None and item.get("status") == "created":
                    try:
                        self._remove_script_client(name)
                    except RuntimeError as cleanup_error:
                        raise RuntimeError(
                            f"Amnezia reported an incomplete creation ({error}); "
                            f"automatic cleanup also failed: {cleanup_error}"
                        ) from cleanup_error
                raise RuntimeError(f"Amnezia add failed for {name!r}: {error}")

            config_path: Path | None = None
            client_id = uuid.uuid4().hex[:8]
            try:
                config_path = self._artifact_path(item, "conf")
                vpnuri_path = self._artifact_path(item, "vpnuri")
                vpnuri = vpnuri_path.read_text(encoding="utf-8").strip()
                if not vpnuri.startswith("vpn://"):
                    raise RuntimeError("The generated Amnezia URI does not start with vpn://")
                address = self._client_address(config_path)
                self.store.add(
                    client_id,
                    self.settings.server_id,
                    name,
                    address,
                    config_path,
                )
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                try:
                    self._remove_script_client(name)
                except RuntimeError as cleanup_error:
                    raise RuntimeError(
                        f"Client was created but could not be registered ({exc}); "
                        f"automatic cleanup also failed: {cleanup_error}"
                    ) from cleanup_error
                raise RuntimeError(f"Could not register generated client: {exc}") from exc
            return CreatedClient(
                client_id=client_id,
                name=name,
                address=address,
                config_path=config_path,
                vpnuri=vpnuri,
            )

    def revoke_client(self, client_id: str) -> str:
        with self.lock:
            row = self.store.get(client_id)
            if row is None or not row["active"]:
                raise ValueError("Active client was not found")
            result = self._call_script("remove", row["name"], confirm=True)
            item = self._result_for(result[1], row["name"])
            if item is not None and item.get("status") == "removed":
                self.store.deactivate(client_id)
                if result[0] != 0 or result[1].get("ok") is not True:
                    raise RuntimeError(
                        "Amnezia removed the client files and server config, but failed to "
                        "apply the change to the live interface; check the Amnezia log"
                    )
                return row["name"]
            else:
                self._check_operation("remove", row["name"], "removed", result)
            self.store.deactivate(client_id)
            return row["name"]


def _qr_image(text: str) -> BytesIO:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=8,
        border=4,
    )
    qr.add_data(text)
    qr.make(fit=True)
    image = qr.make_image(fill_color="black", back_color="white")
    output = BytesIO()
    image.save(output, format="PNG")
    output.seek(0)
    return output


def _authorized(update: Update, admin_ids: set[int]) -> bool:
    user = update.effective_user
    chat = update.effective_chat
    return (
        user is not None
        and chat is not None
        and chat.type == Chat.PRIVATE
        and user.id in admin_ids
    )


def _main_menu_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("➕ Создать пользователя", callback_data="menu:create")],
            [InlineKeyboardButton("🗑 Удалить пользователя", callback_data="menu:revoke")],
            [InlineKeyboardButton("👥 Список пользователей", callback_data="menu:clients")],
            [InlineKeyboardButton("🖥 Серверы", callback_data="menu:servers")],
        ]
    )


def _server_keyboard(
    servers: list[ServerSettings], callback_prefix: str
) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(
            f"{server.server_id} — {server.endpoint}",
            callback_data=f"{callback_prefix}:{server.server_id}",
        )
        for server in servers
    ]
    return InlineKeyboardMarkup(
        [[button] for button in buttons]
        + [[InlineKeyboardButton("↩️ В меню", callback_data="menu:cancel")]]
    )


async def _show_menu(message: Any) -> None:
    await message.reply_text("Выберите действие:", reply_markup=_main_menu_markup())


async def start_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE, admin_ids: set[int]
) -> None:
    if not _authorized(update, admin_ids):
        await update.effective_message.reply_text("Доступ запрещён.")
        return
    await update.effective_message.reply_text(
        "Бот AmneziaWG готов.\n"
        "Управляйте пользователями кнопками или командами:\n"
        "/new <имя> [сервер] — создать клиента\n"
        "/clients — список активных клиентов\n"
        "/revoke <id> — отозвать клиента\n"
        "/servers — список серверов",
        reply_markup=_main_menu_markup(),
    )


async def menu_action(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_ids: set[int],
    servers: list[ServerSettings],
    store: ClientStore,
) -> int:
    query = update.callback_query
    if not _authorized(update, admin_ids):
        await query.answer()
        await query.message.reply_text("Доступ запрещён.")
        return ConversationHandler.END

    await query.answer()
    action = query.data.partition(":")[2]
    context.user_data.pop("pending_client_name", None)
    if action == "create":
        await query.edit_message_text("Введите имя пользователя (1–32 символа):")
        return CREATE_NAME
    if action == "revoke":
        await query.edit_message_text(
            "Выберите сервер:",
            reply_markup=_server_keyboard(servers, "revoke_server"),
        )
        return REVOKE_SERVER
    if action == "clients":
        rows = await asyncio.to_thread(store.active_clients)
        text = (
            "Активных пользователей нет."
            if not rows
            else "Активные пользователи:\n"
            + "\n".join(
                f"{row['client_id']} — {row['name']} — {row['address']} — {row['server_id']}"
                for row in rows
            )
        )
        await query.edit_message_text(text, reply_markup=_main_menu_markup())
        return ConversationHandler.END
    if action == "servers":
        await query.edit_message_text(
            "Настроенные серверы:\n"
            + "\n".join(f"{server.server_id} — {server.endpoint}" for server in servers),
            reply_markup=_main_menu_markup(),
        )
        return ConversationHandler.END

    await query.edit_message_text("Выберите действие:", reply_markup=_main_menu_markup())
    return ConversationHandler.END


async def create_name_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_ids: set[int],
    servers: list[ServerSettings],
) -> int:
    if not _authorized(update, admin_ids):
        await update.effective_message.reply_text("Доступ запрещён.")
        return ConversationHandler.END
    name = update.effective_message.text.strip()
    if not NAME_PATTERN.fullmatch(name):
        await update.effective_message.reply_text(
            "Недопустимое имя. Используйте 1–32 буквы, цифры, точку, дефис или подчёркивание."
        )
        return CREATE_NAME

    context.user_data["pending_client_name"] = name
    await update.effective_message.reply_text(
        "Выберите сервер:",
        reply_markup=_server_keyboard(servers, "create_server"),
    )
    return CREATE_SERVER


async def create_server_action(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_ids: set[int],
    managers: dict[str, AmneziaWGManager],
) -> int:
    query = update.callback_query
    if not _authorized(update, admin_ids):
        await query.answer()
        await query.message.reply_text("Доступ запрещён.")
        return ConversationHandler.END
    await query.answer()
    server_id = query.data.partition(":")[2]
    manager = managers.get(server_id)
    name = context.user_data.pop("pending_client_name", None)
    message = update.effective_message
    if manager is None or not isinstance(name, str):
        await message.reply_text("Не удалось продолжить: сервер или имя не выбраны.")
        await _show_menu(message)
        return ConversationHandler.END

    try:
        client = await asyncio.to_thread(manager.create_client, name)
        await _send_created_client(message, client)
    except Exception as exc:
        LOGGER.exception("Failed to create a client")
        await message.reply_text(f"Не удалось создать клиента: {exc}")
    await _show_menu(message)
    return ConversationHandler.END


async def revoke_server_action(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_ids: set[int],
    store: ClientStore,
) -> int:
    query = update.callback_query
    if not _authorized(update, admin_ids):
        await query.answer()
        await query.message.reply_text("Доступ запрещён.")
        return ConversationHandler.END
    await query.answer()
    server_id = query.data.partition(":")[2]
    rows = await asyncio.to_thread(store.active_clients, server_id)
    message = update.effective_message
    if not rows:
        await message.reply_text("На этом сервере нет активных пользователей.")
        await _show_menu(message)
        return ConversationHandler.END

    buttons = [
        InlineKeyboardButton(
            f"{row['name']} — {row['address']}",
            callback_data=f"revoke_client:{row['client_id']}",
        )
        for row in rows
    ]
    keyboard_rows = [buttons[index : index + 2] for index in range(0, len(buttons), 2)]
    keyboard_rows.append(
        [InlineKeyboardButton("↩️ В меню", callback_data="menu:cancel")]
    )
    await message.reply_text(
        "Выберите пользователя для удаления:",
        reply_markup=InlineKeyboardMarkup(keyboard_rows),
    )
    return REVOKE_CLIENT


async def revoke_client_action(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_ids: set[int],
    managers: dict[str, AmneziaWGManager],
    store: ClientStore,
) -> int:
    query = update.callback_query
    if not _authorized(update, admin_ids):
        await query.answer()
        await query.message.reply_text("Доступ запрещён.")
        return ConversationHandler.END
    await query.answer()
    client_id = query.data.partition(":")[2]
    message = update.effective_message
    try:
        name = await _revoke_client(client_id, managers, store)
        await message.reply_text(f"Пользователь {name} удалён с сервера.")
    except Exception as exc:
        LOGGER.exception("Failed to revoke a client")
        await message.reply_text(f"Не удалось удалить пользователя: {exc}")
    await _show_menu(message)
    return ConversationHandler.END


async def cancel_menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_ids: set[int],
) -> int:
    if not _authorized(update, admin_ids):
        await update.effective_message.reply_text("Доступ запрещён.")
        return ConversationHandler.END
    context.user_data.pop("pending_client_name", None)
    query = update.callback_query
    if query is not None:
        await query.answer()
        await query.edit_message_text(
            "Выберите действие:", reply_markup=_main_menu_markup()
        )
    else:
        await update.effective_message.reply_text(
            "Действие отменено.", reply_markup=_main_menu_markup()
        )
    return ConversationHandler.END


async def new_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_ids: set[int],
    managers: dict[str, AmneziaWGManager],
) -> None:
    message = update.effective_message
    if not _authorized(update, admin_ids):
        await message.reply_text("Доступ запрещён.")
        return
    if len(context.args) not in (1, 2):
        await message.reply_text("Использование: /new <имя> [сервер]")
        return
    if len(context.args) == 2:
        manager = managers.get(context.args[1])
        if manager is None:
            await message.reply_text("Такого сервера нет. Используйте /servers.")
            return
    elif len(managers) == 1:
        manager = next(iter(managers.values()))
    else:
        await message.reply_text("Укажите сервер: /new <имя> <сервер>. Список: /servers.")
        return
    try:
        client = await asyncio.to_thread(manager.create_client, context.args[0])
    except Exception as exc:
        LOGGER.exception("Failed to create a client")
        await message.reply_text(f"Не удалось создать клиента: {exc}")
        return

    await _send_created_client(message, client)


async def _send_created_client(message: Any, client: CreatedClient) -> None:
    try:
        with client.config_path.open("rb") as profile_file:
            await message.reply_document(
                document=profile_file,
                filename=f"client_{client.name}.conf",
                caption=f"Клиент создан: {client.name} ({client.address}), ID: {client.client_id}",
            )
        if len(client.vpnuri) <= 4096:
            await message.reply_text(client.vpnuri)
        else:
            await message.reply_text(
                "Ссылка слишком длинная для сообщения Telegram; используйте QR-код."
            )
        await message.reply_photo(
            photo=_qr_image(client.vpnuri),
            caption="QR-код ключа vpn:// для AmneziaVPN",
        )
    except Exception as exc:
        LOGGER.exception("Client %s was created but delivery failed", client.client_id)
        await message.reply_text(
            f"Клиент создан (ID: {client.client_id}), но Telegram не доставил часть "
            f"материалов: {exc}"
        )


async def clients_command(
    update: Update,
    admin_ids: set[int],
    store: ClientStore,
) -> None:
    message = update.effective_message
    if not _authorized(update, admin_ids):
        await message.reply_text("Доступ запрещён.")
        return
    rows = await asyncio.to_thread(store.active_clients)
    if not rows:
        await message.reply_text("Активных клиентов нет.")
        return
    await message.reply_text(
        "\n".join(
            f"{row['client_id']} — {row['name']} — {row['address']} — {row['server_id']}"
            for row in rows
        )
    )


async def revoke_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    admin_ids: set[int],
    managers: dict[str, AmneziaWGManager],
    store: ClientStore,
) -> None:
    message = update.effective_message
    if not _authorized(update, admin_ids):
        await message.reply_text("Доступ запрещён.")
        return
    if len(context.args) != 1:
        await message.reply_text("Использование: /revoke <id>")
        return
    try:
        name = await _revoke_client(context.args[0], managers, store)
        await message.reply_text(f"Клиент {name} отозван.")
    except Exception as exc:
        LOGGER.exception("Failed to revoke a client")
        await message.reply_text(f"Не удалось отозвать клиента: {exc}")


async def _revoke_client(
    client_id: str,
    managers: dict[str, AmneziaWGManager],
    store: ClientStore,
) -> str:
    row = await asyncio.to_thread(store.get, client_id)
    if row is None or not row["active"]:
        raise ValueError("Активный клиент с таким ID не найден.")
    manager = managers.get(row["server_id"])
    if manager is None:
        raise ValueError("Сервер клиента не настроен; отозвать его автоматически нельзя.")
    return await asyncio.to_thread(manager.revoke_client, client_id)


async def servers_command(
    update: Update,
    admin_ids: set[int],
    servers: list[ServerSettings],
) -> None:
    message = update.effective_message
    if not _authorized(update, admin_ids):
        await message.reply_text("Доступ запрещён.")
        return
    await message.reply_text(
        "Настроенные серверы:\n"
        + "\n".join(f"{server.server_id} — {server.endpoint}" for server in servers)
    )


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    token, admin_ids, database_path, servers = load_settings()
    state_dir = database_path.parent
    store = ClientStore(database_path)
    managers = {
        server.server_id: AmneziaWGManager(server, store, state_dir) for server in servers
    }
    builder = Application.builder().token(token)
    telegram_proxy = os.environ.get("TELEGRAM_API_PROXY", "").strip()
    if telegram_proxy:
        builder.request(HTTPXRequest(proxy=telegram_proxy))
        builder.get_updates_request(HTTPXRequest(proxy=telegram_proxy))
    application = builder.build()
    menu_entry = CallbackQueryHandler(
        lambda update, context: menu_action(
            update, context, admin_ids, servers, store
        ),
        pattern=r"^menu:(create|revoke|clients|servers)$",
    )
    application.add_handler(
        ConversationHandler(
            entry_points=[menu_entry],
            states={
                CREATE_NAME: [
                    MessageHandler(
                        filters.TEXT & ~filters.COMMAND,
                        lambda update, context: create_name_input(
                            update, context, admin_ids, servers
                        ),
                    )
                ],
                CREATE_SERVER: [
                    CallbackQueryHandler(
                        lambda update, context: create_server_action(
                            update, context, admin_ids, managers
                        ),
                        pattern=r"^create_server:",
                    )
                ],
                REVOKE_SERVER: [
                    CallbackQueryHandler(
                        lambda update, context: revoke_server_action(
                            update, context, admin_ids, store
                        ),
                        pattern=r"^revoke_server:",
                    )
                ],
                REVOKE_CLIENT: [
                    CallbackQueryHandler(
                        lambda update, context: revoke_client_action(
                            update, context, admin_ids, managers, store
                        ),
                        pattern=r"^revoke_client:",
                    )
                ],
            },
            fallbacks=[
                CommandHandler(
                    "start",
                    lambda update, context: start_command(
                        update, context, admin_ids
                    ),
                ),
                CommandHandler(
                    "cancel",
                    lambda update, context: cancel_menu(
                        update, context, admin_ids
                    ),
                ),
                CallbackQueryHandler(
                    lambda update, context: menu_action(
                        update, context, admin_ids, servers, store
                    ),
                    pattern=r"^menu:(create|revoke|clients|servers)$",
                ),
                CallbackQueryHandler(
                    lambda update, context: cancel_menu(
                        update, context, admin_ids
                    ),
                    pattern=r"^menu:cancel$",
                ),
            ],
            allow_reentry=True,
        )
    )
    application.add_handler(
        CommandHandler(
            "start",
            lambda update, context: start_command(update, context, admin_ids),
        )
    )
    application.add_handler(
        CommandHandler(
            "new",
            lambda update, context: new_command(
                update, context, admin_ids, managers
            ),
        )
    )
    application.add_handler(
        CommandHandler(
            "clients",
            lambda update, context: clients_command(update, admin_ids, store),
        )
    )
    application.add_handler(
        CommandHandler(
            "revoke",
            lambda update, context: revoke_command(
                update, context, admin_ids, managers, store
            ),
        )
    )
    application.add_handler(
        CommandHandler(
            "servers",
            lambda update, context: servers_command(update, admin_ids, servers),
        )
    )
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
