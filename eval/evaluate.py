"""Оценка качества на размеченных звонках: python eval/evaluate.py
Метрики: найденные ожидаемые замечания (recall), лишние значимые замечания (ложные), ложные красные на «чистых» записях,
отклонение тайм-кода от реального начала речи в аудио (допуск 3 с). Добавляйте новые записи в gold.json — метрики пересчитаются."""
import json, pathlib, sys
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'backend'))
import pipeline as P

gold = json.loads((ROOT / 'eval' / 'gold.json').read_text(encoding='utf-8'))
found = exp_total = extra = false_red = 0; devs = []
for cid, g in gold.items():
    r = P.analyze((ROOT / 'data/transcripts' / f'{cid}.txt').read_text(encoding='utf-8'), cid)
    sig = [f for f in r['findings'] if f['severity'] != 'minor']
    used = set()
    for e in g['expected']:
        exp_total += 1
        m = next((f for f in sig if f['id'] not in used and f['type'] == e['type'] and abs(f['t_start'] - e['t']) <= 3), None)
        if m:
            found += 1; used.add(m['id']); devs.append(abs(m['t_start'] - e['audio_onset']))
    extra += len([f for f in sig if f['id'] not in used])
    if g['color'] == 'green' and r['color'] == 'red': false_red += 1
    print(f"{cid:18} цвет {r['color']:6} (ожидался {g['color']:6}) значимых замечаний: {len(sig)}, ожидалось: {len(g['expected'])}")
print(f"\nНайдено ожидаемых: {found}/{exp_total}  |  лишних значимых замечаний: {extra}  |  ложных красных на чистых: {false_red}")
print(f"Отклонение тайм-кода от начала речи в аудио: макс {max(devs):.1f} с (допуск 3 с)" if devs else '')
assert found == exp_total and false_red == 0 and (not devs or max(devs) <= 3)
