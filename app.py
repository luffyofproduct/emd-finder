import asyncio
import csv
import io
import json
import os
import threading
import time
import uuid
from typing import List, Optional

import requests
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import domain_finder

# Load API keys from local .env
load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), ".env"))

KR_URL = os.getenv("KEYWORD_RESEARCH_URL", "http://localhost:7070")
KE_API_KEY = os.getenv("KEYWORDS_EVERYWHERE_API_KEY", "")

app = FastAPI(title="EMD Finder")

# In-memory job store. Each job: {done, cancelled, events, result, error, created_at}
_jobs: dict = {}
_jobs_lock = threading.Lock()

JOB_TTL_SECONDS = 3600  # in-memory jobs expire after 1 hour
# Finished results are also persisted to disk so they survive server restarts
# (--reload wipes the in-memory store on every file change).
JOBS_DIR = os.path.join(os.path.dirname(__file__), "jobs")
JOB_FILE_TTL_SECONDS = 7 * 86400


def _cleanup_old_jobs() -> None:
    cutoff = time.time() - JOB_TTL_SECONDS
    with _jobs_lock:
        expired = [jid for jid, j in _jobs.items() if j.get("created_at", 0) < cutoff]
        for jid in expired:
            del _jobs[jid]
    try:
        file_cutoff = time.time() - JOB_FILE_TTL_SECONDS
        for fn in os.listdir(JOBS_DIR):
            path = os.path.join(JOBS_DIR, fn)
            if os.path.getmtime(path) < file_cutoff:
                os.remove(path)
    except OSError:
        pass


def _load_job_file(job_id: str) -> Optional[dict]:
    # job_id comes from a UUID we issued, but sanitize anyway before path use
    safe = "".join(c for c in job_id if c.isalnum() or c == "-")
    try:
        with open(os.path.join(JOBS_DIR, f"{safe}.json")) as f:
            return json.load(f)
    except Exception:
        return None


def _new_job() -> str:
    _cleanup_old_jobs()
    job_id = str(uuid.uuid4())
    with _jobs_lock:
        _jobs[job_id] = {
            "done": False,
            "cancelled": False,
            "events": [],
            "result": None,
            "error": None,
            "created_at": time.time(),
        }
    return job_id


def _push_event(job_id: str, event: dict) -> None:
    with _jobs_lock:
        if job_id in _jobs:
            _jobs[job_id]["events"].append(event)


def _finish_job(job_id: str, result=None, error: Optional[str] = None) -> None:
    with _jobs_lock:
        if job_id in _jobs:
            _jobs[job_id]["done"] = True
            _jobs[job_id]["result"] = result
            _jobs[job_id]["error"] = error
    try:
        os.makedirs(JOBS_DIR, exist_ok=True)
        with open(os.path.join(JOBS_DIR, f"{job_id}.json"), "w") as f:
            json.dump({"result": result, "error": error}, f)
    except OSError:
        pass


# --- Request models ---

class FindRequest(BaseModel):
    topics: List[str]
    gl: str = "us"
    hl: str = "en"
    mode: str = "simple"
    max_recursive_seeds: int = 50
    tlds: List[str] = ["com"]
    max_keywords: int = 200
    fetch_msv: bool = True
    exclude_informational: bool = True
    local_only: bool = False
    expand: bool = True   # False = skip discovery, check the exact seed list only


# --- API Routes ---

@app.get("/api/ke/credits")
async def ke_credits():
    # KE has no standalone credits endpoint; we report the cached balance from
    # the most recent volume fetch (persisted in .ke_credits.json).
    cache = domain_finder.load_ke_credits() or {}
    return {"configured": bool(KE_API_KEY), "credits": cache.get("credits"), "ts": cache.get("ts")}


@app.post("/api/ke/credits/refresh")
async def ke_credits_refresh():
    """Probe the live balance — costs 1 KE credit."""
    if not KE_API_KEY:
        raise HTTPException(status_code=400, detail="KEYWORDS_EVERYWHERE_API_KEY not set.")
    try:
        credits = await asyncio.to_thread(domain_finder.probe_ke_credits, KE_API_KEY)
        return {"credits": credits}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Keywords Everywhere error: {e}")


@app.get("/api/serpapi/account")
async def serpapi_account():
    """SerpAPI balance, proxied from the keyword-research app (free to check).
    Discovery itself doesn't consume SerpAPI credits — shown for awareness."""
    try:
        r = await asyncio.to_thread(
            requests.get, f"{KR_URL}/api/serpapi/account", timeout=15)
        return r.json()
    except Exception:
        raise HTTPException(status_code=502, detail="keyword-research app unreachable.")


def _run_discovery(job_id: str, req: FindRequest, should_cancel) -> List[str]:
    """Run a discovery job on the keyword-research app and relay its progress."""
    try:
        resp = requests.post(
            f"{KR_URL}/api/discover/start",
            json={"topics": req.topics, "gl": req.gl, "hl": req.hl,
                  "mode": req.mode, "max_recursive_seeds": req.max_recursive_seeds},
            timeout=30,
        )
        resp.raise_for_status()
    except requests.ConnectionError:
        raise RuntimeError(
            f"Cannot reach the keyword-research app at {KR_URL}. "
            "Start it with: uvicorn app:app --port 7070 (in the keyword-research app)"
        )
    kr_job = resp.json()["job_id"]

    with requests.get(f"{KR_URL}/api/jobs/{kr_job}/stream", stream=True, timeout=None) as s:
        for line in s.iter_lines():
            if should_cancel():
                requests.post(f"{KR_URL}/api/jobs/{kr_job}/cancel", timeout=10)
                return []
            if not line or not line.startswith(b"data: "):
                continue
            event = json.loads(line[6:])
            if event.get("type") == "progress":
                _push_event(job_id, {
                    "type": "progress", "stage": "discovery",
                    "count": event.get("count", 0),
                    "message": event.get("message", ""),
                })
            elif event.get("type") == "warning":
                _push_event(job_id, {"type": "warning", "message": event.get("message", "")})
            elif event.get("type") in ("done", "cancelled", "error"):
                break

    # Result may lag the done event briefly
    for _ in range(10):
        r = requests.get(f"{KR_URL}/api/jobs/{kr_job}/result", timeout=30)
        if r.status_code == 200:
            return [row["keyword"] for row in r.json().get("result", [])]
        if r.status_code != 202:
            raise RuntimeError(f"keyword-research result error: {r.text}")
        time.sleep(1)
    raise RuntimeError("Timed out waiting for keyword-research result.")


@app.post("/api/find/start")
async def start_find(req: FindRequest):
    topics = [t.strip() for t in req.topics if t.strip()]
    if not topics:
        raise HTTPException(status_code=400, detail="At least one seed keyword is required.")
    if not req.tlds:
        raise HTTPException(status_code=400, detail="At least one TLD is required.")

    job_id = _new_job()

    def run() -> None:
        def should_cancel() -> bool:
            return _jobs.get(job_id, {}).get("cancelled", False)

        try:
            # 1. Keyword discovery (delegated to the keyword-research app) —
            #    skipped entirely in exact-list mode.
            if req.expand:
                _push_event(job_id, {"type": "status", "stage": "discovery",
                                     "message": "Discovering keywords via Google Suggest…"})
                keywords = _run_discovery(job_id, req, should_cancel)
                if should_cancel():
                    _finish_job(job_id, result=[])
                    return
            else:
                keywords = []
                _push_event(job_id, {"type": "status", "stage": "discovery",
                                     "message": f"Discovery skipped — checking your exact list of {len(topics)} keywords."})
            # Seeds are always part of the pool — their own EMDs are the
            # headline opportunities and must survive the max_keywords cap.
            keywords = topics + [k for k in keywords if k not in topics]

            # Always drop malformed Suggest artifacts ("flooring laminate flooring")
            kept = [k for k in keywords
                    if k in topics or not domain_finder.is_suggest_artifact(k)]
            if len(kept) < len(keywords):
                _push_event(job_id, {"type": "status", "stage": "filter",
                                     "message": f"Removed {len(keywords) - len(kept)} malformed Suggest artifacts."})
            keywords = kept

            # 2. Drop informational-intent keywords (questions, how-tos, DIY…)
            #    before MSV so no credits are spent on them. Seeds are exempt.
            if req.exclude_informational:
                kept = [k for k in keywords
                        if k in topics or not domain_finder.is_informational(k)]
                dropped = len(keywords) - len(kept)
                if dropped:
                    _push_event(job_id, {"type": "status", "stage": "filter",
                                         "message": f"Excluded {dropped} informational keywords ({len(kept)} remain)."})
                keywords = kept

            # 3. Optionally keep only local keywords (city/state/'near me').
            #    Seeds are exempt, same as everywhere else.
            if req.local_only:
                kept = [k for k in keywords
                        if k in topics or domain_finder.is_local(k)]
                dropped = len(keywords) - len(kept)
                if dropped:
                    _push_event(job_id, {"type": "status", "stage": "filter",
                                         "message": f"Local-only: excluded {dropped} non-local keywords ({len(kept)} remain)."})
                keywords = kept

            # 4. MSV for ALL remaining keywords — this is what ranks them
            vols: dict = {}
            if req.fetch_msv and KE_API_KEY:
                _push_event(job_id, {"type": "status", "stage": "volume",
                                     "message": f"Fetching MSV for {len(keywords)} keywords (≤{len(keywords)} KE credits; cached keywords are free)…"})
                try:
                    vols, credits_left = domain_finder.fetch_volumes(
                        keywords, req.gl, KE_API_KEY,
                        progress_callback=lambda e: _push_event(job_id, e),
                        should_cancel=should_cancel,
                    )
                    if credits_left is not None:
                        _push_event(job_id, {"type": "status", "stage": "volume",
                                             "message": f"MSV fetched — {credits_left:,} KE credits remaining."})
                except Exception as e:
                    _push_event(job_id, {"type": "warning", "message": f"Volume lookup failed: {e}"})
            elif req.fetch_msv:
                _push_event(job_id, {"type": "warning",
                                     "message": "KEYWORDS_EVERYWHERE_API_KEY not set — skipping MSV."})
            if should_cancel():
                _finish_job(job_id, result=[])
                return

            # 5. Keep the top max_keywords by MSV (seeds always kept);
            #    without MSV data, fall back to discovery order.
            if len(keywords) > req.max_keywords:
                if vols:
                    ranked = sorted(keywords, key=lambda k: -(vols.get(k, {}).get("vol") or 0))
                    top = ranked[:req.max_keywords]
                    top += [t for t in topics if t not in top]
                    keywords = top
                    _push_event(job_id, {"type": "warning",
                                         "message": f"{len(ranked)} keywords found; checking domains for the {req.max_keywords} most searched."})
                else:
                    _push_event(job_id, {"type": "warning",
                                         "message": f"{len(keywords)} keywords found; no MSV to rank by — checking the first {req.max_keywords} in discovery order."})
                    keywords = keywords[:req.max_keywords]

            # 6. Domain candidates
            candidates = domain_finder.generate_candidates(keywords, topics, req.tlds)
            _push_event(job_id, {"type": "status", "stage": "availability",
                                 "message": f"{len(keywords)} keywords → checking {len(candidates)} domains…"})

            # 7. Availability
            domain_finder.check_domains(
                candidates,
                progress_callback=lambda e: _push_event(job_id, e),
                should_cancel=should_cancel,
            )

            topic_order = {t: i for i, t in enumerate(topics)}
            for c in candidates:
                v = vols.get(c["keyword"], {})
                c["msv"] = v.get("vol")
                c["cpc"] = v.get("cpc")
                c["competition"] = v.get("competition")
                c["is_seed"] = c["keyword"] in topic_order
                c["seed_order"] = topic_order.get(c["keyword"])
                c["register_url"] = f"https://www.namecheap.com/domains/registration/results/?domain={c['domain']}"

            available_count = sum(1 for c in candidates if c["available"] == "available")
            _push_event(job_id, {"type": "done", "count": len(candidates), "available": available_count})
            _finish_job(job_id, result=candidates)
        except Exception as e:
            _push_event(job_id, {"type": "error", "message": str(e)})
            _finish_job(job_id, error=str(e))

    threading.Thread(target=run, daemon=True).start()
    return {"job_id": job_id}


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str):
    with _jobs_lock:
        if job_id not in _jobs:
            raise HTTPException(status_code=404, detail="Job not found.")
        _jobs[job_id]["cancelled"] = True
    return {"status": "cancellation requested"}


@app.get("/api/jobs/{job_id}/stream")
async def stream_job(job_id: str):
    if job_id not in _jobs:
        # EventSource auto-reconnects after a server restart; if the job
        # finished before the restart, end the stream with a done event.
        if _load_job_file(job_id) is not None:
            async def finished():
                yield f"data: {json.dumps({'type': 'done'})}\n\n"
            return StreamingResponse(finished(), media_type="text/event-stream",
                                     headers={"Cache-Control": "no-cache"})
        raise HTTPException(status_code=404, detail="Job not found.")

    async def generator():
        last_idx = 0
        while True:
            job = _jobs.get(job_id, {})
            events = job.get("events", [])
            for event in events[last_idx:]:
                yield f"data: {json.dumps(event)}\n\n"
            last_idx = len(events)

            if job.get("done") or job.get("cancelled"):
                events = _jobs.get(job_id, {}).get("events", [])
                for event in events[last_idx:]:
                    yield f"data: {json.dumps(event)}\n\n"
                if job.get("cancelled"):
                    yield f"data: {json.dumps({'type': 'cancelled'})}\n\n"
                break

            await asyncio.sleep(0.3)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/jobs/{job_id}/result")
async def get_result(job_id: str):
    job = _jobs.get(job_id)
    if not job:
        disk = _load_job_file(job_id)
        if disk is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        if disk.get("error"):
            raise HTTPException(status_code=500, detail=disk["error"])
        return {"result": disk.get("result") or []}
    if not job.get("done"):
        raise HTTPException(status_code=202, detail="Job still running.")
    if job.get("error"):
        raise HTTPException(status_code=500, detail=job["error"])
    return {"result": job.get("result", [])}


CSV_COLUMNS = ["domain", "keyword", "match", "is_seed", "tld", "available", "msv", "cpc", "competition", "register_url"]


@app.get("/api/jobs/{job_id}/download")
async def download_result(job_id: str, filename: str = "emd-results"):
    job = _jobs.get(job_id)
    if job and job.get("done"):
        result = job.get("result")
    else:
        disk = _load_job_file(job_id)
        result = disk.get("result") if disk else None
    if not result:
        raise HTTPException(status_code=404, detail="No results to download.")

    # Seed keywords first (input order), then discovered: available first, MSV descending
    rows = sorted(result, key=lambda r: (
        not r.get("is_seed"),
        r.get("seed_order") if r.get("is_seed") else 0,
        r.get("available") != "available",
        -(r.get("msv") or 0),
    ))
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)

    safe_name = "".join(c for c in filename if c.isalnum() or c in "-_") or "emd-results"
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}.csv"'},
    )


# Mount static files last so API routes take precedence
app.mount("/", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static"), html=True), name="static")
