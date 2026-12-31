"""Destructive recovery exercises confined to the two disposable portal volumes."""

from contextlib import ExitStack
import os
from pathlib import Path
import subprocess
import tempfile
import time
from zipfile import ZipFile

from portal_recovery import cancel_and_verify, query_db, row_lock
from portal_stack import CHECKS, ITEM, Client, wait_mysql

REQUEST = 'reserve-request.topic.reserved'
RESULT = 'inventory-updated.topic.reserved'


def docker(*args, **kwargs):
    subprocess.run(['docker', *args], check=True, timeout=120, **kwargs)


def wait_queues(mq, expected):
    # Read broker counters without consuming or acknowledging the evidence.
    deadline = time.monotonic() + 120
    while True:
        data = subprocess.check_output(['docker', 'exec', mq, 'rabbitmqctl', '-q', 'list_queues',
                                        'name', 'messages_ready', 'messages_unacknowledged'], text=True, timeout=30)
        counts = {name: (int(ready), int(active)) for name, ready, active in
                  (line.split('\t') for line in data.splitlines() if line.count('\t') == 2)
                  if name in expected}
        if all(counts.get(name) == (size, 0) for name, size in expected.items()):
            return
        if time.monotonic() >= deadline:
            raise RuntimeError(f'Expected {expected}, got ready/unacknowledged {counts}')
        time.sleep(2)


def run_amqp(root, env, source, *args):
    # Use the same AMQP client as the generated application, without adding a test dependency.
    jar = root / 'msa-reserve-item-service/build/libs/msa-reserve-item-service.jar'
    with tempfile.TemporaryDirectory() as tmp, ZipFile(jar) as app:
        libraries = [app.extract(name, tmp) for name in app.namelist()
                     if name.startswith(('BOOT-INF/lib/amqp-client-', 'BOOT-INF/lib/slf4j-api-'))]
        subprocess.run(['java', '--class-path', os.pathsep.join(libraries), '--source', '17',
                        str(Path(__file__).with_name(source)), *args], env=env, check=True, timeout=60)


def inventory_state(db, env, ids):
    # The IDs are canonical UUIDs parsed from the two HTTP 201 responses.
    first, second = ids
    return query_db(db, env, f"""SELECT a.reserve_status_id, b.reserve_status_id, i.inventory_qty,
        (SELECT COUNT(*) FROM msaportal.reserve_inventory_result
         WHERE reserve_id IN ('{first}', '{second}') AND applied=1),
        (SELECT COUNT(*) FROM reservation.reserve_request_outbox)
        FROM reservation.reserve a JOIN reservation.reserve b ON b.reserve_item_id=a.reserve_item_id
        JOIN msaportal.reserve_item i ON i.reserve_item_id=a.reserve_item_id
        WHERE a.reserve_id='{first}' AND b.reserve_id='{second}'""").split()


def verify_pair(clients, ids, db, env):
    user, employee = clients['USER'], clients['EMPLOYEE']
    for client, rid, quantity in ((user, ids[0], 2), (employee, ids[1], 3)):
        detail = client.api(CHECKS + rid)
        if (detail['reserveStatusId'] != 'approve' or detail['reserveId'] != rid
                or detail['userId'] != client.user_id or detail['reserveQty'] != quantity):
            raise RuntimeError('Recovered reservation does not match its original owner or quantity')
    if inventory_state(db, env, ids) != ['approve', 'approve', '5', '2', '0'] or user.api(ITEM)['inventoryQty'] != 5:
        raise RuntimeError('Expected two decisions, five remaining and no pending publication')
    cancel_and_verify(user, ids[0], 7)
    cancel_and_verify(employee, ids[1], 10)


def verify_dead_letters(root, clients, db, mq, env):
    user, employee = clients['USER'], clients['EMPLOYEE']
    item = user.api(ITEM)
    with ExitStack() as locks:
        with row_lock(db, env['DB_PASSWORD']) as wait_inventory:
            first = user.reserve(item, 2)
            wait_inventory(1)
            wait_status = locks.enter_context(row_lock(db, env['DB_PASSWORD'], first))
        wait_status(1)
        # The first item debit committed but its status update is blocked. Block the second debit too.
        with row_lock(db, env['DB_PASSWORD'], stock=8) as wait_both:
            second = employee.reserve(item, 3)
            wait_both(2)
            docker('stop', '--timeout', '0', db, stdout=subprocess.DEVNULL)
    # Keep MySQL offline through the full consumer backoff; both deliveries must be parked by RabbitMQ.
    wait_queues(mq, {REQUEST: 0, RESULT: 0, REQUEST + '.dlq': 1, RESULT + '.dlq': 1})
    docker('start', db, stdout=subprocess.DEVNULL)
    wait_mysql(db, env['DB_PASSWORD'])
    ids = first, second
    if inventory_state(db, env, ids) != ['request', 'request', '8', '1', '0']:
        raise RuntimeError('Unexpected state before replay of the two dead letters')
    run_amqp(root, env, 'ReplayReservations.java')
    if not user.result(first) or not employee.result(second):
        raise RuntimeError('Missing approval after dead-letter replay')
    wait_queues(mq, {REQUEST: 0, RESULT: 0, REQUEST + '.dlq': 0, RESULT + '.dlq': 0})
    verify_pair(clients, ids, db, env)
    print('DLQ: MySQL offline until both queues parked, confirmed replay, stock 8 -> 5 -> 7 -> 10', flush=True)


def prepare_backup(clients, db, mq, env, stop):
    user = clients['USER']
    first = user.reserve(user.api(ITEM), 2)
    if not user.result(first):
        raise RuntimeError('Missing approval before backup')
    item = user.api(ITEM)
    stop('reserve-item-service')
    second = clients['EMPLOYEE'].reserve(item, 3)
    ids = first, second
    verify_snapshot(ids, db, mq, env)
    return ids


def verify_snapshot(ids, db, mq, env):
    # The outbox is empty: only the durable RabbitMQ message can finish the pending request.
    wait_queues(mq, {REQUEST: 1, RESULT: 0, REQUEST + '.dlq': 0, RESULT + '.dlq': 0})
    if inventory_state(db, env, ids) != ['approve', 'request', '8', '1', '0']:
        raise RuntimeError('Backup boundary must contain one approval and one queued request')


def archive(volume, mode, *paths, **streams):
    docker('run', '--rm', '-i', '--network', 'none', '--volume', f'{volume}:/data:{mode}',
           '--entrypoint', 'tar', 'rabbitmq:3.13-management', '-C', '/data', '--numeric-owner', *paths, **streams)


def backup(files, volumes, db, mq):
    # No writers remain. Copy the MySQL data directory and the Rabbit node database, not its cookie.
    docker('stop', '--timeout', '60', db, mq, stdout=subprocess.DEVNULL)
    codes = subprocess.check_output(['docker', 'inspect', '--format', '{{.State.ExitCode}}', db, mq], text=True)
    if codes.split() != ['0', '0']:
        raise RuntimeError('Refusing an unclean cold backup')
    snapshots = []
    for volume, path in zip(volumes, ('.', 'mnesia')):
        stream = files.enter_context(tempfile.TemporaryFile())
        archive(volume, 'ro', '-czf', '-', path, stdout=stream, stdin=subprocess.DEVNULL)
        stream.seek(0)
        snapshots.append(stream)
    return snapshots


def restore(snapshots, volumes):
    for stream, volume in zip(snapshots, volumes, strict=True):
        archive(volume, 'rw', '-xzf', '-', stdin=stream)


def verify_restored(gateway, accounts, ids, db, env):
    clients = {role: Client(gateway, role, accounts[role]) for role in ('USER', 'EMPLOYEE')}
    if not clients['EMPLOYEE'].result(ids[1]):
        raise RuntimeError('Restored queued request was not approved')
    verify_pair(clients, ids, db, env)
    print('Restore: new MySQL and RabbitMQ volumes, approval retained, pending SSE true, stock 8 -> 5 -> 7 -> 10', flush=True)
    return clients
