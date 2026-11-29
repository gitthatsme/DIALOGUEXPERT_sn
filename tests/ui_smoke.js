// Проверка интерфейса без браузера (jsdom): npm i jsdom; запустить сервер на порту 8766; node tests/ui_smoke.js
const { JSDOM } = require('jsdom');
const base = 'http://127.0.0.1:8766/';
const sleep = ms => new Promise(r => setTimeout(r, ms));
const errors = [];
(async () => {
  const html = await (await fetch(base)).text();
  const dom = new JSDOM(html, { url: base, runScripts: 'dangerously', pretendToBeVisual: true,
    beforeParse(w) { w.fetch = (u, o) => fetch(new URL(u, base), o); w.HTMLMediaElement.prototype.play = () => Promise.resolve();
      w.Element.prototype.scrollIntoView = function(){}; if (!w.CSS) w.CSS = {}; if (!w.CSS.escape) w.CSS.escape = s => String(s).replace(/([^\w-])/g, '\\$1');
      w.HTMLDialogElement.prototype.showModal = function(){ this.setAttribute('open',''); }; w.HTMLDialogElement.prototype.close = function(){ this.removeAttribute('open'); };
      w.addEventListener('error', e => errors.push(e.message)); } });
  const d = dom.window.document, $ = s => d.querySelector(s), txt = s => ($(s)?.textContent || '').trim().replace(/\s+/g, ' ');
  const ok = (c, m) => { console.log((c ? 'ОК   ' : 'FAIL ') + m); if (!c) process.exitCode = 1; };
  await sleep(600);
  ok(txt('.empty h2') === 'Записей пока нет', 'пустое состояние');
  $('#demo').click(); await sleep(500); $('#run').click(); await sleep(2500);
  ok(d.querySelectorAll('.row[data-id]').length === 3, 'три записи в списке');
  ok($('#bx').hidden, 'Битрикс24 скрыт, пока не подключён');
  d.querySelector('.row[data-id=call_after_promo]').click(); await sleep(800);
  ok(txt('.fi.sel h3') === 'Вопрос без ответа', 'выбрано главное замечание');
  ok([...d.querySelectorAll('.seg button')].map(b => b.textContent).join('|') === 'Подтвердить|Уточнить|Снять замечание', 'три варианта решения: Подтвердить | Уточнить | Снять замечание');
  ok(txt('.decide .hint').startsWith('Выберите решение'), 'до выбора варианта показана подсказка');
  // уточнить
  d.querySelector('[data-mode=refine]').click(); await sleep(700);
  ok(!!$('select[data-turn]') && !!$('textarea[data-missed]') && !!$('textarea[data-advice]'), 'форма «Уточнить»: реплика, что упущено, что могло помочь');
  $('textarea[data-missed]').value = 'Не назвал цену после акции'; $('textarea[data-advice]').value = 'Назвать цену тарифа после акции до оформления заявки';
  d.querySelector('[data-save=refine]').click(); await sleep(900);
  ok(txt('.rev').includes('уточнено руководителем') && txt('.rev').includes('Не назвал цену после акции'), 'итоговый разбор содержит уточнённые поля');
  ok(!!d.querySelector('a[href$="review.txt"]'), 'есть скачивание итогового разбора');
  // отменить и подтвердить
  d.querySelector('[data-undo]').click(); await sleep(800);
  d.querySelector('[data-mode=confirm]').click(); await sleep(700);
  ok(txt('.dform').includes('Что упущено') && txt('.dform').includes('Какое действие могло помочь клиенту'), 'форма «Подтвердить» показывает три поля');
  d.querySelector('[data-save=confirm]').click(); await sleep(900);
  ok(txt('.rev').includes('Вопрос клиента: «А что после акции будет?»') && txt('.pill') === 'Красная', 'подтверждено: разбор готов, запись красная');
  $('#back').click(); await sleep(500);
  // снять
  d.querySelector('.row[data-id=call_address]').click(); await sleep(700);
  d.querySelector('[data-mode=dismiss]').click(); await sleep(700);
  d.querySelector('[data-save=dismiss]').click(); await sleep(200);
  ok(txt('#toast').includes('укажите причину'), 'снять без причины нельзя');
  $('textarea[data-reason]').value = 'адрес подтверждён клиентом в 01:00'; d.querySelector('[data-save=dismiss]').click(); await sleep(900);
  ok(txt('.pill') === 'Зелёная' && txt('.rev').includes('Снято замечаний: 1'), 'снято: запись зелёная, причина в итоге');
  ok(errors.length === 0, 'нет ошибок JavaScript ' + (errors[0] || ''));
  process.exit(process.exitCode || 0);
})().catch(e => { console.error('FAIL', e); process.exit(1); });
