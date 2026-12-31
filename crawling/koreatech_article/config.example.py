MYSQL_CONFIG = {
    'host': '',
    'db': '',
    'user': '',
    'password': '',
    'port': 3306
}

PORTAL_CONFIG = {
    'id': '',
    'password': '',
    'ip': ''
}

S3_CONFIG = {
    'aws_access_key_id': '',
    'aws_secret_access_key': '',
    'bucket': '',
    'upload_domain': ''
}

SLACK_CONFIG = {
    'url': ''
}

BATCH_CONFIG = {
    'email': '',  
    'password': '',  
    'token_url': '',  # 토큰 발급 API URL
    'notification_api_url': '',  # 알림 API URL
    'notice_batch_token': '',  # 운영 공지 수집 완료 전용 키. 비어 있으면 전송하지 않음
}
