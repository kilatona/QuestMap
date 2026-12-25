CREATE TABLE IF NOT EXISTS users (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 name text UNIQUE NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO users(name) VALUES ('owner') ON CONFLICT DO NOTHING;

-- Keep the login identifier separate from the editable public-facing name.
ALTER TABLE users ADD COLUMN IF NOT EXISTS display_name varchar(60) NOT NULL DEFAULT 'Пользователь';
ALTER TABLE users ADD COLUMN IF NOT EXISTS bio varchar(240) NOT NULL DEFAULT '';
ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_color varchar(12) NOT NULL DEFAULT 'violet';

CREATE TABLE IF NOT EXISTS logins (
 token_hash text PRIMARY KEY, user_id bigint NOT NULL REFERENCES users ON DELETE CASCADE,
 expires_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS roadmaps (
 id uuid PRIMARY KEY, owner_id bigint NOT NULL REFERENCES users ON DELETE CASCADE,
 title varchar(80) NOT NULL, version bigint NOT NULL DEFAULT 1,
 updated_at timestamptz NOT NULL DEFAULT now(), last_write uuid NOT NULL, demo boolean NOT NULL DEFAULT false
);
CREATE TABLE IF NOT EXISTS settings (
 user_id bigint PRIMARY KEY REFERENCES users ON DELETE CASCADE,
 last_map uuid REFERENCES roadmaps ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS tasks (
 map_id uuid NOT NULL REFERENCES roadmaps ON DELETE CASCADE,
 id int NOT NULL, position int NOT NULL, title varchar(80) NOT NULL,
 kind text NOT NULL, x double precision NOT NULL, y double precision NOT NULL,
 done boolean NOT NULL, PRIMARY KEY (map_id,id)
);
CREATE TABLE IF NOT EXISTS connections (
 map_id uuid NOT NULL, position int NOT NULL, source int NOT NULL, target int NOT NULL,
 PRIMARY KEY (map_id,source,target), CHECK (source <> target),
 FOREIGN KEY (map_id,source) REFERENCES tasks ON DELETE CASCADE,
 FOREIGN KEY (map_id,target) REFERENCES tasks ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS focus_sessions (
 map_id uuid NOT NULL, task_id int NOT NULL, position int NOT NULL,
 kind text NOT NULL CHECK (kind IN ('focus','manual','legacy')),
 started_ms bigint, duration_ms bigint CHECK (duration_ms >= 0),
 PRIMARY KEY (map_id,task_id,position),
 FOREIGN KEY (map_id,task_id) REFERENCES tasks ON DELETE CASCADE,
 CHECK (duration_ms IS NOT NULL OR (started_ms IS NOT NULL AND kind='focus'))
);
CREATE UNIQUE INDEX IF NOT EXISTS single_timer ON focus_sessions(map_id) WHERE duration_ms IS NULL;

ALTER TABLE roadmaps ADD COLUMN IF NOT EXISTS blocks jsonb NOT NULL DEFAULT '[]'::jsonb;

ALTER TABLE tasks ADD COLUMN IF NOT EXISTS description text NOT NULL DEFAULT '';

-- Endpoints may be tasks (positive IDs) or free blocks (negative IDs).
-- Both endpoints are validated by Graph within the map being saved.
CREATE TABLE IF NOT EXISTS vertical_connections (
 map_id uuid NOT NULL REFERENCES roadmaps ON DELETE CASCADE,
 position int NOT NULL, source int NOT NULL, target int NOT NULL,
 PRIMARY KEY (map_id,source,target),
 CHECK (source <> target AND source <> 0 AND target <> 0)
);

-- Horizontal edges with a frame endpoint. Frame geometry lives in roadmaps.blocks.
CREATE TABLE IF NOT EXISTS group_connections (
 map_id uuid NOT NULL REFERENCES roadmaps ON DELETE CASCADE,
 position int NOT NULL, source int NOT NULL, target int NOT NULL,
 PRIMARY KEY (map_id,source,target),
 CHECK (source <> target AND source <> 0 AND target <> 0 AND (source < 0 OR target < 0))
);

CREATE TABLE IF NOT EXISTS skills (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 user_id bigint NOT NULL REFERENCES users ON DELETE CASCADE,
 name varchar(80) NOT NULL, kind text NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS skill_name ON skills(user_id,lower(name));
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS skill_id uuid REFERENCES skills(id);

ALTER TABLE tasks ADD COLUMN IF NOT EXISTS daily boolean NOT NULL DEFAULT false;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS completed_on date;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS quick_focus boolean NOT NULL DEFAULT false;

-- Prior daily runs keep the skill they were credited to, even after reassignment.
ALTER TABLE focus_sessions ADD COLUMN IF NOT EXISTS archived_on date;
ALTER TABLE focus_sessions ADD COLUMN IF NOT EXISTS archived_skill uuid REFERENCES skills(id);

ALTER TABLE skills ADD COLUMN IF NOT EXISTS metric text NOT NULL DEFAULT 'hours'
 CHECK (metric IN ('hours','tasks'));

-- Decisions outlive the editor's delete/reinsert of all tasks on every save.
-- A NULL slot means a rejected completion. A NULL skill means it was undone.
-- run_day identifies a daily occurrence; 0001-01-01 identifies a one-off task.
CREATE TABLE IF NOT EXISTS task_skill_claims (
 user_id bigint NOT NULL REFERENCES users ON DELETE CASCADE,
 map_id uuid NOT NULL REFERENCES roadmaps ON DELETE CASCADE,
 task_id int NOT NULL,
 run_day date NOT NULL,
 skill_id uuid REFERENCES skills(id),
 recorded_on date,
 slot smallint CHECK (slot BETWEEN 1 AND 5),
 PRIMARY KEY (map_id,task_id,run_day),
 UNIQUE (user_id,recorded_on,slot)
);

CREATE INDEX IF NOT EXISTS skill_claim_total ON task_skill_claims(user_id,skill_id)
 WHERE slot IS NOT NULL;

-- Preserve pre-limit progress on upgrade. Undated legacy credits consume no
-- slots today. Rejected rows are persisted too, so a restart never promotes them.
INSERT INTO task_skill_claims(user_id,map_id,task_id,run_day,skill_id,slot)
SELECT r.owner_id,t.map_id,t.id,coalesce(t.completed_on,DATE '0001-01-01'),t.skill_id,1
FROM tasks t JOIN roadmaps r ON r.id=t.map_id JOIN skills s ON s.id=t.skill_id
WHERE t.done AND NOT r.demo AND s.metric='tasks'
 AND NOT EXISTS (SELECT 1 FROM task_skill_claims)
UNION ALL
SELECT DISTINCT r.owner_id,f.map_id,f.task_id,f.archived_on,f.archived_skill,1
FROM focus_sessions f JOIN roadmaps r ON r.id=f.map_id JOIN skills s ON s.id=f.archived_skill
WHERE f.archived_on IS NOT NULL AND NOT r.demo AND s.metric='tasks'
 AND NOT EXISTS (SELECT 1 FROM task_skill_claims)
ON CONFLICT DO NOTHING;
