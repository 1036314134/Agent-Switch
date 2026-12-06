"""Windowed PyInstaller entry point."""
import sys

from agent_switch.terminal_readback import READBACK_ARG, readback_main


if __name__ == '__main__':
    if sys.argv[1:2] == [READBACK_ARG]:
        raise SystemExit(readback_main(sys.argv[2:]))
    from agent_switch.__main__ import main
    raise SystemExit(main())
