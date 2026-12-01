# Image Monitor 개발 인수인계

현재 배포판은 **0.5.0-alpha.100**이다. 마지막 사용자 Windows 결과는 **alpha.99 통과**, alpha.100은 **Windows 결과 대기**다. 새 세션의 첫 작업은 아래 시험 기준과 새 TXT를 대조하는 것이다. [alpha.100 시험 ZIP](https://raw.githubusercontent.com/dropboxqfml-code/codex/artifacts/image-monitor-native-probe-20261114/downloads/image-monitor-windows-test-0.5.0-alpha.100.zip)

## 어디서 이어갈지

- 저장소 `dropboxqfml-code/codex`의 브랜치 `artifacts/image-monitor-native-probe-20261114`에서 작업한다. 프로젝트는 `image-monitor/`, 버전별 Windows ZIP은 저장소 루트의 `downloads/`에 있다. [배포 목록](../../downloads/README.md)
- 먼저 이 문서의 **alpha.100 시험과 새 세션의 첫 작업**을 읽고, 첨부 TXT의 버전과 마지막 `RESULT`를 대조한다. 초기 요구사항은 [전체 구조 설계](program-design.ko.md), 버전별 완료 기준은 [5단계 개발 계획](development-roadmap.ko.md), 상세 수치와 시험 범위는 [검증 기록](validation.md)에 있다.
- 이 세션의 시작점은 alpha.39 커밋 `347640cd00b06085578dadcdb01cf188241598bc`였다. alpha.98 동작을 재현할 기준 커밋은 `8a7bba80c055275a36e53e53f221814d1a51df4f`다. [이전 인계서](../../downloads/IMAGE_MONITOR_HANDOFF_alpha39_ko.txt)

## 유지할 사용자 요구사항

1. 브라우저(Chrome·Edge) → 갤러리(ID·목록 주소·최근 목록) → 검색 범위와 키워드 → 조사 기간 → 시작 순서다. 범위는 제목+내용·제목·내용·글쓴이 네 가지이며 기본값은 제목+내용이다.
2. 기본은 ‘지금부터 새 글만’이다. 게시글 본문의 **원래 작성 시각**으로 판정한다. 한국 시간 기준 ‘지정 기간만’과 ‘지정일부터 계속’도 제공한다. 같은 감시는 최초 시작점과 확인 위치에서 재개한다. ‘이번 실행 후 작성된 글만’은 실행 때마다 시작점을 새로 잡는 별도 옵션이다.
3. 본문에 삽입된 일반 이미지를 저장한다. 광고·디시콘·댓글 이미지·유튜브 등 외부 콘텐츠와 **다른 게시글 링크가 생성한 미리보기**는 제외한다. 저장할 이미지가 없는 글도 처리 결과를 기록한다.
4. 최종 파일명은 브라우저의 ‘이미지를 다른 이름으로 저장’ 제안명과 확장자를 보존한다. 하단 첨부명은 이 이름과 다를 수 있다. 같은 이름의 서로 다른 이미지가 덮어써지지 않아야 한다. 설정 기반 수집은 글 폴더 아래 `image-<본문 순번>/원래 이름`을 사용한다. 백그라운드 저장을 확대할 때는 실제 우클릭 이름·내용과 대조한다.

## 지금까지 구현하고 확인한 일

| 구간 | 구현과 확인 근거 |
| --- | --- |
| 초기 버전~alpha.39 | 한 글의 네이티브 우클릭 저장에서 단일 갤러리 감시, SQLite 대기열, 재개, 여러 쪽 목록 확인으로 확장했다. alpha.39 사용자 목록 시험에서 3쪽의 순서가 뒤섞여도 신규 후보 39건을 등록하고 미확인 구간을 남겼다. |
| alpha.40~54 | 갤러리·검색어·기간을 설정 화면과 수집기에 연결했다. 새 글 후보의 본문과 이미지 응답을 기록하고, 응답 파일명으로 저장하거나 제안명이 불명확한 이미지를 우클릭 복구할 수 있게 했다. 여러 글 수집·연속 감시·삭제된 글 처리·링크 카드 제외를 추가했다. |
| alpha.55~73 | 후속 검색 쪽, 미확인 구간의 위치·겹침, 본문 보류 재시도, 새 글 전용 실행과 첫 저장 시 종료를 연결했다. 실사이트 Chrome에서 저장 파일의 이름과 본문 응답 해시를 대조했다. 시작 전 요약, 빈 키워드 안내, 최근 갤러리 선택과 표시명 복원을 사용자 화면에서 확인했다. |
| alpha.74~81 | 새 후보와 오래 기다린 후보에 처리 차례를 배분하고 적체 증감, 최장 대기, 첫 쪽 재확인 간격을 기록했다. Windows alpha.76의 열 회차에서 본문 30건·저장 29장, 대기 354→333건이었다. 이후 감시 중 구간 조사, 느린 본문 뒤 최신 목록 복귀, 본문 구조 재판독을 추가했다. |
| alpha.82~92 | 응답 누락·디스크 부족·프로세스 강제 종료 후 파일 단위 재개를 시험했다. Windows 시험에서 10장 중 6장을 보존·재검증하고 4장만 추가 저장했다. 원문 삭제, 이미지 서버 대기, 보류된 링크 카드 제외, 전경 이탈 복구를 다뤘다. Windows Chrome·Edge 각각 로컬 시험 이미지 두 장의 실제 우클릭 저장본과 백그라운드 저장본에서 이름·SHA-256이 일치했다. |
| alpha.93~95 | 수동 Win+L 시험에서 잠금을 관찰하지 못한 기록을 남겼고, 현재 세션의 Windows 잠금·해제 알림을 연결했다. alpha.95 사용자 시험은 프로그램이 잠금을 요청한 경우에 통과했다. 첫 파일을 보존하고 해제 후 남은 두 장만 저장했다. |
| alpha.96~97 | 서로 다른 글을 한 브라우저에서 최대 세 건 복구한다. Windows에서 네 글을 3+1건으로 처리했고 기존 파일을 보존했다. 두 검색에 이미 보류돼 있던 이미지가 일치하면 함께 완료한다. alpha.97에서는 겹친 17·20번 글에 두 검색의 발견 기록 네 건이 남았고, 우클릭은 글마다 한 번이었다. |
| alpha.98~99 | 첫 검색에서 저장을 마친 뒤 다른 검색어가 같은 글을 발견하는 경로를 추가했다. 브라우저 종류·버전, 원문·본문 이미지 정보, 확인한 파일명, 현재 응답과 디스크 파일의 SHA-256을 대조한다. alpha.98 ZIP 로컬 회귀는 213건 통과·3건 건너뜀이다. alpha.98 Windows에서는 첫 복구가 중단됐다. alpha.99에서 저장 창 준비 대기와 중단 진단을 보강했고, 사용자 Windows에서 정상 재사용 세 장을 확인했다. |
| alpha.100 | 같은 주소의 응답 내용 변경·저장 파일 누락 등 기존 파일 재사용 보류 사유를 표시한다. Windows 시험을 두 사례로 확장했다. 실제 PC 결과는 다음 세션에서 확인한다. |

표에서 실사이트로 명시한 결과와 Windows의 로컬 시험 게시글 결과는 시험 대상이 다르다. 특히 Chrome·Edge의 로컬 이미지 이름 일치만으로 모든 갤러리 이미지의 실사이트 일치를 보장할 수 없다.

## 코드와 데이터

| 작업 | 시작할 파일 |
| --- | --- |
| 시작 화면, 검색 조건·기간, SQLite, 후보 본문 처리 | [설정 화면](../src/image_monitor/search_setup_ui.py), [설정 기반 수집](../src/image_monitor/configured_search.py) |
| 새 글 감시, 공통 요청 간격·서버 대기, 구간 재개 | [감시 실행기](../src/image_monitor/search_monitor.py), [미확인 구간](../src/image_monitor/search_gap.py) |
| 본문 이미지 선별, 응답 바이트와 파일 검증 | [본문 검사](../src/image_monitor/dcinside.py), [응답 관찰](../src/image_monitor/image_responses.py), [파일 저장](../src/image_monitor/recorded_save.py) |
| 저장명 보류, 실제 메뉴·저장 창, Windows 인수 | [보류 복구](../src/image_monitor/name_recovery.py), [본문 우클릭](../src/image_monitor/native_body.py), [Windows UI](../src/image_monitor/native_ui.py), [현재 시험](../tests/test_late_name_reuse.py) |

일반 실행 진입점은 `START_IMAGE_MONITOR.cmd`다. 설정 기반 작업 기록은 `%LOCALAPPDATA%\ImageMonitorSearch\search-profiles.sqlite`, 파일은 같은 폴더의 `saved-images` 아래에 있다. 과거 버전의 자료는 보존한다. 현재 Windows 인수 시험은 임시 DB와 로컬 시험 글을 사용한다. 이전 버전 파일에 우클릭 이름 확인 근거를 소급해 부여하지 않는다.

## alpha.100 시험과 새 세션의 첫 작업

1. **alpha.98의 실제 중단 지점.** 사용자 TXT `WINDOWS_TEST_RESULT-2488-17817.txt`에서 첫 검색의 이미지 세 장이 보류됐고 첫 복구는 `saved_files=2`, `recovery_failed`, `stage=native_dialog`로 중단됐다. 전체 시험은 15.43초였다. 실패 당시 네이티브 하위 단계와 예외 상세는 pytest 출력에서 생략됐다. 정확한 원인은 미확정이다. 두 번째 검색의 파일 재사용 단계에는 도달하지 않았다.
2. **alpha.99 인수 완료.** 사용자 TXT `WINDOWS_TEST_RESULT-3931-17253.txt`에서 첫 검색의 우클릭·저장 각 3회, 다음 검색의 재사용 3장·추가 저장 및 보류 각 0장, 발견 기록 6건과 기존 파일 보존을 확인했다. Windows Chrome의 로컬 시험 결과는 23.50초, 1 passed였다.
3. **alpha.100 인수 대기.** ZIP의 `TEST_BATCH_NAME_RECOVERY.cmd`를 한 번 실행하면 `response`와 `missing` 두 시험이 진행된다. 같은 주소의 PNG 응답만 변경하거나 임시 PNG 파일만 제거한다. 각 경우 첫 검색은 세 장을 우클릭·저장하고, 두 번째 검색은 기존 두 장만 재사용하고 추가 저장 0장·보류 1장이어야 한다. TXT의 `hold_reasons`에는 각각 `response_changed` 또는 `saved_file_missing` 한 건이 남아야 한다. 성공 표시는 `2 passed`와 `RESULT: LATE_NAME_REUSE_HOLDS`다.
4. **새 TXT 처리 순서.** 버전과 두 case, 마지막 RESULT를 확인한다. 실패하면 해당 case의 마지막 phase, 글·이미지 순번, 네이티브 단계, 우클릭 목록, 파일 상태와 보류 사유를 대조해 재현한다. 통과하면 검증 기록과 이 문서를 갱신하고 다음 단일 갤러리 인수 과제를 진행한다. 우선순위는 지정 기간 조사를 중단 후 재개했을 때 종료일 경계와 남은 후보 처리가 함께 완료되는지 확인하는 것이다.
5. **이후 로드맵.** 지정 기간 전체의 탐색 완료와 ‘지정일부터 계속’에서 과거 조사·새 글 감시가 함께 재시작되는 경우를 인수한다. 단일 갤러리 장시간 운용과 공통 장애 뒤 한 건으로 회복하는 동작, Edge 실사이트 파일명·재시작 검증, 다중 갤러리 설정·용량 관리·실패 내보내기·갤러리 ID 변경은 계속 추적한다. 지원 환경별 최종 파일·메타데이터·재시작 상태를 확인한 뒤 베타·정식 단계를 판정한다.

새 세션에 전달할 문장 — **“dropboxqfml-code/codex의 artifacts/image-monitor-native-probe-20261114 브랜치에서 image-monitor/docs/session-handoff.ko.md를 먼저 읽고, 첨부한 최신 Windows TXT를 대조해 이어서 개발해.”**

배포는 버전 파일을 갱신한 뒤 `scripts/build_windows_bundle.py --version <버전>`으로 만든 ZIP을 사용한다. 새 파일은 빌드 전 Git에 추가한다. ZIP을 새 폴더에 풀어 시험하고, 브랜치에 반영한 ZIP과 다운로드한 파일이 같은지 확인한다. 사용자에게는 Windows ZIP 링크와 필요한 CMD 이름을 안내하며 한국어 시험 지침은 ZIP 안에 한 부 둔다.
