#!/usr/bin/env python3
"""Generate and exercise the nine MSA applications from either ZIP distribution."""

import argparse
from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import textwrap
import time
from urllib.error import HTTPError
from urllib.request import urlopen
from zipfile import ZipFile

import portal_stack


CLOUD = {'4.1.4': '2025.1.6', '4.2.1': '2026.0.1'}
SERVICES = ('discovery', 'config', 'apigateway', 'board-service', 'portal-service',
            'user-service', 'reserve-check-service', 'reserve-item-service',
            'reserve-request-service')
FRAMEWORK_JAR = re.compile(
    r'spring-(?:aop|aspects|beans|context(?:-support)?|core|expression|jdbc|messaging|orm|'
    r'r2dbc|tx|web(?:flux|mvc)?)-(\d+\.\d+\.\d+)\.jar'
)


def build_script(text, boot):
    # Boot's plugin imports its matching BOM via io.spring.dependency-management.
    # Replace the old parent (including its Tomcat overrides), not just the plugin.
    text = re.sub(r"id 'org.springframework.boot' version '[^']+'",
                  f"id 'org.springframework.boot' version '{boot}'", text)
    text = re.sub(r'(?ms)^dependencyManagement \{.*?^\}', '''dependencyManagement {
    imports {
        mavenBom 'org.springframework.cloud:spring-cloud-dependencies:%s'
    }
}

tasks.withType(JavaCompile).configureEach {
    options.release = 17
    options.compilerArgs += ['-parameters']
}''' % CLOUD[boot], text)
    text = re.sub(r"(?m)^    set\('egovframeBootParentVersion'.*\n", '', text)
    # Mockito 5 uses inline mocks by default; the standalone artifact is no longer managed.
    text = text.replace("    testImplementation 'org.mockito:mockito-inline'\n", '')
    versions = {'springdocVersion': '3.3.1', 'feignReactorVersion': '5.0.0',
                'r2dbcMysqlVersion': '1.4.3', 'logstashLogbackEncoderVersion': '9.0'}
    for name, version in versions.items():
        text = re.sub(rf"(?m)^    set\('{name}', .*", f"    set('{name}', '{version}')", text)
    # The 4.3.2 archive targets Java 8, Sleuth, javax.persistence and springdoc 1.
    text = re.sub(r"(?ms)^// QueryDSL Q클래스의 @Generated .*?^\}\n", '', text)
    text = re.sub(r'(?m)^    annotationProcessor "com.querydsl:querydsl-apt:.*',
                  "    annotationProcessor 'com.querydsl:querydsl-apt::jakarta'", text)
    text = text.replace("    implementation 'org.ehcache:ehcache'", """    implementation('org.ehcache:ehcache') {
        capabilities { requireCapability 'org.ehcache:ehcache-jakarta' }
    }
    runtimeOnly 'org.glassfish.jaxb:jaxb-runtime'""")
    changes = {
        'JavaVersion.VERSION_1_8': 'JavaVersion.VERSION_17',
        'org.egovframe.rte.fdl.cmmn': 'egovframe-rte-fdl-cmmn',
        'org.egovframe.rte.fdl.logging': 'egovframe-rte-fdl-logging',
        "egovframe-rte-fdl-cmmn'": "egovframe-rte-fdl-cmmn:5.1.0'",
        "egovframe-rte-psl-data-jpa'": "egovframe-rte-psl-data-jpa:5.1.0'",
        'javax.persistence:javax.persistence-api:2.2': 'jakarta.persistence:jakarta.persistence-api',
        'javax.annotation:javax.annotation-api:1.3.2': 'jakarta.annotation:jakarta.annotation-api',
        "com.querydsl:querydsl-jpa'": "com.querydsl:querydsl-jpa::jakarta'",
        "['com.querydsl.version']": "['querydsl.version']",
        'springdoc-openapi-ui:': 'springdoc-openapi-starter-webmvc-ui:',
        'springdoc-openapi-webflux-ui:': 'springdoc-openapi-starter-webflux-ui:',
        "spring-cloud-starter-gateway'": "spring-cloud-starter-gateway-server-webflux'",
        'org.springframework.cloud:spring-cloud-starter-sleuth': 'io.micrometer:micrometer-tracing-bridge-brave',
        'org.springframework.cloud:spring-cloud-sleuth-zipkin': 'io.zipkin.reporter2:zipkin-reporter-brave',
        "spring-boot-starter-web'": "spring-boot-starter-webmvc'",
        "spring-boot-starter-webflux'": ("spring-boot-starter-webflux'\n"
                                         "    implementation 'org.springframework.boot:spring-boot-starter-webclient'"),
        "spring-boot-starter-oauth2-client'": "spring-boot-starter-security-oauth2-client'",
        "commons-io:commons-io'": "commons-io:commons-io:2.21.0'",
        "commons-net:commons-net'": "commons-net:commons-net:3.12.0'",
        "testImplementation 'com.h2database:h2'": "runtimeOnly 'com.h2database:h2'",
        "testImplementation 'io.r2dbc:r2dbc-h2'": "runtimeOnly 'io.r2dbc:r2dbc-h2'",
    }
    for old, new in changes.items():
        text = text.replace(old, new)
    return text


def java_source(text):
    text = re.sub(r'\bjavax\.(annotation|mail|persistence|servlet|validation)\.', r'jakarta.\1.', text)
    # R2DBC update now returns Mono<Long>.
    text = re.sub(r'Reserve\.class\)\s*\.map\(Integer::longValue\);.*', 'Reserve.class);', text)
    changes = {
        'boot.autoconfigure.domain.EntityScan': 'boot.persistence.autoconfigure.EntityScan',
        'boot.autoconfigure.orm.jpa.Hibernate': 'boot.hibernate.autoconfigure.Hibernate',
        'boot.autoconfigure.orm.jpa.JpaProperties': 'boot.jpa.autoconfigure.JpaProperties',
        'boot.orm.jpa.EntityManagerFactoryBuilder': 'boot.jpa.EntityManagerFactoryBuilder',
        'boot.web.reactive.error.': 'boot.webflux.error.',
        'org.springdoc.core.GroupedOpenApi': 'org.springdoc.core.models.GroupedOpenApi',
        'org.springdoc.core.SwaggerUiConfigParameters': 'org.springdoc.core.properties.SwaggerUiConfigParameters',
        'e.getStatus().value()': 'e.getStatusCode().value()',
        'status(e.getStatus())': 'status(e.getStatusCode())',
        'getHeaders().containsKey(': 'getHeaders().containsHeader(',
        # Retry deliveries can repeat the decision. Complete this reservation's SSE on its first result.
        '.mergeWith(f)\n            .delayElements(Duration.ofSeconds(5));':
            '.mergeWith(f)\n            .takeUntil(value -> !"no news is good news".equals(value));',
        # The synchronous Rabbit listener must finish the DB change before it
        # acknowledges the message and publishes the result to the SSE client.
        'reserveService.updateStatus(message.getPayload().getReserveId(), ReserveStatus.APPROVE).subscribe();':
            'reserveService.updateStatus(message.getPayload().getReserveId(), ReserveStatus.APPROVE)'
            '.block(java.time.Duration.ofSeconds(10));',
        'reserveService.delete(message.getPayload().getReserveId()).subscribe();':
            'reserveService.delete(message.getPayload().getReserveId()).block(java.time.Duration.ofSeconds(10));',
        'new DaoAuthenticationProvider();\n        authProvider.setUserDetailsService(userService);':
            'new DaoAuthenticationProvider(userService);',
        'security.web.util.matcher.AntPathRequestMatcher': 'security.web.servlet.util.matcher.PathPatternRequestMatcher',
        'security.web.util.matcher.OrRequestMatcher': 'security.web.util.matcher.RequestMatchers',
        'new OrRequestMatcher(': 'RequestMatchers.anyOf(',
        'Mono<AuthorizationDecision> check(': 'Mono<org.springframework.security.authorization.AuthorizationResult> authorize(',
        '.map(AuthorizationDecision::new)': '.<org.springframework.security.authorization.AuthorizationResult>map(AuthorizationDecision::new)',
    }
    for old, new in changes.items():
        text = text.replace(old, new)
    return re.sub(r'new AntPathRequestMatcher\((\w+), HttpMethod.POST.name\(\)\)',
                  r'PathPatternRequestMatcher.withDefaults().matcher(HttpMethod.POST, \1)', text)


def generate(archives, root, boot):
    bundle = archives / 'egovframe-msa-portal-backend.zip'
    bundled = bundle.exists()
    if bundled:
        with ZipFile(bundle) as z:
            z.extractall(root)
    for service in SERVICES:
        project = root / f'msa-{service}'
        if not bundled:
            with ZipFile(archives / f'{project.name}.zip') as z:
                z.extractall(project)
        build = project / 'build.gradle'
        build.write_text(build_script(build.read_text(), boot))
        config = project / 'src/main/resources/application.yml'
        yaml = config.read_text().replace('org.hibernate.dialect.MySQL8Dialect',
                                          'org.hibernate.dialect.MySQLDialect')
        if service == 'apigateway' and '    gateway:\n      routes:' in yaml:
            head, routes = yaml.split('    gateway:\n', 1)
            routes, rest = routes.split('\n# springdoc', 1)
            yaml = (head + '    gateway:\n      server:\n        webflux:\n'
                    + textwrap.indent(routes, '    ') + '\n# springdoc' + rest)
        config.write_text(yaml)
        for path in (project / 'src/main/java').rglob('*.java'):
            before = path.read_text()
            after = java_source(before)
            if before != after:
                path.write_text(after)
    # Both distributions contain the same inventory consumer and repositories.
    subprocess.run(['patch', '-f', '-F', '0', '-p1', '-i', str(Path(__file__).resolve().with_name('reservation.patch'))],
                   cwd=root, check=True)
    for name, schema, outgoing, incoming in (
            ('item', portal_stack.INVENTORY_SCHEMA, 'inventoryUpdated', 'reserveRequest'),
            ('request', portal_stack.OUTBOX_SCHEMA, 'reserveRequest', 'inventoryUpdated')):
        resources = root / f'msa-reserve-{name}-service/src/main/resources'
        with (resources / 'schema.sql').open('a') as sql:
            sql.write(schema)
        with (resources / 'application.yml').open('a') as yaml:
            yaml.write(f'''
spring.rabbitmq.publisher-confirm-type: correlated
spring.rabbitmq.publisher-returns: true
spring.cloud.stream.rabbit.bindings.{outgoing}-out-0.producer.useConfirmHeader: true
spring.cloud.stream.bindings.{incoming}-in-0.consumer.maxAttempts: 6
spring.cloud.stream.rabbit.bindings.{incoming}-in-0.consumer.autoBindDlq: true
spring.cloud.stream.rabbit.bindings.{incoming}-in-0.consumer.republishToDlq: false
''')
    # After a server restart every idle connection may be stale. Validate before checkout
    # and allow replacing even a full pool, including on the first detail request.
    for name in ('item', 'request', 'check'):
        config = root / f'msa-reserve-{name}-service/src/main/resources/application.yml'
        with config.open('a') as yaml:
            yaml.write('''
spring.r2dbc.pool.initial-size: 0
spring.r2dbc.pool.validation-query: SELECT 1
spring.r2dbc.pool.acquire-retry: 10
spring.r2dbc.pool.max-acquire-time: 5s
''')
    service = root / 'msa-reserve-request-service/src/main/java/org/egovframe/cloud/reserverequestservice/service'
    shutil.copyfile(Path(__file__).with_name('ReservationOutbox.java'), service / 'ReservationOutbox.java')
    client = root / 'msa-reserve-check-service/src/main/java/org/egovframe/cloud/reservechecksevice/config'
    shutil.copyfile(Path(__file__).with_name('ReserveItemClientConfig.java'), client / 'ReserveItemClientConfig.java')
    # Aggregate independent wizard projects so Gradle resolves the plugins once.
    (root / 'settings.gradle').write_text(''.join(f"include 'msa-{s}'\n" for s in SERVICES))


def check_archive(jar, boot):
    with ZipFile(jar) as z:
        versions = set()
        has_classes = False
        for entry in z.infolist():
            name = entry.filename
            if name.startswith('BOOT-INF/lib/'):
                match = FRAMEWORK_JAR.fullmatch(name.removeprefix('BOOT-INF/lib/'))
                if match:
                    versions.add(match[1])
            elif name.startswith('BOOT-INF/classes/') and name.endswith('.class'):
                has_classes = True
                with z.open(entry) as f:
                    if int.from_bytes(f.read(8)[6:], 'big') != 61:
                        raise ValueError(f'Not Java 17 bytecode: {name}')
        if not has_classes:
            raise ValueError(f'No application classes in {jar}')
        z.getinfo(f'BOOT-INF/lib/spring-boot-{boot}.jar')
        if len(versions) != 1 or not next(iter(versions)).startswith('7.'):
            raise ValueError(f'Unexpected Spring Framework versions in {jar}: {versions}')
        z.getinfo(f'BOOT-INF/lib/spring-core-{versions.pop()}.jar')


def launch_args(root, service, *, linked=False, config_port=None, port=0):
    options = [
        '--server.address=127.0.0.1', f'--server.port={port}',
        '--management.tracing.enabled=false', '--management.health.mail.enabled=false',
        '--management.endpoint.health.probes.enabled=true', '--management.endpoint.health.show-components=always',
    ]
    if service == 'user-service':
        options.extend(['--spring.sql.init.mode=never',
                        '--spring.security.oauth2.client.registration.kakao.client-authentication-method=client_secret_post'])
    if linked:
        if config_port:
            options.extend([f'--spring.cloud.config.uri=http://127.0.0.1:{config_port}',
                            '--spring.cloud.config.profile=linked', '--spring.cloud.config.fail-fast=true',
                            '--spring.jpa.show-sql=false', '--spring.jpa.hibernate.ddl-auto=none'])
        else:
            options.append('--spring.cloud.config.enabled=false')
        if service == 'discovery':
            options.extend(['--eureka.server.use-read-only-response-cache=false',
                            '--eureka.server.wait-time-in-ms-when-sync-empty=0',
                            '--eureka.client.service-url.defaultZone=http://fixture:${SPRING_SECURITY_USER_PASSWORD}'
                            f'@127.0.0.1:{port}/eureka/'])
        return options
    options.extend([
        '--spring.cloud.config.enabled=false', '--spring.cloud.bus.enabled=false',
        '--spring.cloud.stream.function.autodetect=false', '--management.health.rabbit.enabled=false',
        '--eureka.client.register-with-eureka=false', '--eureka.client.fetch-registry=false',
    ])
    if service != 'discovery':
        options.append('--eureka.client.enabled=false')
    if service not in ('config', 'discovery'):
        config = root / 'msa-config/config'
        files = [(config / 'application.yml').as_uri()]
        if service.endswith('-service'):
            files.append((config / f'{service}-test.yml').as_uri())
        options.append('--spring.config.import=' + ','.join(files))
    if service.startswith('reserve-'):
        # The distributable has the MySQL schema but not the source tree's test DDL.
        project = root / f'msa-{service}'
        sql = (project / 'src/main/resources/schema.sql').read_text()
        sql = re.sub(r'(BIGINT|SMALLINT|TINYINT)\(\d+\)', r'\1', sql)
        sql = sql.replace(' ENGINE=InnoDB DEFAULT CHARSET=utf8mb4', '')
        sql = re.sub(r'ALTER TABLE (\w+) COMMENT ', r'COMMENT ON TABLE \1 IS ', sql)
        schema = project / 'schema-h2.sql'
        schema.write_text(sql)
        options.extend(['--spring.r2dbc.url=r2dbc:h2:mem:///testdb?MODE=MySQL&DB_CLOSE_DELAY=-1',
                        '--spring.sql.init.mode=always',
                        f'--spring.sql.init.schema-locations={schema.as_uri()}'])
    elif service.endswith('-service'):
        options.extend(['--spring.jpa.hibernate.ddl-auto=create-drop',
                        '--spring.jpa.properties.hibernate.dialect=org.hibernate.dialect.H2Dialect',
                        '--spring.jpa.show-sql=false'])
    return options


def check_http(service, port):
    base = f'http://127.0.0.1:{port}'

    def get(path):
        with urlopen(base + path, timeout=15) as response:
            return response.read().decode()

    # "Started" precedes ApplicationReadyEvent. The gateway only permits single-level
    # /actuator/* paths, so distinguish that transition via health's component status.
    deadline = time.monotonic() + 20
    while True:
        try:
            health = json.loads(get('/actuator/health'))
        except HTTPError as exc:
            if exc.code != 503:
                raise
            health = json.load(exc)
            readiness = health.get('components', {}).get('readinessState', {}).get('status')
            if readiness == 'OUT_OF_SERVICE' and time.monotonic() < deadline:
                time.sleep(0.25)
                continue
            raise RuntimeError(f'{service} unavailable: {health}') from exc
        if health['status'] != 'UP':
            raise RuntimeError(f'{service} health is not UP: {health}')
        break
    if service.endswith('-service'):
        # Exercise each template's own controller and verify local Config properties.
        status = get('/actuator/health-info')
        title = service.replace('-', ' ').title()
        if (f'GET {title} on' not in status or f'local.server.port :{port}' not in status
                or 'egov.message :hello' not in status):
            raise RuntimeError(f'Unexpected {service} status: {status}')
    elif service == 'config':
        sources = json.loads(get('/board-service/test'))['propertySources']
        if not any(item['source'].get('egov.message') == 'hello' for item in sources):
            raise RuntimeError('Config server did not load the native repository')
    elif service == 'apigateway':
        urls = {item['url'] for item in json.loads(get('/v3/api-docs/swagger-config'))['urls']}
        expected = {f'/{s}/v3/api-docs' for s in SERVICES if s.endswith('-service')}
        if not expected.issubset(urls):
            raise RuntimeError(f'Missing gateway routes: {expected - urls}')


@contextmanager
def running(root, service, boot, *, env=None, config_port=None, port=0):
    project = root / f'msa-{service}'
    jar = project / 'build/libs' / f'{project.name}.jar'
    check_archive(jar, boot)
    cmd = ['java', '-XX:TieredStopAtLevel=1', '-XX:ActiveProcessorCount=2', '-Xmx384m',
           f'-Duser.home={root}', '-jar', str(jar),
           *launch_args(root, service, linked=env is not None, config_port=config_port, port=port)]
    # Log to disk: services keep writing after startup while their peers run.
    log = project / 'startup.log'
    with log.open('wb') as output, subprocess.Popen(
            cmd, cwd=project, env=env, stdout=output, stderr=subprocess.STDOUT) as app:
        try:
            deadline = time.monotonic() + 120
            port = None
            with log.open('rb') as stream:
                pending = b''
                while app.poll() is None and time.monotonic() < deadline:
                    line = stream.readline()
                    if not line:
                        time.sleep(0.1)
                        continue
                    pending += line
                    if not pending.endswith(b'\n'):
                        continue
                    match = re.search(rb'(?:Netty|Tomcat) started on port (\d+)', pending)
                    if match:
                        port = int(match[1])
                    if port and re.search(rb'Started \w+Application in ', pending):
                        break
                    pending = b''
                else:
                    raise RuntimeError(f'{service} did not start')
            check_http(service, port)
            yield port, app
        except Exception:
            if env is None:
                for line in log.read_text(errors='replace')[-12000:].splitlines():
                    if not re.search(r'password|secret|token', line, re.I):
                        print(line, flush=True)
            raise
        finally:
            app.terminate()
            try:
                app.wait(timeout=15)
            except subprocess.TimeoutExpired:
                app.kill()
                app.wait()


def free_port():
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        return listener.getsockname()[1]


def verify_menus(port):
    base = f'http://127.0.0.1:{port}'
    for site, roots in [(3, [65, 66, 67, 115]), (2, [52, 54, 55, 126])]:
        with urlopen(f'{base}/portal-service/api/v1/menu-roles/{site}', timeout=45) as response:
            menus = json.load(response)
        if [menu['id'] for menu in menus] != roots:
            raise RuntimeError(f'Site {site}: incorrect anonymous menu roots')
        children = [child for menu in menus for child in menu['children']]
        paths = [child['urlPath'] for child in children if child['menuType'] == 'board']
        if (len(children) != 12 or paths != ['/board/normal/1', '/board/normal/2',
                                             '/board/faq/4', '/board/qna/3', '/board/faq/4']):
            raise RuntimeError(f'Site {site}: incorrect anonymous menu links: {paths}')
        print(f'Site {site}: anonymous menu HTTP 200, 4 roots, 12 children, board links verified', flush=True)
    # The board management list is not granted to ROLE_ANONYMOUS.
    try:
        with urlopen(f'{base}/board-service/api/v1/boards', timeout=15):
            raise RuntimeError('Anonymous board management access was not denied')
    except HTTPError as exc:
        if exc.code != 401:
            raise
        print('Anonymous board management: HTTP 401', flush=True)


@contextmanager
def services(root, boot, serve_port, env, *, pause_dispatch, clustered=False):
    with ExitStack() as stack:
        discovery, _ = stack.enter_context(running(root, 'discovery', boot, env=env, port=free_port()))
        gateway = serve_port or free_port()
        portal_stack.configure(root, discovery, gateway)

        def subscriber(name, settings=env):
            if not clustered:
                return settings
            # Separate durable groups preserve Bus broadcasts, including the Config Server.
            return dict(settings, SPRING_APPLICATION_JSON=json.dumps({
                'spring.cloud.stream.bindings.springCloudBusInput.group': name,
            }))

        config, _ = stack.enter_context(running(root, 'config', boot, env=subscriber('config')))
        peers = {}
        processes = {}

        def start(name, port=0, settings=env):
            peers[name], processes[name] = stack.enter_context(
                running(root, name, boot, env=subscriber(name, settings), config_port=config, port=port))

        def stop(name):
            processes[name].kill()
            processes[name].wait(timeout=15)

        def restart(name):
            start(name, peers[name])
            portal_stack.registered(discovery, env, peers)

        for service in SERVICES:
            if service == 'reserve-request-service' and pause_dispatch:
                # Leave the first committed request pending until the API process is killed.
                start(service, settings=dict(env, RESERVATION_OUTBOX_DELAY='3600000'))
            elif service.endswith('-service'):
                start(service)
        portal_stack.registered(discovery, env, peers)
        start('apigateway', gateway)
        portal_stack.registered(discovery, env, peers)
        print('Portal: 9 services UP, Config, Eureka 7/7, MySQL, RabbitMQ', flush=True)
        yield gateway, stop, restart


def linked_portal(root, boot, serve_port):
    credentials = portal_stack.fixture()
    accounts = credentials[0]
    with ExitStack() as backups:
        with portal_stack.volume() as mysql, portal_stack.volume() as rabbit:
            volumes = (mysql, rabbit)
            with portal_stack.infrastructure(free_port(), credentials, volumes, seed=True) as (env, db, mq):
                with services(root, boot, serve_port, env, pause_dispatch=not serve_port) as (gateway, stop, restart):
                    verify_menus(gateway)
                    if serve_port:
                        portal_stack.verify_roles(gateway, accounts)
                        logins = root / 'browser-accounts.json'
                        logins.touch(mode=0o600)
                        logins.write_text(json.dumps({role.lower() + '@example.test': pw for role, pw in accounts.items()}))
                        input(f'Gateway http://127.0.0.1:{gateway} — temporary logins: {logins} — press Enter to stop. ')
                        return

                    import portal_disaster
                    from portal_recovery import verify_before_publish, verify_recovery

                    user = portal_stack.Client(gateway, 'USER', accounts['USER'])
                    verify_before_publish(user, db, mq, env, stop, restart)
                    clients = portal_stack.verify_roles(gateway, accounts)
                    verify_recovery(clients, db, mq, env, stop, restart)
                    portal_disaster.verify_dead_letters(root, clients, db, mq, env)
                    bookings = portal_disaster.prepare_backup(clients, db, mq, env, stop)
                snapshots = portal_disaster.backup(backups, volumes, db, mq)

        # Both source volumes have been removed. Do not seed the replacement stores.
        import portal_online
        with portal_stack.volume() as mysql, portal_stack.volume() as rabbit:
            restored = (mysql, rabbit)
            portal_disaster.restore(snapshots, restored)
            with portal_stack.infrastructure(free_port(), credentials, restored, seed=False) as (env, db, mq):
                portal_disaster.verify_snapshot(bookings, db, mq, env)
                with services(root, boot, None, env, pause_dispatch=False) as (gateway, _, _):
                    clients = portal_disaster.verify_restored(gateway, accounts, bookings, db, env)
                    target = portal_online.new_target(backups, credentials, free_port())
                    snapshot = portal_online.capture(backups, clients, db, mq, env, target)

        # No access to either original store during the point-in-time recovery.
        env, db, mq = target
        portal_online.restore(snapshot, env, db, mq)
        with services(root, boot, None, env, pause_dispatch=False) as (gateway, _, _):
            portal_online.verify(gateway, accounts, snapshot, db, mq, env)

        import portal_cluster
        with portal_cluster.cluster(env, free_port, policy='pause_minority') as (nodes, clustered):
            with services(root, boot, None, clustered, pause_dispatch=False, clustered=True) as (gateway, _, _):
                portal_cluster.verify_retry(root, nodes, gateway, accounts, db, clustered)

        with portal_cluster.cluster(env, free_port) as (nodes, clustered):
            with services(root, boot, None, clustered, pause_dispatch=False, clustered=True) as (gateway, _, _):
                reply = portal_cluster.failover(nodes, gateway, accounts, db, clustered)
            # Test markers may enter business queues only after all their consumers have stopped.
            portal_cluster.verify_replicas(root, nodes, clustered, reply)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('boot', choices=CLOUD)
    parser.add_argument('archives', type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--portal-menu', action='store_true', help='Also check roles and reservations on the linked stack')
    mode.add_argument('--serve-portal', type=int, metavar='PORT', help='Run the linked portal for browser checks')
    args = parser.parse_args()
    if args.serve_portal is not None and not 1 <= args.serve_portal <= 65535:
        parser.error('Gateway port must be between 1 and 65535')
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        generate(args.archives, root, args.boot)
        subprocess.run(['gradle', '--no-daemon', '--max-workers=2', 'build'], cwd=root, check=True)
        if args.serve_portal is None:
            for service in SERVICES:
                with running(root, service, args.boot) as (port, _):
                    print(f'{service} | Boot {args.boot} | Java 17 | HTTP {port} UP', flush=True)
        if args.portal_menu or args.serve_portal is not None:
            linked_portal(root, args.boot, args.serve_portal)


if __name__ == '__main__':
    main()
