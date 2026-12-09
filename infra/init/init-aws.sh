#!/usr/bin/env bash
# Crée les ressources AWS du contrat dans Floci. IDEMPOTENT : peut être relancé sans erreur.
# Exécuté par le service `init` (image amazon/aws-cli) avec AWS_ENDPOINT_URL=http://floci:4566.
set -euo pipefail

BUCKET_NAME="${BUCKET_NAME:-uploads}"
QUEUE_NAME="${QUEUE_NAME:-jobs}"
DLQ_NAME="${QUEUE_NAME}-dlq"
TABLE_NAME="${TABLE_NAME:-results}"

# En mode Swarm, les identifiants arrivent par Docker secrets (comme pour l'API et le worker)
[ -f /run/secrets/aws_access_key_id ] && AWS_ACCESS_KEY_ID="$(cat /run/secrets/aws_access_key_id)"
[ -f /run/secrets/aws_secret_access_key ] && AWS_SECRET_ACCESS_KEY="$(cat /run/secrets/aws_secret_access_key)"
export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_PAGER=""

echo "==> Attente de Floci sur ${AWS_ENDPOINT_URL}"
for _ in $(seq 1 30); do
  aws s3api list-buckets >/dev/null 2>&1 && break
  sleep 2
done
aws s3api list-buckets >/dev/null 2>&1 || { echo "Floci injoignable sur ${AWS_ENDPOINT_URL}" >&2; exit 1; }

# --- Bucket S3 (head-bucket d'abord : create-bucket n'est pas idempotent) ---
if aws s3api head-bucket --bucket "$BUCKET_NAME" 2>/dev/null; then
  echo "    bucket ${BUCKET_NAME} : déjà présent"
else
  aws s3api create-bucket --bucket "$BUCKET_NAME" >/dev/null
  echo "    bucket ${BUCKET_NAME} : créé"
fi

# --- Files SQS : DLQ puis queue principale avec RedrivePolicy ---
aws sqs create-queue --queue-name "$DLQ_NAME" >/dev/null
DLQ_URL=$(aws sqs get-queue-url --queue-name "$DLQ_NAME" --query QueueUrl --output text)
DLQ_ARN=$(aws sqs get-queue-attributes --queue-url "$DLQ_URL" \
  --attribute-names QueueArn --query 'Attributes.QueueArn' --output text)

QUEUE_URL=$(aws sqs create-queue --queue-name "$QUEUE_NAME" --query QueueUrl --output text)
# create-queue est idempotent à attributs identiques : on pose la RedrivePolicy à part,
# sinon un second passage échouerait sur des attributs différents.
aws sqs set-queue-attributes --queue-url "$QUEUE_URL" \
  --attributes "{\"RedrivePolicy\":\"{\\\"deadLetterTargetArn\\\":\\\"${DLQ_ARN}\\\",\\\"maxReceiveCount\\\":\\\"3\\\"}\"}"
echo "    queue ${QUEUE_NAME} : RedrivePolicy -> ${DLQ_NAME} (maxReceiveCount=3)"

# --- Table DynamoDB ---
if aws dynamodb describe-table --table-name "$TABLE_NAME" >/dev/null 2>&1; then
  echo "    table ${TABLE_NAME} : déjà présente"
else
  aws dynamodb create-table --table-name "$TABLE_NAME" \
    --attribute-definitions AttributeName=job_id,AttributeType=S \
    --key-schema AttributeName=job_id,KeyType=HASH \
    --billing-mode PAY_PER_REQUEST >/dev/null
  echo "    table ${TABLE_NAME} : créée"
fi

for _ in $(seq 1 30); do
  status=$(aws dynamodb describe-table --table-name "$TABLE_NAME" \
    --query 'Table.TableStatus' --output text 2>/dev/null || true)
  [ "$status" = "ACTIVE" ] && break
  sleep 1
done
[ "${status:-}" = "ACTIVE" ] || { echo "table ${TABLE_NAME} non ACTIVE (${status:-inconnu})" >&2; exit 1; }

echo "==> Init terminée"
