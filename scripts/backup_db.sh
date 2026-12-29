#!/usr/bin/env bash
# Backup diario de la base de datos de CORRADI-BOT.
#
# Hace un pg_dump comprimido del contenedor corradi-db a /opt/corradi/backups, borra los de
# más de 14 días y, si BACKUP_S3_BUCKET está en /opt/corradi/.env, sube una copia a S3 para
# no perderlo todo si se pierde la máquina. Pensado para un cron en la instancia:
#   0 3 * * * /opt/corradi/scripts/backup_db.sh >> /tmp/corradi_backup.log 2>&1
#
# La subida usa el rol IAM de la instancia (terraform/backups.tf), que solo puede escribir:
# ni leer ni borrar copias. S3 las borra solo a los 30 días. Restaurar: terraform/README.md.
set -euo pipefail

ROOT="${CORRADI_ROOT:-/opt/corradi}"
DIR="$ROOT/backups"
KEEP_DAYS=14
REGION="eu-west-1"
AWS_CLI_IMAGE="amazon/aws-cli:latest"

# Una copia que falla en silencio es como no tenerla: avisa a los admins por Telegram.
on_error() {
  echo "$(date '+%F %T') backup FALLIDO"
  docker exec corradi-bot python -c "import asyncio; from app import alerts; asyncio.run(alerts.alert('Falló la copia de seguridad', 'Mira /tmp/corradi_backup.log en el servidor.'))" || true
}
trap on_error ERR

umask 077
mkdir -p "$DIR"
STAMP=$(date +%Y%m%d-%H%M)
NAME="corradi-$STAMP.sql.gz"
OUT="$DIR/$NAME"

# Se escribe con otro nombre hasta terminar, para no dejar un .sql.gz a medias que parezca bueno.
# El token de Instagram no va en la copia: es una credencial y se vuelve a generar.
docker exec corradi-db pg_dump -U corradi -d corradi --exclude-table-data=instagram_token \
  | gzip > "$OUT.part"
mv "$OUT.part" "$OUT"
echo "$(date '+%F %T') backup OK -> $OUT ($(du -h "$OUT" | cut -f1))"

# Rotación: borra los backups con más de KEEP_DAYS días.
find "$DIR" \( -name 'corradi-*.sql.gz' -o -name 'corradi-*.part' \) -mtime +"$KEEP_DAYS" -delete

BUCKET=$(sed -n 's/^BACKUP_S3_BUCKET=\([a-z0-9.-]*\).*/\1/p' "$ROOT/.env" | tail -n 1)
if [ -z "$BUCKET" ]; then
  echo "$(date '+%F %T') BACKUP_S3_BUCKET vacío: copia solo en esta máquina"
  exit 0
fi
# --network host: el contenedor necesita llegar a los metadatos de la EC2 para usar su rol.
docker run --rm --network host -v "$DIR:/backups:ro" "$AWS_CLI_IMAGE" \
  s3 cp "/backups/$NAME" "s3://$BUCKET/db/$NAME" --region "$REGION" --only-show-errors
echo "$(date '+%F %T') copia en S3 OK -> s3://$BUCKET/db/$NAME"
