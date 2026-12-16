# SPDX-License-Identifier: GPL-3.0-or-later
"""Installs whose file work runs on a worker next to the library's storage.

protocol.py is shared by both sides; the rest is the app's side, starting at
hooks.py (where it plugs in) and installs.py; the worker itself is in worker/
at the repository root.
"""
