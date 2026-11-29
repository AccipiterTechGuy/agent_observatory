"""Serial controller dispatcher, independent of the native AppKit UI thread.

The same controller/VoiceFlow callbacks that use GLib on Linux run here on
one Python worker thread. Cocoa UI and audio remain in the Swift process.

Changed 2026-11-11: mirror GLib source semantics instead of approximating them —
an idle callback returning True runs again on the next turn, a timeout callback
returning True is re-armed after its interval (it used to be re-queued at once,
a busy loop), ``source_remove`` cancels either, and finished one-shot sources
release their tokens so the cancelled set cannot grow without bound.
"""
from __future__ import annotations

import concurrent.futures
import itertools
import logging
import queue
import threading

SOURCE_REMOVE = False
SOURCE_CONTINUE = True


class Dispatcher:
    def __init__(self):
        self.queue = queue.Queue()
        self.tokens = itertools.count(1)
        self.cancelled: set[int] = set()
        self._lock = threading.Lock()
        self.thread = threading.Thread(target=self._run, daemon=True, name="mac-controller")
        self.thread.start()

    def _run(self):
        while True:
            token, callback, args, interval = self.queue.get()
            with self._lock:
                if token in self.cancelled:
                    self.cancelled.discard(token)
                    continue
            try:
                again = callback(*args) is True
            except Exception:
                logging.exception("Mac controller callback failed")
                again = False
            if not again:
                continue
            if interval is None:
                self.queue.put((token, callback, args, None))
            else:
                self._arm(token, interval, callback, args)

    def _arm(self, token, seconds, callback, args):
        def fire():
            self.queue.put((token, callback, args, seconds))
        timer = threading.Timer(max(0.0, float(seconds)), fire)
        timer.daemon = True
        timer.start()

    def idle_add(self, callback, *args):
        token = next(self.tokens)
        self.queue.put((token, callback, args, None))
        return token

    def timeout_add(self, milliseconds, callback, *args):
        token = next(self.tokens)
        self._arm(token, milliseconds / 1000.0, callback, args)
        return token

    def timeout_add_seconds(self, seconds, callback, *args):
        token = next(self.tokens)
        self._arm(token, seconds, callback, args)
        return token

    def source_remove(self, token):
        with self._lock:
            self.cancelled.add(token)
        return True

    def call(self, callback, *args, timeout=30):
        """Run on the controller thread and return its result (re-entrant)."""
        if threading.current_thread() is self.thread:
            return callback(*args)
        result = concurrent.futures.Future()

        def invoke():
            try:
                result.set_result(callback(*args))
            except BaseException as exc:  # noqa: BLE001 - re-raised in the caller
                result.set_exception(exc)
            return False
        self.idle_add(invoke)
        return result.result(timeout=timeout)


dispatcher = Dispatcher()
