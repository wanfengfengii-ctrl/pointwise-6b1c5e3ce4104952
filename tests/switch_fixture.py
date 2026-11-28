from contextlib import ExitStack
from dataclasses import dataclass, field
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock

from desk.http import make_desk_server
from playout.http import JsonHandler, PeerUnavailable, make_playout_server, request_json, server_for
from tests.support import Rig, RunningServer, example_lineup


@dataclass
class Interruption:
    path: str
    when: str
    drop: bool
    reached: Event = field(default_factory=Event)
    resume: Event = field(default_factory=Event)
    response: dict | None = None

    def apply(self, response=None):
        self.response = response
        self.reached.set()
        if not self.resume.wait(2) or self.drop:
            raise PeerUnavailable(self.path)


class RelayHandler(JsonHandler):
    def dispatch(self, path, body):
        relay = self.server.relay
        with relay.lock:
            fault = relay.fault if relay.fault and relay.fault.path == path else None
            if fault is not None:
                relay.fault = None
            destination = relay.destination
        if fault is not None and fault.when == "before":
            fault.apply()
        if destination is None:
            raise PeerUnavailable(path)
        answer = request_json(destination, path, body)
        if fault is not None and fault.when == "after":
            fault.apply(answer)
        return answer


class Relay:
    def __init__(self):
        self.destination = None
        self.fault = None
        self.lock = Lock()
        server = server_for(RelayHandler, "127.0.0.1", 0)
        server.relay = self
        self.node = RunningServer(server)

    def intercept(self, path, when, *, drop=True, hold=False):
        if when not in {"before", "after"}:
            raise ValueError("expected before or after")
        signal = Interruption(path, when, drop)
        if not hold:
            signal.resume.set()
        with self.lock:
            if self.fault is not None:
                raise RuntimeError("an interruption is already armed")
            self.fault = signal
        return signal

    def call(self, path, **body):
        return request_json(self.node.url, path, body)

    def close(self):
        self.node.close()


class SwitchRig(Rig):
    def __init__(self, *, enable_switch=False):
        self.enable_switch = enable_switch
        self.stack = ExitStack()
        self.nodes = {}
        self.relays = {}
        self.desk_node = None

    def __enter__(self):
        with ExitStack() as setup:
            self.root = Path(setup.enter_context(TemporaryDirectory()))
            for name in ("original", "spare"):
                self.relays[name] = Relay()
                setup.callback(self.relays[name].close)
                setup.callback(self.stop_playout, name)
                self.restart_playout(name)
            setup.callback(self.stop_desk)
            self.restart_desk()
            self.stack = setup.pop_all()
        return self

    def __exit__(self, *exc_info):
        return self.stack.__exit__(*exc_info)

    def stop_playout(self, name):
        node = self.nodes.pop(name, None)
        with self.relays[name].lock:
            self.relays[name].destination = None
        if node is not None:
            node.close()

    def restart_playout(self, name="original"):
        self.stop_playout(name)
        node = RunningServer(make_playout_server(self.root / (name + ".db")))
        self.nodes[name] = node
        with self.relays[name].lock:
            self.relays[name].destination = node.url

    def restart_desk(self):
        self.stop_desk()
        options = {}
        if self.enable_switch:
            options["switch_targets"] = {"spare": self.relays["spare"].node.url}
        server = make_desk_server(self.root / "desk.db", self.relays["original"].node.url, **options)
        self.desk_node = RunningServer(server)

    def playout(self, path, *, node="original", **body):
        return request_json(self.nodes[node].url, path, body)

    def switch(self, programme="R", switch_id="night-swap", target="spare"):
        return self.desk(
            "/switch", programme=programme, switch_id=switch_id, target=target,
        )

    def stage(self):
        copy = self.prepare()
        for request_id, beat in (("A", 10), ("B", 15), ("C", 20)):
            answer = self.admit(request_id, beat)
            if answer["state"] != "accepted":
                raise AssertionError(answer)
        answer = self.desk("/withdraw", programme="R", request_id="C")
        if answer["state"] != "withdrawn":
            raise AssertionError(answer)
        self.walk(1, 9)
        return copy


def expect_lost_reply(relay, path, **body):
    try:
        relay.call(path, **body)
    except PeerUnavailable:
        return
    raise AssertionError(f"fixture received a reply from {path}")


def check_baseline():
    with SwitchRig() as rig:
        rig.stage()
        original, spare = rig.relays["original"], rig.relays["spare"]
        observed = rig.desk("/lineup", programme="R")["current"]
        assert observed == 9, observed
        loss = original.intercept("/tick", "after")
        expect_lost_reply(original, "/tick", programme="R", beat=10)
        assert loss.reached.is_set() and loss.response["state"] == "advanced", loss.response

        probe = {"programme": "relay-probe", "lineup": example_lineup()}
        blocked = spare.intercept("/open", "before")
        expect_lost_reply(spare, "/open", **probe)
        assert blocked.reached.is_set() and blocked.response is None
        assert rig.playout("/lineup", node="spare", programme="relay-probe")["state"] == "not_found"
        committed = spare.intercept("/open", "after")
        expect_lost_reply(spare, "/open", **probe)
        assert committed.reached.is_set() and committed.response["state"] == "open", committed.response

        rig.restart_playout("spare")
        rig.restart_playout()
        rig.restart_desk()
        assert spare.call("/lineup", programme="relay-probe")["state"] == "open"
        assert spare.call("/lineup", programme="R")["state"] == "not_found"
        assert rig.desk("/lineup", programme="R")["current"] == 10
        a, b, c = (original.call("/lookup", programme="R", request_id=key) for key in "ABC")
        assert (a["state"], a["receipt"]["receipt_id"], b["state"], c["state"]) == (
            "aired", "R/air/1", "accepted", "withdrawn",
        ), (a, b, c)
        print(json.dumps({"observed_before_loss": observed, "original_current": 10,
                          "original_receipt": a["receipt"], "waiting": b["command"]["request_id"],
                          "withdrawn": c["command"]["request_id"], "spare_has_programme": False},
                         ensure_ascii=False, sort_keys=True))


def _expect(answer, state, **fields):
    if answer.get("state") != state or any(answer.get(key) != value for key, value in fields.items()):
        raise AssertionError(f"expected {state} {fields}: {answer}")
    return answer


def check_switch():
    with SwitchRig(enable_switch=True) as rig:
        original, spare = rig.relays["original"], rig.relays["spare"]
        copy = rig.stage()

        # Beat 10 is committed on the original while its reply is lost.
        loss = original.intercept("/tick", "after")
        expect_lost_reply(original, "/tick", programme="R", beat=10)
        assert loss.response["state"] == "advanced", loss.response

        # The spare cannot advance a programme it has not taken over.
        probe = rig.playout("/tick", node="spare", programme="R", beat=11)
        assert probe == {"state": "not_found"}, probe

        # A lost yield reply is retried with the same switch id; the result is fixed.
        answer = _attempt_lost_switch(rig, original)
        assert answer["state"] == "switched", answer
        switched = answer

        # The original has yielded promotion and can no longer write.
        _expect(rig.playout("/tick", programme="R", beat=11), "rejected", reason="promotion_yielded")
        old_command = original.call("/lookup", programme="R", request_id="B")["command"]
        _expect(original.call("/receive", command=old_command),
                "rejected", reason="promotion_yielded")
        _expect(original.call("/withdraw-known", programme="R", request_id="B"),
                "rejected", reason="promotion_yielded")
        # The original still serves the settled outcomes.
        a = original.call("/lookup", programme="R", request_id="A")
        assert a["state"] == "aired" and a["receipt"]["receipt_id"] == "R/air/1", a

        # The spare picked up the clock, the pending promise and the settled history.
        spare_lineup = spare.call("/lineup", programme="R")
        assert spare_lineup["current"] == 10, spare_lineup
        b, c = (spare.call("/lookup", programme="R", request_id=key) for key in "BC")
        assert b["state"] == "accepted" and c["state"] == "withdrawn", (b, c)

        # Same switch id is an idempotent read-back; changed parameters are refused.
        assert rig.switch() == switched
        _expect(rig.switch(target="other"), "rejected", reason="identity_mismatch")
        _expect(rig.switch(switch_id="other-id"), "rejected", reason="switch_in_progress")
        # A second switch for another programme can still be validated.
        _expect(rig.switch(programme="missing", switch_id="missing-swap"),
                "rejected", reason="unknown_programme")
        _expect(rig.switch(programme="S", switch_id="unconf-swap", target="unconfigured"),
                "rejected", reason="unknown_target")

        # New admission/withdrawal on the programme now route to the spare.
        readback = rig.desk("/status", programme="R", request_id="A")
        assert readback["state"] == "aired", readback
        assert readback["receipt"]["receipt_id"] == "R/air/1", readback
        b_status = rig.desk("/status", programme="R", request_id="B")
        assert b_status["state"] == "accepted" and b_status["beat"] == 15, b_status
        # A fresh admission conflicts with B's confirmed window on the spare.
        conflict = rig.admit("D", 16)
        assert conflict["state"] == "rejected" and conflict["reason"] == "window_conflict", conflict

        # A late redelivery of the withdrawn C must never air on the spare.
        c_command = original.call("/lookup", programme="R", request_id="C")["command"]
        _expect(spare.call("/receive", command=c_command), "withdrawn")

        # Desk goes offline; the spare still walks its own persistent clock and airs B at 15.
        rig.stop_desk()
        ticks = []
        for beat in range(11, 16):
            ticks.append(_expect(rig.playout("/tick", node="spare", programme="R", beat=beat),
                                 "advanced", beat=beat))
        b_receipt = ticks[-1]["aired"]
        assert len(b_receipt) == 1 and b_receipt[0]["receipt_id"] == "R/air/2", b_receipt
        assert b_receipt[0]["beat"] == 15 and b_receipt[0]["text"] == copy["text"], b_receipt
        # Replaying the old C delivery after it was due still cannot air.
        _expect(spare.call("/receive", command=c_command), "withdrawn")
        for beat in range(16, 21):
            _expect(rig.playout("/tick", node="spare", programme="R", beat=beat), "advanced")

        # Restart every service from the same databases; the demotion and takeover survive.
        rig.restart_playout()
        rig.restart_playout("spare")
        rig.restart_desk()
        _expect(rig.playout("/tick", programme="R", beat=11), "rejected", reason="promotion_yielded")
        assert rig.switch() == switched

        # The original receipt is still retrievable by its original request id, same first receipt.
        a_status = rig.desk("/status", programme="R", request_id="A")
        assert a_status["receipt"] == a["receipt"], (a_status, a)
        evidence = rig.desk("/lineup", programme="R")
        assert evidence["state"] == "finished" and evidence["current"] == 20, evidence

        # Seal through the original closing entry point and re-read by the same report id.
        sealed = rig.desk("/seal", programme="R", report_id="night-end")
        assert sealed["state"] == "sealed", sealed
        rows = sealed["report"]["airings"]
        assert [row["receipt"]["receipt_id"] for row in rows] == ["R/air/1", "R/air/2"], rows
        assert [row["beat"] for row in rows] == [10, 15], rows
        assert rows[0]["copy"] == copy and rows[1]["copy"] == copy, rows
        assert rig.desk("/read_report", report_id="night-end") == sealed

        print(json.dumps({"switch": switched, "spare_airings": [a["receipt"], b_receipt[0]],
                          "report_id": "night-end", "sequences": [1, 2]},
                         ensure_ascii=False, sort_keys=True))


def _attempt_lost_switch(rig, original):
    original.intercept("/yield", "after")
    first = rig.switch()
    assert first == {"state": "pending", "reason": "original_unavailable"}, first
    # The relay dropped the desk's reply; the same switch request is retried.
    return rig.switch()


def check_beat_boundary():
    with SwitchRig(enable_switch=True) as rig:
        rig.stage()
        original, spare = rig.relays["original"], rig.relays["spare"]
        # Beat 10 lost, then beat 11 is committed before the switch is requested.
        original.intercept("/tick", "after")
        expect_lost_reply(original, "/tick", programme="R", beat=10)
        _expect(rig.playout("/tick", programme="R", beat=11), "advanced", beat=11)
        switched = _expect(rig.switch(), "switched", last_beat=11, next_beat=12)
        _expect(rig.playout("/tick", programme="R", beat=12), "rejected", reason="promotion_yielded")
        _expect(rig.playout("/tick", node="spare", programme="R", beat=12), "advanced", beat=12)
        assert spare.call("/lineup", programme="R")["current"] == 12
        print(json.dumps({"boundary": switched}, ensure_ascii=False, sort_keys=True))


def check_pending_gate():
    with SwitchRig(enable_switch=True) as rig:
        rig.stage()
        original = rig.relays["original"]
        # An unconfirmed send must be reconciled before the handover can proceed.
        original.intercept("/receive", "before")
        answer = rig.admit("D", 20)
        assert answer["state"] == "pending", answer
        _expect(rig.switch(), "pending", reason="unconfirmed_requests")
        # No switching row exists yet, so the desk entry points stay usable.
        assert rig.desk("/withdraw", programme="R", request_id="D")["state"] in {"pending", "withdrawn"}
        print(json.dumps({"gate": "unconfirmed_requests"}, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    check_baseline()
    check_switch()
    check_beat_boundary()
    check_pending_gate()
