"""Эталонные проверки: 3 реальных учебных звонка + синтетические сценарии из ТЗ. Запуск: python tests/test_pipeline.py"""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / 'backend'))
import pipeline as P
from pipeline import analyze, BASE


def run(n):
    return analyze((BASE / f'data/transcripts/{n}.txt').read_text(encoding='utf-8'), n)


def types(r): return [f['type'] for f in r['findings']]


# --- 1. «Хороший»: зелёный, нет значимых замечаний (допустима мелкая пометка про резюме)
r = run('call_good')
assert r['color'] == 'green', r['color']
assert all(f['severity'] == 'minor' for f in r['findings']), types(r)
assert not any(f['status'] == 'open' and f['severity'] != 'minor' for f in r['findings'])

# --- 2. «Трактовка адреса»: «возможно ложное», низкая уверенность, не красное; после «Снять» -> зелёный
r = run('call_address')
f = [x for x in r['findings'] if x['type'] == 'address_in_question']
assert len(f) == 1 and f[0]['possibly_false'] and f[0]['confidence'] < 0.5 and r['color'] == 'orange'
assert f[0]['client_quote'] and f[0]['question_t'] == 60          # видно ответ клиента 01:00
dec = [dict(finding_id=f[0]['id'], action='dismiss', reason='адрес подтверждён клиентом в 01:00')]
s = P.summarize(r, dec)
assert s['color'] == 'green' and s['n_live'] == 0

# --- 3. «Стоимость после акции»: красный, вопрос 01:46 без ответа, 230 = сбой ASR, тайм-код ответа оператора 01:49
r = run('call_after_promo')
u = [x for x in r['findings'] if x['type'] == 'unanswered_question']
assert r['color'] == 'red' and len(u) == 1, types(r)          # «по цене не очень» не считается вопросом
assert u[0]['t_start'] == 109 and u[0]['question_t'] == 106 and u[0]['confidence'] >= 0.8
assert u[0]['evidence']['thanks_without_answer']              # клиент сказал «спасибо», ответа не было
assert any(x['status'] == 'asr_suspect' and x['said'] == 230 for x in r['facts'])
assert not any(x['said'] in (400, 800) for x in r['facts'])   # скорости не цены

# --- 4. подтверждение красного пересобирает итог; фидбэк готов только после решения
card0 = P.feedback_card(r, [])
assert not card0['ready'] and not card0['items']
dec = [dict(finding_id=u[0]['id'], action='confirm', reason='')]
card = P.feedback_card(r, dec)
assert card['ready'] and len(card['items']) == 1 and card['items'][0]['t'] == 109
r2 = P.summarize(r, dec); assert r2['color'] == 'red'
dec2 = [dict(finding_id=u[0]['id'], action='dismiss', reason='ответ был, фрагмент потерян при записи')]
assert P.summarize(r, dec2)['color'] == 'green'

# --- 5. синтетика ТЗ: «ответ через две реплики» = ответ был, но поздно (minor, не пропуск)
late = """Спикер 2
00:01
Добрый день, компания SkyNet, меня зовут Иван. Чем могу помочь?
Спикер 1
00:05
Хочу подключить интернет. А после акции столько же?
Спикер 2
00:08
Давайте сначала оформим заявку, подскажите адрес.
Спикер 1
00:12
Тестовая 5, квартира 3.
Спикер 2
00:15
Записал. Под какие задачи подключаете интернет?
Спикер 1
00:19
Домашние.
Спикер 2
00:20
После акции тариф стоит 750 ₽ в месяц.
"""
r = analyze(late, 'synthetic_late')
assert any(x['type'] == 'late_answer' and x['severity'] == 'minor' and x['evidence']['delay_replies'] == 3 for x in r['findings'])
assert not any(x['type'] == 'unanswered_question' for x in r['findings'])

# --- 6. грубость: правило даёт 0.7 -> оранжевый (красный требует подтверждения руководителя / согласия LLM)
rude = late.replace('Давайте сначала оформим заявку, подскажите адрес.', 'Не мешайте, мне некогда, вы не понимаете.')
r = analyze(rude, 'synthetic_rude')
ru = [x for x in r['findings'] if x['type'] == 'rudeness']
assert ru and r['color'] == 'orange'
assert P.summarize(r, [dict(finding_id=ru[0]['id'], action='confirm', reason='')])['color'] == 'red'

# --- 7. пустой вход -> серый, не падение
assert analyze('', 'empty')['color'] == 'gray'
print('OK: все проверки пройдены (3 учебных звонка + 4 синтетических сценария)')
