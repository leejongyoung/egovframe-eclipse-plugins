"""Three real RabbitMQ members on a private Docker bridge for the generated portal."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import json
import secrets
import subprocess
import time

from portal_disaster import REQUEST, RESULT, docker, run_amqp, wait_queues
from portal_recovery import Broker, query_db, verify_approval
from portal_stack import Client, ITEM, container, wait_rabbit


@dataclass
class Node:
    cid: str
    api: Broker
    port: str
    network: str


def bridge(stack):
    name = 'portal-' + secrets.token_hex(8)
    docker('network', 'create', name, stdout=subprocess.DEVNULL)
    stack.callback(docker, 'network', 'rm', name, stdout=subprocess.DEVNULL)
    return name


@contextmanager
def cluster(env, free_port, *, policy='ignore'):
    with ExitStack() as stack:
        network = bridge(stack)
        password = secrets.token_hex(24)
        settings = {'RABBITMQ_DEFAULT_USER': 'portal', 'RABBITMQ_DEFAULT_PASS': password,
                    'RABBITMQ_ERLANG_COOKIE': secrets.token_hex(32), 'ERL_FLAGS': '+S 2:2',
                    'RABBITMQ_SERVER_ADDITIONAL_ERL_ARGS': f'-kernel net_ticktime 10 -rabbit cluster_partition_handling {policy}',
                    'RABBITMQ_PID_FILE': '/var/lib/rabbitmq/portal.pid'}
        addresses, nodes = [], {}
        for host in ('portal-a', 'portal-b', 'portal-c'):
            # Keep the published AMQP and management ports on a private, per-node bridge.
            # Only the second interface participates in broker-to-broker traffic.
            cid, address = stack.enter_context(container('rabbitmq:3.13-management', 5672, settings,
                    '--network', f'name={bridge(stack)},gw-priority=1',
                    '--network', f'name={network},alias={host}', '--hostname', host,
                    '-p', f'127.0.0.1:{free_port()}:15672', host_port=free_port()))
            addresses.append(address)
            nodes['rabbit@' + host] = Node(cid, Broker(cid, password), address.split(':')[1], network)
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


def wait_members(node, expected):
    deadline = time.monotonic() + 90
    while True:
        # Ask the local Erlang node first: cluster_status can block on peers not yet declared down.
        count = subprocess.check_output(['docker', 'exec', node.cid, 'rabbitmqctl', '-q', 'eval',
                                         'length(nodes()).'], timeout=20)
        if int(count) == len(expected) - 1:
            status = json.loads(subprocess.check_output(['docker', 'exec', node.cid, 'rabbitmqctl', '-q',
                                                        '--formatter', 'json', 'cluster_status'], timeout=30))
            if set(status['running_nodes']) == expected and (len(expected) < 3 or not status['partitions']):
                return
        if time.monotonic() >= deadline:
            raise RuntimeError(f'Broker did not converge on members {expected}')
        time.sleep(1)


@contextmanager
def partition(nodes, name):
    node = nodes[name]
    docker('network', 'disconnect', node.network, node.cid)
    try:
        yield
    finally:
        docker('network', 'connect', '--alias', name.split('@')[1], node.network, node.cid)


def wait_paused(node):
    deadline = time.monotonic() + 90
    while True:
        running = subprocess.check_output(['docker', 'exec', node.cid, 'rabbitmqctl', '-q', 'eval',
                                           'lists:keymember(rabbit, 1, application:which_applications()).'],
                                          text=True, timeout=20).strip()
        if running == 'false':
            return
        if time.monotonic() >= deadline:
            raise RuntimeError('The isolated RabbitMQ app did not pause')
        time.sleep(1)


def verify_retry(root, nodes, gateway, accounts, db, env):
    user = Client(gateway, 'USER', accounts['USER'])
    primary = nodes['rabbit@portal-a']
    api = primary.api
    # Publisher confirms cover every route. Only the disposable two-voter route will lose quorum.
    # The real request queue and the independent delivery observer retain three voters.
    for queue, voters in (('retry-copies', 3), ('confirm-gate', 2)):
        api.request(f'queues/%2F/{queue}', {'durable': True, 'arguments': {
            'x-queue-type': 'quorum', 'x-quorum-initial-group-size': voters}}, 'PUT')
        api.request(f'bindings/%2F/e/reserve-request.topic/q/{queue}', {'routing_key': '#', 'arguments': {}})
    gate = api.request('queues/%2F/confirm-gate', method='GET')
    if len(gate['members']) != 2 or gate['leader'] != 'rabbit@portal-a':
        raise RuntimeError('Expected two confirm-gate voters with the publisher side as leader')
    isolated, = set(gate['members']) - {gate['leader']}
    with (root / 'msa-reserve-request-service/startup.log').open('rb') as log, partition(nodes, isolated):
        wait_paused(nodes[isolated])
        wait_members(primary, set(nodes) - {isolated})
        log.seek(0, 2)
        rid = user.reserve(user.api(ITEM), 3)
        deadline = time.monotonic() + 35
        timed_out = published = False
        while not (published and timed_out):
            line = log.readline()
            if time.monotonic() >= deadline:
                raise RuntimeError('No outbox confirmation timeout during the partition')
            if not line:
                time.sleep(0.2)
                continue
            published |= b'ReservationOutbox.publish(' in line
            timed_out |= b'java.util.concurrent.TimeoutException' in line
        if query_db(db, env, f"SELECT quantity FROM reservation.reserve_request_outbox WHERE reserve_id='{rid}'") != '3':
            raise RuntimeError('Unconfirmed reservation was removed from the outbox')

    # Restore only the link. Neither the clients nor the broker applications are restarted by the test.
    wait_members(primary, set(nodes))
    wait_members(nodes[isolated], set(nodes))
    deadline = time.monotonic() + 60
    while query_db(db, env, 'SELECT COUNT(*) FROM reservation.reserve_request_outbox') != '0':
        if time.monotonic() >= deadline:
            raise RuntimeError('The original outbox entry did not get a successful retry')
        time.sleep(0.5)
    for _ in range(2):
        copy = api.receive('retry-copies')
        if copy['redelivered'] or json.loads(copy['payload']) != {'reserveId': rid, 'reserveItemId': 1, 'reserveQty': 3}:
            raise RuntimeError('Expected independent sends of the same reservation')
    for queue in ('confirm-gate', 'retry-copies'):
        api.request(f'queues/%2F/{queue}', method='DELETE')
    # Require repeated real replies, not just two attempted sends or a single successful delivery.
    deadline = time.monotonic() + 45
    while api.request(f'queues/%2F/{rid}', method='GET').get('messages_ready', 0) < 2:
        if time.monotonic() >= deadline:
            raise RuntimeError('Both request copies must reach the inventory and reply consumers')
        time.sleep(1)
    queues = topology(nodes, rid)
    for name in queues:
        verify_commit(primary, name, set(nodes))
    print('Auto-rejoin: minority paused, link restored, 3 voters and 14 portal queues synchronized', flush=True)
    verify_approval(user, rid, 3, db, env)
    wait_queues(primary.cid, {REQUEST: 0, RESULT: 0, REQUEST + '.dlq': 0, RESULT + '.dlq': 0})
    print('Retry: confirm timeout, same ID delivered twice, one SSE, outbox empty, stock 10 -> 7 -> 10', flush=True)


def verify_quorum_loss(root, nodes, env, reply):
    queues = topology(nodes, reply, serving=False)
    leader = queues[reply]['leader']
    isolated = nodes[leader]
    majority = set(nodes) - {leader}
    peer = nodes[sorted(majority)[0]]

    def publish(node, label, *, quorum=True):
        run_amqp(root, dict(env, SPRING_RABBITMQ_PORT=node.port), 'QuorumProbe.java',
                 str(quorum).lower(), label, *queues)

    publish(isolated, 'before')
    with partition(nodes, leader):
        wait_members(isolated, {leader})
        wait_members(peer, majority)
        publish(isolated, 'minority', quorum=False)
        publish(peer, 'majority')
        # Rejoin only the minority from the authoritative pair. Do not merge two live Mnesia partitions.
        docker('exec', isolated.cid, 'rabbitmqctl', '-q', 'stop_app', stdout=subprocess.DEVNULL)
    docker('exec', isolated.cid, 'rabbitmqctl', '-q', 'start_app', stdout=subprocess.DEVNULL)
    wait_members(peer, set(nodes))
    healed = topology(nodes, reply, serving=False)
    for name in queues:
        verify_commit(peer, name, set(nodes))
    print('Partition: 1+2 live, no minority confirms, 14 majority confirms, 3 voters healed', flush=True)

    # Lose a majority at once, including the current reply leader. Leave the third node serving AMQP.
    first = healed[reply]['leader']
    second, survivor = sorted(set(nodes) - {first})
    docker('kill', nodes[first].cid, nodes[second].cid, stdout=subprocess.DEVNULL)
    wait_members(nodes[survivor], {survivor})
    publish(nodes[survivor], 'alone', quorum=False)
    docker('start', nodes[first].cid, stdout=subprocess.DEVNULL)
    wait_rabbit(nodes[first].cid)
    wait_members(nodes[survivor], {first, survivor})
    publish(nodes[survivor], 'restored')
    docker('start', nodes[second].cid, stdout=subprocess.DEVNULL)
    wait_rabbit(nodes[second].cid)
    wait_members(nodes[survivor], set(nodes))
    topology(nodes, reply, serving=False)
    deferred = {'minority': 0, 'alone': 0}
    for name in queues:
        verify_commit(peer, name, set(nodes))
        messages = peer.api.request(f'queues/%2F/{name}/get', {
            'count': 6, 'ackmode': 'ack_requeue_false', 'encoding': 'auto'})
        received = [message['payload'] for message in messages]
        for label in deferred:
            marker = f'{label}:{name}'
            if marker in received:
                received.remove(marker)
                deferred[label] += 1
        if received != [f'{label}:{name}' for label in ('before', 'majority', 'restored')]:
            raise RuntimeError(f'Unexpected message loss, duplicate or ordering in {name}: {received}')
    wait_queues(peer.cid, dict.fromkeys(queues, 0))
    print('Quorum loss: 2 stopped, no confirms on 1, resumed on 2, 42 confirmed messages retained, '
          f'unconfirmed later observed: minority={deferred["minority"]}, alone={deferred["alone"]}', flush=True)


def verify_replicas(root, nodes, env, reply):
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
    docker('start', nodes[leader].cid, stdout=subprocess.DEVNULL)
    wait_rabbit(nodes[leader].cid)
    verify_quorum_loss(root, nodes, env, reply)
