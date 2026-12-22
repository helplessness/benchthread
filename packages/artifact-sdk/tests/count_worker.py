"""Disposable counter for the public HTTP fault tests. Run only as a subprocess."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys

import httpx

from tcode_artifacts import ArtifactIO
from tcode_artifacts.space import Problem, SEGMENT, fingerprint
from tcode_artifacts.transfers import describe


def write_event(kind, **data):
    with Path('events.jsonl').open('a') as output:
        output.write(json.dumps({'kind': kind, **data}) + '\n')
        output.flush()
        os.fsync(output.fileno())


class Disconnect(httpx.HTTPTransport):
    """Drop the response only after the real service has committed the request."""
    def __init__(self, crash):
        super().__init__(trust_env=False)
        self.crash = crash

    def handle_request(self, request):
        op = request.url.path.split('/')[-1]
        response = super().handle_request(request)
        write_event(op, status=response.status_code,
                    bytes=len(request.content) if op == 'part' else int(response.headers.get('content-length', 0))
                    if op == 'read' and response.is_success else 0)
        if op == self.crash and response.is_success:
            response.close()
            os._exit(73)
        return response


def main():
    request = json.load(sys.stdin)
    fault = request['fault']
    assert not Path('.auth').exists() and not Path('users.sqlite3').exists()
    assert 'tcode_agent' not in sys.modules and 'fastapi' not in sys.modules
    work = Path(request['name'])
    with sqlite3.connect('execution.db') as db:
        db.execute('CREATE TABLE IF NOT EXISTS executions (k TEXT PRIMARY KEY, state TEXT, units INTEGER, '
                   'publication TEXT, input_version TEXT, output_plan TEXT, receipt TEXT, held INTEGER)')
        row = db.execute('SELECT * FROM executions').fetchone()
        if row and (row[0] != request['job'] or not row[5] or row[1] == 'unknown'):
            write_event('unknown')
            return 76
        if not row:
            db.execute("INSERT INTO executions VALUES (?,'unknown',1,?,?,NULL,NULL,1)",
                       (request['job'], request['publication'], request['ref']['version']))
            db.commit()
        io = ArtifactIO(request['url'], token=request['credential'], service_id='lab', services={},
                        transport=Disconnect(fault))
        with io.space() as files:
            if not row:
                source = files.materialize(request['ref'], Path('input'))
                assert source.read_bytes() == b'input'
                write_event('execute', job=request['job'])
                content = b'r' * (SEGMENT + 29)
                if request['bundle']:
                    work.mkdir()
                    (work / 'a.txt').write_bytes(b'already checked')
                    (work / 'b.txt').write_bytes(content)
                else:
                    work.write_bytes(content)
                if fault == 'unknown':
                    os._exit(73)
                plan = describe(work)
                evidence = fingerprint(request['job'], request['publication'], request['ref']['version'], plan)
                db.execute("UPDATE executions SET state='computed',output_plan=?,receipt=?",
                           (json.dumps(plan), evidence))
                db.commit()
                write_event('computed', plan=evidence, held=sum(x['size'] for x in plan['files']))
                # Explicitly surrender input reads without reserving or writing any result.
                files.call('finish', manifest=plan)
                if fault == 'before':
                    os._exit(73)
            else:
                plan = json.loads(row[5])
                if (row[3] != request['publication'] or row[4] != request['ref']['version']
                        or row[6] != fingerprint(row[0], row[3], row[4], plan)
                        or not work.exists() or describe(work) != plan):
                    write_event('unknown')
                    return 76
            result = files.publish(work, plan)
            assert result['id'] == request['publication']
            assert hashlib.sha256(b'r' * (SEGMENT + 29)).hexdigest() == plan['files'][-1]['sha256']
            db.execute("UPDATE executions SET state='published',held=0")
            write_event('delivered', version=result['ref']['version'])
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Problem as exc:
        write_event('denied', status=exc.status)
        sys.exit(75)
