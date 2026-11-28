#!/usr/bin/env bash
# Restore drill: proves last night's off-site backup can actually be restored, without touching the live database.
# Downloads the newest dump from R2, restores it into a throwaway database (<DB_NAME>_drill), compares document
# counts with the live database, then drops the copy. Run from the backend folder on the VPS, about once a month:
#
#     bash scripts/restore_drill.sh
#
# Exit code 0 = restore worked. A count difference is normal for busy collections (orders placed since the dump).
set -euo pipefail
DB="${DB_NAME:-$(grep -E '^DB_NAME=' .env 2>/dev/null | cut -d= -f2 || true)}"
DB="${DB:-dropforge}"
DRILL="${DB}_drill"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

echo "1/4 downloading the newest dump from R2"
docker compose exec -T api python scripts/fetch_backup.py > "$TMP/db.archive.gz"
SIZE=$(stat -c %s "$TMP/db.archive.gz")
[ "$SIZE" -gt 1000 ] || { echo "dump is only $SIZE bytes: backup is broken"; exit 1; }
echo "    $((SIZE / 1024)) KB"

echo "2/4 restoring into $DRILL (live database untouched)"
docker compose exec -T mongo mongorestore --quiet --archive --gzip --drop \
  --nsFrom="${DB}.*" --nsTo="${DRILL}.*" < "$TMP/db.archive.gz"

echo "3/4 comparing document counts (live vs restored)"
COUNT_JS='const live = db.getSiblingDB("'"$DB"'"), drill = db.getSiblingDB("'"$DRILL"'");
let bad = 0;
live.getCollectionNames().sort().forEach(c => {
  const a = live[c].estimatedDocumentCount(), b = drill[c].estimatedDocumentCount();
  if (b === 0 && a > 0) bad++;
  print(c.padEnd(28) + String(a).padStart(9) + String(b).padStart(9) + (b === 0 && a > 0 ? "   <- EMPTY IN BACKUP" : ""));
});
quit(bad ? 2 : 0);'
docker compose exec -T mongo mongosh --quiet --eval "$COUNT_JS" && OK=1 || OK=0

echo "4/4 dropping $DRILL"
docker compose exec -T mongo mongosh --quiet --eval "db.getSiblingDB('$DRILL').dropDatabase()" > /dev/null

if [ "$OK" = 1 ]; then echo "RESTORE DRILL PASSED"; else echo "RESTORE DRILL FAILED: some collections are empty in the backup"; exit 2; fi
