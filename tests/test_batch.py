"""Batches against a small in-memory ledger: what is written, and that nothing is written twice."""
import json

import pytest

from moneywiz_mcp import transactions as tx
from moneywiz_mcp.batch import DELETE_AT_ONCE, Batches, Log
from moneywiz_mcp.native import MoneyWizError
from moneywiz_mcp.transactions import Transactions


class Ledger:
    """Stands in for Native: just enough of MoneyWiz for transactions."""

    def __init__(self):
        self.rows, self.writes, self.lookups, self.backups = {}, [], [], 0
        self.names = {"Account": {"A1": "Cash", "A2": "Card"}, "Category": {"C1": "Food"},
                      "Payee": {"P1": "Shop"}, "Tag": {"T1": "trip"}}
        self.fail_at = {}  # number of the write -> the error it raises
        self.notices = []

    # reads
    def query(self, entity, *, where=None, sort=None, limit=None, offset=0, fields=None, count=False, raw=False):
        if entity in self.names:
            self.lookups.append(entity)
            rows = [{"$ref": entity, "gid": gid, "name": name, "currencyName": "CNY", "type": 1,
                     "balanceDictionary": {"BalanceNumber": sum(
                         r["amount"] for r in self.rows.values() if r["account.GID"] == gid)}}
                    for gid, name in self.names[entity].items()]
        else:
            rows = sorted(self.rows.values(), key=lambda r: (r["date"], r["gid"]))
        for path, op, value in where or []:
            wanted = [x["s"] for x in value["arr"]] if op == "in" else [value.get("s")]
            if path in ("GID", "name"):
                rows = [r for r in rows if r["gid" if path == "GID" else "name"] in wanted]
        page = rows[offset or 0:(offset or 0) + limit] if limit else rows
        return {"items": [dict(r) for r in page], "total": len(rows)}

    def get(self, entity, gid, fields=None):
        found = [r for r in self.query(entity)["items"] if r["gid"] == gid]
        return found[0] if found else None

    def ask(self, target, selector, args):
        return ["CNY", "USD"]

    # writes
    def invoke(self, target, selector, args, *, fields=None, quiet=()):
        error = self.fail_at.pop(len(self.writes), None)
        self.writes.append(selector)
        if error and getattr(error, "kind", None) == "UnsavedChanges":
            raise error
        value = self._carry_out(selector, args)
        if error:
            raise error  # after the ledger changed, as when MoneyWiz quits before it answers
        return {"value": value}

    def _add(self, entity, account, amount, desc, date, **more):
        gid = f"X{len(self.writes)}{entity[0]}{len(self.rows)}"
        self.rows[gid] = {"$ref": entity, "gid": gid, "account.GID": account, "account.name": self.names["Account"][account],
                          "account.currencyName": "CNY", "amount": amount, "desc": desc, "status": 2,
                          "date": f"2026-01-01T00:00:{len(self.rows) % 60:02d}+00:00", **more}
        return gid

    def _carry_out(self, selector, args):
        gid = lambda a: a["ref"][1]  # noqa: E731
        if selector == tx.CREATE_EXPENSE:
            new = self._add("WithdrawTransaction", gid(args[0]), -args[7]["n"], args[2]["s"], None)
        elif selector == tx.CREATE_INCOME:
            new = self._add("DepositTransaction", gid(args[0]), args[7]["n"], args[2]["s"], None)
        elif selector == tx.CREATE_REFUND:
            new = self._add("RefundTransaction", gid(args[0]), args[7]["n"], args[2]["s"], None,
                            **{"withdrawTransactionsLinks.withdrawTransaction.GID": [gid(args[1])]})
            self.rows[gid(args[1])].setdefault("refundTransactionsLinks.refundTransaction.GID", []).append(new)
        elif selector == tx.CREATE_TRANSFER:
            new = self._add("TransferWithdrawTransaction", gid(args[0]), -args[4]["n"], args[2]["s"], None)
            other = self._add("TransferDepositTransaction", gid(args[1]), args[7]["n"], args[2]["s"], None,
                              **{"senderTransaction.GID": new, "senderTransaction.account.GID": gid(args[0])})
            self.rows[new] |= {"recipientTransaction.GID": other, "recipientAccount.GID": gid(args[1])}
        elif selector == tx.EDIT_EXPENSE:
            self.rows[gid(args[0])] |= {"amount": -args[7]["n"], "desc": args[2]["s"]}
            return None
        elif selector == "unclearTransaction:":
            self.rows[gid(args[0])]["status"] = 1
            return None
        elif selector in (tx.DELETE, tx.DELETE_MANY):
            for x in [args[0]] if selector == tx.DELETE else args[0]["arr"]:
                row = self.rows.pop(gid(x), {})
                for more in [row.get("recipientTransaction.GID"), row.get("senderTransaction.GID"),
                             *row.get("refundTransactionsLinks.refundTransaction.GID", [])]:
                    self.rows.pop(more, None)
            return None
        else:
            raise AssertionError(selector)
        return {"$ref": self.rows[new]["$ref"], "gid": new}

    # Backups
    def create(self):
        self.backups += 1
        return {"path": "/backups/one.zip"}


@pytest.fixture
def ledger():
    return Ledger()


@pytest.fixture
def batches(ledger, tmp_path):
    return Batches(ledger, backups=ledger, folder=tmp_path / "batches")


def expense(desc, amount="10", **more):
    return {"op": "create", "account": "Cash", "kind": "expense", "amount": amount, "date": "2026-01-01",
            "description": desc, **more}


def lost():
    error = MoneyWizError("The connection to MoneyWiz was lost during the call")
    return error


def unsaved():
    error = MoneyWizError("MoneyWiz has unsaved changes")
    error.kind = "UnsavedChanges"
    return error


def described(ledger):
    return sorted(r["desc"] for r in ledger.rows.values())


def test_a_mixed_batch_is_carried_out_in_order(ledger, batches):
    old = [Transactions(ledger).create(account="Cash", kind="expense", amount_="5", date_="2026-01-01", description=x)["id"]
           for x in ("keep", "drop")]
    sent = Transactions(ledger).create(account="Cash", kind="transfer", amount_="7", date_="2026-01-01", transfer_to="Card",
                                       description="moved")
    out = batches.apply([
        expense("lunch", "20", key="lunch", payee="Shop"),
        {"op": "create", "account": "Cash", "kind": "refund", "amount": "3", "date": "2026-01-02", "refund_of": "lunch",
         "status": "pending"},
        {"op": "update", "id": old[0], "amount": "6"},
        {"op": "delete", "id": old[1]},
        {"op": "delete", "id": sent["id"]},
        {"op": "delete", "id": sent["other_leg_id"]},
    ])
    assert out["complete"] is True and (out["created"], out["updated"], out["deleted"]) == (2, 1, 3)
    lunch, refund = out["results"][0], out["results"][1]
    assert lunch["key"] == "lunch"
    assert ledger.rows[refund["id"]]["withdrawTransactionsLinks.withdrawTransaction.GID"] == [lunch["id"]]
    assert ledger.rows[refund["id"]]["status"] == 1
    assert ledger.rows[old[0]]["amount"] == -6
    assert set(ledger.rows) == {old[0], lunch["id"], refund["id"]}
    assert ledger.writes.count(tx.DELETE_MANY) == 1, "deletions in a row are one call"
    assert out["balances"] == [{"account": "Cash", "before": "-17", "after": "-23"},
                               {"account": "Card", "before": "7", "after": "0"}]
    assert ledger.backups == 1 and out["backup"] == "/backups/one.zip"


def test_one_mistake_and_nothing_is_written(ledger, batches):
    with pytest.raises(MoneyWizError) as refused:
        batches.apply([
            expense("fine"),
            expense("no such category", categories="Fod"),
            expense("typo", acount="Cash"),
            {"op": "create", "account": "Cash", "kind": "expense", "date": "2026-01-01"},
            {"op": "create", "account": "Cash", "kind": "refund", "amount": "3", "date": "2026-01-02", "refund_of": "later"},
            expense("later", key="later"),
            {"op": "update", "id": "nope", "memo": "x"},
            {"op": "delete", "id": "nope"},
            expense("bad state", status="done"),
            expense("bad memo", memo=5),
        ])
    text = str(refused.value)
    assert "Nothing was written: 8 of 10" in text
    for said in ("index 1 (create): Category not found: 'Fod'", "index 2 (create): unknown fields: acount",
                 "index 3 (create): missing: amount", "index 4 (create): Transaction not found: later",
                 "index 6 (update): Transaction not found: nope", "index 7 (delete): Transaction not found: nope",
                 "index 8 (create): status must be", "index 9 (create): memo: text required"):
        assert said in text
    assert not ledger.writes and not ledger.backups


def test_deleted_transactions_are_not_used_later_in_the_batch(ledger, batches):
    gid = Transactions(ledger).create(account="Cash", kind="expense", amount_="5", date_="2026-01-01")["id"]
    refund = {"op": "create", "account": "Cash", "kind": "refund", "amount": "1", "date": "2026-01-02", "refund_of": gid}
    for later in ({"op": "update", "id": gid, "memo": "x"}, refund):
        with pytest.raises(MoneyWizError, match="deleted earlier in this batch"):
            batches.apply([{"op": "delete", "id": gid}, later])
    with pytest.raises(MoneyWizError, match="refunded earlier in this batch"):
        batches.apply([refund, {"op": "delete", "id": gid}])
    assert len(ledger.writes) == 1


def test_a_dry_run_only_tells(ledger, batches, tmp_path):
    spent = Transactions(ledger).create(account="Card", kind="expense", amount_="5", date_="2026-01-01")["id"]
    back = Transactions(ledger).create(account="Card", kind="refund", amount_="5", date_="2026-01-01", refund_of=spent)["id"]
    before = len(ledger.writes)
    ops = [expense("a", "1.10", payee="New shop", tags=["trip", "new"]), expense("b", "2.20", payee="Shop"),
           {"op": "delete", "id": spent}]
    assert batches.apply(ops, dry_run=True) == {
        "dry_run": True, "operations": 3, "create": 2, "delete": 1,
        "creates": [{"account": "Cash", "kind": "expense", "count": 2, "amount": "3.30", "currency": "CNY"}],
        "also_deleted": [back], "new_payees": ["New shop"], "new_tags": ["new"], "accounts": ["Card", "Cash"]}
    assert len(ledger.writes) == before and not ledger.backups
    assert not list((tmp_path / "batches").glob("*.jsonl"))
    out = batches.apply(ops)
    assert out["also_deleted"] == [back] and "not repeated" not in out.get("next", "")


def test_the_same_batch_is_recorded_once_unless_asked(ledger, batches):
    ops = [expense("a"), expense("a")]
    first = batches.apply(ops)
    Transactions(ledger).create(account="Cash", kind="expense", amount_="1", date_="2026-01-01", description="z")
    again = batches.apply(ops)
    assert again["already_applied"] and "again=true" in again["note"]
    assert {k: v for k, v in again.items() if k not in ("already_applied", "note")} == first
    assert described(ledger) == ["a", "a", "z"] and ledger.backups == 1
    assert batches.apply(ops, again=True, dry_run=True)["create"] == 2
    assert batches.apply(ops)["already_applied"], "a dry run forgets nothing"
    assert batches.apply(ops, again=True)["complete"] and described(ledger) == ["a"] * 4 + ["z"]


def test_a_refused_write_stops_the_batch_and_the_same_call_goes_on(ledger, batches):
    ops = [expense("a", key="a"), expense("b"), {"op": "create", "account": "Cash", "kind": "refund", "amount": "1",
                                                 "date": "2026-01-02", "refund_of": "a", "description": "c"}]
    ledger.fail_at[1] = unsaved()
    out = batches.apply(ops)
    assert out["complete"] is False and out["done"] == 1
    assert out["failed"]["index"] == 1 and out["failed"]["error"] == "MoneyWiz has unsaved changes"
    left = json.loads(next(batches.folder.glob("*-from-1.json")).read_text())
    assert [x["description"] for x in left] == ["b", "c"] and left[1]["refund_of"] == out["results"][0]["id"]
    # again=true is for a batch that is done: a stopped one goes on all the same.
    assert batches.apply(ops, again=True)["complete"] is True
    assert described(ledger) == ["a", "b", "c"] and ledger.backups == 1


def test_a_write_that_may_have_been_carried_out_is_never_repeated_blindly(ledger, batches):
    ops = [expense("a"), expense("b"), expense("c")]
    ledger.fail_at[1] = lost()
    out = batches.apply(ops)
    assert out["complete"] is False and "may or may not have been recorded" in out["next"]
    for again in (False, True):
        with pytest.raises(MoneyWizError, match="index 1 was being written"):
            batches.apply(ops, again=again)
    left = next(batches.folder.glob("*-from-1.json"))
    assert str(left) in out["next"]
    assert described(ledger) == ["a", "b"], "it was recorded before the connection went"
    left.write_text(json.dumps(json.loads(left.read_text())[1:]))
    with pytest.raises(MoneyWizError, match="index 1 was being written"):
        batches.apply(ops)  # by mistake, after the file was corrected: the correction stays
    assert batches.apply(file=str(left))["complete"] is True
    assert described(ledger) == ["a", "b", "c"]


def test_a_server_stopped_while_writing_leaves_the_same_doubt(ledger, batches, monkeypatch):
    ops = [expense("a"), expense("b")]
    monkeypatch.setattr(ledger, "invoke", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        batches.apply(ops)
    with pytest.raises(MoneyWizError, match="index 0 was being written"):
        batches.apply(ops)


def test_a_corrected_copy_does_not_record_the_first_half_again(ledger, batches):
    ledger.fail_at[1] = unsaved()
    batches.apply([expense("a", key="k"), expense("b")])
    with pytest.raises(MoneyWizError, match=r"1 of these operations \(index 0\) were already recorded"):
        batches.apply([expense("a"), expense("b, corrected")])
    assert described(ledger) == ["a"]
    assert batches.apply([expense("a"), expense("b, corrected")], again=True)["complete"]
    assert described(ledger) == ["a", "a", "b, corrected"]


def test_a_long_batch_stops_in_time_and_goes_on(ledger, tmp_path):
    now = iter(range(0, 100000, 60))
    slow = Batches(ledger, backups=ledger, folder=tmp_path, clock=lambda: next(now))
    ops = [expense(f"{i:02d}") for i in range(8)]
    calls, out = 1, slow.apply(ops)
    assert out["complete"] is False and "failed" not in out and "Call again with the same operations" in out["next"]
    while not out["complete"]:
        calls, out = calls + 1, slow.apply(ops)
    assert calls > 2 and described(ledger) == [f"{i:02d}" for i in range(8)]
    assert out["balances"] == [{"account": "Cash", "before": "0", "after": "-80"}], "from before the first call"


def test_many_deletions_go_out_in_groups(ledger, batches):
    single = Transactions(ledger)
    ids = [single.create(account="Cash", kind="expense", amount_="1", date_="2026-01-01")["id"]
           for _ in range(DELETE_AT_ONCE + 5)]
    ledger.writes.clear()
    out = batches.apply([{"op": "delete", "id": x} for x in ids])
    assert out["deleted"] == len(ids) and not ledger.rows and "results" not in out
    assert ledger.writes == [tx.DELETE_MANY] * 2
    assert len(Log(next(batches.folder.glob("*.jsonl"))).done) == len(ids), "the log has every result"


def test_names_are_looked_up_once(ledger, batches):
    batches.apply([expense(f"{i}", payee="Shop", tags=["trip"], categories="Food") for i in range(40)])
    assert len(ledger.lookups) < 12


def test_operations_come_from_a_file(ledger, batches, tmp_path):
    lines, listed = tmp_path / "ops.jsonl", tmp_path / "ops.json"
    lines.write_text(json.dumps(expense("午饭"), ensure_ascii=False) + "\n\n" + json.dumps(expense("b")) + "\n")
    listed.write_text(json.dumps([expense("c")], indent=2))
    assert batches.apply(file=str(lines))["created"] == 2 and batches.apply(file=str(listed))["created"] == 1
    listed.write_text("[{]")
    for bad, said in (({"file": str(listed)}, "not a JSON list"), ({"file": str(tmp_path / "none")}, "Cannot read"),
                      ({}, "either operations or file"), ({"operations": []}, "one or more"),
                      ({"operations": [{"op": "merge"}]}, "index 0: each operation needs")):
        with pytest.raises(MoneyWizError, match=said):
            batches.apply(**bad)


def test_one_batch_at_a_time(ledger, batches):
    with batches._alone(), pytest.raises(MoneyWizError, match="Another batch"):
        batches.apply([expense("a")])


def test_an_export_holds_every_match_however_many(ledger, tmp_path):
    single = Transactions(ledger)
    for i in range(1203):
        single.create(account="Cash", kind="expense", amount_="1", date_="2026-01-01", description=str(i))
    out = single.export(str(tmp_path), lambda x: {"id": x["id"], "kind": x["kind"], "date": x["date"]})
    rows = json.loads((tmp_path / "transactions.json").read_text())
    assert out["count"] == len(rows) == len({r["id"] for r in rows}) == 1203
    assert out["kinds"] == {"expense": 1203} and out["example"] == rows[0]
    assert out["saved_to"] == str(tmp_path / "transactions.json")
    with pytest.raises(MoneyWizError, match="Cannot write"):
        single.export(str(tmp_path / "none" / "x.json"))
