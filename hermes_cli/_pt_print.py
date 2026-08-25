"""Cross-thread ANSI printing helper shared between the CLI and the banner.

Originally ``cli.py`` carried a private ``_cprint`` whose docstring captured
the exact failure mode this module exists to fix:

  When called from a background thread while a prompt_toolkit
  ``Application`` is running (the common case for the self-improvement
  background review's ``💾 …`` summary, curator summaries, and other
  bg-thread emissions), a direct ``_pt_print`` races with the input
  area's redraw and the line can end up visually buried behind the
  prompt. Route those cases through ``run_in_terminal`` via
  ``loop.call_soon_threadsafe``, which pauses the input area, prints
  the line above it, and redraws the prompt cleanly.

``hermes_cli/banner.py`` needed the same routing for ``_defer_update_notice``
(issue #83969) but importing ``cli.py`` from ``hermes_cli/`` would create
a circular dependency (``cli.py`` imports banner.py). This module is the
shared sink both call sites reach for. Keep it lean: only depends on
``prompt_toolkit``, never on cli.py, banner.py, or anything that owns a
prompt_toolkit ``Application`` instance.
"""
from __future__ import annotations

import asyncio as _asyncio
from typing import Any

try:
    from prompt_toolkit import print_formatted_text as _pt_print
    from prompt_toolkit.formatted_text import ANSI as _PT_ANSI
except Exception:  # pragma: no cover — prompt_toolkit is a hard dep
    _pt_print = None  # type: ignore[assignment]
    _PT_ANSI = None  # type: ignore[assignment]


def cprint(text: str) -> None:
    """Print ANSI-colored text safely from any thread.

    Three branches, in order:

    1. No prompt_toolkit at all (CI, subprocess worker, plain ``print``
       fallback) — degrade to ``print(text)`` and don't crash the caller.
    2. prompt_toolkit available but no active ``Application`` (banner
       render path, plain CLI mode) — direct ``print_formatted_text`` is
       safe and matches the behavior of spinners / streamed chunks.
    3. Active ``Application`` AND we are *not* on its event-loop thread —
       schedule ``run_in_terminal`` via ``loop.call_soon_threadsafe`` so
       the line prints above the prompt instead of getting buried under
       it. Cross-thread background emissions are the canonical case.

    Branch 3 is the fix for the "deferred update notice doesn't show up
    at all" variant of issue #83969 — the first attempt routed through
    ``prompt_toolkit.print_formatted_text`` directly from the deferred
    background thread, which races the prompt redraw and visually loses
    the line (the "third form" of the bug).
    """
    if _pt_print is None or _PT_ANSI is None:
        try:
            print(text)
        except Exception:
            pass
        return

    # Branch 1: app context isn't loaded yet (banner render) or not
    # running (non-interactive CLI). Direct print is safe.
    app: Any | None = None
    try:
        from prompt_toolkit.application import get_app_or_none

        app = get_app_or_none()
    except Exception:
        app = None

    if app is None or not getattr(app, "_is_running", False):
        try:
            _pt_print(_PT_ANSI(text))
        except Exception:
            # NoConsoleScreenBufferError (Windows), OSError (other). Last-resort
            # degrade to plain print so the caller never breaks over a display
            # helper. Same fallback banner.cprint had before this refactor.
            try:
                print(text)
            except Exception:
                pass
        return

    # Branch 2: app is running. If we are already on the app's event loop
    # thread, direct print is safe (we won't race our own redraw).
    try:
        loop = app.loop  # type: ignore[attr-defined]
    except Exception:
        loop = None
    if loop is None:
        try:
            _pt_print(_PT_ANSI(text))
        except Exception:
            try:
                print(text)
            except Exception:
                pass
        return

    try:
        # Use get_running_loop() instead of get_event_loop() to avoid the
        # DeprecationWarning / RuntimeWarning emitted by Python 3.10+ when
        # get_event_loop() is called from a thread that has no current event
        # loop set (e.g. the process_loop background thread).
        current_loop = _asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    except Exception:
        current_loop = None

    if current_loop is loop and loop.is_running():
        try:
            _pt_print(_PT_ANSI(text))
        except Exception:
            try:
                print(text)
            except Exception:
                pass
        return

    # Branch 3: cross-thread emission. Ask the app's event loop to schedule a
    # ``run_in_terminal`` that wraps the print. This hides the prompt, prints,
    # and redraws. Fire-and-forget — if scheduling fails we fall back to a
    # direct print so the line isn't lost.
    def _schedule() -> None:
        from prompt_toolkit.application import run_in_terminal

        try:
            coro = run_in_terminal(lambda: _pt_print(_PT_ANSI(text)))  # type: ignore[misc]
            if coro is not None and _asyncio.iscoroutine(coro):
                _asyncio.ensure_future(coro)
            # else: run_in_terminal ran the lambda synchronously (mock path);
            # nothing more to do (double-scheduling would print twice).
        except Exception:
            pass  # best-effort; the line may already have been printed

    try:
        loop.call_soon_threadsafe(_schedule)
    except Exception:
        try:
            _pt_print(_PT_ANSI(text))
        except Exception:
            try:
                print(text)
            except Exception:
                pass


def render_markup_to_ansi(text: str) -> str:
    """Render Rich markup to an ANSI escape string (no side effects).

    Used by deferred background-thread prints (``_defer_update_notice`` and
    friends) where we can't call ``Console.print`` directly because:

    1. The interactive CLI installs ``patch_stdout`` once it enters the
       prompt_toolkit session. ``patch_stdout`` wraps ``sys.stdout`` in a
       ``StdoutProxy`` whose ``write()`` strips ESC bytes from any output,
       so anything we write with raw ANSI escapes comes out as the literal
       string ``[1;33m...[0m`` (issue #83969).
    2. By the time the deferred thread runs, the banner frame has already
       been painted, so a fresh ``Console.print`` would interleave its
       output at the wrong cursor position and overwrite the "Available
       Skills" heading.

    Calling this helper converts Rich markup to a complete ANSI sequence
    (foreground/background/bold/dim as configured by the skin), so the
    caller can route the bytes through ``cprint`` (which goes via
    prompt_toolkit's ``print_formatted_text``) or write them straight to
    ``sys.__stdout__`` when ``patch_stdout`` is not active (e.g. the rare
    non-interactive CLI path where the Ink TUI never installs it).
    """
    import io as _io

    from rich.console import Console as _Console

    sink = _io.StringIO()
    capture = _Console(
        file=sink,
        force_terminal=True,
        color_system="truecolor",
        width=10_000,
        no_color=False,
    )
    capture.print(text, end="")
    return sink.getvalue()