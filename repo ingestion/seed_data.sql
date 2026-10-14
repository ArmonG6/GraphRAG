-- Demo data for the GitHub/RAG schema (schema.sql).
-- Run AFTER schema.sql. Insert-only: it never drops anything.
-- Uses high ids (9000001+) for users/repos so it won't collide with real GitHub ids you load later;
-- if you re-run it, delete the old demo rows first (the DELETE block below does this).

-- run "psql -h localhost -U postgres -d rag_db -f seed_data.sql"

BEGIN;

DELETE FROM repositories WHERE id BETWEEN 9100001 AND 9100003;   -- cascades to commits, files, etc.
DELETE FROM users        WHERE id BETWEEN 9000001 AND 9000005;

INSERT INTO users (id, login, name, type, company, location, bio, public_repos, followers, avatar_url, html_url, created_at) VALUES
  (9000001, 'alice', 'Alice Johnson', 'User', 'Acme', 'Pittsburgh, PA', 'Backend engineer', 12, 340, 'https://avatars.example.test/alice', 'https://github.com/alice', now() - interval '3 years'),
  (9000002, 'bob', 'Bob Smith', 'User', 'Acme', 'Austin, TX', 'Frontend engineer', 8, 120, 'https://avatars.example.test/bob', 'https://github.com/bob', now() - interval '3 years'),
  (9000003, 'carol', 'Carol Davis', 'User', NULL, 'Berlin, DE', 'Open source tinkerer', 25, 900, 'https://avatars.example.test/carol', 'https://github.com/carol', now() - interval '3 years'),
  (9000004, 'acme-org', 'Acme Inc', 'Organization', 'Acme', 'Remote', 'We build payments tooling', 6, 5200, 'https://avatars.example.test/acme-org', 'https://github.com/acme-org', now() - interval '3 years'),
  (9000005, 'ci-bot[bot]', 'CI Bot', 'Bot', NULL, NULL, NULL, 0, 0, 'https://avatars.example.test/ci-bot[bot]', 'https://github.com/ci-bot[bot]', now() - interval '3 years');

INSERT INTO repositories (id, owner_id, name, full_name, description, language, topics, fork, archived, stargazers_count, forks_count, html_url, created_at, pushed_at) VALUES
  (9100001, 9000004, 'payments-api', 'acme-org/payments-api', 'Payments REST API with webhook retries', 'Python', ARRAY['payments','api','fastapi'], False, false, 410, 38, 'https://github.com/acme-org/payments-api', now() - interval '2 years', now() - interval '2 days'),
  (9100002, 9000004, 'web-dashboard', 'acme-org/web-dashboard', 'Admin dashboard for payments', 'TypeScript', ARRAY['react','dashboard'], False, false, 95, 12, 'https://github.com/acme-org/web-dashboard', now() - interval '2 years', now() - interval '2 days'),
  (9100003, 9000001, 'cli-tools', 'alice/cli-tools', 'Small command line utilities', 'Go', ARRAY['cli','golang'], False, false, 17, 2, 'https://github.com/alice/cli-tools', now() - interval '2 years', now() - interval '2 days');

INSERT INTO repository_contributors (repository_id, user_id, contributions) VALUES
  (9100001, 9000001, 142), (9100001, 9000002, 31), (9100001, 9000003, 12), (9100001, 9000005, 55),
  (9100002, 9000002, 98),  (9100002, 9000001, 14),
  (9100003, 9000001, 63),  (9100003, 9000003, 9);

INSERT INTO commits (repository_id, sha, message, author_id, author_name, author_email, committed_at, additions, deletions, html_url, llm_data) VALUES
  (9100001, 'b78f576611ec06f96af3ca654c22172a5d746c40', 'Initial FastAPI project skeleton', 9000001, 'Alice Johnson', 'alice@acme.test', now() - interval '60 days', 210, 0, 'https://github.com/x/commit/b78f576611ec06f96af3ca654c22172a5d746c40', NULL),
  (9100001, 'c5fd961c9f737a955a308050062e7a2c34ee67c3', 'Add payment model and migrations', 9000001, 'Alice Johnson', 'alice@acme.test', now() - interval '56 days', 180, 4, 'https://github.com/x/commit/c5fd961c9f737a955a308050062e7a2c34ee67c3', '{"summary": "Adds the payment data model and DB migrations", "task": "payments-core", "category": "feature", "priority": "high", "skills": ["postgres", "sqlalchemy"]}'),
  (9100001, 'e4fbe62d887b8cdee986e6be781203d8d938bbd5', 'Add webhook endpoint for Stripe events', 9000002, 'Bob Smith', 'bob@acme.test', now() - interval '52 days', 140, 10, 'https://github.com/x/commit/e4fbe62d887b8cdee986e6be781203d8d938bbd5', '{"summary": "Adds an endpoint that receives Stripe webhook events", "task": "payment-reliability", "category": "feature", "priority": "high", "skills": ["stripe-api", "fastapi"]}'),
  (9100001, '1b9645e71bb4d1ce9c48520b78a3d94f3f9a6a62', 'Fix race condition in webhook handler', 9000003, 'Carol Davis', 'carol@users.test', now() - interval '48 days', 22, 15, 'https://github.com/x/commit/1b9645e71bb4d1ce9c48520b78a3d94f3f9a6a62', '{"summary": "Fixes a race condition that double-processed webhooks", "task": "payment-reliability", "category": "bugfix", "priority": "critical", "skills": ["concurrency", "postgres"]}'),
  (9100001, '4197f5d83381787bd4639867c8997940a24a0832', 'Add retry logic to payment webhook', 9000001, 'Alice Johnson', 'alice@acme.test', now() - interval '44 days', 96, 8, 'https://github.com/x/commit/4197f5d83381787bd4639867c8997940a24a0832', NULL),
  (9100001, '826f05c1f92a4f413892307852a72987f0e23bee', 'Update README with setup instructions', NULL, 'Dan Unknown', 'dan@personal.test', now() - interval '40 days', 30, 2, 'https://github.com/x/commit/826f05c1f92a4f413892307852a72987f0e23bee', NULL),
  (9100001, 'e88b9eb4a293437625227c529460d0e00a216e9d', 'Merge branch ''feature/retries''', 9000001, 'Alice Johnson', 'alice@acme.test', now() - interval '36 days', 0, 0, 'https://github.com/x/commit/e88b9eb4a293437625227c529460d0e00a216e9d', NULL),
  (9100002, 'ee17560c8b77385b5bb8d8687820f9b82f3fdcdf', 'Scaffold React dashboard', 9000002, 'Bob Smith', 'bob@acme.test', now() - interval '32 days', 320, 0, 'https://github.com/x/commit/ee17560c8b77385b5bb8d8687820f9b82f3fdcdf', '{"summary": "Creates the React dashboard project", "task": "dashboard-v1", "category": "feature", "priority": "normal", "skills": ["react", "typescript"]}'),
  (9100002, 'ce9ed66d82df7ce028a8623498350e2fb4412132', 'Add payments table component', 9000002, 'Bob Smith', 'bob@acme.test', now() - interval '28 days', 150, 12, 'https://github.com/x/commit/ce9ed66d82df7ce028a8623498350e2fb4412132', NULL),
  (9100002, '7cfd024b513673d9b90b6432f97d06812fec5f2b', 'Wire dashboard to payments API', 9000001, 'Alice Johnson', 'alice@acme.test', now() - interval '24 days', 64, 20, 'https://github.com/x/commit/7cfd024b513673d9b90b6432f97d06812fec5f2b', NULL),
  (9100003, '2f22765d04931a078909145ca628d2264c852d7d', 'Add file renamer CLI', 9000001, 'Alice Johnson', 'alice@acme.test', now() - interval '20 days', 120, 0, 'https://github.com/x/commit/2f22765d04931a078909145ca628d2264c852d7d', NULL),
  (9100003, '6b1f53303a732ccc8c6aae6640399827c15250e3', 'Fix panic on empty directory', 9000003, 'Carol Davis', 'carol@users.test', now() - interval '16 days', 9, 3, 'https://github.com/x/commit/6b1f53303a732ccc8c6aae6640399827c15250e3', '{"summary": "Prevents a crash when the directory has no files", "task": "cli-stability", "category": "bugfix", "priority": "normal", "skills": ["golang"]}');

-- parent links are matched by SHA; a few point at commits outside the dataset on purpose
INSERT INTO commit_parents (commit_id, parent_sha, position)
SELECT c.id, v.parent_sha, v.pos
FROM (VALUES
  ('b78f576611ec06f96af3ca654c22172a5d746c40', '4ff4631a51722c5b8099d51dbbb05630b40c60eb', 0),
  ('c5fd961c9f737a955a308050062e7a2c34ee67c3', 'b78f576611ec06f96af3ca654c22172a5d746c40', 0),
  ('e4fbe62d887b8cdee986e6be781203d8d938bbd5', 'c5fd961c9f737a955a308050062e7a2c34ee67c3', 0),
  ('1b9645e71bb4d1ce9c48520b78a3d94f3f9a6a62', 'e4fbe62d887b8cdee986e6be781203d8d938bbd5', 0),
  ('4197f5d83381787bd4639867c8997940a24a0832', 'e4fbe62d887b8cdee986e6be781203d8d938bbd5', 0),
  ('826f05c1f92a4f413892307852a72987f0e23bee', '1b9645e71bb4d1ce9c48520b78a3d94f3f9a6a62', 0),
  ('e88b9eb4a293437625227c529460d0e00a216e9d', '826f05c1f92a4f413892307852a72987f0e23bee', 0),
  ('e88b9eb4a293437625227c529460d0e00a216e9d', '4197f5d83381787bd4639867c8997940a24a0832', 1),
  ('ee17560c8b77385b5bb8d8687820f9b82f3fdcdf', '0d4abf770440e77a59a4387624ca3c9a29556ac0', 0),
  ('ce9ed66d82df7ce028a8623498350e2fb4412132', 'ee17560c8b77385b5bb8d8687820f9b82f3fdcdf', 0),
  ('7cfd024b513673d9b90b6432f97d06812fec5f2b', 'ce9ed66d82df7ce028a8623498350e2fb4412132', 0),
  ('2f22765d04931a078909145ca628d2264c852d7d', '1e6c67393137d905a1db5077d00fe820a85438f3', 0),
  ('6b1f53303a732ccc8c6aae6640399827c15250e3', '2f22765d04931a078909145ca628d2264c852d7d', 0)
) AS v(sha, parent_sha, pos)
JOIN commits c ON c.sha = v.sha;

INSERT INTO files (repository_id, path) VALUES
  (9100001, 'app/main.py'),
  (9100001, 'app/models/payment.py'),
  (9100001, 'app/webhooks.py'),
  (9100001, 'README.md'),
  (9100001, 'migrations/001_init.sql'),
  (9100002, 'src/App.tsx'),
  (9100002, 'src/components/PaymentsTable.tsx'),
  (9100003, 'main.go'),
  (9100003, 'rename/rename.go');

INSERT INTO commit_files (commit_id, file_id, status, additions, deletions, previous_filename, patch)
SELECT c.id, f.id, v.status, v.additions, v.deletions, v.previous_filename, v.patch
FROM (VALUES
  ('b78f576611ec06f96af3ca654c22172a5d746c40', 9100001, 'app/main.py', 'added', 60, 0, NULL, '@@ -0,0 +1,60 @@
+from fastapi import FastAPI
+app = FastAPI()'),
  ('c5fd961c9f737a955a308050062e7a2c34ee67c3', 9100001, 'app/models/payment.py', 'added', 90, 0, NULL, '@@ -0,0 +1,90 @@
+class Payment(Base):
+    __tablename__ = "payments"'),
  ('c5fd961c9f737a955a308050062e7a2c34ee67c3', 9100001, 'migrations/001_init.sql', 'added', 90, 0, NULL, '@@ -0,0 +1,90 @@
+CREATE TABLE payments (...);'),
  ('e4fbe62d887b8cdee986e6be781203d8d938bbd5', 9100001, 'app/webhooks.py', 'added', 140, 0, NULL, '@@ -0,0 +1,140 @@
+@app.post("/webhooks/stripe")'),
  ('e4fbe62d887b8cdee986e6be781203d8d938bbd5', 9100001, 'app/main.py', 'modified', 4, 2, NULL, '@@ -1,2 +1,4 @@
+from app.webhooks import router'),
  ('1b9645e71bb4d1ce9c48520b78a3d94f3f9a6a62', 9100001, 'app/webhooks.py', 'modified', 22, 15, NULL, '@@ -40,15 +40,22 @@
-    process(event)
+    with lock(event.id): process(event)'),
  ('4197f5d83381787bd4639867c8997940a24a0832', 9100001, 'app/webhooks.py', 'modified', 96, 8, NULL, '@@ -60,8 +60,96 @@
+    for attempt in range(MAX_RETRIES):'),
  ('826f05c1f92a4f413892307852a72987f0e23bee', 9100001, 'README.md', 'modified', 30, 2, NULL, '@@ -1,2 +1,30 @@
+## Setup'),
  ('ee17560c8b77385b5bb8d8687820f9b82f3fdcdf', 9100002, 'src/App.tsx', 'added', 320, 0, NULL, '@@ -0,0 +1,320 @@
+export default function App() {}'),
  ('ce9ed66d82df7ce028a8623498350e2fb4412132', 9100002, 'src/components/PaymentsTable.tsx', 'added', 150, 0, NULL, '@@ -0,0 +1,150 @@
+export function PaymentsTable() {}'),
  ('ce9ed66d82df7ce028a8623498350e2fb4412132', 9100002, 'src/App.tsx', 'modified', 0, 12, NULL, '@@ -10,12 +10,0 @@
-placeholder'),
  ('7cfd024b513673d9b90b6432f97d06812fec5f2b', 9100002, 'src/components/PaymentsTable.tsx', 'modified', 64, 20, NULL, '@@ -5,20 +5,64 @@
+fetch("/api/payments")'),
  ('2f22765d04931a078909145ca628d2264c852d7d', 9100003, 'main.go', 'added', 70, 0, NULL, '@@ -0,0 +1,70 @@
+package main'),
  ('2f22765d04931a078909145ca628d2264c852d7d', 9100003, 'rename/rename.go', 'added', 50, 0, NULL, '@@ -0,0 +1,50 @@
+package rename'),
  ('6b1f53303a732ccc8c6aae6640399827c15250e3', 9100003, 'rename/rename.go', 'renamed', 9, 3, 'rename/old_rename.go', '@@ -20,3 +20,9 @@
+if len(files) == 0 { return }')
) AS v(sha, repository_id, path, status, additions, deletions, previous_filename, patch)
JOIN commits c ON c.sha = v.sha AND c.repository_id = v.repository_id
JOIN files   f ON f.path = v.path AND f.repository_id = v.repository_id;

COMMIT;