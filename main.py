import os, re, uuid, zipfile, shutil, json, hmac, subprocess, threading, time
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Optional

from fastapi import FastAPI, Request, UploadFile, File, HTTPException, BackgroundTasks
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
from firebase_admin import credentials, firestore, initialize_app, get_app
from supabase import create_client, Client
from mutagen import File as MutagenFile

BASE = Path(__file__).resolve().parent
TMP_DIR = Path(os.getenv('TMP_DIR', '/tmp/paparchive'))
TMP_DIR.mkdir(parents=True, exist_ok=True)

# Firebase service-account JSON is supplied as a Render secret environment variable.
FIREBASE_SERVICE_ACCOUNT_JSON = os.getenv('FIREBASE_SERVICE_ACCOUNT_JSON', '').strip()
if not FIREBASE_SERVICE_ACCOUNT_JSON:
    raise RuntimeError('Missing FIREBASE_SERVICE_ACCOUNT_JSON environment variable.')
try:
    firebase_info = json.loads(FIREBASE_SERVICE_ACCOUNT_JSON)
    try:
        firebase_app = get_app()
    except ValueError:
        firebase_app = initialize_app(credentials.Certificate(firebase_info))
    fs = firestore.client(firebase_app)
except Exception as exc:
    raise RuntimeError(f'Firebase initialization failed: {exc}') from exc

SUPABASE_URL = os.getenv('SUPABASE_URL', '').strip()
SUPABASE_SECRET_KEY = os.getenv('SUPABASE_SECRET_KEY', '').strip()
SUPABASE_BUCKET = os.getenv('SUPABASE_BUCKET', 'paparchive-recordings').strip()
if not SUPABASE_URL or not SUPABASE_SECRET_KEY:
    raise RuntimeError('Missing SUPABASE_URL or SUPABASE_SECRET_KEY environment variable.')
supabase: Client = create_client(SUPABASE_URL, SUPABASE_SECRET_KEY)

app = FastAPI(title='Paparchive')
secret = os.getenv('SESSION_SECRET', '')
if len(secret) < 32:
    raise RuntimeError('SESSION_SECRET must be at least 32 characters.')
app.add_middleware(SessionMiddleware, secret_key=secret, same_site='lax', https_only=os.getenv('COOKIE_SECURE', 'false').lower() == 'true', max_age=60*60*12)
app.mount('/static', StaticFiles(directory=BASE / 'static'), name='static')

FILENAME_RE = re.compile(r'^(\d{8})_(\d{6})(?:\.(\d+))?([+-]\d{4})_(in|out)_([+\d]+)$', re.I)
MAX_AUDIO_BYTES = int(os.getenv('MAX_AUDIO_BYTES', str(50 * 1024 * 1024)))
MAX_ZIP_BYTES = int(os.getenv('MAX_ZIP_BYTES', str(1024 * 1024 * 1024)))
JOB_LOCK = threading.Lock()
ACTIVE_JOBS = set()


def require_role(request: Request, role: str):
    if request.session.get('role') not in (role, 'admin'):
        raise HTTPException(status_code=401, detail='Please sign in to continue.')


def parse_filename(name: str):
    stem = Path(name).stem
    m = FILENAME_RE.match(stem)
    if not m:
        return {'phone': 'Unknown number', 'direction': 'unknown', 'call_time': None}
    date_s, time_s, _millis, offset, direction, phone = m.groups()
    try:
        dt = datetime.strptime(date_s + time_s, '%Y%m%d%H%M%S')
        sign = 1 if offset[0] == '+' else -1
        minutes = sign * (int(offset[1:3]) * 60 + int(offset[3:5]))
        dt = dt.replace(tzinfo=timezone(timedelta(minutes=minutes)))
    except Exception:
        dt = None
    return {'phone': phone, 'direction': direction.lower(), 'call_time': dt.isoformat() if dt else None}


def get_duration(path: Path):
    try:
        audio = MutagenFile(str(path))
        if audio and audio.info and audio.info.length:
            return max(0, int(audio.info.length))
    except Exception:
        pass
    return None


def archive_ref(archive_id): return fs.collection('archives').document(archive_id)
def recording_ref(recording_id): return fs.collection('recordings').document(recording_id)
def user_id(request: Request):
    # Shared client password: keep stars isolated by a persistent browser identifier.
    return request.cookies.get('paparchive_client_id')


@app.get('/', response_class=HTMLResponse)
def home(): return (BASE / 'static' / 'index.html').read_text()

@app.get('/upload-portal', response_class=HTMLResponse)
def upload_page(): return (BASE / 'static' / 'admin.html').read_text()

@app.post('/api/login')
async def login(request: Request, response: Response):
    body = await request.json()
    password = str(body.get('password', ''))
    admin_pw = os.getenv('ADMIN_PASSWORD', '')
    client_pw = os.getenv('CLIENT_PASSWORD', '')
    if admin_pw and hmac.compare_digest(password, admin_pw):
        request.session.clear(); request.session['role'] = 'admin'
        return {'ok': True, 'role': 'admin'}
    if client_pw and hmac.compare_digest(password, client_pw):
        request.session.clear(); request.session['role'] = 'client'
        client_id = request.cookies.get('paparchive_client_id') or str(uuid.uuid4())
        response.set_cookie('paparchive_client_id', client_id, max_age=60*60*24*365, httponly=True, secure=os.getenv('COOKIE_SECURE', 'false').lower() == 'true', samesite='lax')
        return {'ok': True, 'role': 'client'}
    raise HTTPException(status_code=401, detail='Incorrect password.')

@app.get('/api/me')
def me(request: Request): return {'role': request.session.get('role')}

@app.post('/api/logout')
def logout(request: Request): request.session.clear(); return {'ok': True}

@app.get('/api/archives')
def archives(request: Request):
    require_role(request, 'client')
    docs = fs.collection('archives').order_by('uploaded_at', direction=firestore.Query.DESCENDING).stream()
    return [{'id': d.id, **d.to_dict()} for d in docs if (d.to_dict() or {}).get('status', 'ready') == 'ready']

@app.get('/api/archives/{archive_id}/recordings')
def recordings(archive_id: str, request: Request):
    require_role(request, 'client')
    a = archive_ref(archive_id).get()
    if not a.exists: raise HTTPException(404, 'Archive not found')
    docs = fs.collection('recordings').where('archive_id', '==', archive_id).stream()
    rows = [{'id': d.id, **d.to_dict()} for d in docs]
    rows.sort(key=lambda r: r.get('call_time') or '')
    return [{k: r.get(k) for k in ('id','filename','phone','direction','call_time','duration')} | {'url': f"/api/recordings/{r['id']}/audio", 'download_url': f"/api/recordings/{r['id']}/download"} for r in rows]

def signed_recording_url(recording_id: str, request: Request, download: bool = False):
    require_role(request, 'client')
    doc = recording_ref(recording_id).get()
    if not doc.exists: raise HTTPException(404, 'Recording not found')
    data = doc.to_dict()
    try:
        options = {'download': Path(data.get('filename') or 'recording.mp3').name} if download else None
        signed = supabase.storage.from_(SUPABASE_BUCKET).create_signed_url(data['storage_path'], 60 * 60, options) if options else supabase.storage.from_(SUPABASE_BUCKET).create_signed_url(data['storage_path'], 60 * 60)
        url = signed.get('signedURL') or signed.get('signedUrl')
        if not url: raise RuntimeError('No signed URL returned')
        return RedirectResponse(url, status_code=302)
    except Exception as exc:
        raise HTTPException(502, f'Could not create private audio link: {exc}')

@app.get('/api/recordings/{recording_id}/audio')
def audio(recording_id: str, request: Request):
    return signed_recording_url(recording_id, request)

@app.get('/api/recordings/{recording_id}/download')
def download_recording(recording_id: str, request: Request):
    return signed_recording_url(recording_id, request, download=True)

@app.get('/api/admin/watchlist')
def get_watchlist(request: Request):
    require_role(request, 'admin')
    doc = fs.collection('settings').document('watchlist').get()
    return {'numbers': (doc.to_dict() or {}).get('numbers', [])}

@app.put('/api/admin/watchlist')
async def save_watchlist(request: Request):
    require_role(request, 'admin')
    body = await request.json()
    raw = body.get('numbers', [])
    if not isinstance(raw, list): raise HTTPException(400, 'Numbers must be a list.')
    normalized = []
    for value in raw:
        digits = re.sub(r'[^+0-9]', '', str(value))
        if digits and digits not in normalized: normalized.append(digits)
    if len(normalized) > 500: raise HTTPException(400, 'Maximum 500 tracked numbers.')
    fs.collection('settings').document('watchlist').set({'numbers': normalized, 'updated_at': datetime.now(timezone.utc).isoformat()})
    return {'ok': True, 'numbers': normalized}

@app.get('/api/found-recordings')
def found_recordings(request: Request):
    require_role(request, 'client')
    config = fs.collection('settings').document('watchlist').get().to_dict() or {}
    targets = {re.sub(r'[^0-9]', '', n).lstrip('0') for n in config.get('numbers', [])}
    if not targets: return []
    docs = fs.collection('recordings').stream()
    matches = []
    for doc in docs:
        r = doc.to_dict() or {}
        phone = re.sub(r'[^0-9]', '', str(r.get('phone') or '')).lstrip('0')
        if phone and any(phone == t or phone.endswith(t) or t.endswith(phone) for t in targets if len(t) >= 7):
            matches.append({'id': doc.id, 'filename': r.get('filename'), 'phone': r.get('phone'), 'direction': r.get('direction'), 'call_time': r.get('call_time'), 'duration': r.get('duration'), 'url': f'/api/recordings/{doc.id}/audio', 'download_url': f'/api/recordings/{doc.id}/download'})
    matches.sort(key=lambda r: r.get('call_time') or '', reverse=True)
    return matches

@app.get('/api/stars')
def get_stars(request: Request):
    require_role(request, 'client')
    uid = user_id(request)
    docs = fs.collection('stars').where('client_id', '==', uid).stream()
    ids = [d.to_dict().get('recording_id') for d in docs]
    return {'ids': ids}

@app.get('/api/starred-recordings')
def starred_recordings(request: Request):
    require_role(request, 'client')
    uid = user_id(request)
    star_docs = fs.collection('stars').where('client_id', '==', uid).stream()
    ids = [d.to_dict().get('recording_id') for d in star_docs]
    result = []
    for rid in ids:
        doc = recording_ref(rid).get()
        if doc.exists:
            r = doc.to_dict()
            result.append({'id': rid, 'filename': r.get('filename'), 'phone': r.get('phone'), 'direction': r.get('direction'), 'call_time': r.get('call_time'), 'duration': r.get('duration'), 'url': f'/api/recordings/{rid}/audio', 'download_url': f'/api/recordings/{rid}/download'})
    return result

@app.put('/api/stars/{recording_id}')
def set_star(recording_id: str, request: Request):
    require_role(request, 'client')
    if not recording_ref(recording_id).get().exists: raise HTTPException(404, 'Recording not found')
    uid = user_id(request)
    star_id = f'{uid}_{recording_id}'
    ref = fs.collection('stars').document(star_id)
    if ref.get().exists: ref.delete()
    else: ref.set({'client_id': uid, 'recording_id': recording_id, 'created_at': datetime.now(timezone.utc).isoformat()})
    return {'ok': True}

def update_job(job_id: str, **fields):
    fs.collection('upload_jobs').document(job_id).set(fields, merge=True)


def process_upload_job(job_id: str):
    with JOB_LOCK:
        if job_id in ACTIVE_JOBS: return
        ACTIVE_JOBS.add(job_id)
    job_ref = fs.collection('upload_jobs').document(job_id)
    job = job_ref.get().to_dict() or {}
    stage_path = job.get('staging_path')
    work_dir = TMP_DIR / f'job_{job_id}'
    zip_path = TMP_DIR / f'{job_id}.zip'
    work_dir.mkdir(parents=True, exist_ok=True)
    uploaded_paths = []
    archive_created = False
    try:
        update_job(job_id, status='processing', stage='Downloading uploaded ZIP', percent=0, updated_at=datetime.now(timezone.utc).isoformat())
        raw = supabase.storage.from_(SUPABASE_BUCKET).download(stage_path)
        zip_path.write_bytes(raw)
        extracted = []
        total_uncompressed = 0
        with zipfile.ZipFile(zip_path) as zf:
            infos = [i for i in zf.infolist() if not i.is_dir() and Path(i.filename).suffix.lower() in ('.mp3', '.ogg')]
            if not infos: raise ValueError('No MP3 or OGG files were found in that ZIP.')
            for index, info in enumerate(infos, 1):
                if info.file_size > MAX_AUDIO_BYTES:
                    raise ValueError(f'{Path(info.filename).name} exceeds the per-recording limit ({MAX_AUDIO_BYTES // (1024*1024)} MB).')
                total_uncompressed += info.file_size
                if total_uncompressed > MAX_ZIP_BYTES: raise ValueError('Extracted audio exceeds the configured limit.')
                safe_name = Path(info.filename).name
                if not safe_name or safe_name.startswith('.'): continue
                dest = work_dir / f'{uuid.uuid4().hex}_{safe_name}'
                with zf.open(info) as src, dest.open('wb') as dst: shutil.copyfileobj(src, dst)
                extracted.append((safe_name, dest))
                update_job(job_id, stage='Extracting ZIP', percent=round(index / max(len(infos),1) * 15), processed=index, total=len(infos), updated_at=datetime.now(timezone.utc).isoformat())
        archive_id = job.get('archive_id') or str(uuid.uuid4())
        title = job.get('title') or 'Call archive'
        now = datetime.now(timezone.utc).isoformat()
        fs.collection('archives').document(archive_id).set({'title': title, 'uploaded_at': now, 'count': len(extracted), 'status': 'processing'})
        archive_created = True
        for index, (original, path) in enumerate(extracted, 1):
            final_path = path
            if path.suffix.lower() == '.ogg':
                update_job(job_id, stage=f'Converting OGG to MP3 ({index}/{len(extracted)})', percent=15 + round((index-1)/len(extracted)*65), processed=index-1, total=len(extracted), updated_at=datetime.now(timezone.utc).isoformat())
                converted = path.with_suffix('.mp3')
                result = subprocess.run(['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y', '-i', str(path), '-vn', '-codec:a', 'libmp3lame', '-q:a', '3', str(converted)], capture_output=True, text=True, timeout=600)
                if result.returncode != 0 or not converted.exists():
                    raise RuntimeError(f'Could not convert {original}: {(result.stderr or "FFmpeg conversion failed")[-500:]}')
                final_path = converted
            recording_id = str(uuid.uuid4())
            storage_path = f'{archive_id}/{recording_id}.mp3' if final_path.suffix.lower()=='.mp3' else f'{archive_id}/{recording_id}{final_path.suffix.lower()}'
            with final_path.open('rb') as audio_file:
                supabase.storage.from_(SUPABASE_BUCKET).upload(storage_path, audio_file, {'content-type': 'audio/mpeg' if final_path.suffix.lower()=='.mp3' else 'audio/ogg', 'upsert': 'false'})
            uploaded_paths.append(storage_path)
            meta = parse_filename(original)
            fs.collection('recordings').document(recording_id).set({'archive_id': archive_id, 'filename': str(Path(original).with_suffix('.mp3').name) if path.suffix.lower()=='.ogg' else original, 'original_filename': original, 'storage_path': storage_path, 'phone': meta['phone'], 'direction': meta['direction'], 'call_time': meta['call_time'], 'duration': get_duration(final_path)})
            update_job(job_id, stage='Saving recordings', percent=15 + round(index / len(extracted) * 80), processed=index, total=len(extracted), updated_at=datetime.now(timezone.utc).isoformat())
        archive_ref(archive_id).update({'status': 'ready'})
        update_job(job_id, status='complete', stage='Ready', percent=100, count=len(extracted), completed_at=datetime.now(timezone.utc).isoformat())
    except Exception as exc:
        if archive_created:
            for object_path in uploaded_paths:
                try: supabase.storage.from_(SUPABASE_BUCKET).remove([object_path])
                except Exception: pass
            for doc in fs.collection('recordings').where('archive_id', '==', job.get('archive_id')).stream(): doc.reference.delete()
            archive_ref(job.get('archive_id')).delete()
        update_job(job_id, status='failed', stage='Failed', error=str(exc), updated_at=datetime.now(timezone.utc).isoformat())
    finally:
        if stage_path:
            try: supabase.storage.from_(SUPABASE_BUCKET).remove([stage_path])
            except Exception: pass
        zip_path.unlink(missing_ok=True)
        shutil.rmtree(work_dir, ignore_errors=True)
        with JOB_LOCK: ACTIVE_JOBS.discard(job_id)


@app.post('/api/admin/upload')
async def upload_zip(request: Request, background_tasks: BackgroundTasks, file: UploadFile = File(...)):
    require_role(request, 'admin')
    if not file.filename or not file.filename.lower().endswith('.zip'):
        raise HTTPException(400, 'Please upload a .zip file.')
    job_id = str(uuid.uuid4())
    archive_id = str(uuid.uuid4())
    temp_zip = TMP_DIR / f'{job_id}.zip'
    size = 0
    try:
        with temp_zip.open('wb') as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_ZIP_BYTES: raise HTTPException(413, 'ZIP exceeds the configured upload limit.')
                out.write(chunk)
        try:
            with zipfile.ZipFile(temp_zip) as zf: zf.testzip()
        except zipfile.BadZipFile:
            raise HTTPException(400, 'That file is not a valid ZIP archive.')
        staging_path = f'_staging/{job_id}.zip'
        with temp_zip.open('rb') as zip_file:
            supabase.storage.from_(SUPABASE_BUCKET).upload(staging_path, zip_file, {'content-type': 'application/zip', 'upsert': 'false'})
        title = Path(file.filename).stem
        job_data = {'archive_id': archive_id, 'title': title, 'filename': Path(file.filename).name, 'staging_path': staging_path, 'status': 'queued', 'stage': 'ZIP uploaded; waiting to process', 'percent': 0, 'created_at': datetime.now(timezone.utc).isoformat(), 'size': size}
        fs.collection('upload_jobs').document(job_id).set(job_data)
        background_tasks.add_task(process_upload_job, job_id)
        return {'ok': True, 'job_id': job_id, 'title': title, 'uploaded': True, 'size': size}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, f'ZIP upload failed: {exc}')
    finally:
        temp_zip.unlink(missing_ok=True)


@app.get('/api/admin/upload-jobs/{job_id}')
def upload_job_status(job_id: str, request: Request):
    require_role(request, 'admin')
    doc = fs.collection('upload_jobs').document(job_id).get()
    if not doc.exists: raise HTTPException(404, 'Upload job not found')
    data = doc.to_dict()
    return {k: data.get(k) for k in ('status','stage','percent','processed','total','count','error','created_at','updated_at','completed_at')}


@app.on_event('startup')
def resume_pending_uploads():
    # Jobs are persisted in Firestore and source ZIPs live in Supabase, so a restart can resume them.
    for doc in fs.collection('upload_jobs').where('status', 'in', ['queued', 'processing']).stream():
        data = doc.to_dict() or {}
        if data.get('staging_path'):
            threading.Thread(target=process_upload_job, args=(doc.id,), daemon=True).start()

@app.delete('/api/admin/archives/{archive_id}')
def delete_archive(archive_id: str, request: Request):
    require_role(request, 'admin')
    archive = archive_ref(archive_id).get()
    if not archive.exists: raise HTTPException(404, 'Archive not found')
    docs = list(fs.collection('recordings').where('archive_id', '==', archive_id).stream())
    paths = [d.to_dict().get('storage_path') for d in docs if d.to_dict().get('storage_path')]
    for i in range(0, len(paths), 100):
        supabase.storage.from_(SUPABASE_BUCKET).remove(paths[i:i+100])
    for d in docs: d.reference.delete()
    for d in fs.collection('stars').stream():
        if d.to_dict().get('recording_id') in {x.id for x in docs}: d.reference.delete()
    archive_ref(archive_id).delete()
    return {'ok': True}

@app.delete('/api/admin/recordings/{recording_id}')
def delete_recording(recording_id: str, request: Request):
    require_role(request, 'admin')
    ref = recording_ref(recording_id); doc = ref.get()
    if not doc.exists: raise HTTPException(404, 'Recording not found')
    data = doc.to_dict()
    supabase.storage.from_(SUPABASE_BUCKET).remove([data['storage_path']])
    ref.delete()
    for star in fs.collection('stars').where('recording_id', '==', recording_id).stream(): star.reference.delete()
    aref = archive_ref(data['archive_id']); a = aref.get()
    if a.exists:
        count = max(0, int(a.to_dict().get('count', 1)) - 1)
        if count == 0: aref.delete()
        else: aref.update({'count': count})
    return {'ok': True}

@app.patch('/api/admin/archives/{archive_id}')
async def rename_archive(archive_id: str, request: Request):
    require_role(request, 'admin')
    body = await request.json(); title = str(body.get('title', '')).strip()
    if not title or len(title) > 120: raise HTTPException(400, 'Title must be 1–120 characters.')
    ref = archive_ref(archive_id)
    if not ref.get().exists: raise HTTPException(404, 'Archive not found')
    ref.update({'title': title})
    return {'ok': True}
