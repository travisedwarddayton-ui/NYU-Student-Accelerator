#!/usr/bin/env bash
# Seed a synthetic NYU test student + the 7 target courses, WITHOUT the login/ingest
# LangGraphs (no OpenClaw/Populi scraping). Identity -> Mongo `students`; courses ->
# the student's FalkorDB graph as (:Student)-[:ENROLLED_IN]->(:LMSCourse {is_current:true}),
# which is exactly what the dashboard's read_current_courses() reads.
#
# Idempotent. Email sanitizes to the graph name via re.sub([^A-Za-z0-9_], "_") + the
# nyu_student_ prefix -> test@nyu.edu => graph nyu_student_test_nyu_edu.
set -euo pipefail

MONGO_CONTAINER="${MONGO_CONTAINER:-apostles-mongodb-1}"
FALKOR_CONTAINER="${FALKOR_CONTAINER:-apostles-falkordb-1}"
NYU_DB="${NYU_DB:-nyu_accelerator}"
EMAIL="${EMAIL:-test@nyu.edu}"
GRAPH="${GRAPH:-nyu_student_test_nyu_edu}"

echo ">> Mongo: identity in $NYU_DB.students"
sudo docker exec "$MONGO_CONTAINER" mongosh "$NYU_DB" --quiet --eval '
db.students.updateOne({email:"'"$EMAIL"'"},{$set:{
  email:"'"$EMAIL"'", name:"Test NYU Student", domain:"nyu.edu",
  university_domain:"nyu.edu", tenant_key:"nyu.edu",
  provider:"portal", sync_status:"active", onboarding_complete:true,
  created_at:"2026-07-16", updated_at:"2026-07-16"}},{upsert:true});
print("  students(test)="+db.students.countDocuments({email:"'"$EMAIL"'"}));'

echo ">> FalkorDB: :Student + 7 :LMSCourse (is_current=true) in $GRAPH"
sudo docker exec -i "$FALKOR_CONTAINER" redis-cli -x GRAPH.QUERY "$GRAPH" <<'CYPHER' | grep -vE "Cached|internal|^$" || true
MERGE (s:Student {email:'test@nyu.edu'})
SET s.name='Test NYU Student', s.university_domain='nyu.edu',
    s.onboarding_complete=true, s.updated_at='2026-07-16'
WITH s
UNWIND [
 {lms_id:'CCEA-UH-1009X', code:'CCEA-UH 1009X', title:'A Thousand and One Nights', instructor:'Paulo Lemos Horta'},
 {lms_id:'CCOL-UH-1013',  code:'CCOL-UH 1013',  title:'Colonialism and Postcolonialism', instructor:'NYUAD Core Faculty'},
 {lms_id:'CCOL-UH-1026',  code:'CCOL-UH 1026',  title:'Migration', instructor:'NYUAD Core Faculty'},
 {lms_id:'CCOL-UH-1002',  code:'CCOL-UH 1002',  title:'Indigeneity', instructor:'NYUAD Core Faculty'},
 {lms_id:'CORE-UA-400',   code:'CORE-UA 400',   title:'Texts and Ideas: The Cosmopolitan Imagination', instructor:'Cyrus R. K. Patell'},
 {lms_id:'GWM-UF-201',    code:'GWM-UF 201',    title:'Global Works and Society: Modernity', instructor:'Liberal Studies Faculty'},
 {lms_id:'APRGS-UF-101',  code:'APRGS-UF 101',  title:'Approaches to Global Studies', instructor:'Liberal Studies Faculty'}
] AS c
MERGE (course:LMSCourse {lms_id:c.lms_id})
SET course.code=c.code, course.title=c.title, course.instructor=c.instructor,
    course.term_start='2026-01-26', course.term_end='2026-05-15',
    course.status='active', course.progress=0, course.url='',
    course.is_current=true, course.image_status=''
MERGE (s)-[:ENROLLED_IN]->(course)
RETURN count(course) AS courses_linked
CYPHER
echo ">> Done. Verify on the dashboard with scripts/run_nyu_test_dash.sh"
