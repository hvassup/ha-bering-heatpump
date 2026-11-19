import argparse
import sys

from . import analyze, capture, controller, master, transmit


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m hpbus",
                                     description="Passive RS485 sniffer for the heat pump bus.")
    sub = parser.add_subparsers(dest="command", required=True)
    capture.add_commands(sub)
    analyze.add_command(sub)
    transmit.add_command(sub)
    master.add_command(sub)
    controller.add_command(sub)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
