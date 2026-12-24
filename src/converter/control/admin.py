"""Manual server-console bootstrap and password recovery; never accepts a password argument."""

import argparse
import getpass
import sys

from converter.control.paths import identity_store, prepare_control_directory
from converter.security.store import AccessError, validate_password


def main():
    """Bootstrap or recover the account used by the web service on this platform."""
    parser = argparse.ArgumentParser(prog="ip-media-tool-admin")
    parser.add_argument("action", choices=["bootstrap", "reset-password"])
    parser.add_argument("--username")
    args = parser.parse_args()
    prepare_control_directory()
    store = identity_store("admin.jsonl")
    store.initialize()
    try:
        if args.action == "bootstrap" and store.ready():
            raise AccessError("Адміністратор уже існує. Для відновлення використовуйте reset-password.")
        username = (args.username or input("Логін: ")).strip().lower()
        display_name = input("Ім’я адміністратора: ").strip() if args.action == "bootstrap" else ""
        password = getpass.getpass("Новий пароль (12–128 символів): ")
        validate_password(password)
        if password != getpass.getpass("Повторіть пароль: "):
            raise AccessError("Паролі не збігаються.")
        if args.action == "bootstrap":
            store.bootstrap(username, display_name or username, password)
            print("Адміністратора створено. Тепер можна входити через браузер.")
        else:
            store.console_reset(username, password)
            print("Пароль змінено, попередні сесії завершені.")
    except (AccessError, EOFError, KeyboardInterrupt) as error:
        print(str(error) or "Скасовано.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
