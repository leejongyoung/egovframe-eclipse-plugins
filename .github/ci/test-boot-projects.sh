#!/usr/bin/env bash
set -euo pipefail
boot=${1:?Specify the Spring Boot version}
plugin=$PWD/egovframework.boot.dev.imp.ide
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
for kind in core web; do (
  cd "$work"
  unzip -q "$plugin/examples/egovframe-boot-$kind.zip" -d "$kind"
  cd "$kind"
  cmp pom.xml "$plugin/src/egovframework/boot/dev/imp/ide/wizards/examples/pom-boot-web.xml"
  sed -e 's/###GROUP_ID###/org.example/g' -e "s/###ARTIFACT_ID###/sample-$kind/g" \
      -e 's/###VERSION###/1.0.0/g' -e "s/###NAME###/sample-$kind/g" \
      -e 's|###URL###|http://www.egovframe.go.kr|g' -e "s|<version>4.2.1</version>|<version>$boot</version>|" \
      pom.xml > generated.xml
  mv generated.xml pom.xml
  mvn -B -ntp verify
  jar=target/sample-$kind-1.0.0.jar
  unzip -Z1 "$jar" > entries
  grep -Fx "BOOT-INF/lib/spring-boot-$boot.jar" entries
  grep -E '^BOOT-INF/lib/spring-core-7\.' entries
  if grep -E '^BOOT-INF/lib/spring-[a-z-]+-6\.' entries; then exit 1; fi
  javap -verbose target/classes/egovframework/example/EgovBootApplication.class | grep 'major version: 61'
  java -jar "$jar" --server.address=127.0.0.1 --server.port=0 > server.log 2>&1 &
  pid=$!
  trap 'status=$?; kill "$pid" 2>/dev/null || :; wait "$pid" || :; if ((status)); then cat server.log; fi' EXIT
  for ((i=0; i<90; i++)); do
    kill -0 "$pid"
    port=$(sed -nE 's/.*Tomcat started on port ([0-9]+).*/\1/p' server.log)
    [[ -n $port ]] && break
    sleep 1
  done
  base=http://127.0.0.1:${port:?Missing Tomcat port}
  # Tomcat can accept connections before Spring publishes ApplicationReadyEvent.
  curl -fsS --retry 5 --retry-delay 1 --max-time 10 "$base/actuator/health/readiness" -o readiness.json
  grep -F '"status":"UP"' readiness.json
  curl -fsS --max-time 15 "$base/actuator/health" | grep -F '"status":"UP"'
  if [[ $kind == web ]]; then
    curl -fsS --max-time 15 "$base/" > list.html
    grep -Eq 'SAMPLE-[0-9]{5}' list.html
    curl -fsS --max-time 15 -d 'pageIndex=2' "$base/egovSampleList.do" > next.html
    grep -Eq 'SAMPLE-[0-9]{5}' next.html
    if cmp -s <(grep -oE 'SAMPLE-[0-9]{5}' list.html) <(grep -oE 'SAMPLE-[0-9]{5}' next.html); then exit 1; fi
  fi
  echo "$kind $boot HTTP checks passed"
); done
