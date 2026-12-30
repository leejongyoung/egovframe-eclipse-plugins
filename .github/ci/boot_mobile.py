"""Generate and run the Device API web template with Spring Boot 4 and Java 17."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET
from zipfile import ZipFile


MAVEN = '{http://maven.apache.org/POM/4.0.0}'
RUNTIME = '5.1.0'
ARTIFACT = 'egovframe-mobile-deviceapi'


def generate_pom(path, boot):
    tree = ET.parse(path)
    root = tree.getroot()
    for key, value in {'groupId': 'org.example', 'artifactId': ARTIFACT, 'version': '1.0.0',
                       'name': ARTIFACT, 'url': 'https://www.egovframe.go.kr'}.items():
        root.find(MAVEN + key).text = value
    parent = root.find(MAVEN + 'parent')
    parent.find(MAVEN + 'groupId').text = 'org.springframework.boot'
    parent.find(MAVEN + 'artifactId').text = 'spring-boot-starter-parent'
    parent.find(MAVEN + 'version').text = boot
    props = root.find(MAVEN + 'properties')
    ET.SubElement(props, MAVEN + 'maven.compiler.release').text = '17'
    central = root.find(f"{MAVEN}repositories/{MAVEN}repository[{MAVEN}id='mvn2s']")
    central.find(MAVEN + 'id').text = 'central'
    central.find(MAVEN + 'url').text = 'https://repo.maven.apache.org/maven2/'

    deps = root.find(MAVEN + 'dependencies')
    for dep in list(deps):
        artifact = dep.find(MAVEN + 'artifactId')
        if dep.findtext(MAVEN + 'groupId') == 'org.egovframe.rte':
            artifact.text = artifact.text.removeprefix('org.').replace('.', '-')
            ET.SubElement(dep, MAVEN + 'version').text = RUNTIME
            # Use the runtime's Log4j2 provider instead of the legacy Boot 2 bridge.
            exclusions = dep.find(MAVEN + 'exclusions')
            if exclusions is not None:
                dep.remove(exclusions)
        elif artifact.text in ('spring-boot-starter-log4j2', 'log4j-spring-boot'):
            deps.remove(dep)
        elif artifact.text == 'spring-boot-starter-web':
            artifact.text = 'spring-boot-starter-webmvc'
        elif artifact.text in ('springdoc-openapi-ui', 'springdoc-openapi-starter-webmvc-ui'):
            artifact.text = 'springdoc-openapi-starter-webmvc-ui'
            dep.find(MAVEN + 'version').text = '3.3.1'
        elif artifact.text == 'commons-io':
            ET.SubElement(dep, MAVEN + 'version').text = '2.22.0'

    # Apply the logging exclusion to every web starter and select MyBatis for Spring 7.
    managed = ET.SubElement(ET.SubElement(root, MAVEN + 'dependencyManagement'), MAVEN + 'dependencies')
    starter = ET.SubElement(managed, MAVEN + 'dependency')
    ET.SubElement(starter, MAVEN + 'groupId').text = 'org.springframework.boot'
    ET.SubElement(starter, MAVEN + 'artifactId').text = 'spring-boot-starter'
    ET.SubElement(starter, MAVEN + 'version').text = boot
    web = deps.find(f"{MAVEN}dependency[{MAVEN}artifactId='spring-boot-starter-webmvc']")
    exclusion = web.find(MAVEN + 'exclusions')
    web.remove(exclusion)
    starter.append(exclusion)
    mybatis = ET.SubElement(managed, MAVEN + 'dependency')
    ET.SubElement(mybatis, MAVEN + 'groupId').text = 'org.mybatis'
    ET.SubElement(mybatis, MAVEN + 'artifactId').text = 'mybatis-spring'
    ET.SubElement(mybatis, MAVEN + 'version').text = '4.1.0'
    # javac 23+ no longer discovers processors implicitly on the classpath.
    compiler = ET.SubElement(root.find(f'{MAVEN}build/{MAVEN}plugins'), MAVEN + 'plugin')
    ET.SubElement(compiler, MAVEN + 'artifactId').text = 'maven-compiler-plugin'
    config = ET.SubElement(compiler, MAVEN + 'configuration')
    processor = ET.SubElement(ET.SubElement(config, MAVEN + 'annotationProcessorPaths'), MAVEN + 'path')
    ET.SubElement(processor, MAVEN + 'groupId').text = 'org.projectlombok'
    ET.SubElement(processor, MAVEN + 'artifactId').text = 'lombok'
    ET.SubElement(processor, MAVEN + 'version').text = '${lombok.version}'
    ET.register_namespace('', MAVEN[1:-1])
    ET.indent(tree)
    tree.write(path, encoding='utf-8', xml_declaration=True)


def migrate_sources(project):
    substitutions = {
        'javax.annotation.': 'jakarta.annotation.',
        'javax.servlet.': 'jakarta.servlet.',
        'javax.validation.': 'jakarta.validation.',
        'org.thymeleaf.spring5.': 'org.thymeleaf.spring6.',
        'org.springdoc.api.annotations.': 'org.springdoc.core.annotations.',
        'org.springdoc.core.GroupedOpenApi': 'org.springdoc.core.models.GroupedOpenApi',
        'dataaccess.mapper.Mapper;': 'dataaccess.mapper.EgovMapper;',
        '@Mapper(': '@EgovMapper(',
        'annotationClass = Mapper.class': 'annotationClass = EgovMapper.class',
        '.antMatchers(': '.requestMatchers(',
        'boot.autoconfigure.security.SecurityProperties': 'boot.security.autoconfigure.SecurityProperties',
        'com.fasterxml.jackson.databind.': 'tools.jackson.databind.',
        '.asText(': '.asString(',
        '.isTextual()': '.isString()',
    }
    for path in (project / 'src/main/java').rglob('*.java'):
        source = migrated = path.read_text(encoding='utf-8')
        for old, new in substitutions.items():
            migrated = migrated.replace(old, new)
        if path.name == 'EgovPushDeviceAPIServiceImpl.java':
            migrated = migrated.replace('import org.springframework.http.HttpEntity;\n', '')
            migrated = migrated.replace('import org.springframework.http.HttpMethod;\n', '')
            migrated = migrated.replace('org.springframework.web.client.RestTemplate;',
                                        'org.springframework.web.client.RestClient;')
            migrated = migrated.replace('RestTemplate restTemplate = new RestTemplate();',
                                        'RestClient restClient = RestClient.create();')
            migrated, count = re.subn(
                r'ResponseEntity<String> res = restTemplate\.exchange\(fcmRequestPath, HttpMethod\.POST,\s+'
                r'new HttpEntity<>\((.*), headers\), String\.class\);',
                r'ResponseEntity<Void> res = restClient.post().uri(fcmRequestPath)'
                r'\n\t\t\t\t\t.headers(h -> h.addAll(headers)).body(\1)'
                r'\n\t\t\t\t\t.retrieve().toBodilessEntity();',
                migrated,
            )
            if count != 1:
                raise ValueError(f'Unexpected push client in {path}')
        if migrated != source:
            path.write_text(migrated, encoding='utf-8')


def check_http(project, jar):
    log = project / 'startup.log'
    with log.open('w') as output, subprocess.Popen(
        ['java', '-jar', str(jar), '--server.address=127.0.0.1', '--server.port=0'],
        cwd=project, stdout=output, stderr=subprocess.STDOUT,
    ) as app:
        try:
            deadline = time.monotonic() + 90
            with log.open() as stream:
                port = None
                while app.poll() is None and time.monotonic() < deadline:
                    line = stream.readline()
                    if not line:
                        time.sleep(0.2)
                        continue
                    match = re.search(r'Tomcat started on port (\d+)', line)
                    if match:
                        port = match[1]
                    if port and 'Started EgovBootApplication' in line:
                        break
                else:
                    raise RuntimeError('Device API startup failed or timed out')
            url = f'http://127.0.0.1:{port}/dvc/selectDeviceInfoList.do'
            with urllib.request.urlopen(url, timeout=15) as response:
                result = json.load(response)
                if (response.status != 200 or result.get('resultState') != 'OK'
                        or not isinstance(result.get('deviceInfoList'), list)):
                    raise RuntimeError(f'Unexpected Device API response: {result}')
            print(f'{url}: HTTP 200, resultState=OK, deviceInfoList returned')
        except Exception:
            print(log.read_text())
            raise
        finally:
            app.terminate()
            try:
                app.wait(timeout=10)
            except subprocess.TimeoutExpired:
                app.kill()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('boot', choices=('4.1.4', '4.2.1'))
    parser.add_argument('zip_path', type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='deviceapi-') as work:
        project = Path(work)
        with ZipFile(args.zip_path) as template:
            template.extractall(project)
        generate_pom(project / 'pom.xml', args.boot)
        migrate_sources(project)
        subprocess.run(['mvn', '-B', '-ntp', 'verify'], cwd=project, check=True)
        jar = project / 'target' / f'{ARTIFACT}-1.0.0.jar'
        with ZipFile(jar) as archive:
            archive.getinfo(f'BOOT-INF/lib/spring-boot-{args.boot}.jar')
            archive.getinfo(f'BOOT-INF/lib/egovframe-rte-psl-dataaccess-{RUNTIME}.jar')
            with archive.open('BOOT-INF/classes/egovframework/hyb/EgovBootApplication.class') as main_class:
                if int.from_bytes(main_class.read(8)[6:], 'big') != 61:
                    raise RuntimeError('Expected Java 17 bytecode')
        check_http(project, jar)


if __name__ == '__main__':
    main()
