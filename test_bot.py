import asyncio
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from bot import (
    AmneziaWGManager,
    ClientStore,
    CREATE_SERVER,
    CreatedClient,
    REVOKE_CLIENT,
    ServerSettings,
    _qr_image,
    create_name_input,
    new_command,
    parse_script_response,
    revoke_server_action,
)


class AmneziaScriptTests(unittest.TestCase):
    def test_parses_json_after_script_logs(self) -> None:
        output = (
            "INFO: client created\n"
            '{"command":"add","ok":true,"results":'
            '[{"name":"alice","status":"created","conf":"/tmp/alice.conf"}]}\n'
        )
        response = parse_script_response(output, "add")
        self.assertTrue(response["ok"])
        self.assertEqual(response["results"][0]["name"], "alice")

    def test_parser_rejects_output_without_expected_command(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "no JSON response"):
            parse_script_response('{"command":"list","ok":true}', "add")

    def test_create_and_revoke_use_amnezia_script_and_generated_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = ClientStore(root / "clients.sqlite3")
            settings = ServerSettings(
                server_id="main",
                client_script=root / "manage_amneziawg.sh",
                config_path=root / "awg0.conf",
                endpoint="vpn.example.com:51820",
            )
            manager = AmneziaWGManager(settings, store, root)
            config_path = manager.client_output_dir / "alice.conf"
            vpnuri_path = manager.client_output_dir / "alice.vpnuri"
            config_path.write_text(
                "[Interface]\nAddress = 192.0.2.2/32\nPrivateKey = client-private\n",
                encoding="utf-8",
            )
            vpnuri_path.write_text("vpn://example-key\n", encoding="utf-8")
            created_response = {
                "command": "add",
                "ok": True,
                "results": [
                    {
                        "name": "alice",
                        "status": "created",
                        "conf": str(config_path),
                        "vpnuri": str(vpnuri_path),
                    }
                ],
            }
            removed_response = {
                "command": "remove",
                "ok": True,
                "results": [{"name": "alice", "status": "removed"}],
            }
            with patch(
                "bot.subprocess.run",
                side_effect=[
                    subprocess.CompletedProcess([], 0, json.dumps(created_response), ""),
                    subprocess.CompletedProcess([], 0, json.dumps(removed_response), ""),
                ],
            ) as run:
                client = manager.create_client("alice")
                row = store.get(client.client_id)
                self.assertEqual(client.address, "192.0.2.2/32")
                self.assertEqual(client.vpnuri, "vpn://example-key")
                self.assertEqual(client.config_path, config_path)
                self.assertEqual(row["name"], "alice")

                self.assertEqual(manager.revoke_client(client.client_id), "alice")

            add_args = run.call_args_list[0].args[0]
            remove_args = run.call_args_list[1].args[0]
            self.assertIn("add", add_args)
            self.assertIn(f"--conf-dir={manager.client_output_dir}", add_args)
            self.assertIn("--server-conf=" + str(settings.config_path), add_args)
            self.assertIn("remove", remove_args)
            self.assertIn("--yes", remove_args)
            self.assertFalse(store.get(client.client_id)["active"])

    def test_failed_add_is_reported_without_registering_client(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = ClientStore(root / "clients.sqlite3")
            manager = AmneziaWGManager(
                ServerSettings(
                    server_id="main",
                    client_script=root / "manage_amneziawg.sh",
                    config_path=root / "awg0.conf",
                    endpoint="vpn.example.com:51820",
                ),
                store,
                root,
            )
            response = {
                "command": "add",
                "ok": False,
                "results": [{"name": "alice", "status": "exists"}],
            }
            with patch(
                "bot.subprocess.run",
                return_value=subprocess.CompletedProcess([], 1, json.dumps(response), ""),
            ):
                with self.assertRaisesRegex(RuntimeError, "exists"):
                    manager.create_client("alice")
            self.assertEqual(store.active_clients(), [])

    def test_partial_remove_marks_client_inactive_and_reports_apply_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = ClientStore(root / "clients.sqlite3")
            manager = AmneziaWGManager(
                ServerSettings(
                    server_id="main",
                    client_script=root / "manage_amneziawg.sh",
                    config_path=root / "awg0.conf",
                    endpoint="vpn.example.com:51820",
                ),
                store,
                root,
            )
            config_path = manager.client_output_dir / "alice.conf"
            vpnuri_path = manager.client_output_dir / "alice.vpnuri"
            config_path.write_text(
                "[Interface]\nAddress = 192.0.2.2/32\n", encoding="utf-8"
            )
            vpnuri_path.write_text("vpn://example-key", encoding="utf-8")
            created_response = {
                "command": "add",
                "ok": True,
                "results": [
                    {
                        "name": "alice",
                        "status": "created",
                        "conf": str(config_path),
                        "qr": None,
                        "vpnuri": str(vpnuri_path),
                    }
                ],
            }
            partial_remove_response = {
                "command": "remove",
                "ok": False,
                "results": [{"name": "alice", "status": "removed"}],
            }
            with patch(
                "bot.subprocess.run",
                side_effect=[
                    subprocess.CompletedProcess([], 0, json.dumps(created_response), ""),
                    subprocess.CompletedProcess([], 1, json.dumps(partial_remove_response), ""),
                ],
            ):
                client = manager.create_client("alice")
                with self.assertRaisesRegex(RuntimeError, "live interface"):
                    manager.revoke_client(client.client_id)
            self.assertFalse(store.get(client.client_id)["active"])

    def test_new_command_sends_one_config_one_uri_and_one_qr(self) -> None:
        async def run_test() -> None:
            with tempfile.TemporaryDirectory() as directory:
                config_path = Path(directory) / "alice.conf"
                config_path.write_text(
                    "[Interface]\nAddress = 192.0.2.2/32\n", encoding="utf-8"
                )
                client = CreatedClient(
                    client_id="client123",
                    name="alice",
                    address="192.0.2.2/32",
                    config_path=config_path,
                    vpnuri="vpn://example-key",
                )
                manager = Mock()
                manager.create_client.return_value = client
                message = SimpleNamespace(
                    reply_document=AsyncMock(),
                    reply_photo=AsyncMock(),
                    reply_text=AsyncMock(),
                )
                update = SimpleNamespace(
                    effective_user=SimpleNamespace(id=123),
                    effective_chat=SimpleNamespace(type="private"),
                    effective_message=message,
                )
                context = SimpleNamespace(args=["alice"])

                await new_command(update, context, {123}, {"main": manager})

                message.reply_document.assert_awaited_once()
                message.reply_text.assert_awaited_once_with("vpn://example-key")
                message.reply_photo.assert_awaited_once()
                self.assertEqual(
                    message.reply_photo.await_args.kwargs["caption"],
                    "QR-код ключа vpn:// для AmneziaVPN",
                )

        asyncio.run(run_test())

    def test_create_flow_validates_name_then_offers_server_buttons(self) -> None:
        async def run_test() -> None:
            message = SimpleNamespace(
                text="alice",
                reply_text=AsyncMock(),
            )
            update = SimpleNamespace(
                effective_user=SimpleNamespace(id=123),
                effective_chat=SimpleNamespace(type="private"),
                effective_message=message,
            )
            context = SimpleNamespace(user_data={})
            server = ServerSettings(
                server_id="main",
                client_script=Path("manage.sh"),
                config_path=Path("awg0.conf"),
                endpoint="vpn.example.com:51820",
            )

            state = await create_name_input(update, context, {123}, [server])

            self.assertEqual(state, CREATE_SERVER)
            self.assertEqual(context.user_data["pending_client_name"], "alice")
            markup = message.reply_text.await_args.kwargs["reply_markup"]
            self.assertEqual(
                markup.inline_keyboard[0][0].callback_data,
                "create_server:main",
            )

        asyncio.run(run_test())

    def test_revoke_flow_lists_only_clients_on_selected_server(self) -> None:
        async def run_test() -> None:
            with tempfile.TemporaryDirectory() as directory:
                store = ClientStore(Path(directory) / "clients.sqlite3")
                store.add("client1", "main", "alice", "192.0.2.2/32", Path("alice.conf"))
                store.add("client2", "backup", "bob", "192.0.2.3/32", Path("bob.conf"))
                message = SimpleNamespace(reply_text=AsyncMock())
                query = SimpleNamespace(
                    data="revoke_server:main",
                    answer=AsyncMock(),
                )
                update = SimpleNamespace(
                    effective_user=SimpleNamespace(id=123),
                    effective_chat=SimpleNamespace(type="private"),
                    effective_message=message,
                    callback_query=query,
                )

                state = await revoke_server_action(
                    update, SimpleNamespace(), {123}, store
                )

                self.assertEqual(state, REVOKE_CLIENT)
                markup = message.reply_text.await_args.kwargs["reply_markup"]
                client_buttons = [
                    button
                    for row in markup.inline_keyboard
                    for button in row
                    if button.callback_data.startswith("revoke_client:")
                ]
                self.assertEqual(
                    [button.callback_data for button in client_buttons],
                    ["revoke_client:client1"],
                )

        asyncio.run(run_test())

    def test_qr_is_generated_as_png(self) -> None:
        self.assertTrue(
            _qr_image("vpn://example-key").read(8).startswith(b"\x89PNG")
        )


if __name__ == "__main__":
    unittest.main()
