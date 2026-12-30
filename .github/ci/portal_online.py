"""Point-in-time drill for the generated portal; no existing servers or volumes."""

from dataclasses import dataclass
import json
import re
import secrets
import subprocess
import tempfile
import time
from typing import BinaryIO

from portal_disaster import REQUEST, RESULT, docker, verify_pair, wait_queues
from portal_recovery import Broker, cancel_and_verify, row_lock
from portal_stack import CHECKS, ITEM, Client, infrastructure, volume


@dataclass
class Snapshot:
    base: BinaryIO
    ids: tuple
    topology: dict
    messages: dict
    end: tuple


def new_target(stack, credentials, port):
    volumes = stack.enter_context(volume()), stack.enter_context(volume())
    return stack.enter_context(infrastructure(port, credentials, volumes, seed=False))


def mysql(db, sql=None, *, stream=None, vertical=False):
    # Keep local administrative credentials inside the disposable MySQL container.
    command = ['docker', 'exec', '-i', db, 'sh', '-c',
               'export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"; exec mysql -uroot -B --binary-mode --skip-reconnect '
               + ('--vertical' if vertical else '--skip-column-names')]
    output = subprocess.run(command, input=sql.encode() if sql else None, stdin=stream,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90)
    if output.returncode:
        error = re.search(rb'ERROR \d+ \([A-Z0-9]+\)', output.stderr)
        raise RuntimeError(f'MySQL recovery failed: {error[0].decode() if error else output.returncode}')
    return output.stdout.decode().strip()


def position(db):
    file, offset, *_ = mysql(db, 'SHOW BINARY LOG STATUS').split()
    return file, int(offset)


def relay_status(db):
    fields = ('Source_Log_File', 'Read_Source_Log_Pos', 'Last_IO_Errno', 'Last_SQL_Errno',
              'Relay_Source_Log_File', 'Exec_Source_Log_Pos', 'Replica_SQL_Running')
    rows = mysql(db, 'SHOW REPLICA STATUS', vertical=True)
    return {k: v.strip() for k, v in re.findall(r'^\s*(\w+): (.*)$', rows, re.M) if k in fields}


def wait_relay(db, end, *, applied=False):
    deadline = time.monotonic() + 45
    while True:
        status = relay_status(db)
        file, offset = (('Relay_Source_Log_File', 'Exec_Source_Log_Pos') if applied else
                        ('Source_Log_File', 'Read_Source_Log_Pos'))
        if (status.get(file), int(status.get(offset, -1))) == end:
            return
        if time.monotonic() >= deadline or any(status.get(k, '0') != '0' for k in ('Last_IO_Errno', 'Last_SQL_Errno')):
            raise RuntimeError(f'Relay missed recovery position {end}: {status}')
        time.sleep(0.25)


def online_dump(db, stream, employee):
    # Backpressure on a FIFO holds the dump transaction open without pausing application writers.
    script = r'''
        export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"
        mkfifo /tmp/portal-stream
        mysqldump -uroot --single-transaction --source-data=2 --set-gtid-purged=OFF --quick \
          --hex-blob --no-tablespaces --databases msaportal reservation > /tmp/portal-stream &
        pid=$!
        exec 3</tmp/portal-stream
        head -c 4096 <&3 >/tmp/portal-base
        echo ready
        read -r resume
        cat <&3 >>/tmp/portal-base
        wait "$pid"
        sed -n '/^-- CHANGE REPLICATION SOURCE TO /p' /tmp/portal-base
    '''
    with subprocess.Popen(['docker', 'exec', '-i', db, 'bash', '-ec', script],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as dump:
        if dump.stdout.readline().strip() != 'ready':
            raise RuntimeError('No live snapshot')
        try:
            during = employee.reserve(employee.api(ITEM), 3)
            if not employee.result(during) or employee.api(ITEM)['inventoryQty'] != 5:
                raise RuntimeError('Concurrent reservation failed during online dump')
            active = mysql(db, """SELECT COUNT(*) FROM information_schema.innodb_trx t
                JOIN information_schema.processlist p ON t.trx_mysql_thread_id=p.id
                WHERE p.user='root' AND p.id<>CONNECTION_ID()""")
            if active != '1':
                raise RuntimeError('The dump transaction did not overlap the online approval')
        finally:
            print('resume', file=dump.stdin, flush=True)
        if dump.wait(timeout=60):
            raise RuntimeError('Live dump failed')
        match = re.search(r"SOURCE_LOG_FILE='([\w.-]+)', SOURCE_LOG_POS=(\d+)", dump.stdout.read())
        if not match:
            raise RuntimeError('No binlog coordinates in live dump')
    docker('exec', db, 'cat', '/tmp/portal-base', stdout=stream)
    stream.seek(0)
    return during, (match[1], int(match[2]))


def topology(broker, pending=None):
    # The vhost export contains definitions, not messages. Retain only durable reservation routes.
    defs = broker.request('definitions/%2F', method='GET')
    names = {REQUEST, RESULT, REQUEST + '.dlq', RESULT + '.dlq', pending}
    queues = [q for q in defs['queues'] if q['name'] in names and q['durable']]
    bindings = [b for b in defs['bindings'] if b['destination_type'] == 'queue' and b['destination'] in names]
    exchanges = {b['source'] for b in bindings} | {'success-or-not.direct'}
    return {'queues': queues, 'bindings': bindings,
            'exchanges': [e for e in defs['exchanges'] if e['name'] in exchanges and e['durable']]}


def capture(stack, clients, db, mq, env, target):
    user, employee = clients['USER'], clients['EMPLOYEE']
    _, replica, _ = target
    network = subprocess.check_output(['docker', 'network', 'create', '--internal',
                                       'portal-' + secrets.token_hex(8)], text=True).strip()
    stack.callback(docker, 'network', 'rm', network, stdout=subprocess.DEVNULL)
    docker('network', 'connect', '--alias', 'portal-source', network, db)
    docker('network', 'connect', network, replica)
    stack.callback(docker, 'network', 'disconnect', network, replica)
    # MySQL replication connections accept at most 32 password characters.
    password = secrets.token_hex(16)
    mysql(db, f"CREATE USER 'relay'@'%' IDENTIFIED BY '{password}' REQUIRE SSL; "
              "GRANT REPLICATION SLAVE ON *.* TO 'relay'@'%';")
    first = user.reserve(user.api(ITEM), 2)
    if not user.result(first) or user.api(ITEM)['inventoryQty'] != 8:
        raise RuntimeError('Missing base approval')
    broker = Broker(mq, env['SPRING_RABBITMQ_PASSWORD'])
    broker.bind('online-journal', 'reserve-request.topic', '#')
    routes = topology(broker)
    stream = stack.enter_context(tempfile.TemporaryFile())
    during, start = online_dump(db, stream, employee)
    print('Online: live dump transaction overlapped approval, stock 8 -> 5', flush=True)

    # Collect changes outside the source volume. Do not run the SQL thread until the base is restored.
    mysql(replica, f"""SET GLOBAL server_id=2;
        CHANGE REPLICATION SOURCE TO SOURCE_HOST='portal-source', SOURCE_SSL=1,
          SOURCE_LOG_FILE='{start[0]}', SOURCE_LOG_POS={start[1]}, SOURCE_CONNECT_RETRY=1;
        START REPLICA IO_THREAD USER='relay' PASSWORD='{password}';""")
    cancel_and_verify(user, first, 7)
    later = user.reserve(user.api(ITEM), 2)
    if not user.result(later) or user.api(ITEM)['inventoryQty'] != 5:
        raise RuntimeError('Post-backup approval failed')
    item = employee.api(ITEM)
    with row_lock(db, env['DB_PASSWORD'], stock=5) as wait:
        pending = employee.reserve(item, 1)
        wait(1)
        messages = {}
        for rid in (during, later, pending):
            message = broker.receive('online-journal')
            if json.loads(message['payload'])['reserveId'] != rid:
                raise RuntimeError('Missing or out-of-order event in online journal')
            messages[rid] = message
        delta = topology(broker, pending)
        routes['queues'].extend(q for q in delta['queues'] if q['name'] == pending)
        routes['bindings'].extend(b for b in delta['bindings'] if b['destination'] == pending)
        if mysql(db, 'SELECT COUNT(*) FROM reservation.reserve_request_outbox') != '0':
            raise RuntimeError('Expected all messages published before the recovery point')
        end = position(db)
    # Keep the later cancellation in the relay log to prove that UNTIL excludes it.
    if not employee.result(pending):
        raise RuntimeError('Source did not finish processing past the cut')
    cancel_and_verify(employee, pending, 5)
    latest = position(db)
    if latest == end:
        raise RuntimeError('No post-cut change')
    wait_relay(replica, latest)
    mysql(replica, 'STOP REPLICA IO_THREAD')
    return Snapshot(stream, (first, during, later, pending), routes, messages, end)


def state(db, ids):
    keys = ','.join(f"'{rid}'" for rid in ids)
    return mysql(db, f"""SELECT reserve_status_id FROM reservation.reserve WHERE reserve_id IN ({keys})
        ORDER BY FIELD(reserve_id,{keys});
        SELECT inventory_qty FROM msaportal.reserve_item WHERE reserve_item_id=1;
        SELECT COUNT(*) FROM reservation.reserve_request_outbox;""").split()


def restore(snapshot, env, db, mq):
    mysql(db, stream=snapshot.base)
    mysql(db, "GRANT ALL ON reservation.* TO 'portal'@'%'")
    if state(db, snapshot.ids) != ['approve', '8', '0']:
        raise RuntimeError('The base must contain only the approval from before the live dump')
    file, offset = snapshot.end
    mysql(db, f"START REPLICA SQL_THREAD UNTIL SOURCE_LOG_FILE='{file}', SOURCE_LOG_POS={offset}")
    wait_relay(db, snapshot.end, applied=True)
    mysql(db, 'STOP REPLICA SQL_THREAD; RESET REPLICA ALL;')
    if state(db, snapshot.ids) != ['cancel', 'approve', 'approve', 'request', '5', '0']:
        raise RuntimeError('Unexpected replayed approvals, cancellation or cutoff state')
    broker = Broker(mq, env['SPRING_RABBITMQ_PASSWORD'])
    broker.request('definitions/%2F', snapshot.topology)
    # Never replay completed reservations, even when the journal contains their original events.
    for rid, message in snapshot.messages.items():
        if mysql(db, f"SELECT reserve_status_id FROM reservation.reserve WHERE reserve_id='{rid}'") == 'request':
            broker.publish(message)
    wait_queues(mq, {REQUEST: 1, RESULT: 0})
    print('Delta: base stock 8, binlog cutoff stock 5, one pending event, later cancellation excluded', flush=True)


def verify(gateway, accounts, snapshot, db, mq, env):
    clients = {role: Client(gateway, role, accounts[role]) for role in ('USER', 'EMPLOYEE')}
    first, during, later, pending = snapshot.ids
    employee = clients['EMPLOYEE']
    if not employee.result(pending):
        raise RuntimeError('Recovered request did not finish')
    detail = employee.api(CHECKS + pending)
    if (detail['userId'] != employee.user_id or detail['reserveQty'] != 1
            or state(db, snapshot.ids) != ['cancel', 'approve', 'approve', 'approve', '4', '0']):
        raise RuntimeError('Point-in-time recovery lost a change or charged twice')
    wait_queues(mq, {REQUEST: 0, RESULT: 0, REQUEST + '.dlq': 0, RESULT + '.dlq': 0})
    cancel_and_verify(employee, pending, 5)
    verify_pair(clients, (later, during), db, env)
    print('PITR: pending SSE true, original IDs retained, stock 4 -> 5 -> 7 -> 10', flush=True)
