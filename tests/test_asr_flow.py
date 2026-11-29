"""Путь «только MP3, без расшифровки»: имитация Whisper (модель не скачивается). Проверяет этапы прогресса, роли по каналам,
восстановление «зависшего» статуса после перезапуска и понятную ошибку при отсутствии модели. Запуск: python tests/test_asr_flow.py"""
import pathlib, sys, time, types, os
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'backend'))
import server, transcribe as T
from fastapi.testclient import TestClient
server.DB = ROOT / 'data' / 'runtime' / 'test_asr.db'
if server.DB.exists(): server.DB.unlink()

SCRIPT = {  # канал 0 = клиент, канал 1 = оператор (как в записях организаторов)
 'ch0.wav': [(3, 5, 'Да, здравствуйте.'), (22, 24, 'Хочу интернет.'), (40, 42, 'А что будет после акции?')],
 'ch1.wav': [(0, 2.5, 'Добрый день, компания SkyNet, меня зовут Иван.'), (6, 12, 'Подскажите, пожалуйста, адрес подключения?'), (44, 48, 'Давайте выберем время визита.')]}
class FakeModel:
    def transcribe(self, path, **kw):
        segs = [types.SimpleNamespace(start=a, end=b, text=t) for a, b, t in SCRIPT[pathlib.Path(path).name]]
        return iter(segs), types.SimpleNamespace(duration=60.0)
stages = []
T.load_model = lambda name=None, device=None, progress=None: (progress and progress('Загрузка модели (имитация)'), FakeModel())[1]

# 1. прямой вызов: роли по каналу, прогресс сообщается
turns = T.transcribe_to_turns(str(ROOT / 'data/audio/address.mp3'), progress=stages.append)
assert [t['role'] for t in turns] == ['operator', 'client', 'operator', 'client', 'client', 'operator'], [(t['role'], t['text'][:12]) for t in turns]
assert any('Загрузка модели' in s for s in stages) and any('канала 1 из 2' in s for s in stages) and stages[-1].startswith('Готово')
assert T.turns_to_text(turns).startswith('# operator=2')
assert '# operator_channel=1' in T.turns_to_text(turns) and '# role_source=opening_phrase' in T.turns_to_text(turns)
assert all(t['role_source'] == 'opening_phrase' and t['role_confidence'] >= 0.9 for t in turns)

# 1a. Разбиение по word timestamps сохраняет фразы и не склеивает длинный монолог в одну карточку.
words = [
    types.SimpleNamespace(start=0.0, end=0.7, word=' Привет.'),
    types.SimpleNamespace(start=0.9, end=1.4, word=' Как'),
    types.SimpleNamespace(start=1.5, end=2.0, word=' дела?'),
    types.SimpleNamespace(start=2.3, end=2.9, word=' Новая'),
    types.SimpleNamespace(start=3.0, end=3.7, word=' фраза.'),
]
seg = types.SimpleNamespace(start=0.0, end=4.0, text=' Привет. Как дела? Новая фраза.', words=words)
phrases = T._split_segment_by_words(seg)
assert len(phrases) == 3 and phrases[0]['text'] == 'Привет.' and phrases[1]['text'].endswith('Как дела?') and phrases[2]['text'].endswith('Новая фраза.'), phrases
assert len(T.merge_segments([dict(start=0, end=1, text='Привет.'), dict(start=1.1, end=2, text='Как дела?')])) == 2

# 2. через сайт: загружаем только MP3, анализ идёт, статусы меняются, результат появляется
c = TestClient(server.app)
src = (ROOT / 'data/audio/address.mp3').read_bytes()
added = c.post('/api/upload', files=[('files', ('Тест_только_mp3.mp3', src, 'audio/mpeg'))]).json()['added']
c.post('/api/analyze'); seen = set()
for _ in range(80):
    row = next(x for x in c.get('/api/calls').json()['calls'] if x['id'] == added[0]); seen.add(row['status'])
    if row['status'] != 'analyzing': break
    time.sleep(0.1)
assert row['status'] == 'done', row
d = c.get(f"/api/calls/{added[0]}").json()
assert d['turns'][0]['role'] == 'operator' and any(f['type'] == 'unanswered_question' for f in d['findings'])   # вопрос про «после акции» без ответа
assert d['role_selection_available'] is True and d['role_assignment']['source'] == 'opening_phrase'

# 3. Руководитель может исправить автоматическое назначение канала прямо из интерфейса.
r = c.post(f"/api/calls/{added[0]}/role", json={'operator_channel': 0})
assert r.status_code == 200 and r.json()['operator_channel'] == 0
for _ in range(80):
    row = next(x for x in c.get('/api/calls').json()['calls'] if x['id'] == added[0])
    if row['status'] != 'analyzing': break
    time.sleep(0.1)
d2 = c.get(f"/api/calls/{added[0]}").json()
assert d2['role_assignment']['source'] == 'explicit_override' and d2['role_assignment']['operator_channel'] == 0
assert d2['turns'][0]['role'] == 'client'   # первый во времени сегмент пришёл из канала 1, но оператором выбран канал 0
assert c.post(f"/api/calls/{added[0]}/role", json={'operator_channel': 2}).status_code == 400

# 3a. Если MP3+TXT загружены из Colab, руководитель может исправить канал без повторного ASR.
txt = '''# operator=2
# operator_channel=1
# role_source=opening_phrase
# role_confidence=0.96
Спикер 2
00:00
Добрый день, компания SkyNet, меня зовут Иван.
Спикер 1
00:05
Да, здравствуйте.
'''
pair = c.post('/api/upload', files=[
    ('files', ('role_pair.mp3', src, 'audio/mpeg')),
    ('files', ('role_pair.txt', txt.encode('utf-8'), 'text/plain')),
]).json()['added'][0]
c.post('/api/analyze')
for _ in range(80):
    row = next(x for x in c.get('/api/calls').json()['calls'] if x['id'] == pair)
    if row['status'] != 'analyzing': break
    time.sleep(0.1)
dp = c.get(f'/api/calls/{pair}').json()
assert dp['role_selection_mode'] == 'channel' and dp['role_assignment']['operator_channel'] == 1, dp
rr = c.post(f'/api/calls/{pair}/role', json={'operator_channel': 0})
assert rr.status_code == 200 and rr.json()['operator_speaker'] == 1, rr.text
for _ in range(80):
    row = next(x for x in c.get('/api/calls').json()['calls'] if x['id'] == pair)
    if row['status'] != 'analyzing': break
    time.sleep(0.1)
dp2 = c.get(f'/api/calls/{pair}').json()
assert dp2['role_assignment']['operator_channel'] == 0 and dp2['role_assignment']['source'] == 'manual_channel', dp2
assert dp2['turns'][0]['role'] == 'client' and dp2['turns'][1]['role'] == 'operator', dp2['turns']

# 3b. Для старого TXT без метаданных доступны ручные роли по speaker-id.
old_txt = '''Спикер 1
00:00
Добрый день, компания SkyNet, меня зовут Иван.
Спикер 2
00:05
Да, здравствуйте.
'''
old_pair = c.post('/api/upload', files=[
    ('files', ('old_role_pair.mp3', src, 'audio/mpeg')),
    ('files', ('old_role_pair.txt', old_txt.encode('utf-8'), 'text/plain')),
]).json()['added'][0]
c.post('/api/analyze')
for _ in range(80):
    row = next(x for x in c.get('/api/calls').json()['calls'] if x['id'] == old_pair)
    if row['status'] != 'analyzing': break
    time.sleep(0.1)
do = c.get(f'/api/calls/{old_pair}').json()
assert do['role_selection_mode'] == 'speaker', do
ro = c.post(f'/api/calls/{old_pair}/role', json={'operator_speaker': 2})
assert ro.status_code == 200 and ro.json()['operator_speaker'] == 2, ro.text
for _ in range(80):
    row = next(x for x in c.get('/api/calls').json()['calls'] if x['id'] == old_pair)
    if row['status'] != 'analyzing': break
    time.sleep(0.1)
do2 = c.get(f'/api/calls/{old_pair}').json()
assert do2['role_assignment']['operator_speaker'] == '2' and do2['role_assignment']['source'] == 'manual_speaker', do2
assert do2['turns'][0]['role'] == 'client' and do2['turns'][1]['role'] == 'operator', do2['turns']

# 4. зависший статус после перезапуска возвращается в очередь и перезапускается кнопкой
with server.LOCK, server.db() as cx:
    cx.execute("UPDATE calls SET status='analyzing' WHERE id=?", (added[0],))
row = next(x for x in c.get('/api/calls').json()['calls'] if x['id'] == added[0]); assert row['stalled']
server.recover_stuck()
assert next(x for x in c.get('/api/calls').json()['calls'] if x['id'] == added[0])['status'] == 'new'
c.post(f"/api/calls/{added[0]}/reanalyze"); time.sleep(1.0)
assert next(x for x in c.get('/api/calls').json()['calls'] if x['id'] == added[0])['status'] == 'done'

# 5. нет модели/интернета: понятная ошибка в статусе, а не вечный «анализ»
def boom(name=None, device=None, progress=None): raise RuntimeError('не удалось загрузить модель «small»: нет сети')
T.load_model = boom
c.post(f"/api/calls/{added[0]}/reanalyze"); time.sleep(1.0)
row = next(x for x in c.get('/api/calls').json()['calls'] if x['id'] == added[0])
assert row['status'] == 'error' and 'модель' in row['error'], row
# 5. Автоопределение не угадывает, если каналы говорят примерно одинаково; ручной override работает.
ambiguous = [[dict(start=0, end=5, text='Здравствуйте, слушаю.')], [dict(start=0, end=5, text='Здравствуйте, слушаю.')]]
os.environ.pop('WHISPER_OPERATOR_CHANNEL', None)
try:
    T.pick_operator_details(ambiguous)
    raise AssertionError('ожидалась неоднозначность ролей')
except RuntimeError as e:
    assert 'WHISPER_OPERATOR_CHANNEL' in str(e)
os.environ['WHISPER_OPERATOR_CHANNEL'] = '0'
assert T.pick_operator_details(ambiguous) == (0, 'manual_channel', 1.0)
os.environ.pop('WHISPER_OPERATOR_CHANNEL', None)

server.DB.unlink(); print('OK: MP3: прогресс, авто- и ручной выбор ролей, восстановление после перезапуска, понятная ошибка')
