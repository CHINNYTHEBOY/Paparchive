import os, re, uuid, zipfile, shutil, subprocess
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional

from fastapi import FastAPI, Request, UploadFile, File, HTTPException, Depends
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
from sqlalchemy import create_engine, String, Integer, DateTime, ForeignKey, select, desc
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker, Session, relationship

BASE = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv('DATA_DIR', str(BASE / 'data')))
UPLOAD_DIR = DATA_DIR / 'recordings'
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

DATABASE_URL = os.getenv('DATABASE_URL', f"sqlite:///{DATA_DIR / 'archive.db'}")
if DATABASE_URL.startswith('postgres://'):
    DATABASE_URL = DATABASE_URL.replace('postgres://', 'postgresql://', 1)
engine = create_engine(DATABASE_URL, connect_args={'check_same_thread': False} if DATABASE_URL.startswith('sqlite') else {})
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

class Base(DeclarativeBase): pass
class Archive(Base):
    __tablename__ = 'archives'
    id: Mapped[str] = mapped_column(String, primary_key=True)
    title: Mapped[str] = mapped_column(String)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    count: Mapped[int] = mapped_column(Integer, default=0)
    recordings: Mapped[list['Recording']] = relationship(back_populates='archive', cascade='all, delete-orphan')
class Recording(Base):
    __tablename__ = 'recordings'
    id: Mapped[str] = mapped_column(String, primary_key=True)
    archive_id: Mapped[str] = mapped_column(ForeignKey('archives.id', ondelete='CASCADE'))
    filename: Mapped[str] = mapped_column(String)
    stored_path: Mapped[str] = mapped_column(String)
    phone: Mapped[str] = mapped_column(String, default='Unknown number')
    direction: Mapped[str] = mapped_column(String, default='unknown')
    call_time: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    duration: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    archive: Mapped[Archive] = relationship(back_populates='recordings')

Base.metadata.create_all(engine)
app = FastAPI(title='Call Archive')
secret = os.getenv('SESSION_SECRET')
if not secret:
    # Development-only fallback. Set a long random SESSION_SECRET in Render.
    secret = 'dev-only-change-this-session-secret'
app.add_middleware(SessionMiddleware, secret_key=secret, same_site='lax', https_only=os.getenv('COOKIE_SECURE', 'false').lower() == 'true', max_age=60*60*12)
app.mount('/static', StaticFiles(directory=BASE / 'static'), name='static')

FILENAME_RE = re.compile(r'^(\d{8})_(\d{6})(?:\.(\d+))?([+-]\d{4})_(in|out)_([+\d]+)', re.I)

def db_session():
    db = SessionLocal()
    try: yield db
    finally: db.close()

def require_role(request: Request, role: str):
    if request.session.get('role') not in (role, 'admin'):
        raise HTTPException(status_code=401, detail='Please sign in to continue.')

def parse_filename(name: str):
    stem = Path(name).stem
    m = FILENAME_RE.match(stem)
    if not m:
        return {'phone': 'Unknown number', 'direction': 'unknown', 'call_time': None}
    date_s, time_s, millis, offset, direction, phone = m.groups()
    try:
        dt = datetime.strptime(date_s + time_s, '%Y%m%d%H%M%S')
        sign = 1 if offset[0] == '+' else -1
        minutes = sign * (int(offset[1:3]) * 60 + int(offset[3:5]))
        from datetime import timedelta
        dt = dt.replace(tzinfo=timezone(timedelta(minutes=minutes)))
    except Exception:
        dt = None
    return {'phone': phone, 'direction': direction.lower(), 'call_time': dt}

def get_duration(path: Path):
    try:
        result = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1', str(path)], capture_output=True, text=True, timeout=15)
        if result.returncode == 0: return max(0, int(float(result.stdout.strip())))
    except Exception: pass
    return None

def fmt_iso(dt):
    if not dt: return None
    if isinstance(dt, str): return dt
    if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()

@app.get('/', response_class=HTMLResponse)
def home(): return (BASE / 'static' / 'index.html').read_text()
@app.get('/upload-portal', response_class=HTMLResponse)
def upload_page(): return (BASE / 'static' / 'admin.html').read_text()

@app.post('/api/login')
async def login(request: Request):
    body = await request.json()
    password = str(body.get('password', ''))
    admin_pw = os.getenv('ADMIN_PASSWORD')
    client_pw = os.getenv('CLIENT_PASSWORD')
    import hmac
    if admin_pw and hmac.compare_digest(password, admin_pw):
        request.session.clear(); request.session['role'] = 'admin'
        return {'ok': True, 'role': 'admin'}
    if client_pw and hmac.compare_digest(password, client_pw):
        request.session.clear(); request.session['role'] = 'client'
        return {'ok': True, 'role': 'client'}
    raise HTTPException(status_code=401, detail='Incorrect password.')

@app.get('/api/me')
def me(request: Request): return {'role': request.session.get('role')}
@app.post('/api/logout')
def logout(request: Request): request.session.clear(); return {'ok': True}

@app.get('/api/archives')
def archives(request: Request, db: Session = Depends(db_session)):
    require_role(request, 'client')
    rows = db.scalars(select(Archive).order_by(desc(Archive.uploaded_at))).all()
    return [{'id': a.id, 'title': a.title, 'uploaded_at': fmt_iso(a.uploaded_at), 'count': a.count} for a in rows]

@app.get('/api/archives/{archive_id}/recordings')
def recordings(archive_id: str, request: Request, db: Session = Depends(db_session)):
    require_role(request, 'client')
    archive = db.get(Archive, archive_id)
    if not archive: raise HTTPException(404, 'Archive not found')
    rows = db.scalars(select(Recording).where(Recording.archive_id == archive_id).order_by(Recording.call_time.asc().nullslast())).all()
    return [{'id': r.id, 'filename': r.filename, 'phone': r.phone, 'direction': r.direction, 'call_time': fmt_iso(r.call_time), 'duration': r.duration, 'url': f'/api/recordings/{r.id}/audio'} for r in rows]

@app.get('/api/recordings/{recording_id}/audio')
def audio(recording_id: str, request: Request, db: Session = Depends(db_session)):
    require_role(request, 'client')
    r = db.get(Recording, recording_id)
    if not r: raise HTTPException(404, 'Recording not found')
    path = Path(r.stored_path).resolve()
    if not path.is_relative_to(UPLOAD_DIR.resolve()) or not path.is_file(): raise HTTPException(404, 'Audio file not found')
    media = 'audio/ogg' if path.suffix.lower() == '.ogg' else 'audio/mpeg'
    return FileResponse(path, media_type=media, filename=r.filename, content_disposition_type='inline')

@app.post('/api/admin/upload')
async def upload_zip(request: Request, file: UploadFile = File(...), db: Session = Depends(db_session)):
    require_role(request, 'admin')
    if not file.filename or not file.filename.lower().endswith('.zip'):
        raise HTTPException(400, 'Please upload a .zip file.')
    archive_id = str(uuid.uuid4())
    target = UPLOAD_DIR / archive_id
    target.mkdir(parents=True, exist_ok=True)
    temp_zip = DATA_DIR / f'{archive_id}.zip'
    try:
        size = 0
        with temp_zip.open('wb') as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > 1024 * 1024 * 1024: raise HTTPException(413, 'ZIP exceeds the 1 GB upload limit.')
                out.write(chunk)
        extracted = []
        with zipfile.ZipFile(temp_zip) as zf:
            for info in zf.infolist():
                if info.is_dir(): continue
                # Only accept audio files; never trust paths stored inside ZIPs.
                suffix = Path(info.filename).suffix.lower()
                if suffix not in ('.mp3', '.ogg'): continue
                safe_name = Path(info.filename).name
                if not safe_name or safe_name.startswith('.'): continue
                dest = target / f'{uuid.uuid4().hex}_{safe_name}'
                with zf.open(info) as src, dest.open('wb') as dst: shutil.copyfileobj(src, dst)
                extracted.append((safe_name, dest))
        if not extracted: raise HTTPException(400, 'No MP3 or OGG files were found in that ZIP.')
        now = datetime.now(timezone.utc)
        archive = Archive(id=archive_id, title=Path(file.filename).stem, uploaded_at=now, count=len(extracted))
        db.add(archive)
        for original, path in extracted:
            meta = parse_filename(original)
            db.add(Recording(id=str(uuid.uuid4()), archive_id=archive_id, filename=original, stored_path=str(path), phone=meta['phone'], direction=meta['direction'], call_time=meta['call_time'].isoformat() if meta['call_time'] else None, duration=get_duration(path)))
        db.commit()
        return {'ok': True, 'archive_id': archive_id, 'title': archive.title, 'count': len(extracted)}
    except zipfile.BadZipFile:
        shutil.rmtree(target, ignore_errors=True)
        raise HTTPException(400, 'That file is not a valid ZIP archive.')
    except Exception:
        db.rollback(); shutil.rmtree(target, ignore_errors=True); raise
    finally:
        temp_zip.unlink(missing_ok=True)

@app.delete('/api/admin/archives/{archive_id}')
def delete_archive(archive_id: str, request: Request, db: Session = Depends(db_session)):
    require_role(request, 'admin')
    archive = db.get(Archive, archive_id)
    if not archive: raise HTTPException(404, 'Archive not found')
    shutil.rmtree(UPLOAD_DIR / archive_id, ignore_errors=True)
    db.delete(archive); db.commit()
    return {'ok': True}

@app.delete('/api/admin/recordings/{recording_id}')
def delete_recording(recording_id: str, request: Request, db: Session = Depends(db_session)):
    require_role(request, 'admin')
    rec = db.get(Recording, recording_id)
    if not rec: raise HTTPException(404, 'Recording not found')
    Path(rec.stored_path).unlink(missing_ok=True)
    archive_id = rec.archive_id
    db.delete(rec)
    archive = db.get(Archive, archive_id)
    if archive:
        archive.count = max(0, archive.count - 1)
        if archive.count == 0: db.delete(archive)
    db.commit()
    return {'ok': True}
