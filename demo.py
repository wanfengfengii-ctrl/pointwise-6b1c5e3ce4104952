import json
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from desk.http import make_desk_server
from playout.http import make_playout_server, request_json
from tests.switch_fixture import SwitchRig, expect_lost_reply


@contextmanager
def running(server):
    with server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01})
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}'
        finally:
            server.shutdown()
            thread.join()


def require(result, state):
    if result['state'] != state:
        raise RuntimeError(f'expected {state}: {result}')
    return result


def run_day(sample, directory, playout_url):
    programme = sample['programme']
    with running(make_desk_server(directory / 'desk.db', playout_url)) as desk_url:
        def desk(path, **body):
            return request_json(desk_url, path, body)

        require(desk('/open', programme=programme, lineup=sample['lineup']), 'open')
        for item in sample['drafts']:
            draft = require(desk('/revision', copy_id=item['copy_id'], text=item['text']), 'registered')
            identity = {'copy_id': item['copy_id'], 'revision': draft['revision']['revision']}
            require(desk('/review', **identity, reviewer=item['reviewer'], approved=True), 'reviewed')
            preview = require(desk('/preview', **identity), 'previewed')['preview']
            frozen = require(desk('/release', **identity, programme=programme, prompt_id=item['prompt_id']), 'released')
            if frozen['copy']['text'] != preview['text']:
                raise RuntimeError('frozen text differs from the approved preview')

        first, too_close, later, extra = sample['requests']
        decisions = [require(desk('/admit', programme=programme, **first), 'accepted')]
        require(desk('/seal', programme=programme, report_id=sample['report_id']), 'pending')
        for beat in range(sample['lineup']['first'], first['beat'] + 1):
            result = require(request_json(playout_url, '/tick', {'programme': programme, 'beat': beat}), 'advanced')
        if len(result['aired']) != 1:
            raise RuntimeError('first cue did not air exactly once at its beat')
        receipt = result['aired'][0]
        known = require(desk('/status', programme=programme, request_id=first['request_id']), 'aired')
        if known['receipt'] != receipt:
            raise RuntimeError('status did not preserve the first receipt')
        blocked = require(desk('/admit', programme=programme, **too_close), 'rejected')
        if blocked.get('reason') != 'window_conflict' or blocked.get('conflicts') != [10]:
            raise RuntimeError('unexpected reason for denial at beat 12')
        decisions.append(blocked)
        for item in (later, extra):
            decisions.append(require(desk('/admit', programme=programme, **item), 'accepted'))
        withdrawn = require(desk('/withdraw', programme=programme, request_id=extra['request_id']), 'withdrawn')
        for beat in range(first['beat'] + 1, sample['lineup']['last'] + 1):
            require(request_json(playout_url, '/tick', {'programme': programme, 'beat': beat}), 'advanced')
        sealed = require(desk('/seal', programme=programme, report_id=sample['report_id']), 'sealed')

    with running(make_desk_server(directory / 'desk.db', playout_url)) as restarted:
        replay = require(request_json(restarted, '/read_report', {'report_id': sample['report_id']}), 'sealed')
    rows = replay['report']['airings']
    if replay != sealed or [row['beat'] for row in rows] != [10, 15] or rows[0]['receipt'] != receipt:
        raise RuntimeError('sealed report does not match the observed day')
    return {'decisions': decisions, 'withdrawal': withdrawn, 'report': replay['report']}


def run_switch_demo():
    with SwitchRig(enable_switch=True) as rig:
        original, spare = rig.relays['original'], rig.relays['spare']
        rig.stage()
        # Beat 10 is committed on the original machine while its reply is lost.
        loss = original.intercept('/tick', 'after')
        expect_lost_reply(original, '/tick', programme='R', beat=10)
        if loss.response['state'] != 'advanced':
            raise RuntimeError('the lost beat 10 tick was not committed')

        switched = require(rig.switch(), 'switched')
        if (switched['last_beat'], switched['next_beat']) != (10, 11):
            raise RuntimeError('unexpected handover boundary')

        # The original has yielded promotion; only the spare may advance programme R.
        blocked = rig.playout('/tick', programme='R', beat=11)
        if blocked['reason'] != 'promotion_yielded':
            raise RuntimeError('the original machine kept promotion after yielding')
        for beat in range(11, 21):
            require(rig.playout('/tick', node='spare', programme='R', beat=beat), 'advanced')

        b_receipt = spare.call('/lookup', programme='R', request_id='B')['receipt']
        c_redelivery = spare.call(
            '/receive',
            command=original.call('/lookup', programme='R', request_id='C')['command'],
        )
        if b_receipt['receipt_id'] != 'R/air/2' or c_redelivery['state'] != 'withdrawn':
            raise RuntimeError('the spare did not honour the inherited promises')

        sealed = require(rig.desk('/seal', programme='R', report_id='night-end'), 'sealed')
        reread = require(rig.desk('/read_report', report_id='night-end'), 'sealed')
        if reread != sealed:
            raise RuntimeError('the sealed shift report could not be re-read')
        rows = sealed['report']['airings']
        return {
            'switch': switched,
            'spare_airings': [row['receipt']['receipt_id'] for row in rows],
            'beats': [row['beat'] for row in rows],
            'withdrawn_redelivery': c_redelivery['state'],
        }


def main():
    sample_path = Path(__file__).resolve().parent / 'sample' / 'day.json'
    sample = json.loads(sample_path.read_text(encoding='utf-8'))
    with TemporaryDirectory() as temp:
        directory = Path(temp)
        with running(make_playout_server(directory / 'playout.db')) as playout_url:
            result = run_day(sample, directory, playout_url)
        switch_result = run_switch_demo()
    print(json.dumps({'day': result, 'switch': switch_result}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
