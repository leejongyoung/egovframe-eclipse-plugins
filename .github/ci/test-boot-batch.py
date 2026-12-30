"""Build bat-core and exercise CLI, Quartz and Web on generated DB and file projects."""
import argparse
import csv
from decimal import Decimal
from pathlib import Path
import re
from shutil import copyfile
from subprocess import PIPE, Popen, run, STDOUT
from time import monotonic, sleep
from urllib.parse import urlencode
from urllib.request import urlopen
from tempfile import TemporaryDirectory
import xml.etree.ElementTree as ET
from zipfile import ZipFile

from batch_runtime import install_batch, RUNTIME

BEANS = '{http://www.springframework.org/schema/beans}'
MAVEN = '{http://maven.apache.org/POM/4.0.0}'


def update_context(path):
    tree = ET.parse(path)
    root = tree.getroot()
    if path.name == 'context-batch-job-launcher.xml':
        # MapJobRegistry registers the jobs itself in Batch 6.
        registrar = next(bean for bean in root.findall(BEANS + 'bean')
                         if bean.get('class', '').endswith(('JobRegistrySmartInitializingSingleton',
                                                           'JobRegistryBeanPostProcessor')))
        root.remove(registrar)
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


def migrate_java(path):
    if path.name == 'EgovConfigJobLauncher.java':
        copyfile(Path(__file__).parent / 'batch' / path.name, path)
        return
    text = path.read_text(encoding='utf-8')
    if path.name == 'EgovBootApplication.java' and '@SpringBootApplication' in text:
        text = re.sub(r'import org.springframework.boot.autoconfigure.batch.BatchAutoConfiguration;\n'
                      r'|import org.springframework.batch.core.configuration.annotation.EnableBatchProcessing;\n'
                      r'|@EnableBatchProcessing\n|, exclude = BatchAutoConfiguration.class|^// .*\n', '', text, flags=re.M)
    if 'JobBuilderFactory' in text:
        # The 4.3.2 ZIPs predate constructor injection of the repository into the builders.
        text = text.replace('configuration.annotation.JobBuilderFactory;',
                            'job.builder.JobBuilder;\nimport org.springframework.batch.core.repository.JobRepository;')
        text = text.replace('configuration.annotation.StepBuilderFactory;', 'step.builder.StepBuilder;')
        text = text.replace('JobBuilderFactory jobBuilderFactory', 'JobRepository jobRepository')
        params = 'JobRepository jobRepository'
        if 'PlatformTransactionManager transactionManager' not in text:
            params += ', PlatformTransactionManager transactionManager'
            text = text.replace('import org.springframework.context.annotation.Bean;',
                                'import org.springframework.context.annotation.Bean;\n'
                                'import org.springframework.transaction.PlatformTransactionManager;')
        text = text.replace('StepBuilderFactory stepBuilderFactory', params)
        text = re.sub(r'jobBuilderFactory.get\((".*?")\)', r'new JobBuilder(\1, jobRepository)', text)
        text = re.sub(r'stepBuilderFactory.get\((".*?")\)', r'new StepBuilder(\1, jobRepository)', text)
        text = text.replace('\n\t\t\t\t.transactionManager(transactionManager)', '')
    if path.name == 'BatchRunController.java' and 'String getUniqueJobParameters' in text:
        text = text.replace('import java.util.Map;', 'import java.util.Map;\nimport java.util.Properties;')
        text = re.sub(r'\s*// EgovBatchRunner\(4\.3\.2\).*\n', '\n', text)
        text = text.replace('String getUniqueJobParameters', 'Properties getUniqueJobParameters')
        text = text.replace('String jobParameters =', 'Properties jobParameters =')
        text = re.sub(r'(return|jobParameters =) egovBatchRunner.addJobParameter\(jobParameters, ([^;]+);',
                      lambda m: f'jobParameters.setProperty({m[2]};' +
                      ('\n\t\treturn jobParameters;' if m[1] == 'return' else ''), text)
    text = re.sub(r'>chunk\(2(?:, transactionManager)?\)', '>chunk(2)\n\t\t\t\t.transactionManager(transactionManager)', text)
    text = text.replace('javax.persistence.', 'jakarta.persistence.').replace('Oracle10gDialect', 'OracleDialect')
    text = text.replace('getJobExecution().getJobId()', 'getJobExecution().getJobInstanceId()')
    text = text.replace('org.springframework.batch.item.', 'org.springframework.batch.infrastructure.item.')
    for group, classes in [('job', ('Job', 'JobExecution', 'JobExecutionException')),
                           ('job.parameters', ('JobParameters', 'JobParametersBuilder')),
                           ('step', ('Step', 'StepExecution'))]:
        for name in classes:
            text = text.replace(f'batch.core.{name};', f'batch.core.{group}.{name};')
    text = text.replace('configuration.JobLocator;', 'configuration.JobRegistry;')
    text = text.replace('JobLocator jobLocator', 'JobRegistry jobLocator').replace('JobLauncher;', 'JobOperator;')
    text = text.replace('JobLauncher jobLauncher', 'JobOperator jobLauncher')
    text = text.replace('jobLauncher.run(', 'jobLauncher.start(')
    path.write_text(text, encoding='utf-8')


def verify_batch_nature(pom_zip, boot, runtime, workspace, maven):
    # The batch nature contributes only a POM, not an application or a main class.
    run([*maven, 'clean', 'install'], cwd=runtime / 'Integration/org.egovframe.rte.itl.integration', check=True)
    project = workspace / 'batch-nature'
    with ZipFile(pom_zip) as archive:
        pom = Path(archive.extract('pom.xml', project))
    tree = ET.parse(pom)
    root = tree.getroot()
    parent = root.find(MAVEN + 'parent')
    parent.find(MAVEN + 'groupId').text = 'org.springframework.boot'
    parent.find(MAVEN + 'artifactId').text = 'spring-boot-starter-parent'
    parent.find(MAVEN + 'version').text = boot
    props = ET.SubElement(root, MAVEN + 'properties')
    ET.SubElement(props, MAVEN + 'maven.compiler.release').text = '17'
    for dep in root.find(MAVEN + 'dependencies'):
        if dep.findtext(MAVEN + 'groupId') == 'org.egovframe.rte':
            name = dep.findtext(MAVEN + 'artifactId')
            version = RUNTIME if name in ('egovframe-rte-bat-core', 'egovframe-rte-itl-integration') else '5.1.0'
            ET.SubElement(dep, MAVEN + 'version').text = version
    ET.register_namespace('', MAVEN[1:-1])
    tree.write(pom, encoding='utf-8', xml_declaration=True)
    run([*maven, 'verify', 'dependency:build-classpath', '-Dmdep.outputFile=classpath'], cwd=project, check=True)
    classpath = (project / 'classpath').read_text()
    for jar in (f'spring-boot-{boot}.jar', f'egovframe-rte-bat-core-{RUNTIME}.jar',
                f'egovframe-rte-itl-integration-{RUNTIME}.jar'):
        if jar not in classpath:
            raise ValueError(f'Missing batch nature dependency: {jar}')
    print(f'Batch nature {boot}: resolved standalone modules')


def generate(archive, boot, project, schema):
    with ZipFile(archive) as source:
        source.extractall(project)
    pom = project / 'pom.xml'
    tree = ET.parse(pom)
    root = tree.getroot()
    for key, value in {'groupId': 'org.example', 'artifactId': project.name, 'version': '1.0.0',
                       'name': project.name, 'url': 'https://example.org'}.items():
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
    for dep in list(deps):
        artifact = dep.find(MAVEN + 'artifactId')
        if artifact.text == 'spring-boot-starter-batch':
            # The projects wire the JDBC repository and scopes themselves.
            deps.remove(dep)
        elif artifact.text in ('org.egovframe.rte.bat.core', 'egovframe-rte-bat-core'):
            artifact.text = 'egovframe-rte-bat-core'
            bat = dep
        elif artifact.text in ('spring-boot-starter-web', 'spring-boot-starter-thymeleaf',
                                'spring-boot-starter-data-jpa'):
            exclusions = ET.SubElement(dep, MAVEN + 'exclusions')
            exclusion = ET.SubElement(exclusions, MAVEN + 'exclusion')
            ET.SubElement(exclusion, MAVEN + 'groupId').text = 'org.springframework.boot'
            ET.SubElement(exclusion, MAVEN + 'artifactId').text = 'spring-boot-starter-logging'
    ET.SubElement(bat, MAVEN + 'version').text = RUNTIME
    ET.register_namespace('', MAVEN[1:-1])
    tree.write(pom, encoding='utf-8', xml_declaration=True)
    src = project / 'src/main'
    for path in src.rglob('*.java'):
        migrate_java(path)
    for path in (src / 'resources/egovframework/batch').rglob('*.xml'):
        text = path.read_text(encoding='utf-8')
        text = text.replace('org.springframework.batch.item.', 'org.springframework.batch.infrastructure.item.')
        text = text.replace('org.springframework.batch.support.', 'org.springframework.batch.infrastructure.support.')
        path.write_text(text, encoding='utf-8')
        update_context(path)
    # Replace only the metadata tables in the disposable HSQL sample, never an existing database.
    ddl = src / 'resources/db/hsql/all_batch_ddl_hsql.sql'
    sql = ddl.read_text(encoding='utf-8')
    sql = sql[:sql.index('-- Spring Batch')] + schema + '\n' + sql[sql.index('-- 샘플 테이블'):]
    ddl.write_text(sql.replace('BATCH_JOB_SEQ', 'BATCH_JOB_INSTANCE_SEQ'), encoding='utf-8')


def web_checks(project, jar, kind):
    jobs = (['mybatisToDelimitedJob', 'mybatisToFixedLengthJob', 'jdbcToJdbcJob', 'myBatisToMybatisJob',
             'jpaPagingToJpaJob', 'jpaCursorToJpaJob'] if kind == 'db' else
            ['delimitedToDelimitedJob', 'fixedLengthToFixedLengthJob', 'fixedLengthToJdbcJob', 'fixedLengthToMybatisJob'])
    log = project / 'web.log'
    with log.open('w') as out, Popen(['java', '-jar', jar, '--server.address=127.0.0.1', '--server.port=0'],
                                   cwd=project, stdout=out, stderr=STDOUT) as server:
        try:
            deadline = monotonic() + 90
            with log.open() as lines:
                while server.poll() is None and monotonic() < deadline:
                    line = lines.readline()
                    if not line:
                        sleep(0.2)
                        continue
                    port = re.search(r'Tomcat started on port (\d+)', line)
                    if port:
                        break
                else:
                    raise RuntimeError('Batch Web did not start')
            base = f'http://127.0.0.1:{port[1]}'
            with urlopen(base + '/', timeout=30) as response:
                choices = re.findall(r'name="jobName" value="([^"]+)"', response.read().decode())
            if sorted(choices) != sorted(jobs):
                raise ValueError(f'Unexpected Web job list: {choices}')
            for job in ['not-registered', *jobs]:
                with urlopen(base + '/batchRun.do', urlencode({'jobName': job}).encode(), timeout=45) as response:
                    result = response.read().decode()
                if job == 'not-registered':
                    if '실행할 수 없는 Job' not in result or 'COMPLETED' in result:
                        raise ValueError('Unregistered job was not rejected')
                    continue
                counts = re.findall(r'<td [^>]*align="center"[^>]*>([^<]*)</td>', result)
                if (f'>{job}</td>' not in result or result.count('>COMPLETED</td>') != 2
                        or counts[2:4] != ['4', '4'] or counts[4:8] != ['0'] * 4):
                    raise ValueError(f'{job}: unexpected job/step result: {counts}')
                print(f'Web {job}: COMPLETED, 4 reads, 4 writes')
        except Exception:
            print(log.read_text())
            raise
        finally:
            server.terminate()
            server.wait(timeout=30)


def verify(project, kind, mode, boot, maven):
    run([*maven, 'verify'], cwd=project, check=True)
    jar = project / f'target/{project.name}-1.0.0.jar'
    with ZipFile(jar) as artifact:
        artifact.getinfo(f'BOOT-INF/lib/spring-boot-{boot}.jar')
        artifact.getinfo(f'BOOT-INF/lib/egovframe-rte-bat-core-{RUNTIME}.jar')
        with artifact.open('BOOT-INF/classes/egovframework/example/EgovBootApplication.class') as main:
            if int.from_bytes(main.read(8)[6:], 'big') != 61:
                raise ValueError('Expected Java 17 bytecode')
    csv_job = 'mybatisToDelimitedJob' if kind == 'db' else 'delimitedToDelimitedJob'
    if mode == 'commandline':
        for job in (['jdbcToJdbcJob', csv_job] if kind == 'db' else [csv_job]):
            run(['java', '-jar', jar, '/egovframework/batch/context-commandline.xml', job],
                cwd=project, check=True, timeout=90)
    elif mode == 'scheduler':
        result = run(['java', '-jar', jar], cwd=project, stdout=PIPE, stderr=STDOUT, text=True, timeout=90)
        print(result.stdout)
        result.check_returncode()
        fired = result.stdout.count(f'Quartz trigger firing with Spring Batch jobName={csv_job}')
        completed = [line for line in result.stdout.splitlines()
                     if f'name={csv_job}]' in line and 'status: [COMPLETED]' in line]
        if fired < 2 or len(completed) != fired:
            raise ValueError(f'Quartz: {len(completed)} completions for {fired} triggers')
    else:
        web_checks(project, jar, kind)
    folder = 'outputs' if mode == 'web' else 'test-outputs'
    with (project / 'target' / folder / 'csvOutput.csv').open(encoding='utf-8', newline='') as output:
        rows = [(name, Decimal(credit)) for name, credit in csv.reader(output)]
    credits = [100050] * 4 if kind == 'db' else [10, 20, 30, 40]
    expected = [(f'customer{i}', value + 5) for i, value in enumerate(credits, 1)]
    if rows != expected:
        raise SystemExit(f'{kind}: expected {expected}, got {rows}')
    print(f'{project.name} {boot}: verified four credits')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('boot', choices=['4.1.4', '4.2.1'])
    parser.add_argument('runtime', type=Path)
    parser.add_argument('--archives', type=Path, help='Use release ZIPs instead of Eclipse wizard inputs')
    parser.add_argument('--output', type=Path, help='Keep generated projects and verified JARs in a new directory')
    parser.add_argument('--modes', nargs='+', choices=['commandline', 'scheduler', 'web'],
                        default=['commandline', 'scheduler', 'web'])
    args = parser.parse_args()
    boot = args.boot
    runtime = args.runtime.resolve()
    with TemporaryDirectory() as temp:
        workspace = Path(temp)
        projects = workspace
        if args.output:
            projects = args.output.resolve()
            projects.mkdir()
        maven = install_batch(workspace, boot, runtime, test=True)
        if not args.archives:
            verify_batch_nature(Path('egovframework.bdev.imp.batchnature/examples/pomFile.zip'),
                                boot, runtime, workspace, maven)
        archives = args.archives or Path('egovframework.bdev.imp.ide/examples')
        module = runtime / 'Batch/org.egovframe.rte.bat.core'
        batch_core, = (module / 'target/dependency').glob('spring-batch-core-6.*.jar')
        with ZipFile(batch_core) as library:
            schema = library.read('org/springframework/batch/core/schema-hsqldb.sql').decode()
        for mode in args.modes:
            for kind in ('db', 'file'):
                project = projects / f'{kind}-{mode}'
                archive = archives / f'egovframe-boot-batch-{project.name}.zip'
                generate(archive, boot, project, schema)
                verify(project, kind, mode, boot, maven)
