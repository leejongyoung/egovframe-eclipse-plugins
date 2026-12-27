# eGovFrame 개발환경 · 이전 포크 기록

`leejongyoung/egovframe-development` (GitHub ID 1433252893) · 2026-12-27 UTC 보관본

[소스 코드](https://github.com/leejongyoung/egovframe-eclipse-plugins/tree/legacy) · [통합 이슈](https://github.com/leejongyoung/egovframe-eclipse-plugins/issues/4) · [공식 PR 관제](https://github.com/leejongyoung/egovframe-eclipse-plugins/issues/2) · [체크섬](SHA256SUMS)

이슈 6건, 병합 PR 3건, 댓글 6건과 마일스톤 3개를 보존했습니다. 아래 번호와 상태는 **이전 포크 기준**입니다. 열람본의 일부 링크는 보관 위치로 연결되며 원문과 당시 URL은 [JSON](data/)에 남아 있습니다. 과거 공식 저장소의 PR 165·166은 접근할 수 없어 제출 당시 포크의 변경 내역을 참조하세요.

## 후속 작업

- [오류 처리와 HTTPS 점검](https://github.com/leejongyoung/egovframe-eclipse-plugins/issues/5) ← [PR 5](pulls/5.md), [이슈 2](issues/2.md), [이슈 4](issues/4.md)
- [RDT 독립 테스트 실행](https://github.com/leejongyoung/egovframe-eclipse-plugins/issues/6) ← [PR 6](pulls/6.md), [이슈 3](issues/3.md)

## 이슈

| 번호 | 제목 | 당시 상태 | 댓글 |
|---|---|---|---:|
| [#1](issues/1.md) | [build] codegen.model만 JavaSE-1.8, 나머지 21개 번들은 JavaSE-21 | 종료 | 2 |
| [#2](issues/2.md) | [config] 생성 프로젝트 URL http 하드코딩 5곳·update 사이트 확인 | 종료 | 1 |
| [#3](issues/3.md) | [test] rte.rdt 테스트가 실행 수단 없이 방치됨 | 열림 | 1 |
| [#4](issues/4.md) | [quality] printStackTrace 11곳·System.out 디버그 잔재 | 종료 | 1 |
| [#7](issues/7.md) | [infra] 포크 이슈에서 업스트림 PR 상태 자동 수집 | 종료 | 0 |
| [#8](issues/8.md) | [관제] egovframe-development 업스트림 PR 현황 | 열림 | 0 |

## PR

| 번호 | 제목 | 당시 상태 | 댓글 |
|---|---|---|---:|
| [#5](pulls/5.md) | fix: 플러그인 오류를 Error Log로 보내고 생성 프로젝트 URL에 https 사용 | 병합 | 0 |
| [#6](pulls/6.md) | test: RDT 모델·XML 테스트용 standalone Maven 빌드 추가 | 병합 | 0 |
| [#9](pulls/9.md) | ci: 포크 이슈에 업스트림 PR 관제 자동화 적용 | 병합 | 1 |

## 마일스톤

- 빌드·환경 정합 (open) · [#1](issues/1.md)
- 테스트 실행 복구 (open) · [#3](issues/3.md)
- 위생 정리 (open) · [#2](issues/2.md), [#4](issues/4.md)

[마일스톤 원본](data/milestones.json) · [라벨](data/labels.json) · [이슈·PR 본문](data/issues.json) · [댓글](data/comments.json) · [타임라인](data/issues/) · [PR 상세·diff](data/pulls/) · [이벤트](data/events.json) · [이전 관제 실행 결과](data/workflow-runs.json)

이슈 1의 REST 집계는 1이지만 댓글 API, 타임라인과 GraphQL 모두 댓글 2개를 반환해 두 원문을 보존했습니다.

## 코드 복원

커밋 150개, 브랜치 13개, 태그 13개입니다. 이전 work는 legacy에, 나머지 브랜치는 legacy/heads/ 아래 태그에, 태그는 legacy/tags/ 아래에 저장했습니다. PR 3건의 제출 커밋도 해당 브랜치와 일치합니다. [참조명·객체 ID 대응표](data/refs.json) · [전체 Git 객체 명세](data/objects.txt)

아래 명령은 비어 있는 새 디렉터리에 이전 참조를 복원합니다. 기록 브랜치 ZIP만으로는 전체 Git 이력이 복원되지 않습니다.

```sh
git init --bare -b work development.git
git -C development.git fetch --no-tags https://github.com/leejongyoung/egovframe-eclipse-plugins.git \
  'refs/heads/legacy:refs/heads/work' \
  'refs/tags/legacy/heads/*:refs/heads/*' \
  'refs/tags/legacy/tags/*:refs/tags/*'
git -C development.git fsck --full
```

## 과거 LFS 파일

브랜치·태그의 최종 트리에는 LFS 포인터가 없습니다. 이력 중 포인터 101개는 구 포크 LFS에서 모두 404였습니다. 원본 Git 객체에서 SHA-256과 크기가 일치하는 **62개**를 찾아 [일반 Git 파일](data/lfs/)로 따로 보존했습니다. [경로·크기·해시·복구 출처](data/lfs.json)의 blob 값이 있는 항목은 data/lfs/ 아래 SHA-256 이름의 파일입니다.

나머지 **39개**는 Eclipse 3.9.0 업데이트 사이트의 과거 바이너리입니다. 상위 포크도 404로 응답해 Git 포인터와 명세만 보존했습니다. 이 바이너리의 원본이 필요하면 SHA-256이 같은 배포본을 확보해야 합니다. 해당 중간 커밋: [c037fbda](https://github.com/leejongyoung/egovframe-eclipse-plugins/commit/c037fbda509cdf87f561ddf92e5692ff23ee07c5), [c6c15e65](https://github.com/leejongyoung/egovframe-eclipse-plugins/commit/c6c15e6532049290d2f13bc96fe9bda2d5fded90), [cc9d1200](https://github.com/leejongyoung/egovframe-eclipse-plugins/commit/cc9d1200f90c35ea789b9aaaabb798b975733b58).
