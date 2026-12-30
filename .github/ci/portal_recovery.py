"""Fault injection restricted to the disposable portal created by boot_msa.py."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
import subprocess
from threading import Barrier
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from portal_stack import CHECKS, ITEM


@contextmanager
def inventory_lock(db, password):
    # Hold the actual row until both consumers are waiting, not for a guessed delay.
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

        if query('BEGIN; SELECT inventory_qty FROM reserve_item WHERE reserve_item_id=1 FOR UPDATE') != '10':
            raise RuntimeError('Expected 10 available units before contention')
        try:
            yield wait_for_consumers
        finally:
            print('ROLLBACK;', file=mysql.stdin, flush=True)
            mysql.stdin.close()
            if mysql.wait(timeout=15):
                raise RuntimeError('Failed to release inventory lock')


class Broker:
    def __init__(self, container, password):
        address = subprocess.check_output(['docker', 'port', container, '15672'], text=True).strip()
        self.base = f'http://{address}/api/'
        self.headers = {'Authorization': 'Basic ' + base64.b64encode(f'portal:{password}'.encode()).decode(),
                        'Content-Type': 'application/json'}

    def request(self, path, data, method='POST'):
        request = Request(self.base + path, json.dumps(data).encode(), self.headers, method=method)
        with urlopen(request, timeout=10) as response:
            raw = response.read()
            return json.loads(raw) if raw else None

    def bind(self, name, exchange, key):
        self.request(f'queues/%2F/{name}', {'durable': False, 'auto_delete': False}, 'PUT')
        self.request(f'bindings/%2F/e/{exchange}/q/{name}', {'routing_key': key, 'arguments': {}})

    def receive(self, name):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            messages = self.request(f'queues/%2F/{name}/get', {
                'count': 1, 'ackmode': 'ack_requeue_false', 'encoding': 'auto'})
            if messages:
                return messages[0]
            time.sleep(0.2)
        raise RuntimeError(f'No message received on {name}')

    def redeliver(self, message, rid, accepted):
        # Observe the final reply, not just acceptance by the first exchange.
        self.bind('replies', 'success-or-not.direct', rid)
        sent = self.request('exchanges/%2F/reserve-request.topic/publish', {
            'routing_key': message['routing_key'], 'payload': message['payload'],
            'payload_encoding': message['payload_encoding'], 'properties': {'content_type': 'application/json'}})
        if not sent['routed']:
            raise RuntimeError('Duplicate reservation was not routed')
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


def verify_recovery(clients, db, mq, env, stop_inventory, restart_inventory):
    user, employee = clients['USER'], clients['EMPLOYEE']
    broker = Broker(mq, env['SPRING_RABBITMQ_PASSWORD'])
    broker.bind('requests', 'reserve-request.topic', '#')
    item = user.api(ITEM)
    with inventory_lock(db, env['DB_PASSWORD']) as wait_for:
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

    with inventory_lock(db, env['DB_PASSWORD']) as wait_for:
        rid = user.reserve(item, 3)
        wait_for(1)
        stop_inventory()
    # Restart the Rabbit application with the same durable queues, without publishing a new request.
    for command in ('stop_app', 'start_app'):
        subprocess.run(['docker', 'exec', mq, 'rabbitmqctl', '-q', command], timeout=90, check=True)
    restart_inventory()
    if not user.result(rid):
        raise RuntimeError('Interrupted reservation failed after restart')
    detail = user.api(CHECKS + rid)
    if (detail['reserveStatusId'] != 'approve' or detail['reserveQty'] != 3
            or detail['userId'] != user.user_id or user.api(ITEM)['inventoryQty'] != 7):
        raise RuntimeError('Interrupted reservation was lost or applied twice')
    user.cancel(rid)
    if user.api(CHECKS + rid)['reserveStatusId'] != 'cancel' or user.api(ITEM)['inventoryQty'] != 10:
        raise RuntimeError('Recovered reservation did not restore stock')
    print('Recovery: consumer killed during lock wait, RabbitMQ restarted, SSE true, stock 10 -> 7 -> 10', flush=True)
