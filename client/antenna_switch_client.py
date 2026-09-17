#!/usr/bin/env python3
"""Antenna Switch desktop client entry point.

The implementation lives in the antenna_switch package next to this script
(config.py, network.py, discovery.py, hotkeys.py, ui/). Run this file
directly -- Python adds its own directory to sys.path, so the package next
to it is importable with no extra setup. See README.md for the protocol
and antenna_switch/app.py for the app's structure.

Dependencies: customtkinter, pynput (pip install customtkinter pynput).
Everything else is Python 3.10+ standard library.
"""

from antenna_switch.app import main

if __name__ == "__main__":
    main()
