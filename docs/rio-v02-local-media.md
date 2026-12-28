# Rio v0.2 — 승인형 로컬 미디어 플러그인

이 기능은 기본으로 꺼져 있다. Linux의 분리형 Core/운영자 Bridge에서만
**명시적으로 `--themis --local-media`**를 준 경우에 등록된다. 독립 검수에서
합성 정책과 일회용 상태 디렉터리·소켓을 마련한 뒤 옵션을 확인할 소스 진입점은
**`python3 -m core.execution.bridge --themis --local-media`**이며 `--local-media`만 주면
거절한다. 이 명령을 운영 호스트에서 직접 실행하거나 운영 서비스를 재구성하지 않는다.
보호 런처 `rio-themis.py bridge`는 기존처럼 내부에서
`--themis`만 넘기고 **`--local-media` 옵션을 받지 않는다**. 따라서 보호 런처로 시작한
기본 Bridge에는 미디어가 등록되지 않는다. `rio-themis.py console --text-only`는 연결된
Bridge의 승인·실행 경로를 사용하는 콘솔이지 등록 진입점이 아니다. 서비스 파일·설치
도구·계정/소켓 권한은 바꾸지 않는다. [독립 Core의 stdio 경로](standalone-core.md)
(Windows/POSIX)와 일반 채팅·기존 실행기는 이 기능을 제공하지 않는다.

## 허용된 파일 대상

운영자 계정이 Bridge의 **이미 격리된 상태 디렉터리** 안에 합성 파일을 준비한다.
파일 탐색·업로드·가져오기 API는 없다. 절대/상대 경로, 파일명, 자막 본문, 미디어 바이트는
채팅/요청에 붙여 넣지 않는다. 아래 디렉터리는 브리지 상태 루트 아래 상대 위치다.

```text
local-media/<project-binding>/<session-id>/<slot-id>.wav
local-media/<project-binding>/<session-id>/<slot-id>.bmp
local-media/<project-binding>/<session-id>/<slot-id>.srt
```

- `project-binding`: Core와 Bridge가 공유하는 `RIO_PROJECT_ID`를 JSON 문자열로 인코딩한
  바이트(따옴표 포함, 개행 없음)의 SHA-256. 예: `printf '%s' '"test-media"' | sha256sum`.
- `session-id`: 실행 Core가 이미 발급한 현재 세션의 32자리 소문자 16진수. 기존
  `session.open`이 이 값을 돌려준다. `slot-id`: 운영자가 정하는 32자리 소문자 16진수.
- 모든 하위 디렉터리는 운영자 소유 `0700`, 파일은 운영자 소유 `0600` 일반 파일로
  준비한다. 심볼릭 링크·하드 링크·FIFO·그룹/다른 사용자에 공개된 파일이나 디렉터리는
  허용하지 않는다. 원본이 아니라 합성 파일/운영자가 직접 승인 대상으로 준비한 로컬
  복제물을 넣는다. 승인용 SHA-256은 여기에 넣은 정확한 바이트로 로컬에서 계산한다.
- 로컬 명령과 승인 기록에는 작업 종류, 프로젝트/세션, 불투명 ID, 해시, 구조화한
  측정치만 남는다. 홈/프로젝트 실제 경로, 자막 문구, 오디오 샘플열, 픽셀열은 전달하거나
  로그에 적지 않는다. 명령·결과는 일반 대화 기록, 작업기억 outbox, 모델, TTS로 보내지
  않는다. 이 보장은 전용 명령 경로에 대한 것이며, 일반 채팅에 파일을 붙이는 기능은 아니다.

## 텍스트 콘솔에서 요청하기

분리형 실행 Core에 연결한 **텍스트 콘솔**에서 한 줄씩 요청한다. 쉼표, 꺾쇠, 탭,
추가 설명은 넣지 않는다.

| 명령 | 실제 처리 / 제한 |
| --- | --- |
| `/local-media audio SLOT SHA256` | RIFF PCM 16비트 LE, 1–2채널, 8–96 kHz, 최대 30초 및 12 MiB. 프레임·길이(ms 내림), 채널 및 레이트, 절대 피크·RMS(정수 내림), 최대치 샘플과 0 샘플 수를 계산한다. 음량 설정에 쓰는 분석이며 음성 인식·클리핑 원인 진단·물리 재생이 아니다. |
| `/local-media screen SLOT SHA256` | BITMAPINFOHEADER의 비압축 RGB24 BMP, 최대 2048×2048 및 13 MiB. 화면 좌측 위 픽셀을 배경으로 삼아 다른 픽셀 수 및 외곽 사각형을 구한다(우/하단 좌표 제외, 균일하면 경계 0). 캡처·OCR·번역·PNG/JPG 디코딩은 하지 않는다. |
| `/local-media repair SLOT SHA256` | UTF-8 SRT(선택적 BOM, 일관된 LF 또는 CRLF), 최대 1 MiB·4096 큐. 시작 시각이 증가하고 각 큐가 양수 길이인 파일만 처리한다. 겹치는 앞 큐의 끝을 바로 다음 시작까지 줄인다. 같은 시작/역순/잘못된 시각/비표준 타임라인은 거부한다. 번호·시작·자막 줄·공백·순서·개행 보존. 맞닿음은 겹침이 아니다. |
| `/local-media verify COPY_ID` | 같은 프로젝트와 세션의 **이전에 성공이 확인된** SRT 사본을 새로 읽는다. 저장한 출력 SHA-256, 큐 개수, 유효한 시간 및 겹침 0을 대조한다. 파일을 고치거나 다시 만들지 않는다. |

1. 처음에 Core는 `USER_APPROVAL_REQUIRED`와 요청 ID만 받는다. 운영자 디케나
   기존 `/approvals` → `/approve ID` → `/confirm 코드`에서 대상 ID, 명령 종류,
   프로젝트/세션, 입력 해시 또는 사본 ID를 확인한다. 각각 이번 요청 1회만 승인할 수
   있다. 거절·만료·철회 뒤에는 실행하지 않는다. `/cancel 작업ID`는 디케 미사용 승인을
   철회한다. 이미 승인 소비가 먼저 일어났다면 취소를 확언하지 않는다. 승인 대기 요청을
   수정하는 것은 기존 요청 철회이며, 새 입력은 새 명령으로 별도 제출한다.
2. 처리 뒤 `/resume 작업ID`로 저장한 동일 요청 결과를 읽어 작업 응답을 마무리한다.
   `/tasks [작업ID]`는 미확정 로컬 미디어 작업의 현재 승인/결과를 같은 호출 ID로
   읽기만 한다. 조회 시점의 미사용 승인만 `/approve`를 안내한다. 재접속 중 과거
   승인 안내를 읽어도 새 승인을 요청하지 않는다. 승인 소비 뒤
   결과 미확정 또는 조회 실패이면 중립적으로 안내하며, 결과를 확정하거나 원장에
   반영하는 동작은 아니다. 작업 상태(`UNKNOWN` 등)는 `/resume` 전까지 그대로일 수
   있다. `/resume`의 첫 응답이 기존 결과를 표시하는 단계라면 후속 결과 줄을 확인한다.
   기존 IPC `tool.status`/`tool.history`도 동일 요청의 결과와 호출 흔적을 조회한다.
   이것은 재실행도 디스크 재검사도 아니다. 편집·전송 중단 결과가 불명확하면 재전송하지
   않는다. Bridge 재시작은 살아 있는 미사용 미디어 승인을 닫고, Core 재기동은 중단된
   미디어 호출의 승인을 철회하거나 이미 소비됐는지 조회만 한다.
3. SRT는 같은 세션 디렉터리에 `out-<COPY_ID>.srt` 한 개를 만든다. 준비 중 입력이
   달라지면 중단하고, 기존 출력이 있으면 덮지 않는다. 새 파일을 fsync한 뒤 같은
   디렉터리에서 덮어쓰기 없이 공개하고 디렉터리를 fsync한다. 사본을 열어 새 파일의
   바이트와 겹침 0을 다시 확인한 뒤에만 `SUCCEEDED`를 기록한다. 출력 직후 프로세스가
   죽었거나 검증이 끊긴 경우 사본이나 숨김 `.stage-*`가 남을 수 있다. 파일 존재만으로
   성공을 복원하지 않으며 기존 요청을 자동으로 다시 쓰거나 파일을 정리하지 않는다.
   별도 독립 검수 또는 운영자의 수동 조사 대상이다. 상태 루트와 하위 디렉터리는
   신뢰된 운영자만 소유해야 하며 같은 UID의 악의적 파일 조작을 격리하는 샌드박스는 아니다.

## 오프라인 독립 검수

격리 사본과 이미 준비된 의존성에서 실행한다. 테스트가 합성 WAV/BMP/SRT를 생성한다.
실모델·마이크·화면 캡처·외부 서비스 없이 기존 Core/Bridge/디케 IPC와 실제 파일 처리를
비교한다. 테스트의 두 Unix 프로세스는 같은 UID며, 실제 서비스의 교차 UID ACL 확인을
대체하지 않는다. GTK는 실제 데스크톱을 열지 말고 승인 뷰의 구조와 문구만 비교한다.

```sh
PYTHON_DOTENV_DISABLED=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  python3 -B -m pytest -q tests/test_local_media_plugins.py
```

Python은 기본이다. 기존 검수된 로컬 Rust 실행 파일이 있으면 `RIO_WORK_CONTRACT_RUST_BIN`
으로 절대 경로를 지정해 같은 명령에서 Core의 Python/Shadow/Rust 매개변수를 비교한다
(없으면 native 매개변수만 skip). `RIO_WORK_CONTRACT_RUST_SHA256`을 지정하는 기존
보호 방식은 검증기가 요구하는 root 소유 및 권한 조건을 그대로 따른다. 이미 보존된
로컬 개발 검수 바이너리를 쓰는 경우 먼저 바깥에서 체크섬을 대조하고, 설치·권한 변경은
하지 않는다. 이 경로의 Bridge는 기존대로 Python이다. 버전/승인/플러그인 회귀도 독립
사본에서 확인한다.

```sh
PYTHON_DOTENV_DISABLED=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -B -m pytest -q \
  tests/test_product_version.py tests/test_execution_console.py tests/test_execution_isolation.py \
  tests/test_execution_ipc.py tests/test_p5_capability_recipe.py tests/test_local_media_plugins.py
```
