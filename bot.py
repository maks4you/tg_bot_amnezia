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
from telegram import Chat, Update
from telegram.ext import Application, CommandHandler, ContextTypes
from telegram.request import HTTPXRequest


LOGGER = logging.getLogger("amneziawg_bot")
NAME_PATTERN = re.compile(r"^[A-Za-zА-Яа-яЁё0-9_.-]{1,32}$")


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

    def active_clients(self) -> list[sqlite3.Row]:
        with self.connection() as connection:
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


async def start_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE, admin_ids: set[int]
) -> None:
    if not _authorized(update, admin_ids):
        await update.effective_message.reply_text("Доступ запрещён.")
        return
    await update.effective_message.reply_text(
        "Бот AmneziaWG готов.\n"
        "/new <имя> — создать клиента\n"
        "/clients — список активных клиентов\n"
        "/revoke <id> — отозвать клиента"
    )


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
    row = await asyncio.to_thread(store.get, context.args[0])
    if row is None or not row["active"]:
        await message.reply_text("Активный клиент с таким ID не найден.")
        return
    manager = managers.get(row["server_id"])
    if manager is None:
        await message.reply_text("Сервер клиента не настроен; отозвать его автоматически нельзя.")
        return
    try:
        name = await asyncio.to_thread(manager.revoke_client, context.args[0])
        await message.reply_text(f"Клиент {name} отозван.")
    except Exception as exc:
        LOGGER.exception("Failed to revoke a client")
        await message.reply_text(f"Не удалось отозвать клиента: {exc}")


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
