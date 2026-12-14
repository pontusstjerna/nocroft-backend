"""Print a USERS entry for a username and a password typed at the prompt."""

from __future__ import annotations

import argparse
import getpass
import sys

from nocroft_backend.passwords import hash_password

MIN_PASSWORD_LENGTH = 12


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("username")
    username: str = parser.parse_args().username
    if not username or ":" in username or ";" in username:
        sys.exit("The username cannot be empty or contain ':' or ';'.")

    password = getpass.getpass("Password: ")
    if len(password) < MIN_PASSWORD_LENGTH:
        sys.exit(f"Use at least {MIN_PASSWORD_LENGTH} characters.")
    if getpass.getpass("Repeat password: ") != password:
        sys.exit("The passwords do not match.")

    print(f"{username}:{hash_password(password)}")


if __name__ == "__main__":
    main()
