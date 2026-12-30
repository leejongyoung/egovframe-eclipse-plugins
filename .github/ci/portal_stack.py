"""Local infrastructure and end-to-end checks for the generated portal."""

import base64
from contextlib import contextmanager
from datetime import datetime, timedelta
import hashlib
import json
import os
import secrets
import subprocess
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import UUID


SQL = {
    'msaportal': '29bb5aa602e10970b9042e359dcd16b2b88b941dd4519d61e6f7af10b4ef8892',
    'reservation': 'abf0eddd445f40a4e5c8b3802705ae5901a585b2fce6c8a08610e732c22ffa99',
}
ROLES = {'USER': [], 'EMPLOYEE': [34], 'ADMIN': [34, 39, 76, 83]}


@contextmanager
def container(image, port, env, *options):
    command = ['docker', 'run', '--rm', '-d', '-p', f'127.0.0.1::{port}', *options]
    for key in env:
        command.extend(['-e', key])
    cid = subprocess.check_output([*command, image], env={**os.environ, **env}, text=True).strip()
    try:
        address = subprocess.check_output(['docker', 'port', cid, str(port)], text=True).strip()
        yield cid, address
    finally:
        subprocess.run(['docker', 'rm', '-f', cid], check=True, stdout=subprocess.DEVNULL)


def seed_database(cid, root_password, password, accounts):
    client = ['docker', 'exec', '-i', '-e', 'MYSQL_PWD', cid]
    env = dict(os.environ, MYSQL_PWD=password)
    subprocess.run([*client, 'mysqladmin', '--wait=30', '-h127.0.0.1', '-uportal', 'ping'],
                   env=env, timeout=150, check=True)
    subprocess.run([*client, 'mysql', '-uroot'], env=dict(os.environ, MYSQL_PWD=root_password),
                   input=b"CREATE DATABASE reservation CHARACTER SET utf8mb4; GRANT ALL ON reservation.* TO 'portal'@'%';",
                   timeout=30, check=True)
    mysql = [*client, 'mysql', '-h127.0.0.1', '-uportal', '--default-character-set=utf8mb4']
    for schema, digest in SQL.items():
        url = ('https://raw.githubusercontent.com/eGovFramework/egovframe-msa-edu/'
               f'e7549c2fb267a354fd86977973d1b19b55db7efb/docker-compose/mysql/{schema}.sql')
        with urlopen(url, timeout=30) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f'Unexpected {schema} SQL checksum')
        subprocess.run([*mysql, schema], input=data, env=env, timeout=90, check=True)
    # The official dump has no locations or bookable items. Never use the sample logins.
    rows = []
    for role, plain in accounts.items():
        encoded = subprocess.check_output(['htpasswd', '-niBC', '10', 'fixture'],
                                          input=plain + '\n', text=True).strip().split(':')[1]
        rows.append(f"(UUID(),'Test {role}','{role.lower()}@example.test','{encoded}','{role}','01',NOW(),NOW())")
    fixtures = f"""
        INSERT INTO user(user_id,user_name,email_addr,encrypted_password,role_id,user_state_code,created_date,modified_date)
          VALUES {','.join(rows)};
        INSERT INTO location(location_id,location_name,use_at,sort_seq,create_date) VALUES (1,'Portal Test',1,1,NOW());
        INSERT INTO reserve_item(reserve_item_id,reserve_item_name,location_id,category_id,total_qty,inventory_qty,
          operation_start_date,operation_end_date,request_start_date,request_end_date,reserve_method_id,reserve_means_id,
          period_at,paid_at,use_at,create_date)
          VALUES (1,'Education',1,'education',10,10,NOW()-INTERVAL 3 DAY,NOW()+INTERVAL 7 DAY,
                  NOW()-INTERVAL 3 DAY,NOW()+INTERVAL 3 DAY,'internet','realtime',0,0,1,NOW());
    """
    subprocess.run([*mysql, 'msaportal'], input=fixtures.encode(), env=env, timeout=30, check=True,
                   stderr=subprocess.PIPE)


@contextmanager
def infrastructure():
    root_password, password, broker = (secrets.token_hex(24) for _ in range(3))
    accounts = {role: 'Egov!4' + secrets.token_hex(12) for role in ROLES}
    with container('mysql:8.4', 3306, {'MYSQL_ROOT_PASSWORD': root_password, 'MYSQL_DATABASE': 'msaportal',
                                      'MYSQL_USER': 'portal', 'MYSQL_PASSWORD': password},
                   '--tmpfs', '/var/lib/mysql') as (db, address), container(
            'rabbitmq:3.13-management', 5672, {'RABBITMQ_DEFAULT_USER': 'portal',
                                                'RABBITMQ_DEFAULT_PASS': broker}) as (mq, rabbit):
        seed_database(db, root_password, password, accounts)
        subprocess.run(['docker', 'exec', mq, 'rabbitmqctl', 'await_startup'], timeout=90, check=True)
        yield accounts, dict(os.environ, DB_ADDRESS=address, DB_PASSWORD=password,
                             SPRING_RABBITMQ_HOST='127.0.0.1', SPRING_RABBITMQ_PORT=rabbit.split(':')[1],
                             SPRING_RABBITMQ_USERNAME='portal', SPRING_RABBITMQ_PASSWORD=broker,
                             SPRING_SECURITY_USER_NAME='fixture', SPRING_SECURITY_USER_PASSWORD=secrets.token_hex(24),
                             TOKEN_SECRET=secrets.token_hex(48))


def configure(root, discovery, gateway):
    # Serve a separate profile from the real native Config server. Keep the ZIP's
    # Cloud Stream definitions above the local Bus defaults in property priority.
    repo = root / 'msa-config/config'
    (repo / 'application-linked.properties').write_text(f'''\
eureka.client.service-url.defaultZone=http://fixture:${{SPRING_SECURITY_USER_PASSWORD}}@127.0.0.1:{discovery}/eureka/
eureka.instance.prefer-ip-address=true
eureka.instance.ip-address=127.0.0.1
eureka.instance.hostname=127.0.0.1
eureka.client.registry-fetch-interval-seconds=2
eureka.client.initial-instance-info-replication-interval-seconds=1
eureka.instance.lease-renewal-interval-in-seconds=3
spring.rabbitmq.host=127.0.0.1
spring.rabbitmq.port=${{SPRING_RABBITMQ_PORT}}
spring.rabbitmq.username=portal
spring.rabbitmq.password=${{SPRING_RABBITMQ_PASSWORD}}
token.secret=${{TOKEN_SECRET}}
apigateway.host=http://127.0.0.1:{gateway}
resilience4j.timelimiter.instances.board.timeout-duration=10s
''')
    for name in ('user', 'portal', 'board', 'reserve-item', 'reserve-request', 'reserve-check'):
        driver = 'r2dbc' if name.startswith('reserve-') else 'jdbc'
        prefix = 'spring.r2dbc' if driver == 'r2dbc' else 'spring.datasource'
        schema = 'reservation' if name in ('reserve-request', 'reserve-check') else 'msaportal'
        (repo / f'{name}-service-linked.properties').write_text(
            f'{prefix}.url={driver}:mysql://${{DB_ADDRESS}}/{schema}?serverTimezone=Asia/Seoul\n'
            f'{prefix}.username=portal\n{prefix}.password=${{DB_PASSWORD}}\n')


def registered(port, env, expected):
    user = 'fixture:' + env['SPRING_SECURITY_USER_PASSWORD']
    request = Request(f'http://127.0.0.1:{port}/eureka/apps', headers={
        'Accept': 'application/json', 'Authorization': 'Basic ' + base64.b64encode(user.encode()).decode()})
    deadline = time.monotonic() + 45
    while True:
        with urlopen(request, timeout=10) as response:
            apps = json.load(response)['applications']['application']
        live = {app['name'].lower(): instance['port']['$'] for app in apps
                for instance in app['instance'] if instance['status'] == 'UP'}
        if live == expected:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError(f'Eureka expected {expected}, found {live}')
        time.sleep(0.5)


def verify_roles(port, accounts):
    base = f'http://127.0.0.1:{port}/'
    for role, roots in ROLES.items():
        headers = {'Content-Type': 'application/json', 'X-Site-Id': '3' if role == 'USER' else '1'}
        body = {'email': role.lower() + '@example.test', 'password': accounts[role], 'provider': 'email'}
        with urlopen(Request(base + 'user-service/login', json.dumps(body).encode(), headers), timeout=30) as login:
            if login.status != 200 or not login.headers['access-token'] or not login.headers['token-id']:
                raise RuntimeError(f'{role}: login failed')
            headers['Authorization'] = login.headers['access-token']
            user_id = login.headers['token-id']

        def api(path, body=None, method='GET', status=200):
            data = json.dumps(body).encode() if body is not None else None
            try:
                with urlopen(Request(base + path, data, headers, method=method), timeout=30) as response:
                    if response.status != status:
                        raise RuntimeError(f'{role} {method} {path}: unexpected HTTP {response.status}')
                    return json.load(response) if status != 204 else None
            except HTTPError as error:
                if error.code != status:
                    raise

        for site, expected in ((1, roots), (3, [65, 66, 67, 78, 115])):
            if [m['id'] for m in api(f'portal-service/api/v1/menu-roles/{site}')] != expected:
                raise RuntimeError(f'{role}: wrong menu for site {site}')
        if api('board-service/api/v1/boards')['totalElements'] != 4:
            raise RuntimeError(f'{role}: missing seeded boards')
        status = 200 if role == 'ADMIN' else 401
        roles = api('user-service/api/v1/roles/all', status=status)
        if role == 'ADMIN' and len(roles) != 4:
            raise RuntimeError('Administrator role list is incomplete')
        print(f'{role}: login 200, admin roots {len(roots)}, boards 4, roles HTTP {status}', flush=True)
        if role == 'USER':
            verify_reservation(base, headers, api, user_id)


def verify_reservation(base, headers, api, user_id):
    item = 'reserve-item-service/api/v1/reserve-items/1'
    requests = 'reserve-request-service/api/v1/requests'
    checks = 'reserve-check-service/api/v1/reserves/'
    initial = api(item)
    if initial['inventoryQty'] != 10:
        raise RuntimeError('Incorrect initial stock')
    body = {key: initial[key] for key in ('reserveItemId', 'locationId', 'categoryId', 'totalQty',
            'reserveMethodId', 'reserveMeansId', 'operationStartDate', 'operationEndDate',
            'requestStartDate', 'requestEndDate', 'isPeriod', 'periodMaxCount')}
    start = datetime.now().replace(microsecond=0) + timedelta(days=1)
    body.update(reserveStartDate=start.isoformat(), reserveEndDate=(start + timedelta(hours=1)).isoformat(),
                reserveQty=1, reservePurposeContent='Integration', userEmail='user@example.test')
    booking = api(requests, body, 'POST', 201)
    rid = str(UUID(booking['reserveId']))
    stream = Request(f'{base}{requests}/direct/{rid}', headers={**headers, 'Accept': 'text/event-stream'})
    deadline = time.monotonic() + 45
    with urlopen(stream, timeout=30) as events:
        if events.headers.get_content_type() != 'text/event-stream':
            raise RuntimeError('Reservation stream is not SSE')
        for line in events:
            if time.monotonic() >= deadline:
                raise RuntimeError('No RabbitMQ reservation result')
            if not line.startswith(b'data:') or line[5:].strip() == b'no news is good news':
                continue
            if line[5:].strip() != b'true':
                raise RuntimeError('Reservation stream returned an unsuccessful result')
            break
        else:
            raise RuntimeError('Reservation result stream closed before success')
    for state, quantity in (('approve', 9), ('cancel', 10)):
        if state == 'cancel':
            api(checks + 'cancel/' + rid, {'reasonCancelContent': 'Test complete'}, 'PUT', 204)
        detail = api(checks + rid)
        if (detail['reserveId'] != rid or detail['userId'] != user_id or detail['userName'] != 'Test USER'
                or detail['reserveItem']['reserveItemName'] != 'Education' or detail['reserveQty'] != 1
                or detail['reserveStatusId'] != state or api(item)['inventoryQty'] != quantity):
            raise RuntimeError(f'Incorrect reservation or inventory after {state}')
    print('Reservation: HTTP 201, RabbitMQ SSE true, approve 200, cancel 204, stock 10 -> 9 -> 10', flush=True)
