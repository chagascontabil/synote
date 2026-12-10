#!/usr/bin/env bash
# Synote — instalação em servidor Linux (Ubuntu 22.04 ou 24.04), como root.
#
#   bash instalar_servidor.sh synote.seudominio.com.br voce@exemplo.com.br "Nome do Escritório" "Seu Nome"
#
# Antes de rodar: o domínio já deve apontar (registro A) para o IP deste servidor.
# O que faz: instala o Docker, baixa o Synote em /opt/synote, gera as chaves e o .env,
# libera só as portas 22, 80 e 443, sobe o sistema com HTTPS, cria o primeiro
# escritório com senha provisória e agenda o backup diário do banco.
set -euo pipefail

DOMINIO="${1:?informe o domínio, ex.: synote.seudominio.com.br}"
EMAIL="${2:?informe o e-mail do responsável}"
ESCRITORIO="${3:?informe o nome do escritório}"
RESPONSAVEL="${4:?informe o nome do responsável}"
PASTA=/opt/synote
REPO=https://github.com/chagascontabil/synote.git

[ "$(id -u)" = 0 ] || { echo "Rode como root (sudo -i)."; exit 1; }

echo "==> Instalando Docker e utilitários"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq docker.io docker-compose-v2 git ufw python3 >/dev/null
systemctl enable --now docker >/dev/null

echo "==> Baixando o Synote em $PASTA"
if [ -d "$PASTA/.git" ]; then git -C "$PASTA" pull --ff-only; else git clone --depth 1 "$REPO" "$PASTA"; fi
cd "$PASTA"
mkdir -p dist backups

if [ ! -f .env ]; then
  echo "==> Gerando chaves e o arquivo .env"
  chave() { python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"; }
  SENHA_BANCO="$(python3 -c "import secrets; print(secrets.token_hex(24))")"
  umask 077
  cat > .env <<EOF
SYNOTE_ENV=prod
SYNOTE_BASE_URL=https://$DOMINIO
SYNOTE_DATABASE_URL=postgresql://synote:$SENHA_BANCO@db:5432/synote
SYNOTE_DATA_DIR=/dados
SYNOTE_SECRET_KEY=$(chave)
SYNOTE_MASTER_KEY=$(chave)
SYNOTE_MASTER_KEY_ID=k1
SYNOTE_MASTER_KEYS_ANTIGAS=
SYNOTE_SEFAZ_AMBIENTE=1
SYNOTE_TRUSTED_PROXIES=127.0.0.1
SYNOTE_SMTP_HOST=
SYNOTE_SMTP_PORT=587
SYNOTE_SMTP_USER=
SYNOTE_SMTP_PASSWORD=
SYNOTE_SMTP_FROM=
POSTGRES_PASSWORD=$SENHA_BANCO
DOMINIO=$DOMINIO
EOF
else
  echo "==> .env já existe: mantido"
fi

echo "==> Firewall: só SSH, HTTP e HTTPS"
ufw allow 22/tcp >/dev/null; ufw allow 80/tcp >/dev/null; ufw allow 443/tcp >/dev/null
ufw --force enable >/dev/null

echo "==> Subindo o sistema (a primeira vez leva alguns minutos)"
docker compose up -d --build

echo "==> Aguardando o banco de dados"
for _ in $(seq 1 30); do
  docker compose exec -T db pg_isready -U synote >/dev/null 2>&1 && break
  sleep 2
done

echo "==> Criando o escritório e o acesso principal"
docker compose exec -T app python -m synote criar-escritorio --nome "$ESCRITORIO" \
  --responsavel "$RESPONSAVEL" --email "$EMAIL" --dono-do-sistema --senha-provisoria \
  || echo "    (o escritório já existe ou o e-mail está em uso — nada foi alterado)"

echo "==> Agendando o backup diário do banco (3h, guarda 14 dias)"
cat > /etc/cron.d/synote-backup <<EOF
0 3 * * * root cd $PASTA && docker compose exec -T db pg_dump -U synote -Fc synote > backups/synote-\$(date +\%F).dump && find backups -name 'synote-*.dump' -mtime +14 -delete
EOF

cat <<EOF

Pronto. Abra https://$DOMINIO e entre com $EMAIL e a senha provisória mostrada acima.

GUARDE UMA CÓPIA de $PASTA/.env fora deste servidor: sem a SYNOTE_MASTER_KEY os
certificados guardados não podem ser abertos. Copie também os arquivos de $PASTA/backups
para outro lugar (o backup no mesmo servidor não protege contra a perda do servidor).

Para atualizar depois:  cd $PASTA && git pull && docker compose up -d --build
EOF
