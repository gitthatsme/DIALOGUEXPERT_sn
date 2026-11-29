"""Интеграция с Битрикс24 через ВХОДЯЩИЙ ВЕБХУК (https://<портал>/rest/<id пользователя>/<код>/<метод>.json).
Секрет задаётся ТОЛЬКО переменными окружения (в репозиторий и в интерфейс не попадает):
  BITRIX_WEBHOOK_URL   URL вебхука, например https://skynet.bitrix24.ru/rest/1/abcd1234/
  BITRIX_RESPONSIBLE_ID  кому ставить задачу с фидбэком (руководитель отдела продаж)
  APP_BASE_URL         адрес этого сайта для ссылки на разбор (по умолчанию http://localhost:8000)
Права вебхука: task, crm, telephony (для импорта записей). Если вебхук не задан — тестовый режим: ничего не отправляется,
запрос сохраняется в data/runtime/bitrix_outbox.jsonl и показывается руководителю как предпросмотр.
Выгрузка: (1) задача tasks.task.add ответственному, (2) комментарий crm.timeline.comment.add в сделку/лид/контакт, если известен.
Импорт: voximplant.statistic.get -> список звонков со ссылками на записи (CALL_RECORD_URL)."""
import os, json, time, urllib.request, urllib.error, pathlib, hashlib

BASE = pathlib.Path(__file__).resolve().parent.parent
OUTBOX = BASE / 'data' / 'runtime' / 'bitrix_outbox.jsonl'
ENTITY_TYPES = {'lead', 'deal', 'contact', 'company'}
SEV = {'critical': 'критичное', 'significant': 'значимое', 'minor': 'мелкое'}
CALL_TYPES = {'renewal': 'продление акции', 'inbound_sale': 'входящий, продажа', 'outbound_sale': 'исходящий, заявка'}


def config():
    url = os.environ.get('BITRIX_WEBHOOK_URL', '').strip()
    if url and not url.endswith('/'): url += '/'
    return dict(url=url, configured=bool(url), responsible=os.environ.get('BITRIX_RESPONSIBLE_ID', '').strip(),
                app_base=os.environ.get('APP_BASE_URL', 'http://localhost:8000').rstrip('/'))


def status():
    c = config()
    host = c['url'].split('/rest/')[0].replace('https://', '').replace('http://', '') if c['configured'] else None
    return dict(configured=c['configured'], mode='боевой' if c['configured'] else 'тестовый', portal=host,
                responsible_id=c['responsible'] or None, ready=bool(c['configured'] and c['responsible']))


def call(method, params=None, retries=3, timeout=30):
    """POST JSON на <вебхук>/<метод>.json; повтор при лимите запросов Битрикс24 (QUERY_LIMIT_EXCEEDED)."""
    c = config()
    if not c['configured']: raise RuntimeError('BITRIX_WEBHOOK_URL не задан')
    body = json.dumps(params or {}).encode()
    for attempt in range(retries):
        req = urllib.request.Request(f"{c['url']}{method}.json", body, {'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read())
        except urllib.error.HTTPError as e:
            data = json.loads(e.read() or b'{}') or {'error': str(e.code)}
        if data.get('error') == 'QUERY_LIMIT_EXCEEDED' and attempt < retries - 1:
            time.sleep(1.2 * (attempt + 1)); continue
        if 'error' in data:
            raise RuntimeError(f"Битрикс24: {data.get('error')}: {data.get('error_description', '')}")
        return data
    raise RuntimeError('Битрикс24: превышен лимит запросов')


def mmss(t): return f'{int(t) // 60:02d}:{int(t) % 60:02d}'


def build_payload(view, feedback, entity=None):
    """Что уходит в Битрикс24: только подтверждённое руководителем. Текст — по шаблонам скрипта, не «выводы модели»."""
    c = config()
    link = f"{c['app_base']}/#call={view['id']}"
    lines = [f"Запись: {view['name']}", f"Тип звонка: {CALL_TYPES.get(view.get('call_type'), 'не определён')}", f"Разбор: {link}", '']
    for i in feedback['items']:
        lines.append(f"[{mmss(i['t'])}] {SEV.get(i['severity'], '')}: {i['missed']}")
        if i.get('client_quote'): lines.append(f"  Клиент: «{i['client_quote']}»")
        if i.get('quote'): lines.append(f"  Оператор: «{i['quote']}»")
        lines.append(f"  Что сделать: {i['action']}")
        if i.get('reviewer_note'): lines.append(f"  Комментарий руководителя: {i['reviewer_note']}")
        lines.append('')
    text = '\n'.join(lines).strip()
    payload = dict(task=dict(fields=dict(TITLE=f"Разбор звонка: {view['name']}", DESCRIPTION=text,
                                         RESPONSIBLE_ID=int(c['responsible']) if c['responsible'].isdigit() else c['responsible'] or None, PRIORITY=2 if any(i['severity'] == 'critical' for i in feedback['items']) else 1)),
                   comment=None)
    if entity and entity.get('type', '').lower() in ENTITY_TYPES and str(entity.get('id', '')).isdigit():
        payload['comment'] = dict(fields=dict(ENTITY_ID=int(entity['id']), ENTITY_TYPE=entity['type'].lower(), COMMENT=text))
    payload['hash'] = hashlib.sha1(text.encode()).hexdigest()[:12]
    return payload


def send(payload):
    """Боевая отправка или тестовый режим (запись в outbox). Возвращает {mode, task_id, comment_id}."""
    c = config(); out = dict(mode='боевой' if c['configured'] else 'тестовый', task_id=None, comment_id=None)
    if not c['configured']:
        OUTBOX.parent.mkdir(parents=True, exist_ok=True)
        with OUTBOX.open('a', encoding='utf-8') as f:
            f.write(json.dumps(dict(ts=time.time(), payload=payload), ensure_ascii=False) + '\n')
        return out
    if not c['responsible']: raise RuntimeError('BITRIX_RESPONSIBLE_ID не задан: некому ставить задачу')
    r = call('tasks.task.add', payload['task'])
    res = r.get('result')
    out['task_id'] = (res.get('task') or {}).get('id') if isinstance(res, dict) else res
    if payload.get('comment'):
        out['comment_id'] = call('crm.timeline.comment.add', payload['comment']).get('result')
    return out


def import_calls(days=1, min_duration=30, limit=200):
    """Звонки за последние N дней из Битрикс24 телефонии (с пагинацией по 50). Возвращает метаданные и ссылки на записи."""
    since = time.strftime('%Y-%m-%dT00:00:00', time.localtime(time.time() - days * 86400))
    calls, start = [], 0
    while len(calls) < limit:
        r = call('voximplant.statistic.get', dict(FILTER={'>=CALL_START_DATE': since, '>=CALL_DURATION': min_duration},
                                                  SORT='CALL_START_DATE', ORDER='DESC', start=start))
        for x in r.get('result', []):
            if x.get('CALL_RECORD_URL'):
                calls.append(dict(external_id=str(x.get('ID')), call_id=x.get('CALL_ID'), operator_id=x.get('PORTAL_USER_ID'), start=x.get('CALL_START_DATE'),
                                  duration=int(x.get('CALL_DURATION') or 0), call_type=x.get('CALL_TYPE'), record_url=x['CALL_RECORD_URL'],
                                  crm_type=(x.get('CRM_ENTITY_TYPE') or '').lower(), crm_id=x.get('CRM_ENTITY_ID')))
        if 'next' not in r: break
        start = r['next']
    return calls[:limit]


def download_record(url, dest, max_mb=100):
    """Скачивает запись по подписанной ссылке Битрикс24 (ссылка приходит из voximplant.statistic.get)."""
    dest = pathlib.Path(dest); dest.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url, timeout=60) as r, dest.open('wb') as f:
        n = 0
        while chunk := r.read(1 << 16):
            n += len(chunk)
            if n > max_mb * 2 ** 20: raise RuntimeError('запись слишком большая')
            f.write(chunk)
    return dest
