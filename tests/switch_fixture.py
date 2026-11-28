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


if __name__ == "__main__":
    check_baseline()
