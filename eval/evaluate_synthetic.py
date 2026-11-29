"""Оценка на синтетике: python eval/evaluate_synthetic.py [dev|holdout|all]. Сравниваем множество значимых типов замечаний и цвет."""
import json, pathlib, sys
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'backend'))
import pipeline as P
split = sys.argv[1] if len(sys.argv) > 1 else 'all'
gold = json.loads((ROOT / 'eval/synthetic/gold.json').read_text(encoding='utf-8'))
tp = fp = fn = bad_color = false_red = n = 0
for name, g in gold.items():
    if split != 'all' and g['split'] != split: continue
    n += 1
    r = P.analyze((ROOT / 'eval/synthetic' / f'{name}.txt').read_text(encoding='utf-8'), name)
    got = sorted(f['type'] for f in r['findings'] if f['severity'] != 'minor')
    exp = g['expect']
    t_ = sum(min(got.count(x), exp.count(x)) for x in set(exp)); tp += t_; fp += len(got) - t_; fn += len(exp) - t_
    ok = got == exp and r['color'] == g['color']
    bad_color += r['color'] != g['color']; false_red += (r['color'] == 'red' and g['color'] != 'red')
    if not ok: print(f"  ✗ {name}: ожидалось {exp} / {g['color']}, получено {got} / {r['color']}   все: {[(f['type'], f['severity'], f['confidence']) for f in r['findings']]}")
print(f"[{split}] диалогов {n}: верно найдено {tp}, пропущено {fn}, лишних {fp}; цвет не совпал: {bad_color}; ложных красных: {false_red}")
