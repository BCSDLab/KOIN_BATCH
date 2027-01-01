# KOIN BATCH 프로젝트

BATCH로 구동되는 작업을 모아둔 프로젝트입니다.

# 환경구성

프로젝트에 포함되어있는 run.sh 파일을 활용하여 프로젝트를 구동할 수 있습니다.
사용 전 실행권한을 부여해주세요

```shell
chmod +x run.sh
```

> 사용예시

```shell
run.sh -n koreatech_notice -d /usr/local/KOIN_BATCH 
```

```shell
run.sh -h
```

## Crontab

아우누리 공지는 `bash crawling/koreatech_article/run.sh`로 실행합니다. 두 수집 작업이 끝나면 운영 환경에서만 일반·장학·학사 게시판의 당일 공지와 아우누리 조회수를 전송합니다. 당일 공지가 없는 경우도 정상적으로 전송합니다. 동시 실행과 공개 게시판이 하나라도 빠진 결과는 거부합니다. 공개 공지 저장을 마친 뒤 취업공지 등 다른 게시판에서 발생한 오류는 별도로 보고하며, 정상 수집한 공개 공지 전송을 막지 않습니다.

운영 `crawling/koreatech_article/config.py`의 `BATCH_CONFIG['notice_batch_token']`은 `koin-notice-summary`의 `NOTICE_BATCH_TOKEN`과 같은 전송 전용 키입니다. 실행기·모델 키와 공유하지 않습니다. 미설정 시 기존 수집과 알림만 실행합니다. 전송 실패 시 기존 DB 반영분은 유지되며 다음 수집에서 최신 결과를 보냅니다.

취업공지는 원문 게시일이 2026-09-28인 글부터 저장·알림·삭제 확인 대상에 포함합니다. 이전에 저장된 과거 글은 유지하고, 누락됐던 과거 글을 새로 등록하지 않습니다.

`KOIN_PUBLIC_NOTICE_OWNER` 기본값은 `aws`입니다. 공개 공지를 Cloudflare로 전환할 때는 진행 중인 수집이 끝난 뒤 **기존 크론의 명령 앞에** `KOIN_PUBLIC_NOTICE_OWNER=worker`를 붙입니다. 이때도 취업·현장실습·학생생활은 계속 수집하지만 일반·장학·학사의 저장·삭제 확인·알림과 일간 요약 전송은 실행하지 않습니다. 되돌릴 때는 먼저 Cloudflare 예약과 진행 중인 실행을 중단한 뒤 환경변수를 제거합니다. 두 수집기를 동시에 쓰기 모드로 실행하지 않습니다.

`KOIN_PRIVATE_NOTICE_OWNER` 기본값도 `aws`입니다. 취업·현장실습·학생생활을 Cloudflare Worker로 전환한 뒤 기존 크론의 명령 앞에 `KOIN_PRIVATE_NOTICE_OWNER=worker`를 붙이면 로그인 게시판의 수집·저장·삭제 확인·알림을 실행하지 않습니다. 공개 게시판 소유권과 독립적이며 둘 다 `worker`이면 기존 크론은 아무 게시판도 수집하지 않습니다. 잘못된 값은 오타로 보고 실행을 거부합니다.

학교 공지를 Worker로 전환해도 `crawling/koreatech_article/notice_parity.py`는 매분 실행합니다. 학교에 로그인하지 않고 운영 MySQL에서 글 ID·조회수·철회·첨부를 읽어 기존 공지 전송 키로 수집 Worker에 변경분만 전달합니다. 최초 실행 또는 `--full`은 전체 공지를 대조합니다. 실행 계정 전용 `/var/lib/koin-notice-parity`에 원문 대신 비교용 해시와 마지막 전송 시점을 기록합니다. 전송 중단 시 API는 Java로 돌아갑니다.

Crontab을 활용하여 스케줄링을 구성할 수도 있습니다.

> 사용 예시

```shell
# notice batch
0 5 * * * bash ~/KOIN_BATCH/run.sh -n koreatech_notice > /dev/null 2>&1
```

# env
python 3

# package install
```
pip3 install -r requirements.txt
```
또는
```
pip3 install pymysql
pip3 install requests
pip3 install bs4
pip3 install regex
pip3 install urllib3
pip3 install openpyxl
pip3 install config
```
