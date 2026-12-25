"""Many transactions created, changed and deleted in one call.

Each operation does what the single tools do (Transactions.create, update,
set_status, delete_many) and is saved on its own, as every call is. This module
adds what a long run of them needs:

* Every operation is checked before the first one is written. The check is the
  single tools' own code, run against a Native that stops where a write would
  start, so a batch with a mistake in it writes nothing.
* What operations look up by name (accounts, categories, payees, tags, the
  currency list) is asked once per batch.
* A log on disk records each operation before and after it is written. The same
  batch sent again (a client that timed out and retries, a run that stopped)
  goes on where the log ends and never records an operation twice.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import inspect
import json
import os
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from .accounts import Accounts
from .backups import Backups
from .native import MoneyWizError, Native, arr, s
from .transactions import FIELDS, KIND_ENTITY, Transactions, view
from .values import amount, clean

FOLDER = Path.home() / "Library" / "Application Support" / "moneywiz-mcp" / "batches"
MAX_OPERATIONS = 5000
SECONDS = 200.0  # stop cleanly before MCP clients give a call up (often after 300 s)
DELETE_AT_ONCE = 100  # deletions in a row go through MoneyWiz's bulk delete, this many per save
INLINE = 50  # results listed in the answer itself; the log has all of them
TWIN_DAYS = 7  # how far back an operation that was already recorded is looked for

OPERATIONS = ("create", "update", "delete")
STATUSES = ("cleared", "pending", "reconciled", "unreconciled", "void", "unvoid")
# create()'s parameters by the names the tools give them ("amount" is amount_ in Python).
_CREATE = {name.rstrip("_"): p for name, p in inspect.signature(Transactions.create).parameters.items() if name != "self"}
NUMBERS = {"amount", "fee", "original_amount", "exchange_rate", "transfer_amount", "transfer_exchange_rate"}
LOOKUPS = {"Account", "Category", "Payee", "Tag"}


# -------------------------------------------------------------------- natives

class _Once:
    """A Native that asks each lookup once. An operation may create a payee or a
    tag, which does not matter here: names are handed to MoneyWiz as given."""

    def __init__(self, native: Native, seen: dict):
        self._native, self._seen = native, seen

    def __getattr__(self, name):
        return getattr(self._native, name)

    def _ask(self, method: str, *args, **kwargs):
        key = json.dumps([method, args, kwargs], sort_keys=True, default=str)
        if key not in self._seen:
            self._seen[key] = getattr(self._native, method)(*args, **kwargs)
        return self._seen[key]

    def query(self, entity, **spec):
        return self._ask("query", entity, **spec) if entity in LOOKUPS else self._native.query(entity, **spec)

    def get(self, entity, gid, fields=None):
        return self._ask("get", entity, gid, fields) if entity in LOOKUPS else self._native.get(entity, gid, fields)

    def ask(self, target, selector, args):
        return self._ask("ask", target, selector, args)


class _Reached(Exception):
    """The check got to the point where the operation would be written."""


class _Checking(_Once):
    def __init__(self, native: Native, seen: dict):
        super().__init__(native, seen)
        self.planned: dict[str, dict] = {}  # rows for transactions this batch will create, by key
        self.accounts: dict[str, str] = {}  # every account an operation names or belongs to

    def query(self, entity, **spec):
        result = super().query(entity, **spec)
        if entity == "Account":
            self.accounts.update({r["gid"]: r.get("name") for r in result["items"]})
        return result

    def get(self, entity, gid, fields=None):
        if entity == "Transaction" and gid in self.planned:
            return self.planned[gid]
        row = super().get(entity, gid, fields)
        if entity == "Account" and row:
            self.accounts[row["gid"]] = row.get("name")
        return row

    def invoke(self, *_, **__):
        raise _Reached


class _Writing(_Once):
    sent = False  # whether the ledger may have changed since this was last cleared

    def invoke(self, *args, **kwargs):
        try:
            result = self._native.invoke(*args, **kwargs)
        except MoneyWizError as exc:
            # MoneyWiz's own unsaved changes are looked at before anything is called. Any other
            # failure may have come after the call was carried out and saved.
            self.sent = self.sent or getattr(exc, "kind", None) != "UnsavedChanges"
            raise
        self.sent = True
        return result


# -------------------------------------------------------------------- the log

def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:20]


def _identity(op: dict) -> str:
    """An operation whatever its key, to recognize one that another batch recorded."""
    return _digest({k: v for k, v in op.items() if k != "key"})


class Log:
    """What a batch has done: one JSON object per line. `begin` names the
    operations about to be written, `done` what came of them; `begin` without an
    answer means the server was stopped in between."""

    def __init__(self, path: Path):
        self.path = path
        self._clear()
        with contextlib.suppress(FileNotFoundError):
            for line in path.read_text(encoding="utf-8").splitlines():
                with contextlib.suppress(ValueError):  # a line cut short by the end of the server
                    self._take(json.loads(line))

    def _clear(self):
        self.head: dict = {}
        self.done: dict[int, dict] = {}
        self.unknown: list[int] = []  # begun, and perhaps recorded
        self.failure: tuple[int, str] | None = None  # what the last run stopped at
        self.finished: str | None = None
        self.after: dict | None = None  # the balances then

    def _take(self, entry: dict):
        if "batch" in entry:
            self.head = entry
        elif "begin" in entry:
            self.unknown, self.failure = entry["begin"], None
        elif "done" in entry:
            self.done.update({x["index"]: x for x in entry["done"]})
            self.unknown = []
        elif "failed" in entry:
            self.failure = entry["failed"], entry["error"]
            if not entry.get("perhaps_recorded"):
                self.unknown = []
        elif "finished" in entry:
            self.finished, self.after = entry["finished"], entry["balances"]

    def add(self, **entry):
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        self._take(entry)

    def renew(self, *, keep: bool) -> Log:
        """An empty log for a deliberate repeat; the earlier run's is set aside, unless keep."""
        if not keep:
            self.path.rename(self.path.with_name(f"{self.path.stem}-{time.strftime('%Y%m%d%H%M%S')}.jsonl"))
        self._clear()
        return self


# -------------------------------------------------------------------- batches

class Batches:
    def __init__(self, native: Native, backups: Backups | None = None, folder: Path | None = None,
                 clock=time.monotonic):
        self.n = native
        self.backups = backups or Backups(native)
        self.folder = folder or FOLDER
        self.clock = clock

    def apply(self, operations=None, file: str | None = None, *, dry_run: bool = False, backup: bool = True,
              again: bool = False) -> dict:
        started = self.clock()
        ops = read(operations, file)
        with self._alone():
            log = Log(self.folder / f"{_digest(ops)}.jsonl")
            if log.finished and not again:
                return {"already_applied": log.finished, "note": (
                    "Nothing was done now: this batch was applied before. To record it a second time, pass again=true"
                )} | self._report(ops, log)
            if log.finished:  # again does not restart a batch that stopped halfway: that one goes on
                log = log.renew(keep=dry_run)
            if log.unknown:
                raise MoneyWizError(self._doubt(ops, log))
            if not log.head and not again:
                self._refuse_twins(ops, log)
            todo = [(i, op) for i, op in enumerate(ops) if i not in log.done]
            seen: dict = {}
            plan = self._check(todo, log, seen)
            if dry_run:
                return {"dry_run": True, "operations": len(ops), **plan["summary"],
                        "accounts": sorted(name or gid for gid, name in plan["accounts"].items())}
            if not log.head:
                saved = self.backups.create()["path"] if backup else None
                log.add(batch=log.path.stem, operations=len(ops), started=_now(), backup=saved,
                        accounts=plan["accounts"], balances=self._balances(plan["accounts"]))
            self._run(todo, log, seen, started)
            return self._report(ops, log)

    @contextlib.contextmanager
    def _alone(self):
        """One batch at a time, also across servers."""
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(self.folder / ".lock", "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise MoneyWizError("Another batch is being applied; wait for it to end") from None
            yield

    def _refuse_twins(self, ops: list[dict], log: Log):
        """A corrected copy of a batch that stopped halfway must not record its first half again."""
        creates = {_identity(op): i for i, op in reversed(list(enumerate(ops))) if op["op"] == "create" and i not in log.done}
        since = time.time() - TWIN_DAYS * 86400
        for path in self.folder.glob("*.jsonl"):
            if path == log.path or path.stat().st_mtime < since:
                continue
            twins = sorted(creates[x["hash"]] for x in Log(path).done.values() if x.get("hash") in creates)
            if twins:
                raise MoneyWizError(
                    f"Nothing was written: {len(twins)} of these operations (index {_few(twins)}) were already recorded "
                    f"by an earlier batch ({path}). Leave them out; or, if they are to be recorded a second time, "
                    "pass again=true")

    # ---------------------------------------------------------------- check

    def _check(self, todo: list[tuple[int, dict]], log: Log, seen: dict) -> dict:
        look = _Checking(self.n, seen)
        tx = Transactions(look)
        ids = {x["key"]: x["id"] for x in log.done.values() if x.get("key")}
        gone = {x for entry in log.done.values() if entry["op"] == "delete" for x in [entry["id"], *entry.get("with", [])]}
        rows = self._rows([op.get("id") for _, op in todo if op["op"] == "delete" and isinstance(op.get("id"), str)])
        totals: dict[tuple, list] = {}
        counts, new, also, refunded, errors = dict.fromkeys(OPERATIONS, 0), {"payees": set(), "tags": set()}, [], set(), []

        def create(op):
            fields = _fields(op, _CREATE, "op", "key")
            missing = [k for k, p in _CREATE.items() if p.default is p.empty and k not in fields]
            if missing:
                raise MoneyWizError(f"missing: {', '.join(missing)}")
            key, source = op.get("key"), fields.get("refund_of")
            if key is not None and (not isinstance(key, str) or not key or key in look.planned or key in ids):
                raise MoneyWizError(f"key: a text no other operation uses, got {key!r}")
            if source in gone:
                raise MoneyWizError(f"refund_of: {source} is deleted earlier in this batch")
            if source in ids:
                fields["refund_of"] = ids[source]
            _reach(lambda: tx.create(**_python(fields)))
            if source:
                refunded.add(fields["refund_of"])
            kind = fields["kind"]
            if key is not None:
                look.planned[key] = {"gid": key, "$ref": KIND_ENTITY["transfer_out" if kind == "transfer" else kind]}
            account = tx.accounts.resolve(fields["account"])
            total = totals.setdefault((account["name"], kind), [0, Decimal(0), account["currency"]])
            total[0] += 1
            total[1] += amount(fields["amount"])
            return fields

        def update(op):
            fields = _fields(op, None, "op", "id")
            gid = _id(op)
            if gid in gone:
                raise MoneyWizError(f"{gid} is deleted earlier in this batch")
            if not fields:
                raise MoneyWizError("give at least one field to change")
            changes = {k: v for k, v in fields.items() if k != "status"}
            if changes:
                _reach(lambda: tx.update(gid, **changes))
            else:
                look.accounts.update({x["account_id"]: x.get("account") for x in tx._many([gid]) if x.get("account_id")})
            return fields

        def delete(op):
            _fields(op, (), "op", "id")
            gid = _id(op)
            if gid in gone:
                return {}  # it went with an earlier one
            if gid not in rows:
                raise MoneyWizError(f"Transaction not found: {gid}")
            if gid in refunded:
                raise MoneyWizError(f"{gid} is refunded earlier in this batch")
            extra = tx._goes_with(rows[gid])
            also.extend(extra)
            gone.update([gid, *extra])
            return {}

        for i, op in todo:
            try:
                fields = {"create": create, "update": update, "delete": delete}[op["op"]](op)
            except MoneyWizError as exc:
                errors.append(f"index {i} ({op['op']}): {exc}")
                continue
            counts[op["op"]] += 1
            for name, known, given in (("payees", tx.catalog.payees, fields.get("payee") or []),
                                       ("tags", tx.catalog.tags, fields.get("tags") or [])):
                given = [given] if isinstance(given, str) else given
                if given:
                    new[name].update(set(given) - {x for entry in known() for x in (entry["id"], entry["name"])})
        if errors:
            raise MoneyWizError(f"Nothing was written: {len(errors)} of {len(todo)} operations cannot be carried out.\n"
                                + "\n".join(errors[:INLINE]) + (f"\n… and {len(errors) - INLINE} more" if len(errors) > INLINE else ""))

        listed = {op["id"] for _, op in todo if op["op"] == "delete"}
        also = [x for x in dict.fromkeys(also) if x not in listed]
        look.accounts.update({x["account_id"]: x.get("account") for x in rows.values() if x.get("account_id")})
        look.accounts.update({x["account_id"]: x.get("account") for x in self._rows(also).values() if x.get("account_id")})
        return {"accounts": look.accounts, "summary": clean({
            **{name: counts[name] or None for name in OPERATIONS},
            "creates": [{"account": account, "kind": kind, "count": n, "amount": format(total, "f"), "currency": currency}
                        for (account, kind), (n, total, currency) in totals.items()],
            "also_deleted": also,
            "new_payees": sorted(new["payees"]), "new_tags": sorted(new["tags"])})}

    def _rows(self, ids: list[str]) -> dict[str, dict]:
        """The transactions with these ids that exist, as views."""
        found = {}
        for at in range(0, len(ids), 500):
            found.update({r["gid"]: view(r) for r in self.n.query(
                "Transaction", where=[["GID", "in", arr(s(x) for x in ids[at:at + 500])]], fields=FIELDS)["items"]})
        return found

    # ---------------------------------------------------------------- write

    def _run(self, todo: list[tuple[int, dict]], log: Log, seen: dict, started: float):
        """Carry the operations out in order, until one fails or the time is up."""
        look = _Writing(self.n, seen)
        tx = Transactions(look)
        ids = {x["key"]: x["id"] for x in log.done.values() if x.get("key")}
        gone = {x for entry in log.done.values() if entry["op"] == "delete" for x in [entry["id"], *entry.get("with", [])]}
        at = 0
        while at < len(todo) and self.clock() - started < SECONDS:
            group = [todo[at]]
            while group[0][1]["op"] == "delete" and len(group) < DELETE_AT_ONCE and at + len(group) < len(todo) \
                    and todo[at + len(group)][1]["op"] == "delete":
                group.append(todo[at + len(group)])
            look.sent = False
            log.add(begin=[i for i, _ in group])
            try:
                done = self._delete(tx, group, gone) if group[0][1]["op"] == "delete" else [self._write(tx, *group[0], ids)]
            except MoneyWizError as exc:
                log.add(failed=group[0][0], error=str(exc), perhaps_recorded=look.sent)
                return
            log.add(done=done)
            at += len(group)
        if at == len(todo):
            log.add(finished=_now(), balances=self._balances(log.head["accounts"]))

    def _write(self, tx: Transactions, index: int, op: dict, ids: dict[str, str]) -> dict:
        fields = {k: v for k, v in op.items() if k not in ("op", "key", "id", "status") and v is not None}
        entry = {"index": index, "op": op["op"], "hash": _identity(op)}
        if op["op"] == "create":
            if fields.get("refund_of") in ids:
                fields["refund_of"] = ids[fields["refund_of"]]
            made = tx.create(**_python(fields))
            entry["id"] = made["id"]
            if made.get("other_leg_id"):
                entry["other_leg_id"] = made["other_leg_id"]
            if op.get("key"):
                entry["key"] = op["key"]
                ids[op["key"]] = made["id"]
        else:
            entry["id"] = op["id"]
            if fields:
                tx.update(op["id"], **fields)
        if op.get("status"):
            try:
                tx.set_status(entry["id"], op["status"])
            except MoneyWizError as exc:  # the transaction itself is recorded: go on, and say so
                entry["problem"] = f"status not set to {op['status']}: {exc}"
        return entry

    @staticmethod
    def _delete(tx: Transactions, group: list[tuple[int, dict]], gone: set[str]) -> list[dict]:
        ids = [op["id"] for _, op in group if op["id"] not in gone]
        entries = [{"index": i, "op": "delete", "id": op["id"]} for i, op in group]
        if ids:
            result = tx.delete_many(list(dict.fromkeys(ids)))
            gone.update(result["deleted"])
            extra = [x for x in result.get("also_deleted", []) if x not in {op["id"] for _, op in group}]
            if extra:
                entries[0]["with"] = extra
        return entries

    # ---------------------------------------------------------------- answer

    def _balances(self, accounts: dict[str, str]) -> dict[str, str]:
        return {x["id"]: x.get("balance") for x in Accounts(self.n).list(include_archived=True) if x["id"] in accounts}

    def _report(self, ops: list[dict], log: Log) -> dict:
        done = [log.done[i] for i in sorted(log.done)]
        names = log.head["accounts"]
        after = self._balances(names) if log.after is None else log.after
        also = [x for entry in done for x in entry.get("with", [])]
        out = {
            "complete": bool(log.finished), "operations": len(ops), "done": len(done),
            **{word: sum(x["op"] == op for x in done) or None
               for word, op in (("created", "create"), ("updated", "update"), ("deleted", "delete"))},
            "also_deleted": also if len(also) <= INLINE else f"{len(also)} (listed in the log)",
            "problems": [{"index": x["index"], "id": x["id"], "problem": x["problem"]} for x in done if x.get("problem")][:INLINE],
            "balances": [{"account": names[gid], "before": before, "after": after.get(gid)}
                         for gid, before in log.head["balances"].items() if before != after.get(gid)],
            "results": [{k: v for k, v in x.items() if k in ("index", "op", "id", "key", "other_leg_id")} for x in done]
            if len(ops) <= INLINE else None,
            "log": str(log.path), "backup": log.head.get("backup"),
        }
        if not log.finished:
            left = next(i for i in range(len(ops)) if i not in log.done)
            if log.failure is None:
                out["next"] = (f"The time for one call was up before index {left}. Call again with the same operations to go "
                               "on: what is done is not repeated")
            else:
                out["failed"] = {"index": left, "operation": ops[left], "error": log.failure[1]}
                out["next"] = self._doubt(ops, log) if log.unknown else (
                    f"Nothing before index {left} needs repeating. Once the cause is gone, call again with the same "
                    f"operations; to correct them, edit and apply only {self._remaining(ops, log)}")
        return clean(out)

    def _doubt(self, ops: list[dict], log: Log) -> str:
        first = log.unknown[0]
        what = f"index {first}" if len(log.unknown) == 1 else f"indexes {first}-{log.unknown[-1]}"
        return (f"The batch stopped while {what} was being written, and it may or may not have been recorded. Look it up "
                f"in the ledger: {json.dumps(ops[first], ensure_ascii=False)}. Then apply {self._remaining(ops, log)}, "
                "which holds what is left from there on, after taking out of it what turned out to be recorded. "
                "Nothing before it needs repeating")

    def _remaining(self, ops: list[dict], log: Log) -> Path:
        """A file with the operations not done, keys of recorded transactions replaced by their ids. One
        already written stays as it is: it may have been corrected since."""
        first = next(i for i in range(len(ops)) if i not in log.done)
        path = log.path.with_name(f"{log.path.stem}-from-{first}.json")
        if path.exists():
            return path
        ids = {x["key"]: x["id"] for x in log.done.values() if x.get("key")}
        left = [op | ({"refund_of": ids[op["refund_of"]]} if op.get("refund_of") in ids else {})
                for i, op in enumerate(ops) if i not in log.done]
        path.write_text("[\n" + ",\n".join(json.dumps(op, ensure_ascii=False) for op in left) + "\n]\n",
                        encoding="utf-8")
        return path


# -------------------------------------------------------------------- input

def read(operations, file: str | None) -> list[dict]:
    """The operations given in the call, or in a file: a JSON list, or one JSON object per line."""
    if (operations is None) == (file is None):
        raise MoneyWizError("Give either operations or file")
    if file is not None:
        try:
            text = Path(file).expanduser().read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise MoneyWizError(f"Cannot read {file!r}: {exc}") from None
        try:
            operations = json.loads(text) if text.lstrip().startswith("[") \
                else [json.loads(line) for line in text.splitlines() if line.strip()]
        except ValueError as exc:
            raise MoneyWizError(f"{file}: not a JSON list, nor one JSON object per line ({exc})") from None
    if not isinstance(operations, list) or not operations:
        raise MoneyWizError("operations: a list of one or more operations")
    if len(operations) > MAX_OPERATIONS:
        raise MoneyWizError(f"At most {MAX_OPERATIONS} operations at once, got {len(operations)}")
    for i, op in enumerate(operations):
        if not isinstance(op, dict) or op.get("op") not in OPERATIONS:
            raise MoneyWizError(f'index {i}: each operation needs "op": one of {", ".join(OPERATIONS)}')
    return operations


def _id(op: dict) -> str:
    if not isinstance(op.get("id"), str) or not op["id"]:
        raise MoneyWizError('"id" is needed: the transaction\'s id')
    return op["id"]


def _fields(op: dict, allowed, *own: str) -> dict:
    """The operation's fields that are set, their names and types checked. allowed
    None leaves the names to Transactions.update, which knows them per kind."""
    fields = {k: v for k, v in op.items() if k not in own and v is not None}
    unknown = sorted(set(fields) - set(allowed)) if allowed is not None else []
    if unknown:
        raise MoneyWizError(f"unknown fields: {', '.join(unknown)}")
    for name, value in fields.items():
        if name == "tags":
            if not isinstance(value, str) and not (isinstance(value, list) and all(isinstance(x, str) for x in value)):
                raise MoneyWizError("tags: a list of names")
        elif name not in NUMBERS and name != "categories" and not isinstance(value, str):
            raise MoneyWizError(f"{name}: text required, got {value!r}")
    if "status" in fields and fields["status"] not in STATUSES:
        raise MoneyWizError(f"status must be one of {', '.join(STATUSES)}")
    return fields


def _python(fields: dict) -> dict:
    return {(k + "_" if k in ("amount", "date") else k): v for k, v in fields.items()}


def _reach(call):
    with contextlib.suppress(_Reached):
        call()


def _few(numbers: list[int]) -> str:
    return ", ".join(map(str, numbers[:10])) + (", …" if len(numbers) > 10 else "")


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")
