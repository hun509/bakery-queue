#!/bin/bash
# EC2에서 실행: bash deploy.sh
set -e
cd "$(dirname "$0")"

# 1) Docker 설치 확인
if ! command -v docker >/dev/null 2>&1; then
  echo "[1/5] Docker 설치"
  if command -v dnf >/dev/null 2>&1; then sudo dnf install -y docker
  else sudo apt-get update -y && sudo apt-get install -y docker.io; fi
fi
sudo systemctl enable --now docker

# 2) Docker Compose 플러그인 확인
if ! sudo docker compose version >/dev/null 2>&1; then
  echo "[2/5] Docker Compose 설치"
  sudo mkdir -p /usr/local/lib/docker/cli-plugins
  sudo curl -fsSL "https://github.com/docker/compose/releases/latest/download/docker-compose-linux-$(uname -m)" \
    -o /usr/local/lib/docker/cli-plugins/docker-compose
  sudo chmod +x /usr/local/lib/docker/cli-plugins/docker-compose
fi

# 3) 메모리가 작은 인스턴스(t2.micro 등)용 스왑 1GB
if [ "$(free -m | awk '/Mem:/{print $2}')" -lt 2000 ] && [ "$(free -m | awk '/Swap:/{print $2}')" -eq 0 ]; then
  echo "[3/5] 스왑 1GB 생성"
  sudo dd if=/dev/zero of=/swapfile bs=1M count=1024 status=none
  sudo chmod 600 /swapfile && sudo mkswap /swapfile >/dev/null && sudo swapon /swapfile
fi

# 4) .env 생성 (처음 한 번만)
if [ ! -f .env ]; then
  echo "[4/5] 환경설정(.env) 생성"
  read -rp "운영자 비밀번호를 입력하세요: " ADMIN_PW
  read -rp "S3 빵 사진 주소 (예: https://버킷.s3.ap-northeast-2.amazonaws.com/images, 없으면 Enter): " S3URL
  R() { head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
  DBPW=$(R)
  cat > .env <<ENV
ADMIN_ID=admin
ADMIN_PASSWORD=${ADMIN_PW}
SECRET_KEY=$(R)
S3_BASE_URL=${S3URL%/}
DB_NAME=bakery
DB_USER=bakery
DB_PASSWORD=${DBPW}
MYSQL_DATABASE=bakery
MYSQL_USER=bakery
MYSQL_PASSWORD=${DBPW}
MYSQL_ROOT_PASSWORD=$(R)
ENV
  chmod 600 .env
fi

# 5) 8080 포트를 쓰는 기존 컨테이너 정지 후 실행
OLD=$(sudo docker ps -q --filter publish=8080)
if [ -n "$OLD" ]; then echo "8080 포트를 쓰던 기존 컨테이너 정지: $OLD"; sudo docker stop $OLD; fi
echo "[5/5] 서비스 실행"
sudo docker compose up -d
echo "MySQL 초기화와 패키지 설치에 1~2분 걸립니다. 확인: curl localhost:8080/api/health"
