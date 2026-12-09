# Telegram-бот для AmneziaWG

Бот вызывает штатный скрипт Amnezia для создания и удаления клиентов. Он не генерирует ключи самостоятельно и не редактирует конфигурацию AWG. Управление доступно только Telegram ID из `TELEGRAM_ADMIN_IDS`.

После `/new` бот отправляет клиентский `.conf`, текст `vpn://`-ссылки и один QR-код этой ссылки для импорта в AmneziaVPN.

## Требования

- Linux-сервер с работающим AmneziaWG и `/root/awg/manage_amneziawg.sh`.
- Python 3.10 или новее.
- Бот, созданный через `@BotFather`.

Служба запускается от root, чтобы вызвать скрипт и применить изменения AWG. Конфигурации клиентов хранятся в закрытом каталоге `/var/lib/amneziawg-bot`.

## Установка

1. Разместите файлы проекта в `/opt/amneziawg-bot`.
2. Установите копию скрипта Amnezia в доступный службе каталог:

   ```sh
   install -o root -g root -m 755 /root/awg/manage_amneziawg.sh /usr/local/sbin/manage_amneziawg.sh
   ```

   Бот передаёт скрипту каталог для клиентских файлов и логов внутри `/var/lib/amneziawg-bot`; исходный каталог `/root/awg` службе открывать не нужно.

3. Создайте виртуальное окружение и установите зависимости:

   ```sh
   cd /opt/amneziawg-bot
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```

4. Скопируйте `servers.example.json` в `/opt/amneziawg-bot/servers.json` и проверьте настройки каждого сервера:
   - `client_script` — путь к скрипту Amnezia;
   - `config_path` — конфигурация AWG-сервера;
   - `endpoint` — публичный адрес сервера и порт для списка `/servers`.

   Клиентские файлы и журнал скрипта сохраняются отдельно для каждого сервера в `STATE_DIR/clients/<id>`. Этот каталог передаётся как `--conf-dir` и должен содержать файлы установки Amnezia `awgsetup_cfg.init` и `awg_common.sh`, а также каталог `keys`. Для сервера `main` с `STATE_DIR=/var/lib/amneziawg-bot` подготовьте его:

   ```sh
   install -d -o root -g root -m 700 /var/lib/amneziawg-bot/clients/main/keys
   install -o root -g root -m 600 /root/awg/awgsetup_cfg.init /var/lib/amneziawg-bot/clients/main/awgsetup_cfg.init
   install -o root -g root -m 700 /root/awg/awg_common.sh /var/lib/amneziawg-bot/clients/main/awg_common.sh
   ```

   Для других ID серверов или нестандартного `STATE_DIR` скорректируйте путь назначения. Скрипт получает `--json` и `--server-conf`; удаление запускается с `--yes`, без интерактивного запроса.

5. Создайте `/etc/amneziawg-bot.env` на основе `.env.example`. Укажите токен бота и числовой Telegram ID администратора:

   ```sh
   chmod 600 /etc/amneziawg-bot.env /opt/amneziawg-bot/servers.json
   ```

   Бот использует long polling и сам открывает исходящие HTTPS-соединения к `api.telegram.org`. Если прямой доступ недоступен, задайте `TELEGRAM_API_PROXY`.

6. Установите и запустите службу:

   ```sh
   install -m 644 /opt/amneziawg-bot/amneziawg-bot.service /etc/systemd/system/amneziawg-bot.service
   systemctl daemon-reload
   systemctl enable --now amneziawg-bot
   systemctl status amneziawg-bot
   ```

Если конфигурация AWG лежит не в `/etc/amnezia/amneziawg`, измените `ReadWritePaths` в unit-файле. Включите `STATE_DIR` в защищённые резервные копии.

## Использование

- `/start` — меню управления с кнопками создания и удаления пользователя, просмотра списка и серверов.
- Создание кнопками: нажмите «Создать пользователя», введите имя и выберите сервер. Бот отправит `.conf`, `vpn://`-ссылку и QR-код.
- Удаление кнопками: нажмите «Удалить пользователя», выберите сервер, затем пользователя.
- `/cancel` или «В меню» — отменить текущий шаг и вернуться к меню.
- `/new имя` — создать клиента на единственном или сервере по умолчанию.
- `/servers` — показать серверы и их короткие ID.
- `/new имя сервер` — выбрать сервер, если настроено несколько.
- `/clients` — список последних 100 активных клиентов с их ID.
- `/revoke ID` — удалить клиента штатной командой Amnezia, отключить его в списке и удалить его файлы.

Для добавления сервера добавьте запись в JSON с уникальным `id`. При нескольких серверах указывайте его в команде `/new`. Команды принимаются только в личном чате с ботом.

## Проверка и диагностика

```sh
journalctl -u amneziawg-bot -f
awg show awg0
```

Для первой проверки создайте тестового клиента, импортируйте `.conf` или `vpn://`-ссылку в соответствующее приложение Amnezia и убедитесь, что подключение работает. Затем отзовите клиента командой `/revoke`.
