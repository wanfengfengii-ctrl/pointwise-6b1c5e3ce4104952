import argparse
from dataclasses import asdict
from threading import Lock, RLock

from desk.admission import admit
from desk.status import RequestLedger, request_status
from desk.switch import SwitchLedger, perform_switch
from desk.withdrawal import withdraw
from handover.history import ReportHistory, read_report
from handover.seal import seal
from materials.archive import FrozenCopyStore
from materials.drafts import create_revision, initialize_drafts, read_revision
from materials.preview import make_preview
from materials.release import release_copy
from materials.review import initialize_reviews, record_review
from playout.http import JsonHandler, PeerUnavailable, database, decode, request_json, server_for, transaction


class PlayoutClient:
    def __init__(self, url):
        self.url = url.rstrip('/')

    def call(self, path, **body):
        try:
            return request_json(self.url, path, body)
        except PeerUnavailable:
            return None

    def lineup(self, programme):
        return self.call('/lineup', programme=programme)

    def receive(self, command):
        return self.call('/receive', command=command)

    def lookup(self, programme, request_id):
        return self.call('/lookup', programme=programme, request_id=request_id)

    def withdraw_known(self, programme, request_id):
        return self.call('/withdraw-known', programme=programme, request_id=request_id)

    def evidence(self, programme):
        return self.call('/evidence', programme=programme)


class DeskHandler(JsonHandler):
    def dispatch(self, path, body):
        with database(self.server.db_path) as connection:
            return self.handle_desk(connection, path, body)

    def peer_for(self, connection, programme):
        entry = SwitchLedger(connection).find_for_programme(programme)
        if entry is not None and entry['state'] == 'switched':
            return self.server.switch_targets[entry['target']]
        return self.server.peer

    def handle_desk(self, connection, path, body):
        archive = FrozenCopyStore(connection)
        if path == '/open':
            params = decode(body, 'programme', 'lineup')
            response = self.peer_for(connection, params['programme']).call(
                '/open', **params,
            )
            return response if response is not None else {'state': 'pending', 'reason': 'playout_unavailable'}
        if path == '/lineup':
            params = decode(body, 'programme')
            response = self.peer_for(connection, params['programme']).lineup(**params)
            return response if response is not None else {'state': 'pending', 'reason': 'playout_unavailable'}
        if path == '/switch':
            return self.handle_switch(connection, body)
        peer = self.server.peer
        if path == '/revision':
            params = decode(body, 'copy_id', 'text')
            with transaction(connection):
                revision = create_revision(connection, **params)
            return {'state': 'registered', 'revision': asdict(revision)}
        if path == '/get_revision':
            revision = read_revision(connection, **decode(body, 'copy_id', 'revision'))
            if revision is None:
                return {'state': 'not_found'}
            return {'state': 'found', 'revision': asdict(revision)}
        if path == '/review':
            params = decode(body, 'copy_id', 'revision', 'reviewer', 'approved')
            with transaction(connection):
                state, decision = record_review(connection, **params)
            result = {'state': state}
            if decision is not None:
                result['review'] = asdict(decision)
            return result
        if path == '/preview':
            state, preview = make_preview(connection, **decode(body, 'copy_id', 'revision'))
            return {'state': state} if preview is None else {'state': state, 'preview': asdict(preview)}
        if path == '/release':
            params = decode(body, 'programme', 'copy_id', 'revision', 'prompt_id')
            release_peer = self.peer_for(connection, params['programme'])
            return release_copy(archive, release_peer.lineup, **params)
        if path == '/frozen':
            copy = archive.get(**decode(body, 'prompt_id'))
            return {'state': 'not_found'} if copy is None else {'state': 'found', 'copy': asdict(copy)}
        if path in {'/admit', '/withdraw', '/status'}:
            return self.handle_request(RequestLedger(connection), archive, connection, path, body)
        if path == '/seal':
            params = decode(body, 'programme', 'report_id')
            evidence_peer = self.peer_for(connection, params['programme'])
            return seal(ReportHistory(connection), archive, evidence_peer.evidence, **params)
        if path == '/read_report':
            return read_report(ReportHistory(connection), **decode(body, 'report_id'))
        return None

    def handle_switch(self, connection, body):
        params = decode(body, 'programme', 'switch_id', 'target')
        with self.server.gate_guard:
            gate = self.server.programme_gates.setdefault(params['programme'], RLock())
        with gate:
            return perform_switch(
                connection, self.server.switch_targets, self.server.peer,
                params['programme'], params['switch_id'], params['target'],
            )

    def handle_request(self, ledger, archive, connection, path, body):
        names = ('programme', 'request_id')
        if path == '/admit':
            names += ('prompt_id', 'beat')
        params = decode(body, *names)
        with self.server.gate_guard:
            gate = self.server.programme_gates.setdefault(params['programme'], RLock())
        with gate:
            active_switch = SwitchLedger(connection).find_for_programme(params['programme'])
            if active_switch is not None and active_switch['state'] == 'switching' \
                    and path in {'/admit', '/withdraw'}:
                return {'state': 'pending', 'reason': 'switch_in_progress'}
            peer = self.peer_for(connection, params['programme'])
            if path == '/admit':
                return admit(ledger, archive, peer, **params)
            if path == '/withdraw':
                return withdraw(ledger, peer.withdraw_known, **params)
            return request_status(ledger, peer.lookup, **params)


def make_desk_server(db_path, playout_url, host='127.0.0.1', port=0, switch_targets=None):
    with database(db_path) as connection, transaction(connection):
        initialize_drafts(connection)
        initialize_reviews(connection)
        FrozenCopyStore(connection).initialize()
        RequestLedger(connection).initialize()
        ReportHistory(connection).initialize()
        SwitchLedger(connection).initialize()
    server = server_for(DeskHandler, host, port)
    server.db_path = db_path
    server.peer = PlayoutClient(playout_url)
    server.switch_targets = {
        name: PlayoutClient(url) for name, url in (switch_targets or {}).items()
    }
    server.gate_guard = Lock()
    server.programme_gates = {}
    return server

def serve_desk(db_path, playout_url, host='127.0.0.1', port=8760, switch_targets=None):
    with make_desk_server(db_path, playout_url, host, port, switch_targets) as server:
        server.serve_forever()


def main():
    parser = argparse.ArgumentParser(description='Community radio desk service')
    parser.add_argument('--db', required=True)
    parser.add_argument('--playout', required=True)
    parser.add_argument('--port', type=int, default=8760)
    parser.add_argument(
        '--switch-target', action='append', default=[], metavar='NAME=URL',
        help='optional spare playout target, e.g. spare=http://127.0.0.1:8762',
    )
    args = parser.parse_args()
    switch_targets = {}
    for item in args.switch_target:
        name, separator, url = item.partition('=')
        if not separator or not name.strip() or not url.strip():
            parser.error('--switch-target expects NAME=URL')
        switch_targets[name.strip()] = url.strip()
    serve_desk(args.db, args.playout, port=args.port, switch_targets=switch_targets)


if __name__ == '__main__':
    main()
