"""Build disposable Boot 4 WARs from the Eclipse examples or the 4.3.2 release."""
import argparse
import base64
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import secrets
import socket
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread, Timer
import urllib.request
import xml.etree.ElementTree as ET
from zipfile import ZipFile

from batch_runtime import RUNTIME, install_batch

M = '{http://maven.apache.org/POM/4.0.0}'
ET.register_namespace('', M[1:-1])
BOOT = 'org.springframework.boot'
COMMON = 'template-common-components'
APPS = ('web', 'mobile-web', 'template-simple', 'template-enterprise', 'template-portal',
        'mobile-common-components', COMMON)
CORES = ('core', 'mobile-core')

# RTE 5.1 uses new security/crypto configuration, servlet multipart handling and
# login bridges. Port those non-mechanical changes from the matching Eclipse ZIP.
PORTS = set('''EgovWebApplicationInitializer EgovCryptoKeyGuard EgovCryptoKeyGuardFilter
    EgovCryptoKeyInitializer EgovCryptoKeyPolicy EgovAuthorizationHelper EgovLoginUserMapping
    EgovMultipartResolver EgovCsrfTokenLoadFilter EgovUserDetailsSecurityServiceImpl
    EgovLoginController EgovMblLoginController EgovMultiPartEmail EgovSndngMailServiceImpl
    EgovOpenApiController EgovValidationControllerAdvice EgovImageProcessController
    EgovFileUploadUtil EgovFileTokenUtil EgovAdminAuthorizationAspect EgovQnaAuthUtil
    EgovFileAuthServiceImpl EgovKrdsPaginationRenderer EgovCryptoController AuthenticInterceptor
    ChatServerAppConfig UsersServerEndpointConfigurator UsersServerHandshakeInterceptor
    EgovAuthorRoleController CkImageSaver FileSaveManager DefaultFileSaveManager DefaultItemWriter'''.split())
RETIRED = set('''EgovSecurityFilterLookup EgovSpringSecurityLoginFilter EgovSpringSecurityLogoutFilter
    EgovAuthenticatedAccessFilter EgovSecurityHeaderFilter EgovXssProtectionHeaderPostProcessor
    EgovMultipartFilter context-crypto context-security egov-com-access'''.split())


def eclipse_zip(root, kind):
    plugin = 'mdev' if kind.startswith('mobile-') else 'dev'
    return root / f'egovframework.{plugin}.imp.ide/examples/egovframe-{kind}.zip'


def jakarta_port(project, release, reference):
    # Keep the release's services, controllers, DAOs, MyBatis mappings, SQL and assets.
    with ZipFile(release) as old, ZipFile(reference) as new:
        old.extractall(project)
        for name in old.namelist():
            path = project / name
            if not name.startswith('src/main/') or name.endswith('/'):
                continue
            if name not in new.NameToInfo and path.stem in RETIRED:
                path.unlink()
            elif path.suffix == '.java' and path.stem not in PORTS:
                original = path.read_text(encoding='utf-8')
                text = re.sub(r'javax\.(servlet|validation|annotation|json|mail|websocket|inject)\.',
                              r'jakarta.\1.', original)
                text = (text.replace('dataaccess.mapper.Mapper;', 'dataaccess.mapper.EgovMapper;')
                        .replace('@Mapper', '@EgovMapper')
                        .replace('rte.fdl.cryptography.', 'rte.fdl.crypto.'))
                if text != original:
                    path.write_text(text, encoding='utf-8')
        for entry in new.infolist():
            name = entry.filename
            path = Path(name)
            if entry.is_dir() or not name.startswith('src/main/'):
                continue
            previous = old.NameToInfo.get(name)
            if previous is None or (previous.CRC != entry.CRC and (
                    path.stem in PORTS or path.suffix in ('.tld', '.jsp', '.properties') or
                    path.name == 'web.xml' or path.name.startswith(('context-', 'egov-com-')))):
                new.extract(entry, project)
        # The Jakarta parent supplies the corresponding servlet, RTE and vendor dependencies.
        new.extract('pom.xml', project)


def add(parent, tag, value=None):
    element = ET.SubElement(parent, M + tag)
    element.text = value
    return element


def dependency(deps, group, artifact, version=None, scope=None):
    dep = add(deps, 'dependency')
    add(dep, 'groupId', group)
    add(dep, 'artifactId', artifact)
    if version:
        add(dep, 'version', version)
    if scope:
        add(dep, 'scope', scope)
    return dep


def configure(project, kind, boot):
    pom = project / 'pom.xml'
    tree = ET.parse(pom)
    root = tree.getroot()
    for field, value in {'groupId': 'org.example', 'artifactId': kind, 'version': '1.0.0',
                         'name': kind, 'url': 'https://example.org'}.items():
        root.find(M + field).text = value
    boot_parent(root, boot)
    repos = root.find(M + 'repositories')
    central = ET.Element(M + 'repository')
    add(central, 'id', 'central')
    add(central, 'url', 'https://repo.maven.apache.org/maven2/')
    repos.insert(0, central)
    for repo in repos.findall(f"{M}repository[{M}id='mvn2s']"):
        repos.remove(repo)
    deps = root.find(M + 'dependencies')
    for dep in list(deps):
        artifact = dep.findtext(M + 'artifactId')
        if artifact in ('jakarta.servlet-api', 'jakarta.servlet.jsp-api', 'jakarta.websocket-api',
                        'jakarta.websocket-client-api'):
            deps.remove(dep)  # Supplied by embedded Tomcat, including Jasper.
        elif artifact in ('HikariCP', 'selenium-chrome-driver', 'assertj-core'):
            dep.remove(dep.find(M + 'version'))
    dependency(deps, BOOT, 'spring-boot')
    dependency(deps, BOOT, 'spring-boot-tomcat', scope='provided')
    dependency(deps, 'org.apache.tomcat.embed', 'tomcat-embed-jasper', scope='provided')
    dependency(deps, 'org.mybatis', 'mybatis-spring', '4.1.0')
    security = deps.find(f"{M}dependency[{M}artifactId='egovframe-rte-fdl-security']")
    if security is not None:
        add(security, 'version', RUNTIME)
    if kind == COMMON:
        dependency(deps, 'org.apache.tomcat.embed', 'tomcat-embed-websocket', scope='provided')
        # Spring LDAP imports the repository XSD even without Spring Data repositories.
        dependency(deps, 'org.springframework.data', 'spring-data-commons')
        bat = deps.find(f"{M}dependency[{M}artifactId='egovframe-rte-bat-core']")
        add(bat, 'version', RUNTIME)
        migrate_batch(project)
    build = root.find(M + 'build')
    for node in list(build):
        if node.tag != M + 'resources':
            build.remove(node)
    add(build, 'finalName', kind)
    plugins = add(build, 'plugins')
    compiler = add(plugins, 'plugin')
    add(compiler, 'artifactId', 'maven-compiler-plugin')
    config = add(compiler, 'configuration')
    add(config, 'release', '17')
    processor = add(add(config, 'annotationProcessorPaths'), 'path')
    add(processor, 'groupId', 'org.projectlombok')
    add(processor, 'artifactId', 'lombok')
    add(processor, 'version', '${lombok.version}')
    plugin = add(plugins, 'plugin')
    add(plugin, 'groupId', BOOT)
    add(plugin, 'artifactId', 'spring-boot-maven-plugin')
    add(add(plugin, 'configuration'), 'mainClass', 'org.example.WarApplication')
    ET.indent(tree, space='    ')
    tree.write(pom, encoding='utf-8', xml_declaration=True)
    launcher = project / 'src/main/java/org/example/WarApplication.java'
    launcher.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).with_suffix('.java'), launcher)


def migrate_batch(project):
    items = project / 'src/main/java/egovframework/com/ext/easybatch/item'
    for path in (items / 'DefaultItemReader.java', items / 'DefaultItemWriter.java'):
        text = path.read_text(encoding='utf-8')
        for old, new in (
                ('batch.core.JobParameters', 'batch.core.job.parameters.JobParameters'),
                ('batch.core.StepExecution', 'batch.core.step.StepExecution'),
                ('batch.item.', 'batch.infrastructure.item.'),
                ('new FlatFileItemReader<>()', 'new FlatFileItemReader<>(resource, lineMapper)'),
                ('new FlatFileItemWriter<>()', 'new FlatFileItemWriter<>((WritableResource) this.resource, lineAggregator)'),
                ('new JdbcCursorItemReader()', 'new JdbcCursorItemReader(this.dataSource, this.sql, rowMapper)')):
            text = text.replace(old, new)
        text = re.sub(r'(?m)^\s*\(\((?:FlatFileItem(?:Reader|Writer)<T>|JdbcCursorItemReader)\)'
                      r'this\.(?:reader|writer)\)\.set(?:LineMapper|LineAggregator|Resource|DataSource|Sql|RowMapper)\(.*\);\n',
                      '', text)
        # Reader constructors validate their required collaborators in Batch 6.
        text = re.sub(r'(?m)^([ \t]+)(this.reader = new (?:FlatFileItemReader<>|JdbcCursorItemReader)\(.*\);)'
                      r'\s+try \{\s+\(\((?:FlatFileItemReader<T>|JdbcCursorItemReader)\)this.reader\)\.afterPropertiesSet\(\);',
                      r'\1try {\n\1\t\2', text)
        path.write_text(text, encoding='utf-8')


def boot_parent(root, boot):
    props = root.find(M + 'properties')
    if props is None:
        props = add(root, 'properties')
    else:
        props.clear()
    add(props, 'java.version', '17')
    add(props, 'maven.compiler.release', '17')
    parent = root.find(M + 'parent')
    parent.clear()
    add(parent, 'groupId', BOOT)
    add(parent, 'artifactId', 'spring-boot-starter-parent')
    add(parent, 'version', boot)
    add(parent, 'relativePath')
    # Import Boot before the web BOM so the latter only fills gaps (RTE, vendor libraries).
    management = root.find(M + 'dependencyManagement')
    if management is None:
        management = add(root, 'dependencyManagement')
        add(management, 'dependencies')
    managed = management.find(M + 'dependencies')
    for group, artifact, version in [(BOOT, 'spring-boot-dependencies', boot),
                                     ('org.egovframe.web', 'egovframe-web-config-parent', '5.1.0')]:
        add(dependency(managed, group, artifact, version, 'import'), 'type', 'pom')


def install_security(work, boot, maven):
    # The released 5.1.0 providers still call removed Security 6 constructors.
    source = Path(os.environ['EGOV_SECURITY_RUNTIME']) / 'Foundation/org.egovframe.rte.fdl.security'
    project = work / 'security'
    shutil.copytree(source / 'src/main', project / 'src/main')
    tree = ET.parse(source / 'pom.xml')
    root = tree.getroot()
    boot_parent(root, boot)
    add(root, 'groupId', 'org.egovframe.rte')
    add(root, 'version', RUNTIME)
    deps = root.find(M + 'dependencies')
    for dep in list(deps):
        if dep.findtext(M + 'scope') == 'test':
            deps.remove(dep)
        elif dep.findtext(M + 'artifactId') == 'spring-security-access':
            dep.remove(dep.find(M + 'version'))
    tree.write(project / 'pom.xml', encoding='utf-8', xml_declaration=True)
    subprocess.run([*maven, 'install'], cwd=project, check=True, timeout=240)


@contextmanager
def running(command, cwd, ready, timeout=120):
    with subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True) as process:
        timer = Timer(timeout, process.kill)
        timer.start()
        try:
            for line in process.stdout:
                print(line, end='')
                match = re.search(ready, line)
                if match:
                    # Keep draining logs during requests (a full pipe blocks Tomcat).
                    logger = Thread(target=sys.stdout.writelines, args=(process.stdout,))
                    logger.start()
                    try:
                        yield match
                    finally:
                        process.terminate()
                        logger.join(timeout=5)
                    return
            raise RuntimeError(f'{command[0]} exited before startup')
        finally:
            timer.cancel()
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()


@contextmanager
def database(project, maven):
    # Only desktop Common Components requires an external database.
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    password = secrets.token_hex(24)
    init = project / 'init.sql'
    init.write_text("CREATE DATABASE com CHARACTER SET utf8mb4;\n"
                    f"CREATE USER 'app'@'127.0.0.1' IDENTIFIED BY '{password}';\n"
                    "GRANT ALL ON com.* TO 'app'@'127.0.0.1';\n", encoding='utf-8')
    subprocess.run(['mariadb-install-db', '--no-defaults', '--skip-test-db',
                    '--auth-root-authentication-method=socket', f'--datadir={project}/data'],
                   cwd=project, check=True, timeout=60)
    server = ['mariadbd', '--no-defaults', f'--datadir={project}/data', '--socket=db.sock',
              '--skip-name-resolve', '--bind-address=127.0.0.1', f'--port={port}',
              f'--init-file={init}', '--innodb-buffer-pool-size=64M']
    with running(server, project, 'ready for connections', timeout=480):
        for script in ('DDL', 'DML'):
            sql = project / f'script/{script.lower()}/maria/com_{script}_maria.sql'
            with sql.open('rb') as commands:
                subprocess.run(['mariadb', '--no-defaults', '--host=127.0.0.1', f'--port={port}',
                                '--user=app', '--default-character-set=utf8mb4', 'com'],
                               stdin=commands, env={**os.environ, 'MYSQL_PWD': password}, check=True, timeout=60)
        # Feed the ephemeral DB password through the template's encryption and
        # verification path, rather than putting a plaintext value in the WAR.
        initializer = project / 'src/main/java/egovframework/com/cmm/crypto/EgovCryptoKeyInitializer.java'
        code = initializer.read_text(encoding='utf-8')
        seeded = code.replace('Choice choice = chooseKey();',
                              'plainValues.put("Globals.maria.Password", System.getenv("WAR_DB_PASSWORD"));\n'
                              '\t\t\tChoice choice = chooseKey();')
        initializer.write_text(seeded, encoding='utf-8')
        globals_file = project / 'src/main/resources/egovframework/egovProps/globals.properties'
        config = globals_file.read_text(encoding='utf-8')
        for key, value in {'DbType': 'maria', 'maria.Url': f'jdbc:mariadb://127.0.0.1:{port}/com',
                           'maria.UserName': 'app'}.items():
            config = re.sub(rf'(?m)^Globals\.{re.escape(key)}\s*=.*$', f'Globals.{key}={value}', config)
        globals_file.write_text(config, encoding='utf-8')
        subprocess.run([*maven, 'compile', 'exec:java',
                        '-Dexec.mainClass=egovframework.com.cmm.crypto.EgovCryptoKeyInitializer',
                        '-Dexec.args=--generate -y'], cwd=project, timeout=240, check=True,
                       env={**os.environ, 'WAR_DB_PASSWORD': password})
        initializer.write_text(code, encoding='utf-8')
        yield


def generate(project, kind, boot, source, eclipse):
    reference = eclipse_zip(eclipse, kind)
    if source == eclipse:
        with ZipFile(reference) as archive:
            archive.extractall(project)
    else:
        jakarta_port(project, source / reference.name, reference)
    resources = project / 'src/main/resources'
    if kind == COMMON:
        logging = resources / 'log4j2.xml'
        logging.write_text(logging.read_text(encoding='utf-8').replace('level="DEBUG"', 'level="INFO"'),
                           encoding='utf-8')
    elif kind not in CORES and not kind.endswith('web'):
        # The HSQL samples don't contain the desktop key initializer.
        config = resources / 'egovframework/egovProps/conf/egov-crypto-config.properties'
        key = secrets.token_hex(16)
        digest = base64.b64encode(hashlib.sha256(key.encode()).digest()).decode()
        text = config.read_text(encoding='utf-8')
        for prop, value in [('algorithmKey', key), ('algorithmKeyHash', digest)]:
            text = re.sub(rf'(?m)^{prop}\s*=.*$', f'{prop}={value}', text)
        config.write_text(text, encoding='utf-8')
    configure(project, kind, boot)


def check_http(kind, port):
    base = f'http://127.0.0.1:{port}'

    def get(path, data=None):
        with urllib.request.urlopen(base + path, data=data, timeout=25) as response:
            return response.read().decode('utf-8')

    if kind in ('web', 'mobile-web'):
        first = re.findall(r'SAMPLE-\d{5}', get('/'))
        second = re.findall(r'SAMPLE-\d{5}', get('/egovSampleList.do', b'pageIndex=2'))
        if not first or not second or first == second:
            raise RuntimeError(f'{kind}: sample list did not paginate')
    elif kind == 'mobile-common-components':
        if '전자정부 모바일 프레임워크' not in get('/') or '일반로그인' not in get('/uat/uia/egovLoginUsr.mdo'):
            raise RuntimeError(f'{kind}: expected the mobile index and login form')
    else:
        # The secured desktop index redirects anonymous clients to this MVC form.
        login = get('/uat/uia/egovLoginUsr.do')
        if 'type="password"' not in login or 'loginForm' not in login:
            raise RuntimeError(f'{kind}: expected the login form')


def verify(project, kind, boot, maven):
    subprocess.run([*maven, 'verify'], cwd=project, check=True, timeout=360)
    war = project / f'target/{kind}.war'
    with ZipFile(war) as archive:
        archive.getinfo(f'WEB-INF/lib/spring-boot-{boot}.jar')
        expected = {'spring-core': '7', 'spring-webmvc': '7'}
        if kind not in CORES and not kind.endswith('web'):
            expected['spring-security-core'] = '7'
            archive.getinfo(f'WEB-INF/lib/egovframe-rte-fdl-security-{RUNTIME}.jar')
        if kind == COMMON:
            expected['spring-batch-core'] = '6'
            archive.getinfo(f'WEB-INF/lib/egovframe-rte-bat-core-{RUNTIME}.jar')
        for name in archive.namelist():
            library = re.fullmatch(r'WEB-INF/lib/(spring-[a-z-]+)-(\d+)\..*\.jar', name)
            if library:
                artifact, major = library.groups()
                if artifact in expected:
                    if expected.pop(artifact) != major:
                        raise RuntimeError(f'{kind}: incompatible dependency {name}')
                elif major in ('5', '6') and not artifact.startswith('spring-batch-'):
                    raise RuntimeError(f'{kind}: incompatible dependency {name}')
            if name.startswith('WEB-INF/classes/') and name.endswith('.class'):
                with archive.open(name) as bytecode:
                    if int.from_bytes(bytecode.read(8)[6:], 'big') != 61:
                        raise RuntimeError(f'{kind}: not Java 17 bytecode: {name}')
        if expected:
            raise RuntimeError(f'{kind}: missing libraries {expected}')
    if kind in CORES:
        print(f'{kind} {boot}: packaged empty WAR skeleton', flush=True)
        return
    command = ['java']
    if kind == COMMON:
        command.append('-Dspring.profiles.active=maria')
    with running([*command, '-jar', war], project, r'WAR listening on port (\d+)') as started:
        check_http(kind, started[1])
        print(f'{kind} {boot}: HTTP checks passed', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('boot', choices=['4.1.4', '4.2.1'])
    parser.add_argument('archives', type=Path, help='Eclipse checkout or v4.3.2 release directory')
    args = parser.parse_args()
    source = args.archives.resolve()
    eclipse = source if eclipse_zip(source, 'web').is_file() else Path(os.environ['ECLIPSE_PLUGINS']).resolve()
    with TemporaryDirectory() as temp:
        work = Path(temp)
        maven = install_batch(work, args.boot, Path(os.environ['EGOV_RUNTIME']))
        install_security(work, args.boot, maven)
        for kind in APPS + (CORES if source == eclipse else ()):
            project = work / kind
            generate(project, kind, args.boot, source, eclipse)
            if kind == COMMON:
                with database(project, maven):
                    verify(project, kind, args.boot, maven)
                if source == eclipse:
                    from wizard_components import verify_components
                    verify_components(project, eclipse, maven)
            else:
                verify(project, kind, args.boot, maven)
