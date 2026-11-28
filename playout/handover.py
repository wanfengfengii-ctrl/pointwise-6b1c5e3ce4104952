from dataclasses import asdict

from playout.errors import BadInput
from playout.inbox import InboxEntry, PlayCommand
from playout.receipts import AirReceipt
from programme.segments import is_beat
from programme.timeline import compile_timeline

COMMAND_FIELDS = frozenset(PlayCommand.__dataclass_fields__)
RECEIPT_FIELDS = frozenset(AirReceipt.__dataclass_fields__)
COMMAND_STATES = frozenset({'accepted', 'aired', 'withdrawn'})
STRING_COMMAND_FIELDS = ('programme', 'request_id', 'prompt_id', 'copy_id', 'reviewer', 'text')
STRING_RECEIPT_FIELDS = ('programme', 'request_id', 'prompt_id', 'receipt_id', 'copy_id', 'reviewer', 'text')


class HandoverStore:
    def __init__(self, connection):
        self.connection = connection

    def initialize(self):
        self.connection.execute('''
            CREATE TABLE IF NOT EXISTS handovers (
                programme TEXT PRIMARY KEY REFERENCES lineups (programme),
                switch_id TEXT NOT NULL, role TEXT NOT NULL CHECK (role IN ('demoted', 'acquired')),
                last_beat INTEGER
            )
        ''')

    def get(self, programme):
        row = self.connection.execute(
            'SELECT * FROM handovers WHERE programme = ?', (programme,),
        ).fetchone()
        return None if row is None else dict(row)

    def is_demoted(self, programme):
        marker = self.get(programme)
        return marker is not None and marker['role'] == 'demoted'

    def record_demotion(self, programme, switch_id, last_beat):
        self.connection.execute(
            "INSERT OR IGNORE INTO handovers VALUES (?, ?, 'demoted', ?)",
            (programme, switch_id, last_beat),
        )

    def record_acquisition(self, programme, switch_id, last_beat):
        self.connection.execute(
            "INSERT OR IGNORE INTO handovers VALUES (?, ?, 'acquired', ?)",
            (programme, switch_id, last_beat),
        )


def yield_shift(connection, lineups, inbox, receipts, handovers, programme, switch_id):
    lineup = lineups.get(programme)
    if lineup is None:
        return {'state': 'not_found'}
    marker = handovers.get(programme)
    if marker is not None and marker['role'] == 'acquired':
        return {'state': 'rejected', 'reason': 'already_acquired'}
    last_beat = _read_clock_beat(connection, programme)
    # Re-yielding with the same switch id rebuilds the frozen snapshot idempotently.
    handovers.record_demotion(programme, switch_id, last_beat)
    return {
        'state': 'yielded', 'programme': programme, 'switch_id': switch_id,
        'last_beat': last_beat, 'lineup': lineup.timeline.source(),
        'commands': [
            {'command': asdict(entry.command), 'state': entry.state}
            for entry in inbox.list_all(programme)
        ],
        'receipts': [asdict(receipt) for receipt in receipts.list_aired(programme)],
    }


def take_over(connection, lineups, inbox, receipts, handovers, payload):
    programme = _require_string(payload, 'programme')
    switch_id = _require_string(payload, 'switch_id')
    marker = handovers.get(programme)
    if marker is not None:
        if marker['role'] != 'acquired' or marker['switch_id'] != switch_id:
            return {'state': 'rejected', 'reason': 'programme_taken'}
        current = _read_clock_beat(connection, programme)
        return _takeover_answer(programme, switch_id, current, lineups.get(programme).timeline)

    existing = lineups.get(programme)
    if existing is not None:
        return {'state': 'rejected', 'reason': 'programme_exists'}
    try:
        timeline = compile_timeline(payload['lineup'])
    except (KeyError, TypeError, ValueError) as error:
        raise BadInput('invalid lineup in handover') from error

    last_beat = _optional_beat(payload, 'last_beat')
    if last_beat is not None and not timeline.contains(last_beat):
        raise BadInput('last_beat outside lineup')
    raw_commands = _require_list(payload, 'commands')
    raw_receipts = _require_list(payload, 'receipts')
    entries, receipts_seen = _validate_commands(raw_commands, programme, timeline)
    imported_receipts = _validate_receipts(raw_receipts, programme, timeline, receipts_seen)

    lineups.insert_opened(programme, timeline)
    for entry in entries:
        inbox.import_entry(entry)
    for receipt in imported_receipts:
        receipts.import_receipt(receipt)
    if last_beat is not None:
        from playout.clock import set_clock
        set_clock(connection, programme, last_beat)
    handovers.record_acquisition(programme, switch_id, last_beat)
    return _takeover_answer(programme, switch_id, last_beat, timeline)


def _validate_commands(raw_commands, programme, timeline):
    entries = []
    seen = set()
    aired = set()
    for item in raw_commands:
        if not isinstance(item, dict) or set(item) != {'command', 'state'}:
            raise BadInput('each handover command needs command and state')
        state = item['state']
        if state not in COMMAND_STATES:
            raise BadInput('invalid handover command state')
        data = item['command']
        if not isinstance(data, dict) or set(data) != COMMAND_FIELDS:
            raise BadInput('invalid handover command fields')
        for name in STRING_COMMAND_FIELDS:
            if not isinstance(data[name], str) or not data[name].strip():
                raise BadInput(f'invalid handover command {name}')
        if not is_beat(data['beat']) or not isinstance(data['revision'], int) or data['revision'] < 1:
            raise BadInput('invalid handover command beat or revision')
        command = PlayCommand(**data)
        if command.programme != programme:
            raise BadInput('handover command programme mismatch')
        if not timeline.contains(command.beat):
            raise BadInput('handover command outside lineup')
        if command.request_id in seen:
            raise BadInput('duplicate handover command')
        seen.add(command.request_id)
        if state == 'aired':
            aired.add(command.request_id)
        entries.append(InboxEntry(command, state))
    return entries, aired


def _validate_receipts(raw_receipts, programme, timeline, aired_commands):
    imported = []
    sequences = set()
    receipt_ids = set()
    for data in raw_receipts:
        if not isinstance(data, dict) or set(data) != RECEIPT_FIELDS:
            raise BadInput('invalid handover receipt fields')
        for name in STRING_RECEIPT_FIELDS:
            if not isinstance(data[name], str) or not data[name].strip():
                raise BadInput(f'invalid handover receipt {name}')
        if not is_beat(data['beat']) or not isinstance(data['revision'], int) or data['revision'] < 1:
            raise BadInput('invalid handover receipt beat or revision')
        if not isinstance(data['sequence'], int) or data['sequence'] < 1:
            raise BadInput('invalid handover receipt sequence')
        receipt = AirReceipt(**data)
        if receipt.programme != programme:
            raise BadInput('handover receipt programme mismatch')
        if not timeline.contains(receipt.beat):
            raise BadInput('handover receipt outside lineup')
        if receipt.sequence in sequences:
            raise BadInput('invalid handover receipt sequence')
        if receipt.receipt_id in receipt_ids:
            raise BadInput('duplicate handover receipt id')
        if receipt.request_id not in aired_commands:
            raise BadInput('handover receipt without aired command')
        sequences.add(receipt.sequence)
        receipt_ids.add(receipt.receipt_id)
        imported.append(receipt)
    if sequences != set(range(1, len(sequences) + 1)):
        raise BadInput('handover receipt sequences must be continuous from 1')
    return imported


def _takeover_answer(programme, switch_id, last_beat, timeline):
    next_beat = timeline.first if last_beat is None else timeline.next_beat(last_beat)
    return {
        'state': 'acquired', 'programme': programme, 'switch_id': switch_id,
        'last_beat': last_beat, 'next_beat': next_beat,
    }


def _read_clock_beat(connection, programme):
    from playout.clock import read_clock
    return read_clock(connection, programme)


def _require_string(payload, name):
    value = payload.get(name)
    if not isinstance(value, str) or not value.strip():
        raise BadInput(f'{name} must be a nonempty string')
    return value


def _optional_beat(payload, name):
    value = payload.get(name)
    if value is None:
        return None
    if type(value) is not int or not -(2 ** 63) <= value < 2 ** 63:
        raise BadInput(f'invalid {name}')
    return value


def _require_list(payload, name):
    value = payload.get(name)
    if not isinstance(value, list):
        raise BadInput(f'{name} must be an array')
    return value
