#!/usr/bin/env bash
# Recreate the NYU data model (Mongo + FalkorDB), cloned/renamed from the Apostles
# data model. STRUCTURE ONLY — collections + indexes and graph schema, NO Apostles
# content, PII, or confessional data (confessional isolation is a hard rule).
#
# Idempotent. Targets can be the shared Apostles engines (default) or a dedicated
# NYU stack — override the container names / hosts via the env vars below.
set -euo pipefail

MONGO_CONTAINER="${MONGO_CONTAINER:-apostles-mongodb-1}"
FALKOR_CONTAINER="${FALKOR_CONTAINER:-apostles-falkordb-1}"
SRC_DB="${SRC_DB:-dio}"                       # Apostles model to clone the shape from
NYU_DB="${NYU_DB:-nyu_accelerator}"
DUMP="${DUMP:-/mnt/projects/backups/nyu-accelerator/nyu_accelerator_structure.archive.gz}"

echo ">> Mongo: clone $SRC_DB structure+indexes -> $NYU_DB (0 documents)"
sudo docker exec "$MONGO_CONTAINER" mongosh --quiet --eval '
var src=db.getSiblingDB("'"$SRC_DB"'"), dst=db.getSiblingDB("'"$NYU_DB"'");
src.getCollectionNames().filter(c=>c.indexOf("system.")!==0).forEach(function(c){
  try{dst.createCollection(c);}catch(e){}
  src.getCollection(c).getIndexes().forEach(function(ix){
    if(ix.name==="_id_")return;
    var o={};["name","unique","sparse","partialFilterExpression","expireAfterSeconds",
      "weights","default_language","language_override","textIndexVersion",
      "2dsphereIndexVersion","collation"].forEach(k=>{if(ix[k]!==undefined)o[k]=ix[k];});
    try{dst.getCollection(c).createIndex(ix.key,o);}catch(e){print("  idx skip "+c+": "+e.message);}
  });
});
print("  collections="+dst.getCollectionNames().length);'

echo ">> FalkorDB: NYU namespace seed graphs (nyu_corpus_ / nyu_student_)"
sudo docker exec "$FALKOR_CONTAINER" redis-cli GRAPH.QUERY nyu_corpus_nyu_edu \
  "MERGE (i:Institution {id:'nyu_edu'}) SET i.name='New York University', i.subdomain='nyu', i.portal='brightspace', i.confessions='', i.tradition_raw='secular', i.provisioned=true RETURN i.name" >/dev/null
sudo docker exec "$FALKOR_CONTAINER" redis-cli GRAPH.QUERY nyu_student_dummy \
  "MERGE (s:PortalSession {seed:true}) RETURN s.seed" >/dev/null

echo ">> Done. Verify:"
sudo docker exec "$MONGO_CONTAINER" mongosh "$NYU_DB" --quiet --eval 'print("  mongo "+db.getName()+": "+db.getCollectionNames().length+" collections")'
sudo docker exec "$FALKOR_CONTAINER" redis-cli GRAPH.LIST | grep -i "^nyu_" | sed 's/^/  falkor graph: /'
