from desk.status import PENDING_STATES, RequestLedger


class SwitchLedger:
    def __init__(self, connection):
        self.connection = connection

    def initialize(self):
        self.connection.execute('''
            CREATE TABLE IF NOT EXISTS switches (
                programme TEXT NOT NULL, switch_id TEXT NOT NULL,
                target TEXT NOT NULL, state TEXT NOT NULL
                    CHECK (state IN ('switching', 'switched')),
                last_beat INTEGER, next_beat INTEGER,
                PRIMARY KEY (programme, switch_id)
            )
        ''')
        self.connection.execute(
            'CREATE INDEX IF NOT EXISTS switches_programme ON switches (programme)'
        )

    def get(self, programme, switch_id):
        row = self.connection.execute(
            'SELECT * FROM switches WHERE programme = ? AND switch_id = ?',
            (programme, switch_id),
        ).fetchone()
        return None if row is None else dict(row)

    def find_for_programme(self, programme):
        row = self.connection.execute(
            'SELECT * FROM switches WHERE programme = ? ORDER BY rowid', (programme,),
        ).fetchone()
        return None if row is None else dict(row)

    def begin(self, programme, switch_id, target):
        self.connection.execute(
            "INSERT INTO switches VALUES (?, ?, ?, 'switching', NULL, NULL)",
            (programme, switch_id, target),
        )

    def complete(self, programme, switch_id, last_beat, next_beat):
        self.connection.execute(
            "UPDATE switches SET state = 'switched', last_beat = ?, next_beat = ? "
            "WHERE programme = ? AND switch_id = ?",
            (last_beat, next_beat, programme, switch_id),
        )


def switched_answer(entry):
    return {
        'state': 'switched', 'programme': entry['programme'], 'switch_id': entry['switch_id'],
        'target': entry['target'], 'last_beat': entry['last_beat'], 'next_beat': entry['next_beat'],
    }


def perform_switch(connection, targets, original, programme, switch_id, target):
    ledger = SwitchLedger(connection)
    requests = RequestLedger(connection)

    entry = ledger.get(programme, switch_id)
    active = ledger.find_for_programme(programme)
    if entry is not None:
        if entry['target'] != target:
            return {'state': 'rejected', 'reason': 'identity_mismatch'}
        if entry['state'] == 'switched':
            return switched_answer(entry)
    elif active is not None:
        return {'state': 'rejected', 'reason': 'switch_in_progress'}

    spare = targets.get(target)
    if spare is None:
        return {'state': 'rejected', 'reason': 'unknown_target'}

    shift = original.lineup(programme)
    if shift is None:
        return {'state': 'pending', 'reason': 'playout_unavailable'}
    if shift['state'] == 'not_found':
        return {'state': 'rejected', 'reason': 'unknown_programme'}
    if shift['state'] == 'finished':
        return {'state': 'rejected', 'reason': 'shift_finished'}

    if entry is None:
        spare_shift = spare.lineup(programme)
        if spare_shift is None:
            return {'state': 'pending', 'reason': 'spare_unavailable'}
        if spare_shift['state'] != 'not_found':
            return {'state': 'rejected', 'reason': 'target_has_programme'}

        unresolved = [
            record for record in requests.list_for_programme(programme)
            if record.state in PENDING_STATES
        ]
        if unresolved:
            return {'state': 'pending', 'reason': 'unconfirmed_requests'}
        with connection:
            ledger.begin(programme, switch_id, target)
        entry = ledger.get(programme, switch_id)

    snapshot = original.call('/yield', programme=programme, switch_id=switch_id)
    if snapshot is None:
        return {'state': 'pending', 'reason': 'original_unavailable'}
    if snapshot.get('state') != 'yielded' or snapshot.get('switch_id') != switch_id:
        return {'state': 'pending', 'reason': 'yield_unconfirmed'}

    acquisition = spare.call('/takeover', **_takeover_payload(programme, switch_id, snapshot))
    if acquisition is None:
        return {'state': 'pending', 'reason': 'spare_unavailable'}
    if acquisition.get('state') != 'acquired':
        return {'state': 'pending', 'reason': 'takeover_unconfirmed'}

    last_beat = acquisition['last_beat']
    next_beat = acquisition['next_beat']
    with connection:
        ledger.complete(programme, switch_id, last_beat, next_beat)
    return switched_answer(ledger.get(programme, switch_id))


def _takeover_payload(programme, switch_id, snapshot):
    return {
        'programme': programme,
        'switch_id': switch_id,
        'lineup': snapshot['lineup'],
        'last_beat': snapshot['last_beat'],
        'commands': snapshot['commands'],
        'receipts': snapshot['receipts'],
    }
