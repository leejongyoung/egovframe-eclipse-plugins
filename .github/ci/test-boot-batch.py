"""Run the generated command line jobs against a pinned, unpublished Batch 6 candidate."""
import csv
from decimal import Decimal
from pathlib import Path
from subprocess import run
import sys
from tempfile import TemporaryDirectory
import xml.etree.ElementTree as ET
from zipfile import ZipFile

BEANS = '{http://www.springframework.org/schema/beans}'
MAVEN = '{http://maven.apache.org/POM/4.0.0}'


def update_context(path):
    tree = ET.parse(path)
    root = tree.getroot()
    if path.name == 'context-batch-job-launcher.xml':
        # MapJobRegistry registers the jobs itself in Batch 6.
        registrar = 'org.springframework.batch.core.configuration.support.JobRegistrySmartInitializingSingleton'
        root.remove(root.find(f"{BEANS}bean[@class='{registrar}']"))
        # JobOperator is now a JobLauncher, JobRepository is a JobExplorer.
        for name, target in [('jobLauncher', 'jobOperator'), ('jobExplorer', 'jobRepository')]:
            root.remove(root.find(f"{BEANS}bean[@id='{name}']"))
            ET.SubElement(root, BEANS + 'alias', name=target, alias=name)
            operator = root.find(f"{BEANS}bean[@id='jobOperator']")
            operator.remove(operator.find(f"{BEANS}property[@name='{name}']"))
    constructors = {
        'JdbcCursorItemReader': ['dataSource', 'sql', 'rowMapper'],
        'FlatFileItemReader': ['resource', 'lineMapper'],
        'FlatFileItemWriter': ['resource', 'lineAggregator'],
    }
    for bean in root.iter(BEANS + 'bean'):
        class_name = bean.get('class', '').split('.')[-1]
        for index, name in enumerate(constructors.get(class_name, [])):
            prop = bean.find(f"{BEANS}property[@name='{name}']")
            prop.tag = BEANS + 'constructor-arg'
            del prop.attrib['name']
            prop.set('index', str(index))
    tree.write(path, encoding='utf-8', xml_declaration=True)


def generate(kind, boot, project):
    archive = Path('egovframework.bdev.imp.ide/examples') / f'egovframe-boot-batch-{kind}-commandline.zip'
    with ZipFile(archive) as source:
        source.extractall(project)
    pom = project / 'pom.xml'
    tree = ET.parse(pom)
    root = tree.getroot()
    for key, value in {'groupId': 'org.example', 'artifactId': kind, 'version': '1.0.0',
                       'name': kind, 'url': 'https://example.org'}.items():
        root.find(MAVEN + key).text = value
    parent = root.find(MAVEN + 'parent')
    parent.find(MAVEN + 'groupId').text = 'org.springframework.boot'
    parent.find(MAVEN + 'artifactId').text = 'spring-boot-starter-parent'
    parent.find(MAVEN + 'version').text = boot
    props = ET.SubElement(root, MAVEN + 'properties')
    ET.SubElement(props, MAVEN + 'maven.compiler.release').text = '17'
    central = ET.Element(MAVEN + 'repository')
    ET.SubElement(central, MAVEN + 'id').text = 'central'
    ET.SubElement(central, MAVEN + 'url').text = 'https://repo.maven.apache.org/maven2/'
    root.find(MAVEN + 'repositories').insert(0, central)
    deps = root.find(MAVEN + 'dependencies')
    bat = deps.find(f"{MAVEN}dependency[{MAVEN}artifactId='egovframe-rte-bat-core']")
    bat.find(MAVEN + 'artifactId').text = 'batch-data-integration-candidate'
    ET.SubElement(bat, MAVEN + 'version').text = '1.0-SNAPSHOT'
    # The candidate does not transitively supply the EgovMap type alias.
    data = ET.SubElement(deps, MAVEN + 'dependency')
    ET.SubElement(data, MAVEN + 'groupId').text = 'org.egovframe.rte'
    ET.SubElement(data, MAVEN + 'artifactId').text = 'egovframe-rte-psl-dataaccess'
    ET.SubElement(data, MAVEN + 'version').text = '5.1.0'
    exclusions = bat.find(MAVEN + 'exclusions')
    exclusions.clear()
    exclusion = ET.SubElement(exclusions, MAVEN + 'exclusion')
    ET.SubElement(exclusion, MAVEN + 'groupId').text = 'org.springframework.boot'
    ET.SubElement(exclusion, MAVEN + 'artifactId').text = 'spring-boot-starter-logging'
    ET.register_namespace('', MAVEN[1:-1])
    tree.write(pom, encoding='utf-8', xml_declaration=True)
    src = project / 'src/main'
    for path in [*src.rglob('*.java'), *(src / 'resources/egovframework/batch').rglob('*.xml')]:
        text = path.read_text(encoding='utf-8')
        text = text.replace('org.springframework.batch.item.', 'org.springframework.batch.infrastructure.item.')
        text = text.replace('org.springframework.batch.support.', 'org.springframework.batch.infrastructure.support.')
        path.write_text(text, encoding='utf-8')
        if path.suffix == '.xml':
            update_context(path)
    ddl = src / 'resources/db/hsql/all_batch_ddl_hsql.sql'
    ddl.write_text(ddl.read_text(encoding='utf-8').replace('BATCH_JOB_SEQ', 'BATCH_JOB_INSTANCE_SEQ'), encoding='utf-8')


def verify(project, kind, boot, maven):
    run([*maven, 'verify'], cwd=project, check=True)
    jar = project / f'target/{kind}-1.0.0.jar'
    with ZipFile(jar) as artifact:
        artifact.getinfo(f'BOOT-INF/lib/spring-boot-{boot}.jar')
    jobs = ['jdbcToJdbcJob', 'mybatisToDelimitedJob'] if kind == 'db' else ['delimitedToDelimitedJob']
    for job in jobs:
        run(['java', '-jar', jar, '/egovframework/batch/context-commandline.xml', job],
            cwd=project, check=True, timeout=90)
    with (project / 'target/test-outputs/csvOutput.csv').open(encoding='utf-8', newline='') as output:
        rows = [(name, Decimal(credit)) for name, credit in csv.reader(output)]
    credits = [100050] * 4 if kind == 'db' else [10, 20, 30, 40]
    expected = [(f'customer{i}', value + 5) for i, value in enumerate(credits, 1)]
    if rows != expected:
        raise SystemExit(f'{kind}: expected {expected}, got {rows}')
    print(f'{kind} {boot}: verified four credits')


if __name__ == '__main__':
    boot, runtime = sys.argv[1:]
    candidate = Path(runtime).resolve() / 'Batch/spring7'
    with TemporaryDirectory() as temp:
        workspace = Path(temp)
        # Isolate the unpublished snapshot by Boot version. The runtime's own
        # PostgreSQL tests run in its repository, not in the generated HSQL jobs.
        maven = ['mvn', '-B', '-ntp', f'-Dmaven.repo.local={workspace}/repo', f'-Dboot.version={boot}']
        run([*maven, '-DskipTests', 'clean', 'install'], cwd=candidate, check=True)
        for kind in ('db', 'file'):
            generate(kind, boot, workspace / kind)
            verify(workspace / kind, kind, boot, maven)
