"""Worker du pipeline : consomme la queue SQS, analyse le fichier S3, écrit le résultat dans DynamoDB.

Contrat : voir docs/CONTRAT.md (source de vérité partagée avec l'API).
"""

import hashlib
import json
import logging
import os
import signal
import time
from datetime import UTC, datetime
from pathlib import PurePosixPath

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from prometheus_client import Counter, Histogram, start_http_server

BUCKET_NAME = os.environ.get("BUCKET_NAME", "uploads")
QUEUE_NAME = os.environ.get("QUEUE_NAME", "jobs")
TABLE_NAME = os.environ.get("TABLE_NAME", "results")
METRICS_PORT = int(os.environ.get("METRICS_PORT", "9100"))
SECRETS_DIR = os.environ.get("SECRETS_DIR", "/run/secrets")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s worker %(levelname)s %(message)s",
)
log = logging.getLogger("worker")

JOBS_PROCESSED = Counter(
    "jobs_processed_total", "Nombre de fichiers traités avec succès"
)
JOBS_FAILED = Counter(
    "jobs_failed_total", "Nombre de traitements échoués"
)
PROCESSING_SECONDS = Histogram(
    "job_processing_seconds", "Durée de traitement d'un fichier en secondes"
)


class PermanentError(Exception):
    """Erreur définitive : le message ne doit pas être retenté."""

    def __init__(self, message, job_id=None):
        super().__init__(message)
        self.job_id = job_id


running = True


def stop(signum, _frame):
    """Demande un arrêt propre après le message en cours."""
    global running
    log.info("Signal %s reçu : arrêt après le message en cours", signum)
    running = False


def read_secret(name, env_var):
    """Lit un Docker secret, ou utilise la variable d'environnement."""
    try:
        with open(os.path.join(SECRETS_DIR, name), encoding="utf-8") as file:
            return file.read().strip()
    except FileNotFoundError:
        return os.environ.get(env_var)


def aws(service, kind="client"):
    """Crée un client ou une ressource boto3 configuré pour Floci."""
    factory = boto3.client if kind == "client" else boto3.resource
    return factory(
        service,
        endpoint_url=os.environ.get("AWS_ENDPOINT_URL"),
        region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
        aws_access_key_id=read_secret(
            "aws_access_key_id", "AWS_ACCESS_KEY_ID"
        ),
        aws_secret_access_key=read_secret(
            "aws_secret_access_key", "AWS_SECRET_ACCESS_KEY"
        ),
        config=Config(
            connect_timeout=2,
            read_timeout=15,
            retries={"max_attempts": 2},
        ),
    )


def compute_stats(data):
    """Calcule lignes, mots, octets et SHA-256 à partir de bytes."""
    if not isinstance(data, bytes):
        raise TypeError("compute_stats attend des données de type bytes")

    content = data.decode("utf-8", errors="replace")
    return {
        "lines": len(content.splitlines()),
        "words": len(content.split()),
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def process(body, s3, table):
    """Traite un message SQS et enregistre son résultat DONE dans DynamoDB."""
    message = json.loads(body)

    if not isinstance(message, dict):
        raise ValueError("Le message SQS doit être un objet JSON")

    job_id = message["job_id"]
    bucket = message["bucket"]
    key = message["key"]

    if not all(isinstance(value, str) and value for value in (job_id, bucket, key)):
        raise ValueError("job_id, bucket et key doivent être renseignés")

    try:
        response = s3.get_object(Bucket=bucket, Key=key)
        data = response["Body"].read()
    except ClientError as exc:
        error_code = exc.response.get("Error", {}).get("Code", "")
        if error_code in ("NoSuchKey", "404", "NotFound"):
            raise PermanentError(
                f"Fichier S3 introuvable : s3://{bucket}/{key}",
                job_id=job_id,
            ) from exc
        raise

    stats = compute_stats(data)
    item = {
        "job_id": job_id,
        "status": "DONE",
        **stats,
        "filename": PurePosixPath(key).name,
        "processed_at": datetime.now(UTC).isoformat(),
    }
    table.put_item(Item=item)
    log.info("Job %s traité avec succès", job_id)
    return item


def _retry_message(message, sqs, queue_url):
    """Rend immédiatement le message à nouveau disponible."""
    try:
        sqs.change_message_visibility(
            QueueUrl=queue_url,
            ReceiptHandle=message["ReceiptHandle"],
            VisibilityTimeout=0,
        )
    except Exception:
        log.exception("Impossible de remettre le message en visibilité")


def handle(message, sqs, queue_url, s3, table):
    """Traite un message sans laisser une erreur de traitement arrêter le worker."""
    started = time.perf_counter()

    try:
        process(message["Body"], s3, table)

        sqs.delete_message(
            QueueUrl=queue_url,
            ReceiptHandle=message["ReceiptHandle"],
        )
        JOBS_PROCESSED.inc()

    except PermanentError as exc:
        log.error("Erreur définitive : %s", exc)

        try:
            if exc.job_id:
                table.put_item(
                    Item={
                        "job_id": exc.job_id,
                        "status": "FAILED",
                        "error": str(exc),
                        "processed_at": datetime.now(UTC).isoformat(),
                    }
                )

            sqs.delete_message(
                QueueUrl=queue_url,
                ReceiptHandle=message["ReceiptHandle"],
            )
            JOBS_FAILED.inc()

        except Exception:
            log.exception("Impossible d'enregistrer FAILED ou de supprimer le message")
            _retry_message(message, sqs, queue_url)

    except Exception:
        # JSON invalide, erreur AWS temporaire, etc. : on retente.
        log.exception("Erreur temporaire pendant le traitement du message")
        JOBS_FAILED.inc()
        _retry_message(message, sqs, queue_url)

    finally:
        PROCESSING_SECONDS.observe(time.perf_counter() - started)


def get_queue_url(sqs):
    """Attend que la queue SQS soit disponible."""
    while running:
        try:
            return sqs.get_queue_url(QueueName=QUEUE_NAME)["QueueUrl"]
        except Exception as exc:
            log.warning(
                "Queue %s indisponible (%s), nouvel essai dans 2 s",
                QUEUE_NAME,
                exc,
            )
            time.sleep(2)
    return None


def main():
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    start_http_server(METRICS_PORT)
    sqs = aws("sqs")
    s3 = aws("s3")
    table = aws("dynamodb", "resource").Table(TABLE_NAME)

    queue_url = get_queue_url(sqs)
    if not queue_url:
        log.info("Arrêt avant connexion à la queue")
        return

    log.info("Worker en écoute sur %s ; métriques sur :%d", queue_url, METRICS_PORT)

    while running:
        try:
            response = sqs.receive_message(
                QueueUrl=queue_url,
                MaxNumberOfMessages=5,
                WaitTimeSeconds=10,
            )
        except Exception:
            if running:
                log.exception("Erreur lors de la réception SQS")
                time.sleep(2)
            continue

        for message in response.get("Messages", []):
            handle(message, sqs, queue_url, s3, table)
            if not running:
                break

    log.info("Arrêt propre du worker")


if __name__ == "__main__":
    main()
