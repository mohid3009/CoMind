"""Create owner accounts: python -m hub.admin add-owner NAME --credits N [--operator]"""
import argparse
import getpass

from hub.store import Refused, Store


def main():
    parser = argparse.ArgumentParser(prog="python -m hub.admin")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add-owner")
    add.add_argument("name")
    add.add_argument("--credits", type=int, required=True)
    add.add_argument("--operator", action="store_true")
    add.add_argument("--db", default="hub.db")
    args = parser.parse_args()
    password = getpass.getpass("Password: ")
    if not password:
        raise SystemExit("The password cannot be empty")
    try:
        Store(args.db).add_owner(args.name, password, args.credits, operator=args.operator)
    except Refused as error:
        raise SystemExit(error.message)
    print(f"Added {args.name}")


if __name__ == "__main__":
    main()
