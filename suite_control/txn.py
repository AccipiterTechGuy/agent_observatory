"""Crash-safe filesystem transactions for the installer — how a staged env becomes
the ACTIVE env without the product ever being left without a working one.

One category: the durable-journal + promote/rollback machinery, extracted verbatim from
``install.py`` (PLAN_ARCH_REFACTOR card B6). :mod:`suite_control.install` re-exports every
name here, so ``from suite_control.install import EnvPromotion`` keeps working.

The invariants live with the code that enforces them (see :class:`EnvPromotion`): nothing
is deleted before its replacement has passed validation, and every destructive move is
preceded by a durably-journalled record of the intent.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .durability import fsync_parent_dir


# Promotion phases, durably journalled so a killed process can be healed by the next
# run. Deliberately only TWO: the journal records INTENT up front (write-ahead), and
# TXN_VERIFIED is the single durable proof that the promoted env passed final
# validation, written before any cleanup. Intermediate "I moved X" marks would be a
# trap — a kill between the move and its mark would leave the journal claiming less
# than actually happened. Instead the journal records ``had_active`` at begin time,
# which together with the on-disk state determines the recovery unambiguously.
TXN_BEGIN = "begin"        # journal written; the swap may be anywhere in flight
TXN_VERIFIED = "verified"  # post-promotion smoke passed; the backup is now droppable


# --------------------------------------------------------------------------- #
# Filesystem primitives — bounded retries so a transient Windows file-lock
# (antivirus/indexer handle) does not corrupt a promotion.                     #
# --------------------------------------------------------------------------- #
def _retry_fs(op: Callable[[], object], *, attempts: int = 6, delay: float = 0.2):
    last: Exception | None = None
    for index in range(attempts):
        try:
            return op()
        except (PermissionError, OSError) as exc:
            last = exc
            if index == attempts - 1:
                raise
            time.sleep(delay * (index + 1))
    if last:
        raise last


def _rmtree(path: Path) -> None:
    if not path.exists():
        return
    def _onerror(func, target, _exc):  # noqa: ANN001 - shutil callback signature
        try:
            os.chmod(target, 0o700)
            func(target)
        except OSError:
            pass
    _retry_fs(lambda: shutil.rmtree(path, onerror=_onerror))


def _move(src: Path, dst: Path) -> None:
    _retry_fs(lambda: shutil.move(str(src), str(dst)))


def _quarantine(path: Path) -> Path | None:
    """Set a suspected-bad asset aside instead of deleting it.

    A validity check is a heuristic about someone else's data: it can be WRONG (one
    false negative here already destroyed a good, expensive-to-refetch model). The
    installer's rule for envs — preserve, never delete — applies to assets too, so a
    rejected file is renamed and left for the operator to inspect or restore.
    """
    if not path.exists():
        return None
    target = path.with_name(path.name + ".corrupt")
    if target.exists():
        _rmtree(target) if target.is_dir() else target.unlink(missing_ok=True)
    try:
        _move(path, target)
        return target
    except OSError:
        return None


class JournalError(RuntimeError):
    """A crash-recovery journal could not be durably written or read back.

    Fatal by design: the journal is the ONLY thing that makes a promotion recoverable,
    so continuing without it would silently regress to a non-transactional commit —
    backups would be dropped with no record able to undo it.
    """


def _journal_write(path: Path, payload: dict) -> None:
    """Persist a journal atomically AND durably, then prove it reads back.

    ``os.replace`` alone only buys atomicity: without fsync the bytes (and the rename)
    can still be lost on power failure, which is exactly the case these journals exist
    for. Raises :class:`JournalError` rather than returning quietly — a caller that
    cannot journal must not proceed to mutate anything.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with temp.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        # Make the RENAME durable too. This is not best-effort: where the platform
        # supports it, a directory fsync that fails means the journal's existence is
        # not proven across power loss — and this function's whole contract is that a
        # successful return licenses dropping backups. So let it raise.
        fsync_parent_dir(path)
        readback = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        temp.unlink(missing_ok=True)
        raise JournalError(f"could not durably write the journal {path}: {exc}") from exc
    if readback != payload:
        raise JournalError(f"journal {path} did not read back as written")


class RollbackError(RuntimeError):
    """A promotion failed AND the rollback failed — BOTH the old and new env are
    preserved on disk (nothing deleted) so the operator can recover by hand."""

    def __init__(self, *, old_env: Path, new_env: Path, active: Path,
                 cause: BaseException, rollback_error: BaseException):
        self.old_env, self.new_env, self.active = old_env, new_env, active
        # Kept for backward compatibility with earlier field names.
        self.backup, self.staging = old_env, new_env
        self.cause, self.rollback_error = cause, rollback_error
        super().__init__(
            f"promotion into {active} failed ({cause!r}) and rollback also failed "
            f"({rollback_error!r}); nothing deleted — previous env preserved at {old_env}, "
            f"new env preserved at {new_env}"
        )


@dataclass(slots=True)
class EnvPromotion:
    """Promote a staged env into ``active`` transactionally.

    Invariants the rollback guarantees:
      * an interruption (incl. KeyboardInterrupt) at any point leaves the PREVIOUS
        env restored to ``active`` when one existed — the product stays operational;
      * the new (failed) env is moved aside, never deleted, BEFORE the old env is
        restored, so a rollback double-fault preserves both on disk;
      * the previous env is deleted only after the new one passes final validation.

    Same-parent moves resolve to a single atomic ``os.rename`` (all-or-nothing under
    an interrupt); the try/except-``BaseException`` covers the gap between the two
    renames, and ``.failed`` is a stable preservation slot beside ``active``.
    """

    active: Path
    staging: Path
    backup: Path
    had_active: bool = False

    @property
    def _failed(self) -> Path:
        return self.active.parent / f".{self.active.name}.failed"

    def run(self, verify: Callable[[Path], None]) -> None:
        """Swap the staged env in and validate it — but do NOT commit.

        The backup is deliberately RETAINED: its owner (the tier) decides whether the
        whole tier passed. ``commit()`` drops it; ``rollback_promoted()`` puts it back
        when a LATER component in the same tier fails.
        """
        self.had_active = self.active.exists()
        try:
            if self.had_active:
                _move(self.active, self.backup)      # old env -> backup (atomic rename)
            _move(self.staging, self.active)         # new env -> active (NOT yet validated)
            verify(self.active)                      # re-home + post-promotion product smoke
        except BaseException as cause:               # noqa: BLE001 - incl. KeyboardInterrupt
            self._rollback(self.had_active, cause)
            raise

    def commit(self) -> None:
        """Drop the previous env — only ever called once the whole tier is verified."""
        for junk in (self.backup, self._failed, self.staging):
            if junk.exists():
                _rmtree(junk)

    def rollback_promoted(self, cause: BaseException) -> None:
        """Undo an already-promoted+verified component because its TIER failed."""
        self._rollback(self.had_active, cause)

    def _rollback(self, had_active: bool, cause: BaseException) -> None:
        failed = self._failed
        try:
            # Preserve whatever now sits in the active slot (the incomplete/failed new
            # env) by MOVING it aside — never delete before the old env is safe.
            if self.active.exists():
                if failed.exists():
                    _rmtree(failed)
                _move(self.active, failed)
            # Restore the previous env so the product stays operational.
            if had_active and self.backup.exists() and not self.active.exists():
                _move(self.backup, self.active)
        except BaseException as rollback_error:      # noqa: BLE001
            new_env = failed if failed.exists() else (self.active if self.active.exists() else self.staging)
            raise RollbackError(old_env=self.backup, new_env=new_env, active=self.active,
                                cause=cause, rollback_error=rollback_error) from rollback_error
        # Rollback succeeded (or this was a fresh install with no prior env): the failed
        # new env is discarded, and a fresh-install failure leaves the slot empty.
        if not had_active and self.active.exists():
            _rmtree(self.active)
        for junk in (failed, self.staging):
            if junk.exists():
                _rmtree(junk)
