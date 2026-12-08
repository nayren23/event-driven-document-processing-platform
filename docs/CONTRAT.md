# 📜 Contrat d'interface — v1

> Source de vérité partagée par l'API, le worker, la plateforme et la CI.
> À remplir **ensemble** en séquence 0, puis à valider dans l'issue « Contrat d'interface v1 »
> (template `📜 Contrat d'interface`). Toute modification ultérieure passe par une PR relue
> par les rôles concernés.
>
> Validé par : API ☐ · Worker ☐ · Plateforme ☐ · CI & Ops ☐

## Ressources AWS (Floci)

| Élément | Valeur |
|---|---|
| Endpoint (dans le réseau Docker) | `http://floci:4566` |
| Région | `us-east-1` |
| Bucket S3 | `uploads` |
| Queue SQS | `jobs` |
| Dead-letter queue | `jobs-dlq` (`<nom de la queue>-dlq`), `maxReceiveCount=3` |
| Table DynamoDB | `results`, clé de partition `job_id` (chaîne, type `S`) |
| Clé S3 d'un fichier | `<job_id>/<filename>`, où `filename` est le nom nettoyé par l'API (`fichier` si le résultat est vide) |

## Message SQS (JSON, publié par l'API)

```json
{
  "job_id": "123e4567-e89b-42d3-a456-426614174000",
  "bucket": "uploads",
  "key": "123e4567-e89b-42d3-a456-426614174000/rapport.txt",
  "submitted_at": "2026-01-15T10:00:00+00:00"
}
```

Les quatre champs sont des chaînes. L'API génère `job_id` (UUID v4) et renseigne
`submitted_at` (date ISO 8601 en UTC). Le worker a besoin de `job_id`, `bucket`
et `key` ; il accepte aussi un message sans `submitted_at`.

## Item DynamoDB (`results`)

| Attribut | Type | Écrit par | Remarque |
|---|---|---|---|
| `job_id` | S | API, Worker | Clé de partition, identique à celle du message |
| `status` | S | API, Worker | `PENDING` au dépôt, puis `DONE` ou `FAILED` après traitement |
| `filename` | S | API, Worker | Nom nettoyé ; le worker le retrouve dans le dernier segment de `key` |
| `submitted_at` | S | API | Date de dépôt en ISO 8601 UTC, à conserver si présente |
| `processed_at` | S | Worker | Date de fin du traitement en ISO 8601 UTC, pour `DONE` |
| `lines`, `words`, `bytes` | N | Worker | Pour `DONE` : nombres de lignes et de mots (texte UTF-8, caractères invalides remplacés), et taille du fichier brut en octets |
| `sha256` | S | Worker | Pour `DONE` : empreinte hexadécimale du fichier brut |
| `error` | S | Worker | Pour `FAILED` : motif de l'échec, par exemple `Fichier S3 introuvable` |

## API HTTP (port 8000)

| Route | Requête | Réponses |
|---|---|---|
| `POST /upload` | `multipart/form-data`, champ `file` ; requête limitée à 10 Mio | `202` `{"job_id":"<uuid>"}` après dépôt S3, écriture `PENDING` et publication SQS, dans cet ordre ; `400` `{"error":"..."}` si fichier manquant ou sans nom ; `413` si requête trop volumineuse |
| `GET /status/<job_id>` | ID du dépôt dans le chemin, sans corps | `200` item DynamoDB en JSON (statistiques sous forme d'entiers) ; `404` `{"error":"..."}` si le job est inconnu |
| `GET /healthz` | Sans corps ; vérifie l'accès au bucket Floci | `200` `{"status":"ok","version":"<APP_VERSION>"}` ; `503` `{"status":"error"}` si la vérification échoue |
| `GET /metrics` | Sans corps | `200` métriques au format texte Prometheus |

## Gestion des erreurs du worker

| Cas | Décision |
|---|---|
| Succès | Écrire le résultat `DONE` dans DynamoDB, puis supprimer le message SQS. |
| Fichier S3 absent | Écrire `FAILED` avec `error` dans DynamoDB, puis supprimer le message SQS sans le retenter. |
| Message illisible | Ne pas supprimer le message. Remettre sa visibilité à zéro pour le retenter ; SQS le transfère en DLQ après trois réceptions sans succès. |

## Métriques Prometheus

| Service | Port | Métriques |
|---|---|---|
| API | `8000` | `/metrics` : `uploads_total` (dépôts acceptés), `http_requests_total{route,code}` (requêtes par route et statut HTTP), `upload_bytes` (histogramme des tailles en octets) |
| Worker | `9100` | `/metrics` : `jobs_processed_total` (traitements réussis), `jobs_failed_total` (tentatives en échec), `job_processing_seconds` (histogramme des durées de traitement en secondes) |

## Configuration commune

| Variable | Défaut |
|---|---|
| `AWS_ENDPOINT_URL` | `http://floci:4566` dans Docker |
| `AWS_DEFAULT_REGION` | `us-east-1` |
| `BUCKET_NAME` | `uploads` |
| `QUEUE_NAME` | `jobs` |
| `TABLE_NAME` | `results` |
| `METRICS_PORT` (worker) | `9100` |

**Secrets** : en Swarm, les identifiants sont lus dans `/run/secrets/aws_access_key_id`
et `/run/secrets/aws_secret_access_key`. Si un fichier est absent, la variable
d'environnement correspondante (`AWS_ACCESS_KEY_ID` ou `AWS_SECRET_ACCESS_KEY`) est
utilisée. En Compose, ces variables portent uniquement des identifiants factices
pour Floci.
