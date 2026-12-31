"""Fault injection restricted to the disposable portal created by boot_msa.py."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import json
import os
import subprocess
from threading import Barrier
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from portal_stack import CHECKS, ITEM, wait_mysql


@contextmanager
def row_lock(db, password, rid=None, *, stock=10):
    # Hold the inventory or pending request until the consumer is waiting, not for a guessed delay.
    cmd = ['docker', 'exec', '-i', '-e', 'MYSQL_PWD', db, 'mysql', '-h127.0.0.1', '-uportal',
           '--unbuffered', '-N', '-B', 'msaportal']
    with subprocess.Popen(cmd, env=dict(os.environ, MYSQL_PWD=password), text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as mysql:
        def query(statement):
            print(statement + ';', file=mysql.stdin, flush=True)
            line = mysql.stdout.readline()
            if not line:
                raise RuntimeError('Inventory lock session ended')
            return line.strip().split('\t')[-1]

        def wait_for_consumers(count):
            deadline = time.monotonic() + 10
            while int(query("SHOW GLOBAL STATUS LIKE 'Innodb_row_lock_current_waits'")) < count:
                if time.monotonic() >= deadline:
                    raise RuntimeError(f'Expected {count} concurrent inventory lock waiters')
                time.sleep(0.1)

        if rid is None:
            if query('BEGIN; SELECT inventory_qty FROM reserve_item WHERE reserve_item_id=1 FOR UPDATE') != str(stock):
                raise RuntimeError(f'Expected {stock} available units before contention')
        elif query(f"BEGIN; SELECT reserve_status_id FROM reservation.reserve WHERE reserve_id='{rid}' FOR UPDATE") != 'request':
            raise RuntimeError('Expected a pending reservation before inventory commit')
        # Disconnecting releases the lock, including when MySQL itself was killed.
        try:
            yield wait_for_consumers
        finally:
            mysql.stdin.close()
            mysql.wait(timeout=15)


class Broker:
    def __init__(self, container, password):
        address = subprocess.check_output(['docker', 'port', container, '15672'], text=True).strip()
        self.base = f'http://{address}/api/'
        self.headers = {'Authorization': 'Basic ' + base64.b64encode(f'portal:{password}'.encode()).decode(),
                        'Content-Type': 'application/json'}

    def request(self, path, data=None, method='POST'):
        body = json.dumps(data).encode() if data is not None else None
        request = Request(self.base + path, body, self.headers, method=method)
        with urlopen(request, timeout=10) as response:
            raw = response.read()
            return json.loads(raw) if raw else None

    def bind(self, name, exchange, key):
        self.request(f'queues/%2F/{name}', {'durable': False, 'auto_delete': False}, 'PUT')
        self.request(f'bindings/%2F/e/{exchange}/q/{name}', {'routing_key': key, 'arguments': {}})

    def take(self, name):
        return self.request(f'queues/%2F/{name}/get', {
            'count': 1, 'ackmode': 'ack_requeue_false', 'encoding': 'auto'})

    def receive(self, name):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            messages = self.take(name)
            if messages:
                return messages[0]
            time.sleep(0.2)
        raise RuntimeError(f'No message received on {name}')

    def publish(self, message):
        sent = self.request('exchanges/%2F/reserve-request.topic/publish', {
            'routing_key': message['routing_key'], 'payload': message['payload'],
            'payload_encoding': message['payload_encoding'],
            'properties': {'content_type': 'application/json', 'delivery_mode': 2}})
        if not sent['routed']:
            raise RuntimeError('Reservation was not routed')

    def redeliver(self, message, rid, accepted):
        # Observe the final reply, not just acceptance by the first exchange.
        self.bind('replies', 'success-or-not.direct', rid)
        self.publish(message)
        reply = self.receive('replies')
        if reply['routing_key'] != rid or json.loads(reply['payload']) is not accepted:
            raise RuntimeError('A duplicate delivery changed the original decision')


def simultaneous(action, clients):
    barrier = Barrier(2, timeout=10)

    def run(client):
        barrier.wait()
        return action(client)

    with ThreadPoolExecutor(2) as pool:
        return list(pool.map(run, clients))


def cancel(client, rid):
    try:
        client.cancel(rid)
        return 204
    except HTTPError as error:
        if error.code != 400:
            raise
        return error.code


def verify_recovery(clients, db, mq, env, stop, restart):
    user, employee = clients['USER'], clients['EMPLOYEE']
    broker = Broker(mq, env['SPRING_RABBITMQ_PASSWORD'])
    broker.bind('requests', 'reserve-request.topic', '#')
    item = user.api(ITEM)
    with row_lock(db, env['DB_PASSWORD']) as wait_for:
        ids = simultaneous(lambda client: client.reserve(item, 6), [user, employee])
        wait_for(2)
    applicants = dict(zip(ids, (user, employee)))
    decisions = {rid: client.result(rid) for rid, client in applicants.items()}
    if len(decisions) != 2 or sum(decisions.values()) != 1:
        raise RuntimeError('Competing reservations did not produce one approval and one rejection')
    winner = next(rid for rid in ids if decisions[rid])
    loser = next(rid for rid in ids if not decisions[rid])
    owner = applicants[winner]
    detail = owner.api(CHECKS + winner)
    if (detail['reserveStatusId'] != 'approve' or detail['reserveQty'] != 6
            or detail['userId'] != owner.user_id or user.api(ITEM)['inventoryQty'] != 4):
        raise RuntimeError('Approval does not match inventory or owner')
    applicants[loser].api(CHECKS + loser, status=400)
    statuses = simultaneous(lambda client: cancel(client, winner), [owner, owner])
    if sorted(statuses) != [204, 400] or user.api(ITEM)['inventoryQty'] != 10:
        raise RuntimeError('Concurrent cancellation did not restore exactly six units')
    print('Contention: 6+6 of 10, one approved, one rejected, cancel 204/400, stock 10 -> 4 -> 10', flush=True)

    captured = [broker.receive('requests') for _ in ids]
    requests = {json.loads(message['payload'])['reserveId']: message for message in captured}
    # After cancellation both requests would fit again. Neither may reserve anew.
    for rid in ids:
        broker.redeliver(requests[rid], rid, decisions[rid])
    if owner.api(CHECKS + winner)['reserveStatusId'] != 'cancel' or user.api(ITEM)['inventoryQty'] != 10:
        raise RuntimeError('A duplicate request revived a cancellation or changed stock')
    applicants[loser].api(CHECKS + loser, status=400)
    print('Redelivery: approval and rejection preserved, cancellation retained, stock 10', flush=True)

    with row_lock(db, env['DB_PASSWORD']) as wait_for:
        rid = user.reserve(item, 3)
        wait_for(1)
        stop('reserve-item-service')
    # Restart the Rabbit application with the same durable queues, without publishing a new request.
    for command in ('stop_app', 'start_app'):
        subprocess.run(['docker', 'exec', mq, 'rabbitmqctl', '-q', command], timeout=90, check=True)
    restart('reserve-item-service')
    verify_approval(user, rid, 3, db, env)
    print('Recovery: consumer killed during lock wait, RabbitMQ restarted, SSE true, stock 10 -> 7 -> 10', flush=True)

    for after_commit in (False, True):
        verify_mysql_crash(user, db, env, after_commit)


def query_db(db, env, statement):
    return subprocess.check_output(
        ['docker', 'exec', '-e', 'MYSQL_PWD', db, 'mysql', '-h127.0.0.1', '-uportal', '-NB', '-e', statement],
        env=dict(os.environ, MYSQL_PWD=env['DB_PASSWORD']), text=True, timeout=15).strip()


def wait_outbox_empty(db, env, timeout=10):
    # A delivery or SSE can precede the publisher's confirm and the commit deleting its outbox row.
    deadline = time.monotonic() + timeout
    while query_db(db, env, 'SELECT COUNT(*) FROM reservation.reserve_request_outbox') != '0':
        if time.monotonic() >= deadline:
            raise RuntimeError('Reservation publisher did not commit the outbox deletion')
        time.sleep(0.2)


def verify_approval(user, rid, quantity, db, env):
    if not user.result(rid):
        raise RuntimeError('Interrupted reservation failed after restart')
    detail = user.api(CHECKS + rid)
    if (detail['reserveId'] != rid or detail['reserveStatusId'] != 'approve' or detail['reserveQty'] != quantity
            or detail['userId'] != user.user_id or user.api(ITEM)['inventoryQty'] != 10 - quantity):
        raise RuntimeError('Interrupted reservation was lost or applied twice')
    if query_db(db, env, f"SELECT applied FROM msaportal.reserve_inventory_result WHERE reserve_id='{rid}'") != '1':
        raise RuntimeError('Missing committed inventory decision')
    wait_outbox_empty(db, env)
    cancel_and_verify(user, rid, 10)


def cancel_and_verify(user, rid, stock):
    user.cancel(rid)
    if user.api(CHECKS + rid)['reserveStatusId'] != 'cancel' or user.api(ITEM)['inventoryQty'] != stock:
        raise RuntimeError('Recovered reservation did not restore stock')


def verify_before_publish(user, db, mq, env, stop, restart):
    broker = Broker(mq, env['SPRING_RABBITMQ_PASSWORD'])
    broker.bind('first-publish', 'reserve-request.topic', '#')
    rid = user.reserve(user.api(ITEM), 2)
    stop('reserve-request-service')
    state = query_db(db, env, f"""SELECT r.reserve_status_id, o.quantity, i.inventory_qty
        FROM reservation.reserve r JOIN reservation.reserve_request_outbox o USING (reserve_id)
        JOIN msaportal.reserve_item i ON i.reserve_item_id=o.item_id WHERE r.reserve_id='{rid}'""")
    if state != 'request\t2\t10' or broker.take('first-publish'):
        raise RuntimeError('Expected a committed request without an initial publication')
    restart('reserve-request-service')
    verify_approval(user, rid, 2, db, env)
    if json.loads(broker.receive('first-publish')['payload'])['reserveId'] != rid or broker.take('first-publish'):
        raise RuntimeError('Wrong or repeated first publication')
    print('Outbox: API killed after 201 before publish, same ID recovered, SSE true, stock 10 -> 8 -> 10', flush=True)


def verify_mysql_crash(user, db, env, after_commit):
    item = user.api(ITEM)
    with ExitStack() as locks:
        with row_lock(db, env['DB_PASSWORD']) as wait_for:
            rid = user.reserve(item, 4)
            wait_for(1)
            if after_commit:
                wait_status = locks.enter_context(row_lock(db, env['DB_PASSWORD'], rid))
            else:
                crash_mysql(db, env)
        if after_commit:
            deadline = time.monotonic() + 12
            while user.api(ITEM)['inventoryQty'] != 6:
                if time.monotonic() >= deadline:
                    raise RuntimeError('Inventory did not commit before the status update')
                time.sleep(0.1)
            wait_status(1)
            crash_mysql(db, env)
    verify_approval(user, rid, 4, db, env)
    phase = 'after' if after_commit else 'before'
    print(f'MySQL: crash {phase} inventory commit, SSE true, stock 10 -> 6 -> 10', flush=True)


def crash_mysql(db, env):
    # Kill only the disposable MySQL instance. Docker retains its test volume and fixed port.
    subprocess.run(['docker', 'restart', '--timeout', '0', db], timeout=60, check=True, stdout=subprocess.DEVNULL)
    wait_mysql(db, env['DB_PASSWORD'])
