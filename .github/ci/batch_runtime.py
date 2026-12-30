"""Resolve the unreleased Batch 6 module without installing it in the user's repository."""
from pathlib import Path
from subprocess import run

RUNTIME = '5.1.0-spring7-SNAPSHOT'


def install_batch(work, boot, runtime, *, test=False):
    batch = runtime.resolve() / 'Batch'
    settings = work / 'settings.xml'
    settings.write_text('''<settings>
      <profiles><profile><id>runtime</id><repositories>
        <repository><id>central</id><url>https://repo.maven.apache.org/maven2/</url></repository>
        <repository><id>egovframe</id><url>https://maven.egovframe.go.kr/maven/</url></repository>
      </repositories></profile></profiles>
      <activeProfiles><activeProfile>runtime</activeProfile></activeProfiles>
    </settings>''', encoding='utf-8')
    maven = ['mvn', '-B', '-ntp', '-s', settings, f'-Dmaven.repo.local={work}/repo',
             f'-Dmaven.repo.local.tail={Path.home()}/.m2/repository', f'-Dboot.version={boot}']
    run([*maven, '-N', 'install'], cwd=batch, check=True, timeout=240)
    # The Batch suite runs once per platform in the generated-project job. The WAR job only consumes the JAR.
    goals = ['dependency:copy-dependencies', '-DincludeArtifactIds=spring-batch-core'] if test else ['-DskipTests']
    run([*maven, 'clean', 'install', *goals], cwd=batch / 'org.egovframe.rte.bat.core', check=True, timeout=480)
    return maven
