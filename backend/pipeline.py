"""Ядро разбора звонка (без LLM, без сети): расшифровка -> роли -> тип звонка -> шаги скрипта
-> вопросы клиента -> факты -> замечания -> цвет. LLM (llm.py) лишь дополняет, красное в одиночку не ставит."""
import re, json, pathlib

BASE = pathlib.Path(__file__).resolve().parent.parent
SPK = re.compile(r'^Спикер\s*(\d+)\s*$')
TS = re.compile(r'^(\d{1,2}):(\d{2})$')

# Словарь исправлений типичных сбоев распознавания (расширяется по мере пилота)
GLOSSARY = {r'\bscame\b': 'SkyNet', r'\bskyner\b': 'SkyNet', r'\bскайне\b': 'SkyNet',
            r'гибабийск\w*': 'гигабитный', r'гигабийск\w*': 'гигабитный'}

NUM = re.compile(r'(\d{1,3}(?:[ \u00a0]\d{3})+|\d{2,5})(?!\s*:\d)(?!\d)\s*(₽|руб)?')
SPEED_LIST = re.compile(r'\d+(?:[\s,]+(?:и\s+)?\d+)*\s*мбит\S*', re.I)   # «100 400 и 800 Мбит/с» -> не цены
SPEEDS = {100, 200, 300, 400, 500, 600, 800, 1000}
SKIP_TAIL = ('мбит', 'мес', 'дн', 'устр', 'час', 'лет', 'мин')

CONF_RED = 0.8   # порог уверенности для красного


# ---------- разбор расшифровки ----------
def normalize(s):
    for k, v in GLOSSARY.items():
        s = re.sub(k, v, s, flags=re.I)
    return s


def parse(text):
    """Формат: «Спикер N / MM:SS / текст»; метка времени без спикера внутри блока = продолжение реплики."""
    turns, spk, fresh, t = [], None, False, None
    for ln in (l.strip() for l in text.splitlines()):
        if not ln:
            continue
        if m := SPK.match(ln):
            spk, fresh, t = m[1], True, None
        elif m := TS.match(ln):
            if fresh or t is None:
                t = int(m[1]) * 60 + int(m[2])
        elif fresh and t is not None:
            turns.append(dict(id=len(turns), spk=spk, t=t, text=normalize(ln))); fresh = False
        elif turns:
            turns[-1]['text'] += ' ' + normalize(ln)
    for i, x in enumerate(turns):
        x['t_end'] = turns[i + 1]['t'] if i + 1 < len(turns) else x['t'] + 3
    return turns


def assign_roles(turns, op_spk=None):
    """Оператор = тот, кто называет компанию / представляется. Для стерео-записей роли берутся из канала (transcribe.py)."""
    if op_spk is None:
        score = {}
        for x in turns[:6]:
            s = sum(k in x['text'].lower() for k in ('компания', 'меня зовут', 'подскажите', 'skynet'))
            score[x['spk']] = score.get(x['spk'], 0) + s
        op_spk = max(score, key=score.get) if score else None
    for x in turns:
        x['role'] = 'operator' if x['spk'] == op_spk else 'client'


def amounts(text):
    """Денежные суммы из реплики. Скорости (Мбит), длительности, время — не суммы."""
    text = SPEED_LIST.sub(' ', text)
    out = []
    for m in NUM.finditer(text):
        v = int(re.sub(r'\D', '', m[1])); tail = text[m.end():m.end() + 8].lower()
        head = text[max(0, m.start() - 30):m.start()].lower()
        if not m[2] and v in SPEEDS and re.search(r'скорост|игров|базов|профессиональн|увеличить|\bдо\s*$', head):
            continue    # «игровую 400», «увеличить скорость до 800» — скорость, не цена
        if v <= 20000 and ((m[2] and v >= 100) or (v >= 200 and not tail.startswith(SKIP_TAIL))):
            out.append(v)
    return out


def is_backchannel(text):
    return len(re.findall(r'\w+', text)) <= 2   # «Угу.», «Да.» — не считаются ответом


# ---------- тип звонка ----------
def call_type(turns):
    ops = [x for x in turns if x['role'] == 'operator']
    head = ' '.join(x['text'].lower() for x in ops[:4])
    if re.search(r'продлен|продлев|продлит|заканчива\w+ акци|окончани\w+ акци|срок (вашей )?акции|подход\w+ к концу|хотели вам напомнить', head):
        return 'renewal'
    if re.search(r'чем (могу|можем|быть) (вам )?(помочь|полезен)|чем помочь|слушаю', head):
        return 'inbound_sale'
    return 'outbound_sale'


STEPS = [  # id, ключ, название
    (1, 'greeting', 'Приветствие, ФИО / как обращаться'), (2, 'purpose', 'Цель звонка'),
    (3, 'address', 'Уточнение адреса'), (4, 'needs', 'Выявление потребностей'),
    (5, 'presentation', 'Презентация тарифа'), (6, 'objections', 'Отработка возражений'),
    (7, 'equipment', 'Совместимость с оборудованием'), (8, 'visit', 'Дата визита'),
    (9, 'summary', 'Резюме'), (10, 'farewell', 'Прощание')]
APPLICABLE = {'renewal': {1, 2, 3, 10}, 'inbound_sale': set(range(1, 11)), 'outbound_sale': set(range(1, 11))}
STEP_SEVERITY = {1: 'significant', 2: 'significant', 4: 'significant', 8: 'significant', 10: 'minor'}
RX = {
    'greet': r'добр\w+ (день|вечер|утро)|здравствуйте|алло',
    'intro': r'меня зовут|компани\w+|оператор \w+|\bэто \w+ из\b|skynet',
    'purpose': r'звон(им|ю)|по вашему обращению|по вашей заявке|напомнить|беспокоим|чем (могу|можем|быть)|слушаю|как (могу|можем) (вам )?помочь|чем помочь|оставляли (заявку|обращение)|хочу помочь|помогу с',
    'topic': r'заявк|обращени|подключ|акци|тариф|интернет|продл|напомин',
    'needs': r'задач|для чего|зачем|что для себя|ориентир|часто скачива|работаете|играете|занимаетесь|пользуетесь|сколько устройств|сколько человек|чем вы|планируете|нужны ли|много ли устройств',
    'farewell': r'хорошего (дня|вечера|утра)|всего (доброго|хорошего|наилучшего)|до свидания|удачного дня|благодарю за (звонок|обращение)|спасибо за (звонок|обращение)',
    'equip': r'роутер|оборудован',
    'objection_client': r'дорого|дорог\w+|не хочу|не подходит|подумаю|не уверен|слишком|сомнева',
}


def find_op(turns, rx, limit=None, start=0):
    for x in turns[start:limit]:
        if x['role'] == 'operator' and re.search(rx, x['text'].lower()):
            return x
    return None


def client_name_stems(turns):
    """Основы (4 буквы) имени клиента: «говорю с Ольгой?», «…, Елизавета, верно?», ответ на «как к вам обращаться»."""
    st = set()
    for x in turns[:14]:
        if x['role'] == 'operator':
            for m in re.finditer(r'(?:говорю с|разговариваю с)\s+([А-ЯЁ][а-яё]+)|([А-ЯЁ][а-яё]+),?\s+верно\?', x['text']):
                st.add((m[1] or m[2])[:4].lower())
            if re.search(r'как (к вам )?можно обращаться|как вас зовут|ваше имя', x['text'].lower()):
                nxt = next((y for y in turns[x['id'] + 1:] if y['role'] == 'client'), None)
                if nxt:
                    w = re.findall(r'[А-ЯЁ][а-яё]{2,}', nxt['text'])
                    if w: st.add(w[0][:4].lower())
    return st


def summary_elements(text, names=()):
    t = text.lower()
    return {'name': any(n in t for n in names),
            'tariff': bool(amounts(text)) or bool(re.search(r'тариф|абонемент|акци', t)),
            'equipment': bool(re.search(r'роутер|оборудован', t)),
            'address': bool(re.search(r'адрес|улиц|квартир|\bдом', t)),
            'date': bool(re.search(r'завтра|\b\d{1,2}:\d{2}\b', t))}


NUMWORD = r'один|одинн|двен|\bдв[ае]|\bтрет|\bтри\b|четыр|пят|шест|сем[ьиу]|восем|восьм|девят|десят|двадц|тридц|сорок|сто\b|\bсто'


def has_concrete_address(text):
    """В реплике названы конкретные данные адреса: цифры, числа словами или название улицы с заглавной буквы (не в начале предложения)."""
    if re.search(r'\d', text) or re.search(NUMWORD, text.lower()):
        return True
    for m in re.finditer(r'[А-ЯЁ][а-яё]{3,}', text):
        before = text[:m.start()].rstrip()
        if before and before[-1] not in '.!?':
            return True
    return False


def check_address(turns):
    """open — оператор спросил адрес; confirm_full — подтвердил полным адресом и клиент согласился;
    confirm_partial — подтвердил вопросом без квартиры; statement — просто назвал; none — адреса нет."""
    cues = r'адрес|улиц|проспект|переул|шоссе|квартир|\bкв\.?\s*\d|\bдом\s*№?\s*\d|\bдому\b|\bд\.\s*\d'
    open_rx = r'(подскажите|назовите|продиктуйте|уточните|скажите)[^.?!]{0,50}(адрес|улиц|\bдом|квартир)|номер квартиры|какой адрес|ваш адрес|адрес[^.?!]{0,30}(подтверд|назов|скаж|подскаж|уточн|продикт)'
    cand = [x for x in turns if x['role'] == 'operator' and re.search(cues, x['text'].lower())]
    for x in cand:
        tl = x['text'].lower()
        asks = '?' in tl or re.search(r'пожалуйста|подскаж|назов|диктуй|продикт|подтверд|уточн|скаж|напомн', tl)
        if re.search(open_rx, tl) or (asks and not has_concrete_address(x['text'])):
            return dict(kind='open', turn=x)
    for x in cand:
        tl = x['text'].lower()
        nxt = next((y for y in turns[x['id'] + 1:] if y['role'] == 'client'), None)
        confirmed = bool(nxt and re.search(r'\bда\b|верно|правильно|всё так|именно|точно', nxt['text'].lower()))
        if re.search(r'верно|правильно|всё так|подтверд|\?', tl) or (confirmed and has_concrete_address(x['text'])):
            full = bool(re.search(r'адрес|улиц|проспект|переул', tl) and re.search(r'\d|дом|дому', tl) and re.search(r'квартир|\bкв\b', tl))
            return dict(kind='confirm_full' if full else 'confirm_partial', turn=x, reply=nxt, confirmed=confirmed)
    if cand:
        return dict(kind='statement', turn=cand[0])
    return dict(kind='none')


def detect_steps(turns, ctype):
    ops = [x for x in turns if x['role'] == 'operator']
    app = APPLICABLE[ctype]
    res = {}

    def put(i, status, x=None, note=None):
        res[i] = dict(id=i, key=STEPS[i - 1][1], title=STEPS[i - 1][2], applicable=i in app,
                      status=status if i in app else 'na', turn_id=x['id'] if x else None,
                      t=x['t'] if x else None, quote=x['text'][:160] if x else None, note=note)

    g = find_op(turns, RX['greet'] + '|' + RX['intro'], limit=8)
    intro = find_op(turns, RX['intro'], limit=8)
    put(1, 'done' if (g and intro) else 'missing', intro or g)
    p = find_op(turns, RX['purpose'] + '|' + RX['topic'], limit=10)
    if not p and ops and '?' in ops[0]['text'] and len(ops[0]['text'].split()) <= 12:
        p = ops[0]                         # «Что вы хотели?» — приглашающий вопрос на входящем
    put(2, 'done' if p else 'missing', p)
    addr = check_address(turns)
    res['_addr'] = addr
    if addr['kind'] in ('open', 'confirm_full'):
        put(3, 'done', addr['turn'])
    elif addr['kind'] in ('confirm_partial', 'statement'):
        put(3, 'partial', addr['turn'], 'адрес подтверждён вопросом без квартиры' if addr['kind'] == 'confirm_partial' else 'адрес назван, клиент не подтверждал')
    else:
        put(3, 'missing')
    pr = next((x for x in ops if re.search(r'акци|тариф|абонемент|мбит', x['text'].lower())), None)
    n = find_op(turns, RX['needs'])
    if not n:   # структурный признак: содержательный вопрос оператора до презентации (не про адрес, имя, роутер, дату)
        lo = addr['turn']['id'] if addr.get('turn') else -1
        skip = r'адрес|улиц|квартир|обращаться|как вас зовут|говорю с|разговариваю с|роутер|оборудован|верно|правильно|всё так|удобно|подойд'
        n = next((x for x in ops if x['id'] > lo and (pr is None or x['id'] < pr['id']) and '?' in x['text']
                  and not re.search(skip, x['text'].lower())), None)
    put(4, 'done' if n else 'missing', n)
    put(5, 'done' if pr else 'missing', pr)
    obj = next((x for x in turns if x['role'] == 'client' and re.search(RX['objection_client'], x['text'].lower())), None)
    if obj:
        reply = next((y for y in turns[obj['id'] + 1:] if y['role'] == 'operator' and not is_backchannel(y['text'])), None)
        put(6, 'done' if reply else 'missing', reply or obj)
    else:
        put(6, 'na')
    eq = any(re.search(RX['equip'], x['text'].lower()) for x in turns)
    e = find_op(turns, RX['equip']) if eq else None
    put(7, 'done' if e else 'na', e)
    v = next((x for x in ops if re.search(r'завтра|послезавтра|слот|свободн\w+ (окно|время)|понедельник|вторник|сред[ауые]\b|четверг|пятниц|суббот|воскресень', x['text'].lower())), None)
    put(8, 'done' if v else 'missing', v)
    names = client_name_stems(turns)
    tail = [x for x in ops if v and x['id'] > v['id']] or ops[-3:]   # резюме звучит после согласования даты
    got = {}
    for x in tail:
        for k, ok in summary_elements(x['text'], names).items():
            got[k] = got.get(k, False) or ok
    n_el = sum(got.values())
    last = max(tail, key=lambda x: sum(summary_elements(x['text'], names).values())) if tail else None
    put(9, 'done' if n_el >= 3 else ('partial' if n_el >= 1 else 'missing'), last,
        f'в резюме: {", ".join(k for k, v in got.items() if v) or "ничего"} ({n_el} из 5)')
    f = find_op(turns, RX['farewell'], start=max(0, len(turns) - 6))
    put(10, 'done' if f else 'missing', f)
    return res


# ---------- вопросы клиента ----------
def client_questions(turns):
    out = []
    for x in turns:
        if x['role'] != 'client':
            continue
        for sent in re.findall(r'[^.?!]*\?', x['text']):
            s = sent.lower()
            if re.search(r'после (окончани\w+ )?акци|по окончани|когда (акци\w+ )?закончи|дальше|\bпотом\b|через (четыре|4|три|3) месяц', s) and re.search(r'сколько|стоит|стоимост|цен|будет|столько|платить|плат[ёе]ж', s):
                slot = 'price_after_promo'
            elif re.search(r'аренд', s):
                slot = 'rent'
            elif re.search(r'роутер|оборудован', s) and re.search(r'входит|включ|в стоимост|в цену|бесплатн', s):
                slot = 'equipment'          # «роутер входит в стоимость?» — вопрос про оборудование, а не про цену
            elif re.search(r'сколько|стоит|стоимост|цен[аыу]', s):
                slot = 'price'
            elif re.search(r'на сколько|срок|как долго|сколько месяц', s):
                slot = 'terms'
            elif re.search(r'роутер|оборудован', s):
                slot = 'equipment'
            else:
                continue
            out.append(dict(turn=x, slot=slot, text=sent.strip()))
    return out


SLOT_ANSWER_RX = {'rent': r'аренд|привязк|\bнет\b|не сдаём|не предоставля', 'equipment': r'входит|включ|бесплатн|отдельно|куп(ить|ите|ля)|приобрет|\bстоит|\bсвой|гигабит|подходит|совместим|\bнужен|\bнет\b|аренд', 'terms': r'срок|договор|контракт|бессрочн|без привязк'}
PRICE_SLOTS = {'price', 'price_after_promo'}


def track_questions(turns):
    res = []
    for q in client_questions(turns):
        i = q['turn']['id']
        seen = {v for y in turns[:i + 1] if y['role'] == 'operator' for v in amounts(y['text'])}
        later = [y for y in turns[i + 1:] if y['role'] == 'operator' and not is_backchannel(y['text'])]
        ans = None
        for k, y in enumerate(later, 1):
            if k > 3 and q['slot'] not in PRICE_SLOTS:
                break
            if q['slot'] in PRICE_SLOTS:
                vals = [v for v in amounts(y['text']) if v >= 300 and (q['slot'] == 'price' or v not in seen)]
                ok = bool(vals)
            else:
                ok = bool(re.search(SLOT_ANSWER_RX[q['slot']], y['text'].lower()))
            if ok:
                ans = (k, y); break
        thanks = next((c for c in turns[i + 1:] if c['role'] == 'client' and re.search(r'спасибо|благодар', c['text'].lower())), None)
        res.append(dict(slot=q['slot'], q=q['turn'], qtext=q['text'], first_reply=later[0] if later else None,
                        status='unanswered' if ans is None else ('immediate' if ans[0] == 1 else 'delayed'),
                        delay=ans[0] if ans else None, answer=ans[1] if ans else None, horizon=len(later), thanks=thanks))
    return res


# ---------- факты ----------
def check_facts(turns, kb):
    known = {a['amount']: a for a in kb['amounts']}
    allv = {v for x in turns if x['role'] == 'operator' for v in amounts(x['text'])}
    facts = []
    for x in turns:
        if x['role'] != 'operator':
            continue
        for v in amounts(x['text']):
            st = 'match' if v in known else ('asr_suspect' if v * 10 in allv else 'unverified')
            site = known.get(v) or (known.get(v * 10) if st == 'asr_suspect' else None)
            facts.append(dict(turn_id=x['id'], t=x['t'], said=v, status=st, site=site, kb_date=kb['viewed']))
    return facts


RUDE_RX = (r'заткнитесь|идиот|дурак|глупост|тупи\w*|тупой|отстаньте|надоел|не мешайте|сами виноват|мне некогда|вы не понимаете|'
           r'не слышите|непонятлив|(уже|сто раз|сколько (можно|раз)) (объяснял|говорил|повторять)|вас не касается')


def rule_conf(base, *plus):
    return round(min(0.97, base + sum(plus)), 2)


def analyze(text, call_id, duration=None, op_spk=None, turns=None):
    kb = json.loads((BASE / 'kb' / 'tariffs.json').read_text(encoding='utf-8'))
    # Метаданные сохраняются Colab рядом с TXT: оператор, исходный канал, способ и уверенность назначения.
    header = {}
    for key, pattern in (
        ('operator', r'^\s*#\s*operator\s*=\s*(\d+)\s*$'),
        ('operator_channel', r'^\s*#\s*operator_channel\s*=\s*(\d+)\s*$'),
        ('role_source', r'^\s*#\s*role_source\s*=\s*([a-z_]+)\s*$'),
        ('role_confidence', r'^\s*#\s*role_confidence\s*=\s*(0(?:\.\d+)?|1(?:\.0+)?)\s*$'),
    ):
        m = re.search(pattern, text, re.I | re.M)
        if m:
            header[key] = m[1]
    if turns is None:
        if op_spk is None and header.get('operator'):
            op_spk = header['operator']
        turns = parse(text); assign_roles(turns, op_spk)
    if not turns:
        return dict(call_id=call_id, call_type='unknown', color='gray', findings=[], steps=[], facts=[], turns=[],
                    quality=['расшифровка пуста или не разобрана — проверить вручную'], duration=duration or 0,
                    n_live=0, n_minor=0, n_open=0, review_sec=0, saved_sec=0)
    ctype = call_type(turns)
    steps = detect_steps(turns, ctype); addr = steps.pop('_addr')
    F = []

    def add(**kw):
        kw.setdefault('status', 'open'); kw.setdefault('possibly_false', False); kw.setdefault('fact', None)
        kw.setdefault('client_quote', None); kw.setdefault('question_t', None)
        kw.update(id=f'{call_id}#{len(F) + 1}', call_id=call_id)
        F.append(kw)

    # 1. вопросы клиента
    seen_slots = set()
    for q in track_questions(turns):
        if q['status'] == 'unanswered' and q['slot'] in seen_slots:
            continue            # клиент переспросил то же — это одно замечание
        if q['status'] == 'unanswered':
            seen_slots.add(q['slot'])
            price = q['slot'] in PRICE_SLOTS
            rep = q['first_reply'] or q['q']
            conf = rule_conf(0.55, 0.15 if '?' in q['qtext'] else 0, 0.1 if q['slot'] == 'price_after_promo' else 0,
                             0.1 if q['horizon'] >= 3 else 0, 0.05 if q['thanks'] else 0)
            add(type='unanswered_question', severity='critical' if price else 'significant', confidence=conf,
                turn_id=rep['id'], t_start=rep['t'], t_end=rep['t_end'], quote=rep['text'], client_quote=q['qtext'],
                question_t=q['q']['t'], question_turn_id=q['q']['id'], slot=q['slot'], script_step=5,
                evidence=dict(horizon_operator_turns=q['horizon'], thanks_without_answer=bool(q['thanks']),
                              thanks_t=q['thanks']['t'] if q['thanks'] else None))
        elif q['status'] == 'delayed':
            a = q['answer']
            add(type='late_answer', severity='minor', confidence=0.8, turn_id=a['id'], t_start=a['t'], t_end=a['t_end'],
                quote=a['text'], client_quote=q['qtext'], question_t=q['q']['t'], question_turn_id=q['q']['id'], slot=q['slot'], script_step=5,
                evidence=dict(delay_replies=q['delay']))
    # 2. адрес
    if addr['kind'] == 'confirm_partial':
        rep = addr.get('reply')
        add(type='address_in_question', severity='significant', confidence=0.35, possibly_false=True,
            turn_id=addr['turn']['id'], t_start=addr['turn']['t'], t_end=addr['turn']['t_end'], quote=addr['turn']['text'],
            client_quote=rep['text'] if rep else None, question_t=rep['t'] if rep else None, script_step=3,
            evidence=dict(client_confirmed=addr['confirmed'], missing='квартира'))
    elif addr['kind'] == 'none':
        add(type='address_missing', severity='significant', confidence=0.7 if ctype != 'renewal' else 0.5,
            turn_id=None, t_start=turns[0]['t'], t_end=turns[0]['t_end'], quote='', script_step=3, evidence=dict())
    elif addr['kind'] == 'statement':
        add(type='address_unconfirmed', severity='significant', confidence=0.5, turn_id=addr['turn']['id'],
            t_start=addr['turn']['t'], t_end=addr['turn']['t_end'], quote=addr['turn']['text'], script_step=3, evidence=dict())
    # 3. пропущенные шаги скрипта (адрес выше)
    for i, s in steps.items():
        if i == 3 or s['status'] != 'missing' or i not in STEP_SEVERITY:
            continue
        add(type='script_step_missing', severity=STEP_SEVERITY[i], confidence=0.6, turn_id=s['turn_id'],
            t_start=s['t'] if s['t'] is not None else 0, t_end=None, quote=s['quote'] or '', script_step=i, evidence=dict(title=s['title']))
    if steps[5]['status'] == 'missing':
        add(type='script_step_missing', severity='significant', confidence=0.6, turn_id=None, t_start=0, t_end=None, quote='',
            script_step=5, evidence=dict(title=steps[5]['title']))
    if steps[9]['status'] == 'partial':
        add(type='summary_incomplete', severity='minor', confidence=0.6, turn_id=steps[9]['turn_id'], t_start=steps[9]['t'],
            t_end=None, quote=steps[9]['quote'], script_step=9, evidence=dict(note=steps[9]['note']))
    # 4. чек-лист: не более двух вариантов тарифа за раз
    for x in turns:
        if x['role'] == 'operator':
            speeds = {int(v) for m in SPEED_LIST.finditer(x['text']) for v in re.findall(r'\d+', m[0])}
            if len(speeds) >= 3:
                add(type='too_many_options', severity='minor', confidence=0.6, turn_id=x['id'], t_start=x['t'], t_end=x['t_end'],
                    quote=x['text'], script_step=5, evidence=dict(options=sorted(speeds)))
                break
    # 5. грубость (правила; LLM только усиливает, см. llm.py)
    for x in turns:
        if x['role'] == 'operator' and re.search(RUDE_RX, x['text'].lower()):
            add(type='rudeness', severity='critical', confidence=0.7, turn_id=x['id'], t_start=x['t'], t_end=x['t_end'],
                quote=x['text'], script_step=None, evidence=dict(source='rule'))
    facts = check_facts(turns, kb)
    quality = [f"{f['t'] // 60:02d}:{f['t'] % 60:02d}: «{f['said']}» похоже на сбой распознавания ({f['said'] * 10}); проверить по аудио"
               for f in facts if f['status'] == 'asr_suspect']
    role_turns = [x for x in turns if x.get('role_source')]
    role_assignment = None
    if role_turns:
        first_role = role_turns[0]
        role_assignment = dict(operator_channel=next((x.get('speaker_channel') for x in role_turns if x.get('role') == 'operator'), None),
                               source=first_role.get('role_source'), confidence=first_role.get('role_confidence'))
    elif header:
        role_assignment = dict(operator_channel=int(header['operator_channel']) if 'operator_channel' in header else None,
                               operator_speaker=header.get('operator', '2'),
                               source=header.get('role_source', 'transcript_header'),
                               confidence=float(header['role_confidence']) if 'role_confidence' in header else None)
    res = dict(call_id=call_id, call_type=ctype, findings=F, steps=list(steps.values()), facts=facts, quality=quality,
               turns=turns, duration=duration or turns[-1]['t_end'], role_assignment=role_assignment)
    res.update(summarize(res, []))
    return res


# ---------- цвет, экономия времени, решения ----------
def active_findings(res, decisions):
    dec = {d['finding_id']: d for d in decisions}
    out = []
    for f in res['findings']:
        g = dict(f); d = dec.get(f['id'])
        miss, adv = TEMPLATES.get(g['type'], ('Замечание', ''))
        g['defaults'] = dict(missed=miss, advice=adv)
        if d:
            g['status'] = {'confirm': 'confirmed', 'refine': 'refined', 'dismiss': 'dismissed'}[d['action']]
            g['decision'] = d
            if d['action'] in ('confirm', 'refine'):
                if d['action'] == 'refine':
                    g['severity'] = d.get('severity') or g['severity']; g['type'] = d.get('type') or g['type']
                tid = d.get('turn_id')
                if tid is not None and 0 <= int(tid) < len(res['turns']):      # руководитель выбрал другую реплику для обсуждения
                    tr = res['turns'][int(tid)]
                    g['turn_id'], g['t_start'], g['quote'] = tr['id'], tr['t'], tr['text']
                g['missed'] = (d.get('missed') or '').strip() or miss
                g['advice'] = (d.get('advice') or '').strip() or adv
        out.append(g)
    return out


def color_of(fs):
    live = [f for f in fs if f['status'] != 'dismissed']
    conf = lambda f: 1.0 if f['status'] in ('confirmed', 'refined') else f['confidence']
    if any(f['severity'] == 'critical' and conf(f) >= CONF_RED for f in live):
        return 'red'
    if any(f['severity'] in ('critical', 'significant') for f in live):
        return 'orange'
    return 'green'      # только мелкие пометки — зелёный со счётчиком


def review_seconds(fs, duration, pre=15, post=20):
    """Секунды аудио, которые надо послушать: фрагменты значимых замечаний с запасом (закрытые и мелкие не считаются)."""
    iv = sorted((max(0, f['t_start'] - pre), min(duration, (f['t_end'] or f['t_start'] + 5) + post))
                for f in fs if f['status'] != 'dismissed' and f['severity'] != 'minor')
    tot, cur = 0, None
    for a, b in iv:
        if cur and a <= cur[1]:
            cur[1] = max(cur[1], b)
        else:
            if cur: tot += cur[1] - cur[0]
            cur = [a, b]
    if cur: tot += cur[1] - cur[0]
    return tot


def summarize(res, decisions):
    fs = active_findings(res, decisions)
    live = [f for f in fs if f['status'] != 'dismissed']
    sec = review_seconds(fs, res['duration'])
    return dict(findings=fs, color=color_of(fs), n_live=len(live), n_minor=sum(f['severity'] == 'minor' for f in live),
                n_open=sum(f['status'] == 'open' and f['severity'] != 'minor' for f in fs),
                review_sec=sec, saved_sec=max(0, res['duration'] - sec))


TEMPLATES = {  # справочные формулировки по типу замечания (из скрипта), не «выводы модели»
    'unanswered_question': ('Вопрос клиента остался без ответа', 'Назвать цену до оформления заявки и убедиться, что клиенту понятны условия (шаг 5)'),
    'late_answer': ('Ответ на вопрос клиента дан с задержкой', 'Отвечать на вопрос сразу, затем возвращаться к плану разговора'),
    'address_in_question': ('Адрес подтверждён вопросом без полного адреса', 'Уточнять адрес полностью, включая квартиру (шаг 3)'),
    'address_missing': ('Адрес не уточнён', 'Уточнить адрес и номер квартиры (шаг 3)'),
    'address_unconfirmed': ('Адрес назван без подтверждения клиентом', 'Попросить клиента подтвердить адрес (шаг 3)'),
    'script_step_missing': ('Пропущен шаг скрипта', 'Выполнить шаг согласно скрипту'),
    'summary_incomplete': ('Резюме неполное', 'В конце резюмировать ФИО, тариф, оборудование, адрес и дату визита (шаг 9)'),
    'too_many_options': ('Названо больше двух вариантов тарифа за раз', 'Называть не более двух вариантов под потребность клиента (чек-лист «Презентация»)'),
    'rudeness': ('Некорректный тон', 'Сохранять доброжелательный тон, использовать присоединение (чек-лист «Эмпатия»)'),
}


def feedback_card(res, decisions):
    """Карточка для продаж: только подтверждённое/уточнённое; пока есть нерассмотренные значимые замечания — не готова."""
    fs = active_findings(res, decisions)
    open_n = sum(f['status'] == 'open' and f['severity'] != 'minor' for f in fs)
    items, removed = [], []
    for f in fs:
        if f['status'] in ('confirmed', 'refined'):
            items.append(dict(finding_id=f['id'], t=f['t_start'], severity=f['severity'], quote=f['quote'], client_quote=f.get('client_quote'),
                              missed=f['missed'], action=f['advice'], script_step=f['script_step'], status=f['status'],
                              reviewer_note=(f.get('decision') or {}).get('reason')))
        elif f['status'] == 'dismissed':
            removed.append(dict(finding_id=f['id'], type=f['type'], t=f['t_start'], reason=(f.get('decision') or {}).get('reason', '')))
    return dict(call_id=res['call_id'], ready=(open_n == 0), blocked_by=open_n, items=items, removed=removed)


def review_text(res, decisions, name=''):
    """Итоговый разбор для оператора в виде текста: что обсудить, что упущено, что могло помочь клиенту."""
    fb = feedback_card(res, decisions)
    mm = lambda t: f'{int(t) // 60:02d}:{int(t) % 60:02d}'
    lines = [f'Разбор разговора: {name or res["call_id"]}', '']
    if not fb['ready']:
        return '\n'.join(lines + [f'Разбор не завершён: ждут решения замечаний: {fb["blocked_by"]}.'])
    if not fb['items']:
        lines.append('Подтверждённых замечаний нет. Ошибок для обсуждения нет.')
    for n, i in enumerate(fb['items'], 1):
        lines += [f'{n}. Обсудить реплику в {mm(i["t"])}:', f'   «{i["quote"] or i.get("client_quote") or ""}»']
        if i.get('client_quote') and i['quote']: lines.append(f'   Вопрос клиента: «{i["client_quote"]}»')
        lines += [f'   Что упущено: {i["missed"]}', f'   Что могло помочь клиенту: {i["action"]}']
        if i.get('reviewer_note'): lines.append(f'   Комментарий руководителя: {i["reviewer_note"]}')
        lines.append('')
    for r in fb['removed']:
        lines.append(f'Замечание снято ({mm(r["t"])}): {r["reason"]}')
    return '\n'.join(lines).strip() + '\n'


def checklist(res):
    """Раскладка шагов по компетенциям PDF-чек-листа (только то, что проверяется по тексту)."""
    st = {s['id']: s for s in res['steps']}
    groups = [('Приветствие', [1, 2]), ('Потребности', [4]), ('Презентация', [5]), ('Возражения', [6]), ('Завершение', [8, 9, 10])]
    out = []
    for name, ids in groups:
        ss = [st[i] for i in ids if st[i]['status'] != 'na']
        status = 'na' if not ss else ('ok' if all(s['status'] == 'done' for s in ss) else 'gap')
        if name == 'Презентация' and status == 'ok' and any(f['type'] == 'too_many_options' for f in res['findings']):
            status = 'gap'
        out.append(dict(name=name, status=status))
    return out


if __name__ == '__main__':
    for p in sorted((BASE / 'data/transcripts').glob('*.txt')):
        r = analyze(p.read_text(encoding='utf-8'), p.stem)
        print(r['color'].upper().ljust(7), r['call_id'].ljust(17), r['call_type'].ljust(14),
              [(f['type'], f['severity'], f['confidence']) for f in r['findings']], r['quality'])
