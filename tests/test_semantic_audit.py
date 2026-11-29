"""Проверка LLM-аудита вопрос -> ответ без зависимости от работающей Ollama.
Запуск: python tests/test_semantic_audit.py"""
import pathlib, sys
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'backend'))
import pipeline as P
import llm


def make_transcript(answer="После акции ежемесячный платёж составит семьсот пятьдесят рублей."):
    return f"""Спикер 2
00:01
Добрый день, компания SkyNet, меня зовут Иван. Чем могу помочь?
Спикер 1
00:05
Хотела подключить интернет.
Спикер 2
00:07
Подскажите адрес подключения.
Спикер 1
00:10
Тестовая улица, дом пять.
Спикер 1
00:12
А сколько платить после акции?
Спикер 2
00:16
{answer}
Спикер 1
00:20
Понятно, спасибо.
"""


def item_for(res, status, answer_ids=None, category='pricing', confidence=0.94, quote=None, qid=None):
    q = next(t for t in res['turns'] if t['role'] == 'client' and 'после акции' in t['text'].lower())
    return {
        'question_turn_id': q['id'] if qid is None else qid,
        'question_quote': quote or 'А сколько платить после акции?',
        'category': category,
        'intent': 'Узнать будущую ежемесячную стоимость',
        'status': status,
        'answer_turn_ids': answer_ids or [],
        'confidence': confidence,
        'note': 'Проверено по последующим репликам.'
    }


def fake_chat(payload):
    def call(messages, schema):
        return {'items': payload}
    return call


# 1. Если модель находит содержательный ответ, rule-based ложный пропуск снимается.
txt = make_transcript()
res = P.analyze(txt, 'semantic_answered')
q = next(t for t in res['turns'] if t['role'] == 'client' and 'после акции' in t['text'].lower())
a = next(t for t in res['turns'] if t['role'] == 'operator' and 'семьсот пятьдесят' in t['text'].lower())
assert any(f['type'] == 'unanswered_question' for f in res['findings']), res['findings']
llm.semantic_audit(res, fake_chat([item_for(res, 'answered', [a['id']])]))
assert not any(f['type'] == 'unanswered_question' for f in res['findings']), res['findings']
assert res['question_audit'][0]['status'] == 'answered'

# 2. Задержанный ответ сохраняется как minor, а не как пропуск.
late = """Спикер 2
00:01
Добрый день, компания SkyNet, меня зовут Иван. Чем могу помочь?
Спикер 1
00:05
А сколько платить после акции?
Спикер 2
00:08
Сначала уточним адрес.
Спикер 1
00:11
Тестовая 5.
Спикер 2
00:14
Для каких задач нужен интернет?
Спикер 1
00:17
Для работы.
Спикер 2
00:20
После акции будет 750 рублей в месяц.
"""
res2 = P.analyze(late, 'semantic_late')
q2 = next(t for t in res2['turns'] if t['role'] == 'client' and 'после акции' in t['text'].lower())
a2 = next(t for t in res2['turns'] if t['role'] == 'operator' and '750 рублей' in t['text'].lower())
llm.semantic_audit(res2, fake_chat([item_for(res2, 'answered', [a2['id']])]))
late_findings = [f for f in res2['findings'] if f.get('question_turn_id') == q2['id']]
assert len(late_findings) == 1, late_findings
assert late_findings[0]['type'] == 'late_answer', late_findings[0]
assert late_findings[0]['severity'] == 'minor'
assert late_findings[0]['evidence']['delay_replies'] >= 2

# 3. Семантический вывод о вопросе без '?' добавляется, но не становится красным до решения человека.
plain = """Спикер 2
00:01
Добрый день, компания SkyNet, меня зовут Иван.
Спикер 1
00:05
Подскажите, пожалуйста, где посмотреть задолженность по лицевому счёту
Спикер 2
00:09
Могу оформить заявку на подключение.
Спикер 1
00:12
Нет, спасибо.
"""
res3 = P.analyze(plain, 'semantic_new')
q3 = next(t for t in res3['turns'] if t['role'] == 'client')
raw = [{
    'question_turn_id': q3['id'], 'question_quote': 'где посмотреть задолженность по лицевому счёту',
    'category': 'billing', 'intent': 'Узнать, где посмотреть задолженность', 'status': 'unanswered',
    'answer_turn_ids': [], 'confidence': 0.96, 'note': 'Оператор не ответил на вопрос.'
}]
llm.semantic_audit(res3, fake_chat(raw))
new = next(f for f in res3['findings'] if f.get('question_turn_id') == q3['id'])
assert new['type'] == 'unanswered_question' and new['severity'] == 'critical'
assert new['confidence'] <= 0.79
assert new['evidence']['source'] == 'llm_semantic'
# Интеграционный refine пересчитывает цвет и агрегаты после семантического добавления.
res3b = P.analyze(plain, 'semantic_new_refine')
llm.refine(res3b, fake_chat(raw))
assert res3b['llm'] == 'on' and res3b['semantic_audit'] == 'ok'
assert res3b['color'] != 'red' and res3b['n_live'] >= 1

# 5. Валидатор отбрасывает выдуманную цитату, неправильную роль и ссылку на реплику до вопроса.
turns = res3['turns']
client = next(t for t in turns if t['role'] == 'client')
operator = next(t for t in turns if t['role'] == 'operator' and t['id'] > client['id'])
invalid = [
    dict(question_turn_id=client['id'], question_quote='вымышленный вопрос', category='other', intent='x', status='unanswered', answer_turn_ids=[], confidence=.99, note='x'),
    dict(question_turn_id=operator['id'], question_quote=operator['text'][:30], category='other', intent='x', status='unanswered', answer_turn_ids=[], confidence=.99, note='x'),
    dict(question_turn_id=client['id'], question_quote=client['text'][:40], category='other', intent='x', status='answered', answer_turn_ids=[client['id']], confidence=.99, note='x'),
]
accepted, stats = llm.validate_question_audit({'items': invalid}, turns)
assert accepted == [] and stats['rejected'] == 3, (accepted, stats)

# 6. Неправильная/недоступная LLM не ломает базовый анализ.
res4 = P.analyze(make_transcript(), 'semantic_offline')
llm.semantic_audit(res4, lambda *_: (_ for _ in ()).throw(RuntimeError('offline')))
assert res4['semantic_audit'] == 'error'
assert any(f['type'] == 'unanswered_question' for f in res4['findings'])

print('OK: semantic audit — suppress false miss, delayed answer, add semantic finding, evidence validation, graceful LLM failure')
