"""Сервер рабочего места руководителя. Запуск: uvicorn backend.server:app --port 8000  (из корня проекта).
Всё локально: SQLite + файлы в data/runtime. Пользователи/авторизация — вне MVP (внутренняя сеть)."""
import json, sqlite3, pathlib, shutil, zipfile, time, re, io, threading
from fastapi import FastAPI, UploadFile, File, HTTPException, BackgroundTasks
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel
import pipeline as P
import llm
import transcribe as T
import bitrix

BASE = P.BASE
RUNTIME = BASE / 'data' / 'runtime'; RUNTIME.mkdir(parents=True, exist_ok=True)
DB = RUNTIME / 'app.db'
LOCK = threading.Lock()
PROGRESS = {}      # id записи -> (текст этапа, время начала анализа)
app = FastAPI(title='SkyNet Call Review')


def db():
    c = sqlite3.connect(DB, check_same_thread=False); c.row_factory = sqlite3.Row
    c.executescript("""CREATE TABLE IF NOT EXISTS calls(id TEXT PRIMARY KEY, name TEXT, audio TEXT, transcript TEXT, status TEXT,
                         error TEXT, analysis TEXT, duration REAL, created REAL);
                       CREATE TABLE IF NOT EXISTS decisions(finding_id TEXT PRIMARY KEY, call_id TEXT, action TEXT, reason TEXT,
                         severity TEXT, type TEXT, by TEXT, ts REAL);
                       CREATE TABLE IF NOT EXISTS bitrix_exports(call_id TEXT, hash TEXT, mode TEXT, task_id TEXT, comment_id TEXT, ts REAL,
                         PRIMARY KEY(call_id, hash));
                       CREATE TABLE IF NOT EXISTS bitrix_meta(call_id TEXT PRIMARY KEY, meta TEXT);""")
    try: c.execute('ALTER TABLE calls ADD COLUMN operator_channel INTEGER')
    except sqlite3.OperationalError: pass
    for col, typ in (('turn_id', 'INTEGER'), ('missed', 'TEXT'), ('advice', 'TEXT')):   # миграция старой базы
        try: c.execute(f'ALTER TABLE decisions ADD COLUMN {col} {typ}')
        except sqlite3.OperationalError: pass
    return c


def stem(n): return re.sub(r'[\W_]+', '', pathlib.Path(n).stem.lower())


def decisions_for(c, call_id):
    return [dict(r) for r in c.execute('SELECT * FROM decisions WHERE call_id=?', (call_id,))]


def top_finding(fs):
    live = [f for f in fs if f['status'] != 'dismissed']
    key = lambda f: (['minor', 'significant', 'critical'].index(f['severity']), f['confidence'])
    return max(live, key=key) if live else None


def view(row, c):
    """Список/экран собираются из базового анализа + решений руководителя (пересчёт при каждом чтении)."""
    base = json.loads(row['analysis']) if row['analysis'] else None
    out = dict(id=row['id'], name=row['name'], status=row['status'], error=row['error'], duration=row['duration'])
    if row['status'] == 'analyzing':
        pr = PROGRESS.get(row['id'])
        out.update(progress=pr[0] if pr else 'Анализ прерван, нажмите «Повторить»', elapsed=int(time.time() - pr[1]) if pr else None, stalled=pr is None)
    if not base:
        return dict(out, color='gray' if row['status'] == 'error' else None)
    dec = decisions_for(c, row['id'])
    s = P.summarize(base, dec)
    return dict(out, color=s['color'], call_type=base['call_type'], n_live=s['n_live'], n_minor=s['n_minor'], n_open=s['n_open'],
                review_sec=s['review_sec'], saved_sec=s['saved_sec'], quality=base['quality'], llm=base.get('llm', 'off'), semantic_audit=base.get('semantic_audit', 'off'),
                question_audit_stats=base.get('question_audit_stats', {}), top=top_finding(s['findings']), _s=s, _base=base, _dec=dec)


def role_selection_mode(audio, transcript):
    """Какая ручная коррекция доступна: исходные каналы либо speaker-id в готовом TXT."""
    if not audio:
        return None
    if not transcript:
        return 'channel'
    speakers = set(re.findall(r'^Спикер\s*([12])\s*$', transcript, re.I | re.M))
    if speakers != {'1', '2'}:
        return None
    return 'channel' if re.search(r'^\s*#\s*operator_channel\s*=\s*[01]\s*$', transcript, re.I | re.M) else 'speaker'


@app.get('/', response_class=HTMLResponse)
def index():
    return (BASE / 'frontend' / 'index.html').read_text(encoding='utf-8')


@app.post('/api/demo/load')
def load_demo():
    m = json.loads((BASE / 'data' / 'demo_map.json').read_text(encoding='utf-8'))
    with LOCK, db() as c:
        for cid, d in m.items():
            txt = (BASE / 'data' / 'transcripts' / f'{cid}.txt').read_text(encoding='utf-8')
            audio = str(BASE / 'data' / 'audio' / d['audio'])
            try: dur = T.duration(audio)
            except Exception: dur = None
            c.execute('INSERT OR REPLACE INTO calls(id,name,audio,transcript,status,error,analysis,duration,created) VALUES(?,?,?,?,?,?,?,?,?)', (cid, d['name'], audio, txt, 'new', None, None, dur, time.time()))
    return dict(loaded=len(m))


@app.post('/api/upload')
async def upload(files: list[UploadFile] = File(...)):
    """MP3, ZIP (с MP3 и/или TXT) и TXT-расшифровки «Спикер N / MM:SS / текст». Пара MP3+TXT по имени файла."""
    batch = {}
    d = RUNTIME / f'up_{int(time.time() * 1000)}'; d.mkdir()
    def take(name, data):
        name = pathlib.Path(name).name; ext = name.lower().rsplit('.', 1)[-1]
        if ext not in ('mp3', 'txt') or len(data) > 200 * 2 ** 20: return
        p = d / name; p.write_bytes(data)
        batch.setdefault(stem(name), {})[ext] = (name, p)
    for f in files:
        data = await f.read()
        if f.filename.lower().endswith('.zip'):
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                for n in z.namelist():
                    if not n.endswith('/'): take(n, z.read(n))
        else:
            take(f.filename, data)
    added = []
    with LOCK, db() as c:
        for k, v in batch.items():
            name = (v.get('mp3') or v.get('txt'))[0]
            cid = f'{k}_{int(time.time()) % 100000}'
            audio = str(v['mp3'][1]) if 'mp3' in v else None
            txt = v['txt'][1].read_text(encoding='utf-8') if 'txt' in v else None
            try: dur = T.duration(audio) if audio else None
            except Exception: dur = None
            c.execute('INSERT OR REPLACE INTO calls(id,name,audio,transcript,status,error,analysis,duration,created) VALUES(?,?,?,?,?,?,?,?,?)', (cid, name, audio, txt, 'new', None, None, dur, time.time()))
            added.append(cid)
    return dict(added=added)


def recover_stuck():
    """После перезапуска сервера записи в статусе «анализ» никто не обрабатывает: возвращаем их в очередь."""
    with LOCK, db() as c:
        c.execute("UPDATE calls SET status='new' WHERE status='analyzing'")


recover_stuck()


def run_analysis(cid):
    with LOCK, db() as c:
        row = c.execute('SELECT * FROM calls WHERE id=?', (cid,)).fetchone()
    t0 = time.time()
    PROGRESS[cid] = ('В очереди', t0)
    progress = lambda msg: PROGRESS.__setitem__(cid, (msg, t0))
    try:
        turns = None
        if not row['transcript']:
            if not row['audio']: raise RuntimeError('нет ни аудио, ни расшифровки')
            turns = T.transcribe_to_turns(row['audio'], progress=progress, operator_channel=row['operator_channel'])
        progress('Анализ диалога')
        res = P.analyze(row['transcript'] or '', cid, duration=row['duration'], turns=turns)
        llm.refine(res)
        res['checklist'] = P.checklist(res)
        with LOCK, db() as c:
            c.execute('UPDATE calls SET status=?, analysis=?, error=NULL WHERE id=?', ('done', json.dumps(res, ensure_ascii=False), cid))
    except Exception as e:     # ошибка одной записи не ломает остальные: серый статус + причина
        print(f'[АНАЛИЗ] {cid}: {e}', flush=True)
        with LOCK, db() as c:
            c.execute('UPDATE calls SET status=?, error=? WHERE id=?', ('error', str(e)[:300], cid))
    finally:
        PROGRESS.pop(cid, None)


@app.post('/api/analyze')
def analyze(bg: BackgroundTasks, force: bool = False):
    with LOCK, db() as c:
        ids = [r['id'] for r in c.execute("SELECT id FROM calls WHERE status IN ('new','error')" if not force else 'SELECT id FROM calls')]
        for i in ids:
            c.execute("UPDATE calls SET status='analyzing' WHERE id=?", (i,)); PROGRESS[i] = ('В очереди', time.time())
    def job():
        for i in ids: run_analysis(i)
    bg.add_task(job)
    return dict(queued=len(ids))


@app.post('/api/calls/{cid}/reanalyze')
def reanalyze(cid: str, bg: BackgroundTasks):
    with LOCK, db() as c:
        if not c.execute('SELECT 1 FROM calls WHERE id=?', (cid,)).fetchone(): raise HTTPException(404)
        c.execute("UPDATE calls SET status='analyzing', error=NULL WHERE id=?", (cid,)); PROGRESS[cid] = ('В очереди', time.time())
    bg.add_task(run_analysis, cid)
    return dict(queued=1)


RANK = {'red': 0, 'orange': 1, 'gray': 2, 'green': 3, None: 4}


@app.get('/api/calls')
def calls():
    with LOCK, db() as c:
        rows = [view(r, c) for r in c.execute('SELECT * FROM calls ORDER BY created')]
    for r in rows:
        for k in ('_s', '_base', '_dec'): r.pop(k, None)
    rows.sort(key=lambda r: (RANK.get(r['color'], 4), -((r.get('top') or {}).get('confidence', 0))))
    dur = sum(r['duration'] or 0 for r in rows if r.get('review_sec') is not None)
    rev = sum(r['review_sec'] or 0 for r in rows if r.get('review_sec') is not None)
    return dict(calls=rows, stats=dict(total_sec=dur, review_sec=rev, saved_pct=round(100 * (dur - rev) / dur) if dur else 0,
                                       red=sum(r['color'] == 'red' for r in rows), orange=sum(r['color'] == 'orange' for r in rows),
                                       green=sum(r['color'] == 'green' for r in rows), open=sum(r.get('n_open') or 0 for r in rows)))


@app.get('/api/calls/{cid}')
def call(cid: str):
    with LOCK, db() as c:
        row = c.execute('SELECT * FROM calls WHERE id=?', (cid,)).fetchone()
        if not row: raise HTTPException(404)
        v = view(row, c)
    if '_base' not in v:
        return dict(v, turns=[], steps=[], facts=[], findings=[], question_audit=[], question_audit_stats={},
                    semantic_audit='off', role_assignment=None,
                    role_selection_available=bool(role_selection_mode(row['audio'], row['transcript'])),
                    role_selection_mode=role_selection_mode(row['audio'], row['transcript']),
                    audio_url=f'/api/calls/{cid}/audio' if row['audio'] else None,
                    feedback=dict(ready=False, blocked_by=0, items=[], removed=[]), bitrix=dict(exports=[], meta=None), checklist=[])
    base, s, dec = v.pop('_base'), v.pop('_s'), v.pop('_dec')
    v.pop('top', None)
    with LOCK, db() as c:
        exp = [dict(r) for r in c.execute('SELECT mode, task_id, comment_id, ts FROM bitrix_exports WHERE call_id=? ORDER BY ts DESC', (cid,))]
        m = c.execute('SELECT meta FROM bitrix_meta WHERE call_id=?', (cid,)).fetchone()
    return dict(v, bitrix=dict(exports=exp, meta=json.loads(m['meta']) if m else None),
                turns=base['turns'], steps=base['steps'], facts=base['facts'], findings=s['findings'],
                question_audit=base.get('question_audit', []), question_audit_stats=base.get('question_audit_stats', {}),
                role_assignment=base.get('role_assignment'), semantic_audit=base.get('semantic_audit', 'off'),
                role_selection_available=bool(role_selection_mode(row['audio'], row['transcript'])),
                role_selection_mode=role_selection_mode(row['audio'], row['transcript']),
                checklist=P.checklist(dict(base, findings=s['findings'])), feedback=P.feedback_card(base, dec),
                audio_url=f'/api/calls/{cid}/audio' if row['audio'] else None)


@app.get('/api/calls/{cid}/audio')
def audio(cid: str):
    with LOCK, db() as c:
        row = c.execute('SELECT audio FROM calls WHERE id=?', (cid,)).fetchone()
    if not row or not row['audio'] or not pathlib.Path(row['audio']).exists(): raise HTTPException(404)
    return FileResponse(row['audio'], media_type='audio/mpeg')


class RoleSelection(BaseModel):
    operator_channel: int | None = None  # 0 = левый, 1 = правый; для MP3 без готового TXT
    operator_speaker: int | None = None  # 1 или 2; для уже расшифрованного TXT без channel metadata


@app.post('/api/calls/{cid}/role')
def select_operator_channel(cid: str, selection: RoleSelection, bg: BackgroundTasks):
    with LOCK, db() as c:
        row = c.execute('SELECT audio, transcript FROM calls WHERE id=?', (cid,)).fetchone()
        if not row:
            raise HTTPException(404, 'запись не найдена')
        if not row['audio']:
            raise HTTPException(409, 'для ручного выбора ролей нужна исходная аудиозапись')

        transcript = row['transcript'] or ''
        if transcript:
            # TXT из Colab содержит operator_channel. Старые TXT позволяют выбрать operator_speaker.
            if selection.operator_channel is not None:
                if selection.operator_channel not in (0, 1):
                    raise HTTPException(400, 'operator_channel должен быть 0 или 1')
                current_ch = re.search(r'^\s*#\s*operator_channel\s*=\s*([01])\s*$', transcript, re.I | re.M)
                if not current_ch:
                    raise HTTPException(409, 'в TXT нет номера исходного канала; выберите «Оператор — спикер 1/2»')
                current_spk = re.search(r'^\s*#\s*operator\s*=\s*(\d+)\s*$', transcript, re.I | re.M)
                current_spk = int(current_spk.group(1)) if current_spk else 2
                new_spk = current_spk if int(current_ch.group(1)) == selection.operator_channel else (1 if current_spk == 2 else 2)
                transcript = re.sub(r'^\s*#\s*operator\s*=.*$', f'# operator={new_spk}', transcript, count=1, flags=re.I | re.M)
                transcript = re.sub(r'^\s*#\s*operator_channel\s*=.*$', f'# operator_channel={selection.operator_channel}', transcript, count=1, flags=re.I | re.M)
                transcript = re.sub(r'^\s*#\s*role_source\s*=.*$', '# role_source=manual_channel', transcript, count=1, flags=re.I | re.M)
                if not re.search(r'^\s*#\s*role_source\s*=', transcript, re.I | re.M):
                    transcript = '# role_source=manual_channel\n' + transcript
                transcript = re.sub(r'^\s*#\s*role_confidence\s*=.*$', '# role_confidence=1.00', transcript, count=1, flags=re.I | re.M)
                if not re.search(r'^\s*#\s*role_confidence\s*=', transcript, re.I | re.M):
                    transcript = '# role_confidence=1.00\n' + transcript
                c.execute("UPDATE calls SET transcript=?, operator_channel=?, status='analyzing', error=NULL, analysis=NULL WHERE id=?",
                          (transcript, selection.operator_channel, cid))
                selected = dict(operator_channel=selection.operator_channel, operator_speaker=new_spk)
            elif selection.operator_speaker in (1, 2):
                old_spk_m = re.search(r'^\s*#\s*operator\s*=\s*(\d+)\s*$', transcript, re.I | re.M)
                old_spk = int(old_spk_m.group(1)) if old_spk_m else 2
                channel_m = re.search(r'^\s*#\s*operator_channel\s*=\s*([01])\s*$', transcript, re.I | re.M)
                # При наличии метаданных исходного канала обновляем и его соответствие speaker-id.
                if channel_m and old_spk != selection.operator_speaker:
                    new_channel = 1 - int(channel_m.group(1))
                    transcript = re.sub(r'^\s*#\s*operator_channel\s*=.*$', f'# operator_channel={new_channel}', transcript, count=1, flags=re.I | re.M)
                if re.search(r'^\s*#\s*operator\s*=', transcript, re.I | re.M):
                    transcript = re.sub(r'^\s*#\s*operator\s*=.*$', f'# operator={selection.operator_speaker}', transcript, count=1, flags=re.I | re.M)
                else:
                    transcript = f'# operator={selection.operator_speaker}\n' + transcript
                transcript = re.sub(r'^\s*#\s*role_source\s*=.*$', '# role_source=manual_speaker', transcript, count=1, flags=re.I | re.M)
                if not re.search(r'^\s*#\s*role_source\s*=', transcript, re.I | re.M):
                    transcript = '# role_source=manual_speaker\n' + transcript
                transcript = re.sub(r'^\s*#\s*role_confidence\s*=.*$', '# role_confidence=1.00', transcript, count=1, flags=re.I | re.M)
                if not re.search(r'^\s*#\s*role_confidence\s*=', transcript, re.I | re.M):
                    transcript = '# role_confidence=1.00\n' + transcript
                c.execute("UPDATE calls SET transcript=?, operator_channel=NULL, status='analyzing', error=NULL, analysis=NULL WHERE id=?",
                          (transcript, cid))
                selected = dict(operator_speaker=selection.operator_speaker)
            else:
                raise HTTPException(400, 'для TXT укажите operator_channel или operator_speaker')
        else:
            if selection.operator_channel not in (0, 1):
                raise HTTPException(400, 'operator_channel должен быть 0 или 1')
            c.execute("UPDATE calls SET operator_channel=?, status='analyzing', error=NULL, analysis=NULL WHERE id=?",
                      (selection.operator_channel, cid))
            selected = dict(operator_channel=selection.operator_channel)
        PROGRESS[cid] = ('Ручной выбор роли оператора', time.time())
    bg.add_task(run_analysis, cid)
    return dict(queued=1, **selected)


class Decision(BaseModel):
    call_id: str
    finding_id: str
    action: str                 # confirm | refine | dismiss
    reason: str = ''
    severity: str | None = None
    type: str | None = None
    turn_id: int | None = None      # реплика для обсуждения
    missed: str | None = None       # что было упущено
    advice: str | None = None       # какое действие могло помочь клиенту
    by: str = 'руководитель'


@app.post('/api/decisions')
def decide(d: Decision):
    if d.action not in ('confirm', 'refine', 'dismiss'): raise HTTPException(400, 'action')
    if d.action == 'dismiss' and not d.reason.strip(): raise HTTPException(400, 'для снятия замечания нужна причина')
    cur = call(d.call_id)
    f = next((x for x in cur.get('findings', []) if x['id'] == d.finding_id), None)
    if not f: raise HTTPException(404, 'замечание не найдено')
    if d.turn_id is not None and not (0 <= d.turn_id < len(cur['turns'])): raise HTTPException(400, 'нет такой реплики')
    tid = d.turn_id if d.turn_id is not None else f['turn_id']
    missed = (d.missed or '').strip() or f['defaults']['missed']        # подтверждение сохраняет значения агента как итог
    advice = (d.advice or '').strip() or f['defaults']['advice']
    with LOCK, db() as c:
        c.execute('INSERT OR REPLACE INTO decisions(finding_id, call_id, action, reason, severity, type, by, ts, turn_id, missed, advice) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                  (d.finding_id, d.call_id, d.action, d.reason, d.severity, d.type, d.by, time.time(), tid if d.action != 'dismiss' else None,
                   missed if d.action != 'dismiss' else None, advice if d.action != 'dismiss' else None))
    return call(d.call_id)


@app.get('/api/calls/{cid}/review.txt')
def review_txt(cid: str):
    from fastapi.responses import PlainTextResponse
    with LOCK, db() as c:
        row = c.execute('SELECT * FROM calls WHERE id=?', (cid,)).fetchone()
        if not row or not row['analysis']: raise HTTPException(404)
        dec = decisions_for(c, cid)
    base = json.loads(row['analysis'])
    return PlainTextResponse(P.review_text(base, dec, row['name']), headers={'Content-Disposition': f"attachment; filename=\"review_{cid}.txt\""})


@app.delete('/api/decisions')
def undo(call_id: str, finding_id: str):
    with LOCK, db() as c:
        c.execute('DELETE FROM decisions WHERE finding_id=?', (finding_id,))
    return call(call_id)


@app.post('/api/reset')
def reset():
    with LOCK, db() as c:
        c.execute('DELETE FROM decisions'); c.execute('DELETE FROM calls')
    return dict(ok=True)


# ---------------- Битрикс24 ----------------
class ExportReq(BaseModel):
    entity_type: str | None = None      # lead | deal | contact | company
    entity_id: str | None = None
    force: bool = False


def _entity(cid, req_type=None, req_id=None):
    if req_type and req_id: return dict(type=req_type, id=req_id)
    with LOCK, db() as c:
        m = c.execute('SELECT meta FROM bitrix_meta WHERE call_id=?', (cid,)).fetchone()
    meta = json.loads(m['meta']) if m else {}
    return dict(type=meta.get('crm_type'), id=meta.get('crm_id')) if meta.get('crm_id') else None


def _ready_payload(cid, req_type=None, req_id=None):
    d = call(cid)
    if 'feedback' not in d: raise HTTPException(409, 'запись ещё не проанализирована')
    fb = d['feedback']
    if not fb['ready']: raise HTTPException(409, f"сначала примите решение по замечаниям (ждут решения: {fb['blocked_by']})")
    if not fb['items']: raise HTTPException(409, 'нет подтверждённых замечаний: выгружать нечего')
    return d, bitrix.build_payload(d, fb, _entity(cid, req_type, req_id))


@app.get('/api/llm/status')
def llm_status():
    ready = llm.available()
    return dict(available=ready, model=llm.MODEL, feature='semantic_question_audit', mode='ollama' if ready else 'rules_only')


@app.get('/api/bitrix/status')
def bitrix_status():
    return bitrix.status()


@app.get('/api/bitrix/preview/{cid}')
def bitrix_preview(cid: str, entity_type: str | None = None, entity_id: str | None = None):
    d, p = _ready_payload(cid, entity_type, entity_id)
    return dict(status=bitrix.status(), payload=p, exported=d['bitrix']['exports'])


@app.post('/api/bitrix/export/{cid}')
def bitrix_export(cid: str, r: ExportReq):
    d, p = _ready_payload(cid, r.entity_type, r.entity_id)
    with LOCK, db() as c:
        old = c.execute('SELECT * FROM bitrix_exports WHERE call_id=? AND hash=?', (cid, p['hash'])).fetchone()
    if old and not r.force:
        return dict(already=True, mode=old['mode'], task_id=old['task_id'], comment_id=old['comment_id'])
    try:
        out = bitrix.send(p)
    except Exception as e:
        raise HTTPException(502, str(e)[:300])
    with LOCK, db() as c:
        c.execute('INSERT OR REPLACE INTO bitrix_exports VALUES(?,?,?,?,?,?)', (cid, p['hash'], out['mode'], out['task_id'], out['comment_id'], time.time()))
    return dict(already=False, **out)


class ImportReq(BaseModel):
    days: int = 1
    limit: int = 20


@app.post('/api/bitrix/import')
def bitrix_import(r: ImportReq):
    """Загружает звонки с записями из телефонии Битрикс24 в список (анализ запускается кнопкой «Проанализировать»)."""
    if not bitrix.status()['configured']: raise HTTPException(400, 'Битрикс24 не подключён: задайте BITRIX_WEBHOOK_URL')
    try:
        items = bitrix.import_calls(days=max(1, min(r.days, 31)), limit=max(1, min(r.limit, 50)))
    except Exception as e:
        raise HTTPException(502, str(e)[:300])
    added, failed = [], []
    for x in items:
        cid = f"bx_{x['external_id']}"
        try:
            dest = bitrix.download_record(x['record_url'], RUNTIME / 'bitrix_audio' / f'{cid}.mp3')
            try: dur = T.duration(dest)
            except Exception: dur = x['duration']
            with LOCK, db() as c:
                c.execute('INSERT OR IGNORE INTO calls(id,name,audio,transcript,status,error,analysis,duration,created) VALUES(?,?,?,?,?,?,?,?,?)', (cid, f"Битрикс24 {x['start']}", str(dest), None, 'new', None, None, dur, time.time()))
                c.execute('INSERT OR REPLACE INTO bitrix_meta VALUES(?,?)', (cid, json.dumps(x, ensure_ascii=False)))
            added.append(cid)
        except Exception as e:
            failed.append(dict(id=cid, error=str(e)[:120]))
    return dict(found=len(items), added=added, failed=failed)
