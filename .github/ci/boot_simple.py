"""Migrate and exercise a generated Eclipse or release Simple backend on Boot 4."""
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.request import urlopen
import xml.etree.ElementTree as ET
from zipfile import ZipFile

M = '{http://maven.apache.org/POM/4.0.0}'
RUNTIME = '5.1.0'


def migrate_pom(pom, boot):
    tree = ET.parse(pom)
    root = tree.getroot()
    for key, value in {'groupId': 'org.example', 'artifactId': 'simple', 'version': '1.0.0',
                       'name': 'simple', 'url': 'https://example.org'}.items():
        root.find(M + key).text = value
    parent = root.find(M + 'parent')
    parent.find(M + 'groupId').text = 'org.springframework.boot'
    parent.find(M + 'artifactId').text = 'spring-boot-starter-parent'
    parent.find(M + 'version').text = boot
    central = root.find(f'{M}repositories/{M}repository')
    central.find(M + 'id').text = 'central'
    central.find(M + 'url').text = 'https://repo.maven.apache.org/maven2/'
    props = root.find(M + 'properties')
    props.find(M + 'java.version').text = '17'
    ET.SubElement(props, M + 'maven.compiler.release').text = '17'
    # The release archive activates a Java 8 compiler profile even on JDK 17.
    for profile in root.findall(f"{M}profiles/{M}profile[{M}id='java8-api-check']"):
        root.find(M + 'profiles').remove(profile)
    for args in root.findall(f'.//{M}compilerArgs'):
        for arg in args.findall(M + 'arg'):
            if arg.text.startswith('-Aquerydsl.generatedAnnotationClass='):
                args.remove(arg)

    names = {'springdoc-openapi-ui': 'springdoc-openapi-starter-webmvc-ui',
             'spring-boot-starter-web': 'spring-boot-starter-webmvc',
             'log4j-slf4j-impl': 'log4j-slf4j2-impl'}
    versions = {'springdoc-openapi-starter-webmvc-ui': '3.3.1', 'commons-beanutils': '1.11.0',
                'log4jdbc': '1.2', 'icu4j': '78.3', 'httpclient': '4.5.14'}
    deps = root.find(M + 'dependencies')
    for dep in deps:
        artifact = dep.find(M + 'artifactId')
        name = names.get(artifact.text, artifact.text)
        if dep.findtext(M + 'groupId') == 'org.egovframe.rte':
            name = name.removeprefix('org.').replace('.', '-')
            ET.SubElement(dep, M + 'version').text = RUNTIME
        elif name in versions and dep.find(M + 'version') is None:
            ET.SubElement(dep, M + 'version').text = versions[name]
        artifact.text = name
    # Use the Spring 7 bridge instead of the runtime's transitive MyBatis-Spring 3.
    bridge = ET.SubElement(deps, M + 'dependency')
    ET.SubElement(bridge, M + 'groupId').text = 'org.mybatis'
    ET.SubElement(bridge, M + 'artifactId').text = 'mybatis-spring'
    ET.SubElement(bridge, M + 'version').text = '4.1.0'

    # QueryDSL's BOM doesn't manage the jakarta classifier. Include the APT path.
    for item in [*deps, *root.findall(f'.//{M}annotationProcessorPaths/{M}path')]:
        if item.findtext(M + 'groupId') == 'com.querydsl':
            for tag, value in [('classifier', 'jakarta'), ('version', '${querydsl.version}')]:
                child = item.find(M + tag)
                if child is None:
                    child = ET.SubElement(item, M + tag)
                child.text = value
    boot_plugin = root.find(f".//{M}plugin[{M}artifactId='spring-boot-maven-plugin']")
    boot_plugin.remove(boot_plugin.find(M + 'configuration'))  # Removed executable launch script option.
    ET.register_namespace('', M[1:-1])
    tree.write(pom, encoding='utf-8', xml_declaration=True)


def migrate_sources(src):
    properties = src / 'main/resources/application.properties'
    text = properties.read_text(encoding='utf-8')
    text = text.replace('spring.mvc.pathmatch.matching-strategy=ant-path-matcher\n', '')
    text = text.replace('spring.config.use-legacy-processing=true\n', '')
    properties.write_text(text, encoding='utf-8')
    replacements = {
        'javax.annotation.': 'jakarta.annotation.', 'javax.servlet.': 'jakarta.servlet.',
        'javax.validation.': 'jakarta.validation.', 'org.egovframe.rte.fdl.cryptography.': 'org.egovframe.rte.fdl.crypto.',
        'org.springdoc.api.annotations.': 'org.springdoc.core.annotations.',
        'org.springframework.boot.web.servlet.MultipartConfigFactory': 'org.springframework.boot.servlet.MultipartConfigFactory',
        'org.springframework.boot.web.servlet.ServletComponentScan': 'org.springframework.boot.web.server.servlet.context.ServletComponentScan',
        'com.fasterxml.jackson.core.': 'tools.jackson.core.',
        'com.fasterxml.jackson.databind.': 'tools.jackson.databind.',
    }
    for path in src.rglob('*.java'):
        original = text = path.read_text(encoding='utf-8')
        for before, after in replacements.items():
            text = text.replace(before, after)
        if path.name == 'WebMvcConfig.java':
            # Configure Boot's Jackson 3 factory instead of mutating a Jackson 2 mapper copy.
            text = text.replace('org.springframework.http.converter.HttpMessageConverter',
                                'org.springframework.boot.jackson.autoconfigure.JsonFactoryBuilderCustomizer')
            for line in ['import org.springframework.http.converter.json.MappingJackson2HttpMessageConverter;',
                         'import tools.jackson.databind.ObjectMapper;', 'import lombok.RequiredArgsConstructor;',
                         '@RequiredArgsConstructor', 'private final ObjectMapper objectMapper;']:
                text = text.replace(line, '')
            start = text.index('HttpMessageConverter<?> htmlEscapingConverter()')
            end = text.index('}', start)
            text = text[:start] + '''JsonFactoryBuilderCustomizer htmlEscapingCustomizer() {
        return factory -> factory.characterEscapes(new HtmlCharacterEscapes());
    ''' + text[end:]
        if original != text:
            path.write_text(text, encoding='utf-8')


def check_jar(jar, boot):
    with ZipFile(jar) as archive:
        archive.getinfo(f'BOOT-INF/lib/spring-boot-{boot}.jar')
        archive.getinfo(f'BOOT-INF/lib/egovframe-rte-psl-dataaccess-{RUNTIME}.jar')
        libs = archive.namelist()
        if not any(name.startswith('BOOT-INF/lib/spring-core-7.') for name in libs):
            raise RuntimeError('Missing Spring Framework 7')
        for name in libs:
            if re.match(r'BOOT-INF/lib/spring-[a-z-]+-6\.', name):
                raise RuntimeError(f'Unexpected Spring 6 dependency: {name}')
        with archive.open('BOOT-INF/classes/egovframework/EgovBootApplication.class') as app:
            if int.from_bytes(app.read(8)[6:], 'big') != 61:
                raise RuntimeError('Expected Java 17 bytecode')


def probe(port):
    def get(path):
        with urlopen(f'http://127.0.0.1:{port}{path}', timeout=15) as response:
            return json.load(response)

    health = get('/actuator/health')
    if health['status'] != 'UP':
        raise RuntimeError(health)
    api = get('/v3/api-docs')
    if 'get' not in api['paths']['/mainPage']:
        raise RuntimeError('Main page missing from OpenAPI')
    page = get('/mainPage')
    if page['resultCode'] != 200 or not all(isinstance(page['result'][key], list) for key in ('notiList', 'galList')):
        raise RuntimeError(page)
    board = get('/boardFileAtch/BBSMSTR_AAAAAAAAAAAA')
    if board['resultCode'] != 200 or board['result'] != {
            'fileAtchPosblAt': 'Y', 'posblAtchFileNumber': 2, 'posblAtchFileSize': '5242880'}:
        raise RuntimeError(board)


def run_server(project, jar):
    command = ['java', '-jar', jar, '--server.address=127.0.0.1', '--server.port=0']
    log = project / 'server.log'
    with log.open('wb') as output, subprocess.Popen(command, cwd=project, stdout=output, stderr=subprocess.STDOUT) as app:
        try:
            deadline = time.monotonic() + 90
            with log.open('rb') as stream:
                port = None
                partial = b''
                while time.monotonic() < deadline:
                    if app.poll() is not None:
                        raise RuntimeError(f'Backend exited with {app.returncode}')
                    for line in stream:
                        line = partial + line
                        partial = b''
                        if not line.endswith(b'\n'):
                            partial = line
                            break
                        if not port:
                            port = re.search(rb'Tomcat started on port (\d+)', line)
                        if port and b'Started EgovBootApplication' in line:
                            probe(int(port.group(1)))
                            return
                    time.sleep(0.5)
            raise TimeoutError('Backend startup timed out')
        except Exception:
            print(log.read_text(encoding='utf-8', errors='replace'), file=sys.stderr)
            raise
        finally:
            app.terminate()
            try:
                app.wait(timeout=15)
            except subprocess.TimeoutExpired:
                app.kill()


if __name__ == '__main__':
    boot, source = sys.argv[1:]
    with TemporaryDirectory() as temp:
        project = Path(temp)
        with ZipFile(source) as archive:
            archive.extractall(project)
        migrate_pom(project / 'pom.xml', boot)
        migrate_sources(project / 'src')
        subprocess.run(['mvn', '-B', '-ntp', 'verify'], cwd=project, check=True)
        jar = project / 'target/simple-1.0.0.jar'
        check_jar(jar, boot)
        run_server(project, jar)
        print(f'{source}: Boot {boot}, Spring 7, Java 17, health, OpenAPI, main page and HSQL board data verified')
