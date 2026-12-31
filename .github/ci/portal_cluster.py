"""Three real RabbitMQ members on a private Docker bridge for the generated portal."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import json
import secrets
import subprocess
import time

from portal_disaster import REQUEST, RESULT, docker, wait_queues
from portal_recovery import Broker, verify_approval
from portal_stack import Client, ITEM, container, wait_rabbit


@dataclass
class Node:
    cid: str
    api: Broker


@contextmanager
def cluster(env, free_port):
    with ExitStack() as stack:
        network = subprocess.check_output(['docker', 'network', 'create', 'portal-' + secrets.token_hex(8)],
                                          text=True).strip()
        stack.callback(docker, 'network', 'rm', network, stdout=subprocess.DEVNULL)
        password = secrets.token_hex(24)
        settings = {'RABBITMQ_DEFAULT_USER': 'portal', 'RABBITMQ_DEFAULT_PASS': password,
                    'RABBITMQ_ERLANG_COOKIE': secrets.token_hex(32), 'ERL_FLAGS': '+S 2:2',
                    'RABBITMQ_PID_FILE': '/var/lib/rabbitmq/portal.pid'}
        addresses, nodes = [], {}
        for host in ('portal-a', 'portal-b', 'portal-c'):
            cid, address = stack.enter_context(container('rabbitmq:3.13-management', 5672, settings,
                    '--network', network, '--network-alias', host, '--hostname', host,
                    '-p', f'127.0.0.1:{free_port()}:15672', host_port=free_port()))
            addresses.append(address)
            nodes['rabbit@' + host] = Node(cid, Broker(cid, password))
        for name, node in nodes.items():
            wait_rabbit(node.cid)
            if name != 'rabbit@portal-a':
                for command in (['stop_app'], ['join_cluster', 'rabbit@portal-a'], ['start_app']):
                    docker('exec', node.cid, 'rabbitmqctl', '-q', *command, stdout=subprocess.DEVNULL)
        docker('exec', nodes['rabbit@portal-a'].cid, 'rabbitmqctl', 'update_vhost_metadata', '/',
               '--default-queue-type', 'quorum', stdout=subprocess.DEVNULL)
        yield nodes, dict(env, SPRING_RABBITMQ_ADDRESSES=','.join(addresses),
                          SPRING_RABBITMQ_PORT=addresses[0].split(':')[1], SPRING_RABBITMQ_PASSWORD=password,
                          SPRING_RABBITMQ_ADDRESS_SHUFFLE_MODE='none', SPRING_RABBITMQ_REQUESTED_HEARTBEAT='5s')


def queue_names(reply):
    services = ('config', 'apigateway', 'user-service', 'board-service', 'portal-service',
                'reserve-item-service', 'reserve-request-service', 'reserve-check-service')
    return {REQUEST, RESULT, REQUEST + '.dlq', RESULT + '.dlq', 'attachment-entity.topic.attachment',
            reply, *('springCloudBus.' + service for service in services)}


def topology(nodes, reply, *, down=None, serving=True):
    online = set(nodes) - {down}
    api = next(node.api for name, node in nodes.items() if name in online)
    expected = queue_names(reply)
    deadline = time.monotonic() + 75
    while True:
        queues = {q['name']: q for q in api.request('queues/%2F', method='GET')}
        invalid = []
        for name, q in queues.items():
            consumers = 0 if not serving or name.endswith('.dlq') or name == reply else (2 if name == REQUEST else 1)
            if (q['type'] != 'quorum' or not q['durable'] or set(q.get('members', [])) != set(nodes)
                    or set(q.get('online', [])) != online or q.get('leader') not in online
                    or q.get('consumers') != consumers):
                invalid.append((name, q['type'], len(q.get('online', [])), q.get('consumers'), q.get('leader')))
        if queues.keys() == expected and not invalid:
            return queues
        if time.monotonic() >= deadline:
            raise RuntimeError(f'Cluster queue mismatch: missing={expected - queues.keys()}, '
                               f'extra={queues.keys() - expected}, unhealthy={invalid}')
        time.sleep(1)


def failover(nodes, gateway, accounts, db, env):
    user = Client(gateway, 'USER', accounts['USER'])
    rid = user.reserve(user.api(ITEM), 2)
    initial = topology(nodes, rid)
    leader = initial[rid]['leader']
    connections = nodes[leader].api.request('connections?columns=node', method='GET')
    if not connections or not all(c['node'] == leader for c in connections):
        raise RuntimeError('Expected the reply leader to serve all application connections before failover')
    wait_queues(nodes[leader].cid, {rid: 1, REQUEST: 0, RESULT: 0})
    for name in initial:
        verify_commit(nodes[leader], name, set(nodes))
    print(f'Live quorum: {len(initial)} queues on 3 voters, unread approval committed before leader loss', flush=True)
    # Kill the connected leader with the real, unread SSE response still queued.
    docker('kill', nodes[leader].cid, stdout=subprocess.DEVNULL)
    topology(nodes, rid, down=leader)
    verify_approval(user, rid, 2, db, env)
    employee = Client(gateway, 'EMPLOYEE', accounts['EMPLOYEE'])
    after = employee.reserve(employee.api(ITEM), 3)
    verify_approval(employee, after, 3, db, env)
    print('Failover: connected leader killed, unread SSE retained, new booking and cancel on 2/3, stock 10', flush=True)

    # Leave a new response on the survivors so the returning voter has real data to catch up on.
    pending = user.reserve(user.api(ITEM), 1)
    survivor = next(n for name, n in nodes.items() if name != leader)
    wait_queues(survivor.cid, {pending: 1, REQUEST: 0, RESULT: 0})
    if user.api(ITEM)['inventoryQty'] != 9:
        raise RuntimeError('Expected one debit while the original leader was down')
    docker('start', nodes[leader].cid, stdout=subprocess.DEVNULL)
    wait_rabbit(nodes[leader].cid)
    topology(nodes, pending)
    verify_commit(survivor, pending, set(nodes))
    return pending


def verify_commit(node, queue, members):
    deadline = time.monotonic() + 30
    while True:
        output = subprocess.check_output(['docker', 'exec', node.cid, 'rabbitmq-queues', '-q', '--formatter',
                                          'json', 'quorum_status', queue], timeout=30)
        rows = json.loads(output)
        commits = {r['Commit Index'] for r in rows}
        if ({r['Node Name'] for r in rows} == members and len(commits) == 1
                and all(r.get('Membership') == 'voter' and r['Commit Index'] > 0
                        and r['Last Applied'] == r['Last Written'] == r['Last Log Index'] == r['Commit Index']
                        for r in rows)):
            return
        if time.monotonic() >= deadline:
            raise RuntimeError(f'Quorum log not applied by all members: {queue}')
        time.sleep(0.5)


def verify_replicas(nodes, reply):
    queues = topology(nodes, reply, serving=False)
    probe = next(iter(nodes.values()))
    wait_queues(probe.cid, {name: int(name == reply) for name in queues})
    # All portal consumers have exited. Exercise every real queue, including Bus, attachments and DLQs.
    markers = {name: secrets.token_hex(12) for name in queues}
    for name, marker in markers.items():
        result = probe.api.request('exchanges/%2F/amq.default/publish', {
            'routing_key': name, 'properties': {'delivery_mode': 2}, 'payload': marker, 'payload_encoding': 'string'})
        if not result['routed']:
            raise RuntimeError(f'Unroutable quorum marker for {name}')
    wait_queues(probe.cid, {name: 1 + int(name == reply) for name in queues})
    for name in queues:
        verify_commit(probe, name, set(nodes))
    # A second leader loss must not erase even the reply published while the first node was absent.
    leader = queues[reply]['leader']
    docker('kill', nodes[leader].cid, stdout=subprocess.DEVNULL)
    topology(nodes, reply, down=leader, serving=False)
    survivor = next(n for name, n in nodes.items() if name != leader)
    if json.loads(survivor.api.receive(reply)['payload']) is not True:
        raise RuntimeError('Rejoined replica did not preserve the original reply')
    for name, marker in markers.items():
        if survivor.api.receive(name)['payload'] != marker:
            raise RuntimeError(f'Unexpected replicated message for {name}')
    wait_queues(survivor.cid, {name: 0 for name in queues})
    print(f'Quorum: {len(queues)}/{len(queues)} queues, 3 voters caught up, second leader loss, all messages verified', flush=True)
