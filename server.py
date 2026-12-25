"""QuestMap: private single-owner API. Times are milliseconds since UTC epoch."""
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from graphlib import TopologicalSorter, CycleError
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID
import os
import secrets

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, StringConstraints, model_validator
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

ROOT = Path(__file__).parent
CODE = os.environ["QUESTMAP_CODE"]
if len(CODE.strip()) < 3:
    raise RuntimeError("Generate a private access code of at least 3 characters")


def db():
    return psycopg.connect(os.getenv("DATABASE_URL", ""), row_factory=dict_row, connect_timeout=5, prepare_threshold=None)


@asynccontextmanager
async def lifespan(app):
    with db() as c:
        c.execute((ROOT / "schema.sql").read_text())
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def headers(request: Request, call_next):
    if request.method not in ("GET", "HEAD"):
        if request.headers.get("x-questmap") != "1":
            return JSONResponse({"detail": "Missing client header"}, 403)
        if int(request.headers.get("content-length", "0")) > 16_000_000:
            return JSONResponse({"detail": "Map too large"}, 413)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "img-src data:; connect-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'"
    )
    return response


@app.api_route("/", methods=["GET", "HEAD"])
@app.get("/index.html")
def page():
    return FileResponse(ROOT / "index.html")


@app.get("/health")
def health():
    with db() as c:
        c.execute("SELECT 1 FROM users LIMIT 1")
    return {"ok": True}


def digest(token):
    return sha256(token.encode()).hexdigest()


def owner(c, request):
    row = c.execute("SELECT user_id FROM logins WHERE token_hash=%s AND expires_at>now()",
                    (digest(request.cookies.get("qm_session", "")),)).fetchone()
    if not row:
        raise HTTPException(401)
    return row["user_id"]


class Credentials(BaseModel):
    code: str


@app.post("/api/login")
def login(data: Credentials, response: Response):
    if not secrets.compare_digest(data.code.encode(), CODE.encode()):
        raise HTTPException(401)
    token = secrets.token_urlsafe(32)
    with db() as c:
        c.execute("DELETE FROM logins WHERE expires_at<=now()")
        c.execute("""INSERT INTO logins SELECT %s,id,now()+interval '30 days'
                     FROM users WHERE name='owner'""", (digest(token),))
    response.set_cookie("qm_session", token, max_age=2592000, httponly=True, samesite="strict")
    return {"ok": True}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    with db() as c:
        c.execute("DELETE FROM logins WHERE token_hash=%s",
                  (digest(request.cookies.get("qm_session", "")),))
    response.delete_cookie("qm_session")
    return {"ok": True}


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Millis = Annotated[int, Field(ge=0, le=10**14)]


class Interval(BaseModel):
    kind: Literal["manual", "focus", "legacy"]
    at: Millis | None
    ms: Millis


Icon = Literal["bulb","search","layers","code","rocket","flag","book","box",
               "pencil","person","clock","note","list","table","music","camera",
               "heart","star","globe","chart","weight","cap","chat","bolt"]


class Skill(BaseModel):
    name: Name
    kind: Icon
    metric: Literal["hours", "tasks"] = "hours"


class PastInterval(Interval):
    archived_on: date
    archived_skill: UUID | None = None


def moscow_day():
    return datetime.now(timezone(timedelta(hours=3))).date()


class Task(BaseModel):
    id: int = Field(gt=0, le=10**9)
    title: Name
    description: str = Field(default="", max_length=10000)
    kind: Icon
    skill_id: UUID | None = None
    daily: bool = False
    completed_on: date | None = None
    quick_focus: bool = False
    history: list[PastInterval] = Field(default_factory=list)
    x: float = Field(ge=-1e7, le=1e7)
    y: float = Field(ge=-1e7, le=1e7)
    done: bool = False
    elapsed: Millis = 0
    started: Millis | None = None
    log: list[Interval] = Field(default_factory=list)

    def for_day(self, today: date):
        """Project the current run without creating a write conflict at midnight."""
        if not self.daily or not self.done:
            self.completed_on = None
            return self
        # A zero-duration entry keeps an untimed daily completion in the same
        # archive as timed runs, including across export and re-import.
        if not self.log:
            self.log.append(Interval(kind="legacy", at=None, ms=0))
        if not self.completed_on or self.completed_on > today:
            self.completed_on = today
        elif self.completed_on < today:
            self.history.extend(PastInterval(**item.model_dump(), archived_on=self.completed_on,
                                             archived_skill=self.skill_id) for item in self.log)
            self.log = []
            self.elapsed = 0
            self.done = False
            self.completed_on = None
        return self


class Block(BaseModel):
    # Negative IDs keep free blocks separate from positive task IDs.
    id: int = Field(lt=0, ge=-10**9)
    title: Name
    description: str = Field(default="", max_length=10000)
    x: float = Field(ge=-1e7, le=1e7)
    y: float = Field(ge=-1e7, le=1e7)


class Note(Block):
    type: Literal["note"]
    # Allow an old 20k note plus its former 10k description and a blank line.
    text: str = Field(max_length=30002)
    w: int = Field(default=272, ge=176, le=4096, strict=True)
    minHeight: int = Field(default=100, ge=100, le=8192, strict=True)


class ListItem(BaseModel):
    text: str = Field(max_length=500)
    done: bool


class Checklist(Block):
    type: Literal["list"]
    items: list[ListItem] = Field(min_length=1, max_length=200)


class Table(Block):
    type: Literal["table"]
    rows: list[list[Annotated[str, Field(max_length=500)]]] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def rectangular(self):
        width = len(self.rows[0])
        if not 1 <= width <= 20 or any(len(row) != width for row in self.rows):
            raise ValueError("Invalid table size")
        return self


class Group(Block):
    type: Literal["group"]
    w: int = Field(ge=288, le=100000)
    h: int = Field(ge=208, le=100000)


class Graph(BaseModel):
    blocks: list[Annotated[Note | Checklist | Table | Group, Field(discriminator="type")]] = Field(
        default_factory=list, max_length=500)

    title: Name
    demo: bool = False
    origin: UUID | None = None
    draft: bool = False
    nodes: list[Task] = Field(max_length=2000)
    edges: list[tuple[int,int] | tuple[int,int,Literal["v"]]] = Field(max_length=10000)

    @model_validator(mode="after")
    def check_graph(self):
        if len({b.id for b in self.blocks}) != len(self.blocks):
            raise ValueError("Duplicate block")
        points = {n.id:n.x for n in self.nodes}
        ids = set(points).union(b.id for b in self.blocks)
        if len(points) != len(self.nodes) or len({e[:2] for e in self.edges}) != len(self.edges):
            raise ValueError("Duplicate task or edge")
        widths = {n.id: 216 for n in self.nodes}
        for group in self.blocks:
            if isinstance(group, Group):
                points[group.id] = group.x
                widths[group.id] = group.w
        order = TopologicalSorter()
        for edge in self.edges:
            a,b = edge[:2]
            if a not in ids or b not in ids or a == b:
                raise ValueError("Invalid endpoints")
            if len(edge) == 2 and (a not in points or b not in points or points[a]+widths[a]+36 > points[b]):
                raise ValueError("Invalid left-to-right connection")
            order.add(b,a)
        try:
            order.prepare()
        except CycleError as exc:
            raise ValueError("Cyclic connections") from exc
        if sum(n.started is not None for n in self.nodes)>1:
            raise ValueError("Only one running task per map")
        for n in self.nodes:
            if n.started is not None and (n.done or not n.started):
                raise ValueError("Invalid timer")
            if n.elapsed and not n.log:
                n.log.append(Interval(kind="legacy",at=None,ms=n.elapsed))
            if sum(item.ms for item in n.log)!=n.elapsed:
                raise ValueError("Invalid elapsed duration")
        return self


class Change(BaseModel):
    version: int = Field(ge=0)
    write: UUID
    graph: Graph


class Profile(BaseModel):
    display_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
    bio: Annotated[str, StringConstraints(strip_whitespace=True, max_length=240)]
    avatar_color: Literal["violet", "blue", "jade", "amber", "rose"]


def progress_summary(projects):
    """Live task counts and lifetime rewards have different lifecycles."""
    completed = sum(p["done"] for p in projects)
    tasks = sum(p["total"] for p in projects)
    finished = xp = 0
    for p in projects:
        regular = p.get("regular", p["total"])
        p["finished"] = regular > 0 and p.get("regular_done", p["done"]) == regular
        xp += 10 * p.get("credits", p["done"]) + 50 * int(p.get("bonus_earned", p["finished"]))
        finished += int(p["finished"])
    return dict(tasks=tasks, completed=completed, finished=finished,
                xp=xp, level=1 + xp // 100, remaining=100 - xp % 100)


@app.get("/api/skills")
def list_skills(request: Request):
    with db() as c:
        return c.execute("SELECT id,name,kind,metric FROM skills WHERE user_id=%s ORDER BY name",
                         (owner(c, request),)).fetchall()


@app.post("/api/skills")
def create_skill(data: Skill, request: Request):
    with db() as c:
        skill = c.execute("""INSERT INTO skills(user_id,name,kind,metric) VALUES(%s,%s,%s,%s)
            ON CONFLICT DO NOTHING RETURNING id,name,kind,metric""",
            (owner(c, request), data.name, data.kind, data.metric)).fetchone()
        if not skill:
            raise HTTPException(409, "Skill already exists")
        return skill


TASK_LIMIT = 5


def used_slots(c, uid, day):
    return {row["slot"] for row in c.execute("""
        SELECT slot FROM task_skill_claims
        WHERE user_id=%s AND recorded_on=%s AND slot IS NOT NULL""", (uid, day))}


def sync_skill_claims(c, uid, mid, graph, today):
    """Called under the owner row lock. Only the server chooses the quota day."""
    counted = {r["id"] for r in c.execute(
        "SELECT id FROM skills WHERE user_id=%s AND metric='tasks'", (uid,))}
    if not counted:
        return False

    # A daily run keeps the same key as it moves from done to history.
    runs = {}
    if not graph.demo:
        for task in graph.nodes:
            for item in task.history:
                if item.archived_skill in counted:
                    runs[task.id, item.archived_on] = item.archived_skill
            if task.done and task.skill_id in counted:
                runs[task.id, task.completed_on or date.min] = task.skill_id

    # Reopening or unassigning a task removes its point. Reserve its slot for
    # the rest of the day so cycling tasks cannot earn more than five credits.
    prior = {(r["task_id"], r["run_day"]):r for r in c.execute(
        """SELECT task_id,run_day,skill_id,recorded_on,slot
           FROM task_skill_claims WHERE map_id=%s""", (mid,))}
    present = {t.id for t in graph.nodes}
    updates, removals = [], []
    skipped = False
    for key, row in prior.items():
        tid, day = key
        if tid not in present or (day not in (date.min, today) and key not in runs):
            continue  # Removing a card or rolling over never revokes past credits.
        target = key
        # Turning daily repetition on/off for an already closed task is an
        # edit of this run, not a second completion.
        if key not in runs and day in (date.min, today):
            other = tid, (today if day == date.min else date.min)
            if other in runs and other not in prior:
                target = other
        if row["recorded_on"] != today and (not row["skill_id"] or target not in runs):
            removals.append((mid, *key))
            continue
        skill = runs.pop(target, None)
        if skill != row["skill_id"] or target != key:
            updates.append((skill, target[1], mid, *key))
            if skill and not row["slot"]:
                skipped = True

    with c.cursor() as cur:
        if removals:
            cur.executemany("""DELETE FROM task_skill_claims
                WHERE map_id=%s AND task_id=%s AND run_day=%s""", removals)
        if updates:
            cur.executemany("""UPDATE task_skill_claims SET skill_id=%s,run_day=%s
                WHERE map_id=%s AND task_id=%s AND run_day=%s""", updates)
        if not runs:
            return skipped
        used = used_slots(c, uid, today)
        free = iter(i for i in range(1, TASK_LIMIT+1) if i not in used)
        cur.executemany("""INSERT INTO task_skill_claims
            (user_id,map_id,task_id,run_day,skill_id,recorded_on,slot)
            VALUES(%s,%s,%s,%s,%s,%s,%s)""", [
            (uid, mid, tid, day, sid, today, next(free, None))
            for (tid, day), sid in runs.items()])
        return skipped or len(runs) > TASK_LIMIT - len(used)


def stop_locked_focus(c, uid, today):
    """Also enforce midnight when the last tab was closed during a timer."""
    # Like Task.for_day, this deterministic rollover doesn't invalidate edits.
    # An older client cannot resume this timer on save (see check_dependencies).
    c.execute("""
        WITH blocked AS (
            SELECT f.map_id,f.task_id,min(CASE WHEN t.daily AND t.done THEN
                (extract(epoch FROM ((t.completed_on+1)::timestamp AT TIME ZONE 'Europe/Moscow'))*1000)::bigint
                ELSE (extract(epoch FROM now())*1000)::bigint END) AS cutoff
            FROM focus_sessions f JOIN roadmaps r ON r.id=f.map_id
            JOIN (SELECT map_id,source,target FROM connections
                  UNION ALL SELECT map_id,source,target FROM vertical_connections) e
                ON e.map_id=f.map_id AND e.target=f.task_id
            JOIN tasks t ON t.map_id=e.map_id AND t.id=e.source
            WHERE r.owner_id=%s AND f.duration_ms IS NULL
              AND (NOT t.done OR (t.daily AND t.completed_on<%s))
            GROUP BY f.map_id,f.task_id
        )
        UPDATE focus_sessions f SET duration_ms=greatest(0,b.cutoff-f.started_ms)
        FROM blocked b WHERE f.map_id=b.map_id AND f.task_id=b.task_id
        AND f.duration_ms IS NULL""", (uid,today))


def check_dependencies(c, mid, graph, today):
    """Only direct task arrows require completion. Preserve existing work."""
    nodes = {n.id:n for n in graph.nodes}
    blocked = {b for a,b,*_ in graph.edges if a>0 and b>0 and not nodes[a].done}
    if not blocked:
        return
    previous = {r["id"]:r for r in c.execute("""
        SELECT t.id,t.done AND (NOT t.daily OR t.completed_on >= %s) AS done,
               CASE WHEN t.daily AND t.done AND t.completed_on<%s THEN 0
                    ELSE coalesce(sum(f.duration_ms),0) END AS elapsed,max(f.started_ms)
               FILTER (WHERE f.duration_ms IS NULL) AS started
        FROM tasks t LEFT JOIN focus_sessions f ON f.map_id=t.map_id
          AND f.task_id=t.id AND f.archived_on IS NULL
        WHERE t.map_id=%s AND t.id=ANY(%s) GROUP BY t.map_id,t.id""",
        (today,today,mid,list(blocked)))}
    for tid in blocked:
        task = nodes[tid]
        old = previous.get(tid, {})
        # Adding a predecessor or reopening it can end a running interval.
        limit = old.get("elapsed",0)
        if old.get("started") and task.log:
            last = task.log[-1]
            if last.kind == "focus" and last.at == old["started"]:
                limit += last.ms
        if task.started or (task.done and not old.get("done")) or task.elapsed > limit:
            raise HTTPException(423, {"task":tid,"reason":"Incomplete predecessor"})


@app.get("/api/profile")
def profile(request: Request):
    with db() as c:
        uid = owner(c, request)
        today = moscow_day()
        stop_locked_focus(c, uid, today)
        user = c.execute("""SELECT display_name,bio,avatar_color,created_at
            FROM users WHERE id=%s""", (uid,)).fetchone()
        # Aggregate separately so multiple focus intervals cannot inflate task counts.
        projects = c.execute("""
            SELECT r.id,r.title,r.updated_at,t.total,t.done,t.regular,t.regular_done,r.bonus_earned,
                   (SELECT count(*) FROM completions WHERE map_id=r.id) AS credits,
                   f.elapsed + (SELECT coalesce(sum(ms),0) FROM completions a
                       WHERE a.map_id=r.id AND NOT EXISTS (SELECT FROM tasks t
                           WHERE t.map_id=a.map_id AND t.id=a.task_id)) AS elapsed,f.started
            FROM roadmaps r
            CROSS JOIN LATERAL (
                SELECT count(*) AS total,
                       count(*) FILTER (WHERE NOT daily) AS regular,
                       count(*) FILTER (WHERE NOT daily AND done) AS regular_done,
                       count(*) FILTER (WHERE done AND
                           (NOT daily OR completed_on IS NULL OR completed_on >= %s)) AS done
                FROM tasks WHERE map_id=r.id
            ) t
            CROSS JOIN LATERAL (
                SELECT coalesce(sum(duration_ms),0)::bigint AS elapsed,
                       max(started_ms) FILTER (WHERE duration_ms IS NULL) AS started
                FROM focus_sessions WHERE map_id=r.id
            ) f
            WHERE r.owner_id=%s AND NOT r.demo AND NOT r.draft
            ORDER BY r.updated_at DESC,r.id""", (today,uid)).fetchall()
        # Count one row per completed task or prior day, regardless of how
        # many intervals it contains. The current run may have no timer at all.
        skills = c.execute("""
            WITH earned AS (
                SELECT a.* FROM completions a JOIN roadmaps r ON a.map_id=r.id
                WHERE r.owner_id=%s AND NOT r.demo AND NOT r.draft
            )
            SELECT s.id,s.name,s.kind,s.metric,
                   CASE WHEN s.metric='tasks' THEN (
                       SELECT count(*) FROM task_skill_claims a
                       WHERE a.user_id=s.user_id AND a.skill_id=s.id AND a.slot IS NOT NULL
                   ) ELSE count(c.skill_id) END AS completed,
                   CASE WHEN s.metric='hours' THEN coalesce(sum(c.ms),0)::bigint
                        ELSE 0 END AS elapsed
            FROM skills s LEFT JOIN earned c ON c.skill_id=s.id AND s.metric='hours'
            WHERE s.user_id=%s GROUP BY s.id ORDER BY elapsed DESC,s.name""", (uid,uid)).fetchall()
        quota = dict(used=len(used_slots(c, uid, today)), limit=TASK_LIMIT)
        activity = c.execute("""SELECT a.activity_on AS day,count(*) AS tasks
            FROM completions a JOIN roadmaps r ON r.id=a.map_id
            WHERE r.owner_id=%s AND NOT r.demo AND NOT r.draft
            AND a.activity_on BETWEEN %s AND %s
            GROUP BY a.activity_on ORDER BY a.activity_on""",
            (uid,today-timedelta(days=364),today)).fetchall()
    return dict(user=user, stats=progress_summary(projects), projects=projects, skills=skills,
                task_quota=quota, activity=activity, today=today)


@app.put("/api/profile")
def edit_profile(data: Profile, request: Request):
    with db() as c:
        uid = owner(c, request)
        return c.execute("""UPDATE users SET display_name=%s,bio=%s,avatar_color=%s
            WHERE id=%s RETURNING display_name,bio,avatar_color,created_at""",
            (data.display_name, data.bio, data.avatar_color, uid)).fetchone()


@app.get("/api/maps")
def maps(request: Request):
    with db() as c:
        uid = owner(c,request)
        rows = c.execute("""SELECT id,title,version,draft,updated_at, last_map=id AS active
            FROM roadmaps LEFT JOIN settings ON user_id=owner_id
            WHERE owner_id=%s ORDER BY updated_at DESC""",(uid,)).fetchall()
        return rows


@app.get("/api/maps/{mid}")
def read_map(mid: UUID, request: Request, since: int = -1):
    with db() as c:
        uid = owner(c,request)
        today = moscow_day()
        row = c.execute("""SELECT title,version,demo,draft,blocks FROM roadmaps
            WHERE id=%s AND owner_id=%s FOR SHARE""",(mid,uid)).fetchone()
        if not row:
            raise HTTPException(404)
        if since == row["version"]:
            return Response(status_code=204)
        stop_locked_focus(c, uid, today)
        tasks = c.execute("""SELECT id,title,kind,x,y,done,description,skill_id,daily,completed_on,quick_focus FROM tasks
            WHERE map_id=%s ORDER BY position""",(mid,)).fetchall()
        by_id = {}
        for task in tasks:
            task.update(elapsed=0,started=None,log=[],history=[])
            by_id[task["id"]] = task
        for item in c.execute("""SELECT task_id,kind,started_ms,duration_ms,archived_on,archived_skill FROM focus_sessions
            WHERE map_id=%s ORDER BY task_id,position""",(mid,)):
            task = by_id[item["task_id"]]
            if item["archived_on"]:
                task["history"].append(dict(kind=item["kind"],at=item["started_ms"],ms=item["duration_ms"],
                                            archived_on=item["archived_on"],archived_skill=item["archived_skill"]))
            elif item["duration_ms"] is None:
                task["started"] = item["started_ms"]
            else:
                task["elapsed"] += item["duration_ms"]
                task["log"].append(dict(kind=item["kind"],at=item["started_ms"],ms=item["duration_ms"]))
        for task in tasks:
            if task["daily"] and task["done"]:
                task.update(Task(**task).for_day(today).model_dump())
        edges = []
        for r in c.execute("""SELECT position,source,target,false AS vertical FROM connections WHERE map_id=%s
                UNION ALL SELECT position,source,target,false FROM group_connections WHERE map_id=%s
                UNION ALL SELECT position,source,target,true FROM vertical_connections WHERE map_id=%s
                ORDER BY position""",(mid,mid,mid)):
            edge = [r["source"],r["target"]]
            if r["vertical"]:
                edge.append("v")
            edges.append(edge)
        return {"version":row["version"],"graph":dict(origin=mid,draft=row["draft"],title=row["title"],demo=row["demo"],blocks=row["blocks"],nodes=tasks,edges=edges)}


def sync_progress(c, mid, today):
    # Explicit reopening revokes the editable run. Retain deleted cards and
    # previous days, including when an older editor omitted archived intervals.
    c.execute("""DELETE FROM completions a USING tasks t
        WHERE a.map_id=%s AND t.map_id=a.map_id AND t.id=a.task_id
          AND a.run_day IN (DATE '0001-01-01',%s)
          AND (NOT t.done OR a.run_day<>coalesce(t.completed_on,DATE '0001-01-01'))""",
        (mid,today))
    # Updating a title or skill must never move a one-off credit to today.
    c.execute("""INSERT INTO completions(map_id,task_id,run_day,skill_id,ms,activity_on)
        SELECT m.*,coalesce(nullif(m.run_day,DATE '0001-01-01'),%s)
        FROM map_runs m WHERE m.map_id=%s
        ON CONFLICT(map_id,task_id,run_day) DO UPDATE
        SET skill_id=excluded.skill_id,ms=excluded.ms
        WHERE completions.run_day IN (DATE '0001-01-01',%s)""", (today,mid,today))
    c.execute("""UPDATE roadmaps SET bonus_earned=true WHERE id=%s AND NOT bonus_earned
        AND EXISTS (SELECT FROM tasks WHERE map_id=%s AND NOT daily)
        AND NOT EXISTS (SELECT FROM tasks WHERE map_id=%s AND NOT daily AND NOT done)""",
        (mid, mid, mid))


def switch_focus(c, uid, mid, started):
    # The caller locks the owner, serializing concurrent starts across devices.
    # Bump the other map's version so a stale tab cannot restart its timer.
    return c.execute("""WITH paused AS (
        UPDATE focus_sessions f SET duration_ms=greatest(0,%s::bigint-f.started_ms)
        FROM roadmaps r WHERE f.map_id=r.id AND r.owner_id=%s AND r.id<>%s
          AND f.duration_ms IS NULL RETURNING f.map_id
        ) UPDATE roadmaps SET version=version+1,last_write=gen_random_uuid(),updated_at=now()
          WHERE id IN (SELECT map_id FROM paused) RETURNING id,version""", (started,uid,mid)).fetchone()


@app.put("/api/maps/{mid}")
def write_map(mid: UUID, change: Change, request: Request):
    graph = change.graph
    with db() as c:
        uid = owner(c,request)
        c.execute("SELECT id FROM users WHERE id=%s FOR UPDATE",(uid,))
        current = c.execute("SELECT version,last_write,draft FROM roadmaps WHERE id=%s AND owner_id=%s FOR UPDATE",
                            (mid,uid)).fetchone()
        if current and current["last_write"]==change.write:
            return {"version":current["version"],"draft":current["draft"]}
        if (current["version"] if current else 0)!=change.version:
            raise HTTPException(409,"Map changed")
        today = moscow_day()
        stop_locked_focus(c, uid, today)
        draft = current["draft"] if current else graph.draft or graph.origin not in (None, mid)
        assigned = {t.skill_id for t in graph.nodes if t.skill_id}
        assigned.update(item.archived_skill for t in graph.nodes for item in t.history if item.archived_skill)
        if assigned:
            owned = c.execute("SELECT id FROM skills WHERE user_id=%s AND id=ANY(%s)",
                              (uid, list(assigned))).fetchall()
            if len(owned) != len(assigned):
                raise HTTPException(422, "Unknown skill")
        if current:
            # Preserve fields omitted by older tabs. Explicit null clears a skill.
            fields = {"description", "skill_id", "daily", "quick_focus", "completed_on"}
            if any(not fields <= t.model_fields_set for t in graph.nodes):
                saved = {r["id"]:r for r in c.execute(
                    "SELECT id,description,skill_id,daily,quick_focus,completed_on FROM tasks WHERE map_id=%s", (mid,))}
                for t in graph.nodes:
                    if t.id in saved:
                        for field in fields - t.model_fields_set:
                            value = saved[t.id][field]
                            if field == "completed_on" and value and value < today:
                                # Older clients see a fresh task after rollover.
                                value = None
                            setattr(t, field, value)
            legacy = {t.id:t for t in graph.nodes if "history" not in t.model_fields_set
                      and not (t.daily and t.done and t.completed_on and t.completed_on < today)}
            if legacy:
                # Old editors discard history on load. Include yesterday's projected
                # intervals even when this is the first save since midnight.
                for item in c.execute("""SELECT f.task_id,f.kind,f.started_ms AS at,f.duration_ms AS ms,
                        coalesce(f.archived_on,t.completed_on) AS archived_on,
                        CASE WHEN f.archived_on IS NULL THEN t.skill_id ELSE f.archived_skill END AS archived_skill
                        FROM focus_sessions f JOIN tasks t ON t.map_id=f.map_id AND t.id=f.task_id
                        WHERE f.map_id=%s AND (f.archived_on IS NOT NULL OR
                              (t.daily AND t.done AND t.completed_on < %s))
                        ORDER BY f.task_id,f.position""", (mid,today)):
                    if item["task_id"] in legacy:
                        legacy[item["task_id"]].history.append(PastInterval(**item))
            # A tab running the previous editor may not send note dimensions.
            if any("description" not in b.model_fields_set or
                   (isinstance(b, Note) and not {"w", "minHeight"} <= b.model_fields_set)
                   for b in graph.blocks):
                saved_blocks = c.execute("SELECT blocks FROM roadmaps WHERE id=%s", (mid,)).fetchone()["blocks"]
                saved = {(b["id"],b["type"]):b for b in saved_blocks}
                for b in graph.blocks:
                    prior = saved.get((b.id, b.type), {})
                    if "description" not in b.model_fields_set:
                        b.description = prior.get("description", "")
                    if isinstance(b, Note):
                        for field in ("w", "minHeight"):
                            if field not in b.model_fields_set and field in prior:
                                setattr(b, field, prior[field])
        for task in graph.nodes:
            task.for_day(today)
            if draft and not current and task.started:
                # A stale snapshot must never take focus from the live project.
                task.started = None
        if current or not draft:
            check_dependencies(c, mid, graph, today)
        if current:
            c.execute("""UPDATE roadmaps SET title=%s,version=version+1,updated_at=now(),
                last_write=%s,demo=%s WHERE id=%s""",(graph.title,change.write,graph.demo,mid))
            c.execute("DELETE FROM vertical_connections WHERE map_id=%s",(mid,))
            c.execute("DELETE FROM group_connections WHERE map_id=%s",(mid,))
            c.execute("DELETE FROM tasks WHERE map_id=%s",(mid,))
        else:
            c.execute("""INSERT INTO roadmaps(id,owner_id,title,last_write,demo,draft)
                VALUES(%s,%s,%s,%s,%s,%s)""",(mid,uid,graph.title,change.write,graph.demo,draft))
        # Older clients omit blocks. Preserve them on edits made from those tabs.
        if "blocks" in graph.model_fields_set:
            blocks = Jsonb([b.model_dump(exclude_unset=isinstance(b, Note)) for b in graph.blocks])
            c.execute("UPDATE roadmaps SET blocks=%s WHERE id=%s", (blocks,mid))
        started = next((t.started for t in graph.nodes if t.started), None)
        switched = started and switch_focus(c, uid, mid, started)
        skipped = not draft and sync_skill_claims(c, uid, mid, graph, today)
        with c.cursor() as cur:
            cur.executemany("""INSERT INTO tasks(map_id,id,position,title,kind,x,y,done,description,skill_id,
                               daily,completed_on,quick_focus) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                [(mid,n.id,i,n.title,n.kind,n.x,n.y,n.done,n.description,n.skill_id,
                  n.daily,n.completed_on,n.quick_focus) for i,n in enumerate(graph.nodes)])
            cur.executemany("INSERT INTO connections VALUES(%s,%s,%s,%s)",
                [(mid,i,e[0],e[1]) for i,e in enumerate(graph.edges) if len(e)==2 and min(e)>0])
            cur.executemany("INSERT INTO group_connections VALUES(%s,%s,%s,%s)",
                [(mid,i,e[0],e[1]) for i,e in enumerate(graph.edges) if len(e)==2 and min(e)<0])
            cur.executemany("INSERT INTO vertical_connections VALUES(%s,%s,%s,%s)",
                [(mid,i,e[0],e[1]) for i,e in enumerate(graph.edges) if len(e)==3])
            sessions = []
            for n in graph.nodes:
                sessions.extend((mid,n.id,i,item.kind,item.at,item.ms,item.archived_on,item.archived_skill)
                                for i,item in enumerate(n.history))
                sessions.extend((mid,n.id,i,item.kind,item.at,item.ms,None,None)
                                for i,item in enumerate(n.log, start=len(n.history)))
                if n.started:
                    sessions.append((mid,n.id,len(n.history)+len(n.log),"focus",n.started,None,None,None))
            cur.executemany("""INSERT INTO focus_sessions(map_id,task_id,position,kind,started_ms,duration_ms,
                               archived_on,archived_skill) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",sessions)
        if not draft and not graph.demo:
            sync_progress(c, mid, today)
        c.execute("""INSERT INTO settings(user_id,last_map) VALUES(%s,%s)
            ON CONFLICT(user_id) DO UPDATE SET last_map=excluded.last_map""",(uid,mid))
    result = {"version":change.version+1}
    if switched:
        result["paused_other"] = True
        result["pause"] = dict(**switched, at=started)
    if draft:
        result["draft"] = True
    if skipped:
        result["skill_limit_reached"] = True
    return result
