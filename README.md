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

아우누리 공지는 `bash crawling/koreatech_article/run.sh`로 실행합니다. 두 수집 작업이 모두 성공하면 운영 환경에서만 일반·장학·학사 게시판의 당일 공지와 아우누리 조회수를 전송합니다. 당일 공지가 없는 경우도 정상적으로 전송합니다. 동시 실행과 일부 게시판만 수집된 결과는 거부합니다.

운영 `crawling/koreatech_article/config.py`의 `BATCH_CONFIG['notice_batch_token']`은 `koin-notice-summary`의 `NOTICE_BATCH_TOKEN`과 같은 전송 전용 키입니다. 실행기·모델 키와 공유하지 않습니다. 미설정 시 기존 수집과 알림만 실행합니다. 전송 실패 시 기존 DB 반영분은 유지되며 다음 수집에서 최신 결과를 보냅니다.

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
