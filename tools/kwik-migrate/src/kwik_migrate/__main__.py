"""The program ``kwik-migrate``: it loads the command line, which takes a moment, and runs it."""

import sys


def main() -> int:
    """Run the command line; Ctrl-C while it is loaded ends the program as it does later, without a traceback."""
    try:
        from kwik_migrate import cli  # noqa: PLC0415
    except KeyboardInterrupt:
        print("kwik-migrate: interrupted; no file was changed", file=sys.stderr)  # noqa: T201
        return 130
    return cli.main()


if __name__ == "__main__":
    sys.exit(main())
