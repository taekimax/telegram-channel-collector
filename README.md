# telegram-channel-collector

공개 한국어 텔레그램 채널 최대 30개의 글을 한 시간마다 모아 최근 30일치를 보관하는 도구입니다.
에이전트가 쓰는 스킬(`SKILL.md`)과 명령줄 도구(`tgcollect.py`)가 한 폴더에 들어 있습니다.

- 텔레그램 계정이 필요 없습니다. 공개 미리보기 페이지(`https://t.me/s/<채널>`)만 읽습니다.
- 글 본문, 링크, 전달 출처, 조회수, 수정 여부를 저장합니다. 사진·영상·PDF 같은 파일은 받지 않고
  파일 이름과 크기만 남깁니다. 도구가 `t.me/s/...` 외의 주소는 아예 열지 않습니다.
- Python 3.9 이상 표준 라이브러리만 씁니다. 설치할 패키지가 없습니다.
- 비공개 채널(`t.me/c/...`, 초대 링크)은 수집하지 않습니다.

## 설치

```bash
mkdir -p ~/workspace/skills
git clone https://github.com/taekimax/telegram-channel-collector ~/workspace/skills/telegram-channel-collector
cd ~/workspace/skills/telegram-channel-collector
python3 tgcollect.py selftest          # 네트워크 없이 내장 테스트 32개
python3 tgcollect.py probe bornlupin   # 실제 페이지 한 장을 읽어 연결과 화면 구조 확인
python3 tgcollect.py channels add --file seeds/korean-30.txt
python3 tgcollect.py run               # 첫 실행은 채널마다 30일치를 가져옴
```

`t.me` 접속을 허용해야 합니다. 사이트마다 승인을 받는 환경이면 `t.me`를 "항상 허용"으로 두어야
예약 실행이 멈추지 않습니다.

## 매시간 실행

에이전트에 예약 작업 기능이 있으면 그것을 씁니다. 없으면 `deploy/`의 cron 한 줄이나 systemd 타이머를
씁니다. 자세한 방법은 `SKILL.md`의 "Hourly schedule"에 있습니다.

## 자주 쓰는 명령

| 명령 | 하는 일 |
|---|---|
| `run` | 한 번 수집하고 30일 지난 글 삭제 |
| `status --strict` | 수집 상태 점검, 문제가 있으면 종료 코드 3 |
| `recent --hours 24 [--channel a b] [--grep 단어] [--format md\|json\|jsonl]` | 저장된 글 읽기 |
| `channels list / add / remove / block / pin / disable` | 채널 관리 (최대 30개) |
| `review` | 최근 14일 기준 제외 후보와 추가 후보 |
| `probe <채널>` | 채널 첫 페이지만 읽어 확인 (저장 안 함) |

데이터는 `~/workspace/data/telegram-channel-collector/`(또는 `$TGCOLLECT_HOME`)에
`channels.json`과 `messages.sqlite3`로 저장됩니다. 도구를 업데이트해도 이 폴더는 그대로 둡니다.

## 채널 점검 기준

`review`는 한국시간으로 지난 14일을 봅니다.

- 제외 후보: 글 7건 미만, 30자 미만 짧은 글 70% 초과, 하루 18건 이상인 날 6일 이상이면서 90자 이상 글
  30% 미만, 한글 비중이 낮은 채널. 고정(pin) 채널은 제외 후보에 넣지 않습니다.
- 추가 후보: 수집 중인 채널들이 전달한 출처 채널을 서로 다른 원문 수, 총 전달 수, 전달한 채널 수 순으로
  정렬합니다. 본문이 있는 전달만 세고, 한국어 채널만 남기며, 차단했거나 28일 안에 뺀 채널은 뺍니다.

점검 결과는 제안일 뿐이고, 채널 변경은 소유자가 확인한 뒤에만 적용합니다.

## 테스트

```bash
python3 -m unittest discover -s tests -t .
```

테스트는 실제 텔레그램에 접속하지 않고, 텔레그램 미리보기 페이지 구조를 본뜬 HTML로 돌아갑니다.
텔레그램이 페이지 구조를 바꾸면 수집이 `preview_empty_unverified` 같은 오류로 멈추고 `status`에 드러납니다.
