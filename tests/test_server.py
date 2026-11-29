"""Сквозной тест API: демо-загрузка -> анализ -> список -> решение -> пересчёт -> фидбэк. Запуск: python tests/test_server.py"""
import pathlib, sys, time
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'backend'))
import server
from fastapi.testclient import TestClient
server.DB = ROOT / 'data' / 'runtime' / 'test.db'
if server.DB.exists(): server.DB.unlink()
c = TestClient(server.app)
assert c.post('/api/demo/load').json()['loaded'] == 3
assert c.post('/api/analyze').json()['queued'] == 3
for _ in range(50):
    L = c.get('/api/calls').json()
    if all(x['status'] == 'done' for x in L['calls']): break
    time.sleep(0.1)
colors = {x['id']: x['color'] for x in L['calls']}
assert colors == {'call_after_promo': 'red', 'call_address': 'orange', 'call_good': 'green'}, colors
assert [x['id'] for x in L['calls']][0] == 'call_after_promo'          # ранжирование: красные первыми
assert L['stats']['saved_pct'] > 50, L['stats']
# экран разбора
d = c.get('/api/calls/call_address').json()
f = next(x for x in d['findings'] if x['type'] == 'address_in_question')
assert d['audio_url'] and f['possibly_false'] and not d['feedback']['ready']
# снять без причины нельзя
assert c.post('/api/decisions', json=dict(call_id='call_address', finding_id=f['id'], action='dismiss')).status_code == 400
# снять с причиной -> зелёный, список пересчитан
d = c.post('/api/decisions', json=dict(call_id='call_address', finding_id=f['id'], action='dismiss', reason='адрес подтверждён в 01:00')).json()
assert d['color'] == 'green' and d['feedback']['ready'] and d['feedback']['items'] == []
assert {x['id']: x['color'] for x in c.get('/api/calls').json()['calls']}['call_address'] == 'green'
# подтвердить красное -> карточка для продаж
d = c.get('/api/calls/call_after_promo').json()
u = next(x for x in d['findings'] if x['type'] == 'unanswered_question')
d = c.post('/api/decisions', json=dict(call_id='call_after_promo', finding_id=u['id'], action='confirm')).json()
assert d['feedback']['ready'] and d['feedback']['items'][0]['t'] == 109
# откат решения
d = c.delete('/api/decisions', params=dict(call_id='call_after_promo', finding_id=u['id'])).json()
assert not d['feedback']['ready']
# аудио отдаётся
assert c.get('/api/calls/call_good/audio').status_code == 200
# загрузка пары txt + (имя) и плохого файла: ошибка одной записи не ломает остальные
r = c.post('/api/upload', files=[('files', ('broken.txt', b'', 'text/plain'))]).json()
c.post('/api/analyze'); time.sleep(0.5)
L = c.get('/api/calls').json()
print('OK: API сквозной сценарий;', {x['id']: x['color'] for x in L['calls']})
server.DB.unlink()

# ---- Битрикс24: тестовый режим, предпросмотр, идемпотентность, боевая отправка на поддельном портале ----
import os, json, threading, socketserver, http.server
server.DB = ROOT / 'data' / 'runtime' / 'test2.db'
if server.DB.exists(): server.DB.unlink()
c = TestClient(server.app)
c.post('/api/demo/load'); c.post('/api/analyze'); time.sleep(1)
os.environ.pop('BITRIX_WEBHOOK_URL', None)
assert c.get('/api/bitrix/status').json()['mode'] == 'тестовый'
assert c.get('/api/bitrix/preview/call_after_promo').status_code == 409          # решения ещё нет
u = next(x for x in c.get('/api/calls/call_after_promo').json()['findings'] if x['type'] == 'unanswered_question')
c.post('/api/decisions', json=dict(call_id='call_after_promo', finding_id=u['id'], action='confirm'))
pv = c.get('/api/bitrix/preview/call_after_promo').json()
assert 'Вопрос клиента остался без ответа' in pv['payload']['task']['fields']['DESCRIPTION'] and '01:49' in pv['payload']['task']['fields']['DESCRIPTION']
r1 = c.post('/api/bitrix/export/call_after_promo', json={}).json(); assert r1['mode'] == 'тестовый' and not r1['already']
assert c.post('/api/bitrix/export/call_after_promo', json={}).json()['already']            # повтор не дублирует
assert c.post('/api/bitrix/export/call_good', json={}).status_code == 409                    # нечего выгружать
assert c.get('/api/calls/call_after_promo').json()['bitrix']['exports'][0]['mode'] == 'тестовый'
log = []
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length']))); log.append((self.path, body))
        res = {'result': {'task': {'id': 55}}} if 'tasks.task.add' in self.path else {'result': 66}
        b = json.dumps(res).encode(); self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(b)
class ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True

srv = ReusableTCPServer(('127.0.0.1', 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
mock_port = srv.server_address[1]
os.environ.update(BITRIX_WEBHOOK_URL=f'http://127.0.0.1:{mock_port}/rest/1/secret', BITRIX_RESPONSIBLE_ID='12')
assert c.get('/api/bitrix/status').json()['ready']
r2 = c.post('/api/bitrix/export/call_after_promo', json=dict(entity_type='deal', entity_id='31', force=True)).json()
assert r2['mode'] == 'боевой' and r2['task_id'] == 55 and r2['comment_id'] == 66, r2
assert [p.split('/')[-1] for p, b in log] == ['tasks.task.add.json', 'crm.timeline.comment.add.json'] and log[1][1]['fields']['ENTITY_ID'] == 31
srv.shutdown(); srv.server_close(); os.environ.pop('BITRIX_WEBHOOK_URL'); server.DB.unlink()
print('OK: Битрикс24 (предпросмотр, тестовый и боевой режим, без дублей)')

# ---- решение руководителя по ТЗ: подтвердить / уточнить / снять; итог = реплика, что упущено, что могло помочь ----
server.DB = ROOT / 'data' / 'runtime' / 'test3.db'
if server.DB.exists(): server.DB.unlink()
c = TestClient(server.app); c.post('/api/demo/load'); c.post('/api/analyze'); time.sleep(1)
d = c.get('/api/calls/call_after_promo').json()
u = next(x for x in d['findings'] if x['type'] == 'unanswered_question')
assert u['defaults']['missed'] and u['defaults']['advice']
# уточнить: другая реплика, свои формулировки, серьёзность
tid = next(t['id'] for t in d['turns'] if t['role'] == 'operator' and t['t'] == 135) if any(t['t'] == 135 for t in d['turns']) else u['turn_id']
r = c.post('/api/decisions', json=dict(call_id='call_after_promo', finding_id=u['id'], action='refine', severity='significant', turn_id=tid,
        missed='Не назвал цену после акции', advice='Назвать цену тарифа после акции до оформления заявки')).json()
it = r['feedback']['items'][0]
assert it['status'] == 'refined' and it['missed'] == 'Не назвал цену после акции' and it['action'].startswith('Назвать цену') and it['severity'] == 'significant'
assert r['color'] == 'orange'                                      # серьёзность понижена руководителем -> цвет пересчитан
txt = c.get('/api/calls/call_after_promo/review.txt').text
assert 'Что упущено: Не назвал цену после акции' in txt and 'Что могло помочь клиенту: Назвать цену тарифа' in txt and 'Вопрос клиента: «А что после акции будет?»' in txt
# подтвердить: значения агента сохраняются как итог (снимок)
r = c.post('/api/decisions', json=dict(call_id='call_after_promo', finding_id=u['id'], action='confirm')).json()
assert r['feedback']['items'][0]['status'] == 'confirmed' and r['feedback']['items'][0]['missed'] == u['defaults']['missed'] and r['color'] == 'red'
# снять: причина обязательна, замечание исчезает из итога, но остаётся в списке снятых с причиной
a = next(x for x in c.get('/api/calls/call_address').json()['findings'] if x['type'] == 'address_in_question')
assert c.post('/api/decisions', json=dict(call_id='call_address', finding_id=a['id'], action='dismiss', reason='  ')).status_code == 400
r = c.post('/api/decisions', json=dict(call_id='call_address', finding_id=a['id'], action='dismiss', reason='адрес подтверждён клиентом в 01:00')).json()
assert r['feedback']['items'] == [] and r['feedback']['removed'][0]['reason'].startswith('адрес подтверждён') and r['color'] == 'green'
assert 'Ошибок для обсуждения нет' in c.get('/api/calls/call_address/review.txt').text
assert c.post('/api/decisions', json=dict(call_id='call_address', finding_id='нет', action='confirm')).status_code == 404
server.DB.unlink(); print('OK: три решения руководителя (подтвердить/уточнить/снять), итоговый разбор, текст для оператора')
