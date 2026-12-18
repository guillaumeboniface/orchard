"""File-locked fixed-slot resource pool broker with FIFO/priority queueing and slot runner."""

from __future__ import annotations

import fcntl
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from orchard.config import OrchardConfig, SlotConfig

URGENT = "urgent"
STANDARD = "standard"
PRIORITIES = (URGENT, STANDARD)
POLL_SECONDS = 2.0


class BrokerError(RuntimeError):
    """Raised when a lease cannot be acquired or released."""


@dataclass
class Lease:
    slot: str
    pool: str
    holder: str
    acquired_at: float
    expires_at: float
    heartbeat_at: float
    pid: int | None = None
    priority: str = STANDARD
    note: str = ""
    remote_host: str | None = None
    remote_slot: str | None = None
    remote_acquired_at: float | None = None

    def is_expired(self, now: float | None = None) -> bool:
        t = time.time() if now is None else now
        return t >= self.expires_at

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Lease:
        return cls(
            slot=str(data["slot"]),
            pool=str(data["pool"]),
            holder=str(data["holder"]),
            acquired_at=float(data["acquired_at"]),
            expires_at=float(data["expires_at"]),
            heartbeat_at=float(data.get("heartbeat_at", data["acquired_at"])),
            pid=int(data["pid"]) if data.get("pid") is not None else None,
            priority=str(data.get("priority", STANDARD)),
            note=str(data.get("note", "")),
            remote_host=str(data["remote_host"]) if data.get("remote_host") else None,
            remote_slot=str(data["remote_slot"]) if data.get("remote_slot") else None,
            remote_acquired_at=(
                float(data["remote_acquired_at"])
                if data.get("remote_acquired_at") is not None
                else None
            ),
        )


@dataclass
class Waiter:
    ticket_id: str
    pool: str
    holder: str
    priority: str
    created_at: float
    heartbeat_at: float
    pid: int
    preferred_slot: str | None = None
    exclude_slots: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Waiter:
        return cls(
            ticket_id=str(data["ticket_id"]),
            pool=str(data["pool"]),
            holder=str(data["holder"]),
            priority=str(data.get("priority", STANDARD)),
            created_at=float(data["created_at"]),
            heartbeat_at=float(data.get("heartbeat_at", data["created_at"])),
            pid=int(data["pid"]),
            preferred_slot=str(data["preferred_slot"]) if data.get("preferred_slot") else None,
            exclude_slots=[str(s) for s in (data.get("exclude_slots") or [])],
        )


def _pid_alive(pid: int | None) -> bool:
    if pid is None or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None


class PoolBroker:
    """Flock-synchronized broker over fixed-size resource pools."""

    def __init__(self, config: OrchardConfig) -> None:
        self.config = config
        self.root = config.paths.broker_dir
        self.slots_dir = self.root / "slots"
        self.queue_dir = self.root / "queue"

    @contextmanager
    def _guard(self) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        self.slots_dir.mkdir(parents=True, exist_ok=True)
        self.queue_dir.mkdir(parents=True, exist_ok=True)
        with (self.root / ".guard").open("a", encoding="utf-8") as guard_fh:
            fcntl.flock(guard_fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(guard_fh, fcntl.LOCK_UN)

    def _slot_path(self, slot: str) -> Path:
        return self.slots_dir / f"{slot}.json"

    def _waiter_path(self, ticket_id: str) -> Path:
        return self.queue_dir / f"{ticket_id}.json"

    def _read_lease(self, slot: str) -> Lease | None:
        data = _read_json(self._slot_path(slot))
        if not data:
            return None
        try:
            return Lease.from_dict(data)
        except (KeyError, TypeError, ValueError):
            return None

    def _list_waiters_unlocked(self) -> list[Waiter]:
        waiters: list[Waiter] = []
        if not self.queue_dir.exists():
            return waiters
        for p in self.queue_dir.glob("*.json"):
            data = _read_json(p)
            if not data:
                continue
            try:
                waiters.append(Waiter.from_dict(data))
            except (KeyError, TypeError, ValueError):
                continue
        waiters.sort(key=lambda w: (0 if w.priority == URGENT else 1, w.created_at, w.ticket_id))
        return waiters

    def _reap_unlocked(self, now: float) -> tuple[list[str], list[str]]:
        reaped_leases: list[str] = []
        reaped_waiters: list[str] = []
        stale_after = self.config.defaults.stale_waiter_seconds

        if self.slots_dir.exists():
            for p in self.slots_dir.glob("*.json"):
                lease = self._read_lease(p.stem)
                if lease is None or lease.is_expired(now) or not _pid_alive(lease.pid):
                    try:
                        p.unlink()
                        reaped_leases.append(p.stem)
                    except OSError:
                        pass

        for w in self._list_waiters_unlocked():
            if (now - w.heartbeat_at) > stale_after or not _pid_alive(w.pid):
                try:
                    self._waiter_path(w.ticket_id).unlink()
                    reaped_waiters.append(w.ticket_id)
                except OSError:
                    pass

        return reaped_leases, reaped_waiters

    def _candidate_slots(
        self,
        pool: str,
        preferred_slot: str | None,
        exclude_slots: set[str] | None = None,
    ) -> list[str]:
        pool_slots = self.config.pool_slots(pool)
        if preferred_slot is not None:
            if preferred_slot not in pool_slots:
                raise BrokerError(
                    f"Slot {preferred_slot!r} is not in pool {pool!r} (slots: {pool_slots})"
                )
            return [preferred_slot]
        if exclude_slots:
            return [s for s in pool_slots if s not in exclude_slots]
        return pool_slots

    def _try_claim_unlocked(
        self,
        pool: str,
        holder: str,
        ttl_minutes: int,
        priority: str,
        preferred_slot: str | None,
        pid: int | None,
        note: str,
        ticket_id: str | None,
        now: float,
        exclude_slots: set[str] | None = None,
    ) -> Lease | None:
        candidates = self._candidate_slots(pool, preferred_slot, exclude_slots=exclude_slots)
        free_slots = [s for s in candidates if self._read_lease(s) is None]
        if not free_slots:
            return None
        if preferred_slot is None and len(free_slots) > 1:
            free_slots.sort(key=lambda s: 1 if self.config.is_slot_remote(s) else 0)

        waiters = self._list_waiters_unlocked()
        for slot in free_slots:
            blocked_by_earlier = False
            for w in waiters:
                if ticket_id is not None and w.ticket_id == ticket_id:
                    break
                w_candidates = self._candidate_slots(
                    w.pool,
                    w.preferred_slot,
                    exclude_slots=set(w.exclude_slots) or None,
                )
                if slot in w_candidates:
                    blocked_by_earlier = True
                    break
            if blocked_by_earlier:
                continue

            lease = Lease(
                slot=slot,
                pool=pool,
                holder=holder,
                acquired_at=now,
                expires_at=now + ttl_minutes * 60,
                heartbeat_at=now,
                pid=pid,
                priority=priority,
                note=note,
            )
            _atomic_write_json(self._slot_path(slot), lease.to_dict())
            if ticket_id is not None:
                try:
                    self._waiter_path(ticket_id).unlink()
                except OSError:
                    pass
            return lease

        return None

    def acquire(
        self,
        pool: str,
        holder: str,
        *,
        ttl_minutes: int | None = None,
        priority: str = STANDARD,
        wait: bool = False,
        timeout_seconds: float | None = None,
        slot: str | None = None,
        track_pid: bool = True,
        note: str = "",
        poll_seconds: float = POLL_SECONDS,
        exclude_slots: set[str] | None = None,
    ) -> Lease:
        if priority not in PRIORITIES:
            raise BrokerError(f"Invalid priority {priority!r}; expected one of {PRIORITIES}")
        ttl = self.config.defaults.lease_ttl_minutes if ttl_minutes is None else ttl_minutes
        pid = os.getpid() if track_pid else None
        if not self._candidate_slots(pool, slot, exclude_slots=exclude_slots):
            raise BrokerError(f"No eligible slots left in pool {pool!r}")

        deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
        ticket_id: str | None = None

        try:
            while True:
                now = time.time()
                with self._guard():
                    self._reap_unlocked(now)
                    lease = self._try_claim_unlocked(
                        pool=pool,
                        holder=holder,
                        ttl_minutes=ttl,
                        priority=priority,
                        preferred_slot=slot,
                        pid=pid,
                        note=note,
                        ticket_id=ticket_id,
                        now=now,
                        exclude_slots=exclude_slots,
                    )
                    if lease is not None:
                        return lease

                    if not wait:
                        raise BrokerError(
                            f"No free slot in pool {pool!r}"
                            + (f" (requested slot {slot!r})" if slot else "")
                        )

                    if deadline is not None and time.monotonic() >= deadline:
                        raise BrokerError(f"Timed out waiting for a slot in pool {pool!r}")

                    if ticket_id is None:
                        ticket_id = f"{int(now * 1000)}-{uuid.uuid4().hex[:8]}"
                        waiter = Waiter(
                            ticket_id=ticket_id,
                            pool=pool,
                            holder=holder,
                            priority=priority,
                            created_at=now,
                            heartbeat_at=now,
                            pid=os.getpid(),
                            preferred_slot=slot,
                            exclude_slots=sorted(exclude_slots) if exclude_slots else [],
                        )
                    else:
                        existing = _read_json(self._waiter_path(ticket_id))
                        waiter = (
                            Waiter.from_dict(existing)
                            if existing
                            else Waiter(
                                ticket_id=ticket_id,
                                pool=pool,
                                holder=holder,
                                priority=priority,
                                created_at=now,
                                heartbeat_at=now,
                                pid=os.getpid(),
                                preferred_slot=slot,
                                exclude_slots=sorted(exclude_slots) if exclude_slots else [],
                            )
                        )
                        waiter.heartbeat_at = now
                    _atomic_write_json(self._waiter_path(ticket_id), waiter.to_dict())

                time.sleep(poll_seconds)
        finally:
            if ticket_id is not None:
                with self._guard():
                    try:
                        self._waiter_path(ticket_id).unlink()
                    except OSError:
                        pass

    def release(
        self,
        slot: str,
        holder: str | None = None,
        *,
        force: bool = False,
        expected_acquired_at: float | None = None,
    ) -> bool:
        with self._guard():
            lease = self._read_lease(slot)
            if lease is None:
                return False
            if expected_acquired_at is not None and lease.acquired_at != expected_acquired_at:
                return False
            if not force and holder is not None and lease.holder != holder:
                raise BrokerError(
                    f"Slot {slot!r} is held by {lease.holder!r}, not {holder!r} (pass force=True)"
                )
            try:
                self._slot_path(slot).unlink()
                return True
            except FileNotFoundError:
                return False

    def release_holder(self, holder: str) -> list[str]:
        released: list[str] = []
        with self._guard():
            if not self.slots_dir.exists():
                return released
            for p in self.slots_dir.glob("*.json"):
                lease = self._read_lease(p.stem)
                if lease is not None and lease.holder == holder:
                    try:
                        p.unlink()
                        released.append(p.stem)
                    except OSError:
                        pass
        return released

    def get_lease(self, slot: str) -> Lease | None:
        with self._guard():
            return self._read_lease(slot)

    def heartbeat(
        self,
        slot: str,
        holder: str,
        extend_minutes: int | None = None,
        *,
        expected_acquired_at: float | None = None,
    ) -> Lease:
        with self._guard():
            lease = self._read_lease(slot)
            if lease is None or lease.holder != holder:
                raise BrokerError(f"Slot {slot!r} is not held by {holder!r}")
            if expected_acquired_at is not None and lease.acquired_at != expected_acquired_at:
                raise BrokerError(f"Slot {slot!r} lease was replaced")
            now = time.time()
            lease.heartbeat_at = now
            if extend_minutes is not None:
                lease.expires_at = max(lease.expires_at, now + extend_minutes * 60)
            _atomic_write_json(self._slot_path(slot), lease.to_dict())
            return lease

    def reap(self) -> tuple[list[str], list[str]]:
        with self._guard():
            return self._reap_unlocked(time.time())

    def status(self) -> dict[str, Any]:
        with self._guard():
            now = time.time()
            self._reap_unlocked(now)
            all_slots: dict[str, Lease | None] = {}
            for pool_slots in self.config.pools.values():
                for slot in pool_slots:
                    if slot not in all_slots:
                        all_slots[slot] = self._read_lease(slot)
            waiters = self._list_waiters_unlocked()
            return {
                "pools": self.config.pools,
                "slots": all_slots,
                "waiters": waiters,
                "now": now,
            }


def run_command_in_pool(
    config: OrchardConfig,
    pool: str,
    cmd: list[str],
    *,
    holder: str,
    cwd: Path | None = None,
    slot: str | None = None,
    ttl_minutes: int | None = None,
    priority: str = STANDARD,
    wait: bool = True,
    timeout_seconds: float | None = None,
) -> int:
    """Acquire a pool slot lease, run `cmd` locally or over SSH with heartbeat, and release."""
    broker = PoolBroker(config)
    lease = broker.acquire(
        pool=pool,
        holder=holder,
        ttl_minutes=ttl_minutes,
        priority=priority,
        wait=wait,
        timeout_seconds=timeout_seconds,
        slot=slot,
        note=" ".join(cmd)[:120],
    )

    stop_hb = threading.Event()
    extend_min = ttl_minutes or config.defaults.lease_ttl_minutes

    def _heartbeat_loop() -> None:
        while not stop_hb.wait(30.0):
            try:
                broker.heartbeat(
                    lease.slot,
                    holder,
                    extend_minutes=extend_min,
                    expected_acquired_at=lease.acquired_at,
                )
            except BrokerError:
                break

    hb_thread = threading.Thread(target=_heartbeat_loop, daemon=True)
    hb_thread.start()

    try:
        sc: SlotConfig = config.slot_config(lease.slot)
        env = os.environ.copy()
        env.update(config.defaults.env)
        env.update(sc.env)
        env["ORCHARD_CONTEXT"] = config.context
        env["ORCHARD_POOL"] = pool
        env["ORCHARD_SLOT"] = lease.slot
        env["ORCHARD_HOLDER"] = holder

        if sc.is_remote:
            remote_parts: list[str] = []
            for k, v in sc.env.items():
                remote_parts.append(f"export {k}={shlex.quote(v)}")
            remote_parts.append(f"export ORCHARD_CONTEXT={shlex.quote(config.context)}")
            remote_parts.append(f"export ORCHARD_POOL={shlex.quote(pool)}")
            remote_parts.append(f"export ORCHARD_SLOT={shlex.quote(lease.slot)}")
            if sc.workdir:
                remote_parts.append(f"cd {shlex.quote(sc.workdir)}")
            remote_parts.append(" ".join(shlex.quote(a) for a in cmd))
            remote_script = " && ".join(remote_parts)
            proc = subprocess.run(["ssh", sc.ssh_host, "bash", "-lc", remote_script], check=False)
            return proc.returncode

        run_cmd = list(cmd)
        mem_max = sc.memory_max or config.cgroups.slot_memory_max
        if config.cgroups.enabled and mem_max and shutil.which("systemd-run"):
            unit = f"{config.systemd_unit_prefix}-slot-{lease.slot}-{os.getpid()}"
            run_cmd = [
                "systemd-run",
                "--user",
                "--scope",
                "--quiet",
                f"--unit={unit}",
                "-p",
                f"MemoryMax={mem_max}",
                "--",
                *run_cmd,
            ]
        run_cwd = str(Path(sc.workdir).expanduser()) if sc.workdir else (str(cwd) if cwd else None)
        proc = subprocess.run(run_cmd, cwd=run_cwd, env=env, check=False)
        return proc.returncode
    finally:
        stop_hb.set()
        hb_thread.join(timeout=1.0)
        broker.release(lease.slot, holder, expected_acquired_at=lease.acquired_at)
