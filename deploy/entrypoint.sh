#!/usr/bin/env sh
# Démarrage du backend Tchokos en production.
# migrate + collectstatic à chaud (le .env — SECRET_KEY, DATABASE_URL — est
# injecté par docker-compose), puis gunicorn sur 0.0.0.0:8000.
set -e

echo "→ Migrations base de données"
python manage.py migrate --noinput

echo "→ Collecte des fichiers statiques (WhiteNoise)"
python manage.py collectstatic --noinput

# Filet de sécurité des paiements : interroge Tara sur les paiements en attente
# (webhook perdu, demande jamais partie). RECONCILE_INTERVAL=0 pour désactiver.
if [ "${RECONCILE_INTERVAL:-300}" -gt 0 ]; then
  echo "→ Réconciliation des paiements toutes les ${RECONCILE_INTERVAL:-300} s"
  ( while true; do
      sleep "${RECONCILE_INTERVAL:-300}"
      python manage.py reconcile_payments || true
    done ) &
fi

echo "→ Gunicorn sur 0.0.0.0:${PORT:-8000} (${GUNICORN_WORKERS:-3} workers)"
exec gunicorn tchokos.wsgi:application \
  --bind "0.0.0.0:${PORT:-8000}" \
  --workers "${GUNICORN_WORKERS:-3}" \
  --timeout 60 \
  --access-logfile - \
  --error-logfile -
