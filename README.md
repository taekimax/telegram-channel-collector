# telegram-channel-collector

공개 한국어 텔레그램 채널 일반 최대 50개와 유지 채널 14개의 글을 한 시간마다 모아 최근 30일치를 보관하는 도구입니다.
에이전트가 쓰는 스킬(`SKILL.md`)과 명령줄 도구(`tgcollect.py`)가 한 폴더에 들어 있습니다.

- 텔레그램 계정이 필요 없습니다. 공개 미리보기 페이지(`https://t.me/s/<채널>`)만 읽습니다.
- 글 본문, 링크, 전달 출처, 조회수, 수정 여부를 저장합니다. 사진·영상·GIF·링크 미리보기 이미지는
  파일 자체를 받지 않고 페이지에 이미 들어 있는 CDN 주소만 `media`로 남깁니다(아래 "미디어" 참고).
  PDF 같은 문서는 주소 없이 파일 이름과 크기만 남깁니다. 도구가 `t.me/s/...` 외의 주소는 아예 열지 않습니다.
- Python 3.9 이상 표준 라이브러리만 씁니다. 설치할 패키지가 없습니다.
- 비공개 채널(`t.me/c/...`, 초대 링크)은 수집하지 않습니다.

## 설치

```bash
mkdir -p ~/workspace/skills
git clone https://github.com/taekimax/telegram-channel-collector ~/workspace/skills/telegram-channel-collector
cd ~/workspace/skills/telegram-channel-collector
python3 tgcollect.py selftest          # 네트워크 없이 내장 테스트
python3 tgcollect.py probe bornlupin   # 실제 페이지 한 장을 읽어 연결과 화면 구조 확인
python3 tgcollect.py channels add --file seeds/korean-52.txt
python3 tgcollect.py channels add --file seeds/kept.txt
python3 tgcollect.py run               # 첫 실행은 채널마다 30일치를 가져옴
```

`seeds/blocked.txt`(차단: butler_works, hibulls)와 `seeds/muted.txt`(muted: stocknews24h)는
추가하는 목록이 아닙니다. 저장소에 있어 어느 VM에서도 수집·랭킹 후보·수동 추가가 모두 막히고
(`--force`로도 안 됩니다), 이미 목록에 있는 항목은 비활성화됩니다. 풀려면 해당 파일에서 줄을
지우고 커밋해야 합니다. 유지 목록 `seeds/kept.txt`와 대칭입니다.

다른 곳에 설치해도 됩니다. 데이터 위치는 설치 위치에서 정해집니다: `$TGCOLLECT_HOME`이 있으면 그곳,
없으면 이 저장소가 들어 있는 워크스페이스의 `data/telegram-channel-collector`(예: `~/workspace/skills/…`에
설치했으면 `~/workspace/data/…`)입니다. 실행 경로를 옮겨 적을 필요는 없습니다.

`t.me` 접속을 허용해야 합니다. 사이트마다 승인을 받는 환경이면 `t.me`를 "항상 허용"으로 두어야
예약 실행이 멈추지 않습니다.

프록시는 `HTTPS_PROXY` / `https_proxy`를 CONNECT 터널로 씁니다(주소에 `user:password`가 있으면
`Proxy-Authorization`을 보냅니다). `NO_PROXY`에 적힌 호스트는 직접 연결하고, `SSL_CERT_FILE` /
`REQUESTS_CA_BUNDLE`의 CA 번들을 신뢰합니다(프록시가 TLS를 들여다보는 환경에서 필요).

워커 스레드는 페이지 사이에 연결을 닫지 않고 이어서 씁니다(HTTP keep-alive). 그래서 첫 실행으로 30일치를
거슬러 올라갈 때 TLS 핸드셰이크가 페이지마다가 아니라 워커마다 한 번씩만 듭니다(8페이지 기준 페이지당
1.03초 → 0.32초). 서버나 프록시가 놀고 있던 연결을 끊었거나 본문이 `Content-Length`보다 짧게 끝나면 그
연결을 버리고 새 연결로 한 번 더 요청하며, 그 재시도까지 실패해야 채널에 `network` / `truncated`가
남습니다.

## 매시간 실행

에이전트에 예약 작업 기능이 있으면 그것을 씁니다. 없으면 `deploy/`의 cron 한 줄이나 systemd 타이머를
씁니다. 자세한 방법은 `SKILL.md`의 "Hourly schedule"에 있습니다.

## 자주 쓰는 명령

| 명령 | 하는 일 |
|---|---|
| `run` | 한 번 수집하고 30일 지난 글 삭제 (채널 6개씩 병렬, `--workers N`; 이미 저장한 최신 글에 닿으면 그 채널은 1페이지에서 끝) |
| `status --strict` | 수집 상태 점검, 문제가 있으면 종료 코드 3 |
| `recent --hours 24 [--since ISO시각] [--channel a b] [--grep 단어] [--dedup] [--format md\|json\|jsonl]` | 저장된 글 읽기 (`--since`: 그 시각 이후 새 글·내용이 바뀐 글만, 미변경 재수집 글은 다시 안 나옴; `--dedup`: 같은 원본 글은 대표 1건만) |
| `post-text <채널> <글번호>` | 공개 페이지에서 글 하나의 본문 읽기 (저장 안 함) |
| `channels list / add / remove / block / pin / disable` | 채널 관리 (일반 최대 50개 + 유지 채널; 편집은 수집·랭킹과 같은 락을 잡음) |
| `rank [--json]` | Heatseeker식 자율 랭킹 미리보기 (상태 변경 없음) |
| `rank --auto [--json]` | 확인 없이 제외·후보 추가·플래그 변경 적용 + 결정 로그 |
| `review` | 최근 14일 기준 규칙 위반과 추가 후보 읽기 전용 점검 |
| `probe <채널>` | 채널 첫 페이지만 읽어 확인 (저장 안 함) |

데이터는 `$TGCOLLECT_HOME`, 없으면 이 저장소가 들어 있는 워크스페이스의
`data/telegram-channel-collector/`에 `channels.json`, `messages.sqlite3`,
`ranking-decisions.jsonl`로 저장됩니다. 도구를 업데이트해도 이 폴더는 그대로 둡니다.

## 자율 채널 랭킹 기준

`rank`와 `rank --auto`는 한국시간으로 완료된 지난 14일을 봅니다. 미리보기와 자율 적용은
같은 계획을 쓰며, 후보는 선택 순서에 도달했을 때 공개 페이지와 한국어 비중을 실제로 확인합니다.

- 차단·muted 채널(로컬 차단 + `seeds/blocked.txt`·`seeds/muted.txt`)은 랭킹 대상도 후보도
  되지 않습니다. 목록에 남아 있는 항목도 수집·랭킹에서 제외됩니다.
- 제외 규칙: 14일 게시물 700건 초과, 7건 미만, 30자 미만 짧은 글 70% 초과, 하루 18건 이상인
  날 6일 이상이면서 90자 이상 글 30% 미만. 고정(pin) 채널은 규칙과 최대 개수 경쟁에서 제외되지
  않습니다. 유일한 예외는 비활성입니다 — 조건부 유지 채널은 모두 7일 50건 미만이면 제거되며,
  뉴스라인·중국 탭·일반 유지 구분 없이 같은 50건 기준입니다. 고정 유지(건수 제한 없음)는
  chinadagudong·china_kis·kgrowth 세 개입니다.
  고정 목록은 저장소의 `seeds/kept.txt`에 있어 어느 에이전트·VM에 설치해도 같은
  채널이 유지됩니다. 로컬 `channels pin`은 그 목록에 더해집니다. 수동 muted 채널은 계속 muted로 남고 다시 발견되지 않습니다.
  비활성 판정은 수집이 실제로 그 기간을 봤을 때만 합니다 — 한국어 게이트에 걸려 계속
  건너뛰거나 수집이 실패 중인 유지 채널은 마지막 성공 수집이 관찰 기간 종료 이후일
  때까지 판정을 보류합니다(안 쌓인 것을 비활성으로 읽지 않음).
- 선택: 남은 기존 채널과 전달 출처 후보를 정규화 본문·링크 묶음·전달 원본 지문의 한계 고유
  기여 순으로 탐욕적으로 골라 일반 최대 50개를 채웁니다. 유지 채널은 정원에 세지 않으므로
  전체 활성 수는 적격 유지 채널 수에 따라 달라집니다. 먼저 선택된 기존 일반 채널이 primary,
  나머지와 새 후보는 provisional입니다.
- 제외된 기존 채널은 목록에서 빠지고 사유·지표와 함께 28일 재진입 금지로 기록됩니다.
  후보 발견은 이 기간을 존중합니다. 새 후보도 한국어 게이트를 통과해야 자동 추가됩니다.
- `rank --auto`의 모든 결정은 데이터 폴더의 `ranking-decisions.jsonl`에 한 줄씩 남습니다.
  후보 검증이 시간 제한(`--deadline-minutes`, 기본 20분)을 넘기면 아무것도 적용하지
  않고 중단합니다(반쯤 선택된 계획으로 나머지를 탈락시키지 않음).

## 전달(포워드)과 중복

텔레그램은 같은 글을 실어 나른 채널마다 한 번씩 보여 줍니다. 원본 글, 그 글의 포워드(원본 주소를
달고 있습니다), 그리고 주소가 없는 포워드(비공개 채널·개인·봇)나 다른 채널이 손으로 옮겨 적은 글이
모두 따로 저장됩니다. 저장은 그대로 두고(증분 수집 위치, 30일 통계, 수정 감지가 이 행들을 읽습니다)
조회에서만 하나로 묶습니다.

- 각 행은 `canonical_key`(포워드면 원본의 `<채널>/<글번호>`, 아니면 자기 주소)와 `text_hash`
  (주소·공백·문장부호를 뺀 본문의 지문, 40자 이상만)를 함께 저장합니다. 스키마 2부터이며, 기존
  데이터베이스는 처음 열 때 그 자리에서 올라갑니다(`ALTER TABLE` + 백필, 행 삭제 없음).
- `recent --dedup`: 같은 `canonical_key` 또는 `text_hash` 그룹에서 ① 원본 ② 원본이 없으면 가장 먼저
  발행된 포워드 1건만 보여 줍니다. 한 채널이 같은 문장을 두 번 올린 것은 그 채널의 발행으로 보고
  합치지 않습니다.

수집 마감(`run --deadline-minutes`)은 채널 시작 때만이 아니라 페이지마다 확인하고,
한 페이지 요청 전체(대기·재시도 포함)에도 총시간 상한이 있습니다. 글 하나가 깨져
있으면(시간 없음 등) 그 글만 건너뛰고 경고를 남기며, 페이지의 글이 전부 깨졌을
때만 채널이 실패합니다. 한 채널을 저장하다 생긴 예외는 그 채널만 실패로 남고
나머지 채널과 실행 기록은 계속됩니다.

## 미디어

각 글은 페이지에 실린 미디어 주소를 문서 순서대로 `media` 목록으로 저장합니다(스키마 3,
`messages.media_json` + `messages.hidden`). 파일은 받지 않으며 주소만 남깁니다.

- 사진: `{"type": "photo", "url": <CDN 주소>}` — 앨범이면 사진마다 한 항목씩 순서대로
- 링크 미리보기 이미지: `{"type": "link_preview", "url": <주소>}`
- 영상: `{"type": "video", "url": <mp4 주소>, "poster": <포스터 주소>, "duration": "0:42"}`
  (포스터·길이는 페이지에 있을 때만; 길이는 페이지 표기 그대로)
- GIF(자동재생·무음·반복 mp4): `{"type": "gif", "url": ..., "poster": ...}`
- 재생 주소가 없는 영상(예: "Media is too big"): `url`이 `null`이고 포스터·길이만 남습니다.
- 본문도 미디어도 없이 "Please open Telegram to view this post" 자리표시만 있는 글은
  `media`가 빈 목록이고 `hidden`이 1입니다.
- PDF·문서는 기존대로 이름·크기만 저장하고 주소는 남기지 않습니다.
- 저장하는 주소(본문 링크·미디어·링크 미리보기)는 http(s)만 남깁니다.
  `javascript:`·`data:` 같은 스킴은 버립니다.

스키마 3 이전에 저장된 행은 `media_json`이 `NULL`(아직 읽지 않음), `hidden`이 0으로 올라가며,
그 글이 다시 수집될 때 채워집니다. 재수집에서 미디어가 비어 있게 읽히면 이미 저장된 미디어를
지우지 않습니다. `recent --format json`은 디코딩된 `media` 목록과 `hidden`을 함께 보여 줍니다.

## 테스트

```bash
python3 -m unittest discover -s tests -t .
```

테스트는 실제 텔레그램에 접속하지 않고, 텔레그램 미리보기 페이지 구조를 본뜬 HTML로 돌아갑니다.
`tests/test_fetch.py`는 루프백(127.0.0.1)에 HTTPS 서버와 CONNECT 프록시를 띄워 연결 재사용·프록시 터널·
끊김 재시도를 실제 소켓으로 확인합니다(테스트용 인증서는 `openssl` 명령으로 만들며, 없으면 이 테스트만
건너뜁니다).
텔레그램이 페이지 구조를 바꾸면 수집이 `preview_empty_unverified` 같은 오류로 멈추고 `status`에 드러납니다.
