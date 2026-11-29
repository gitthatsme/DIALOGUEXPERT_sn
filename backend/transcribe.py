"""Локальная расшифровка MP3 (faster-whisper). Записи организаторов СТЕРЕО: один канал = один говорящий (корреляция каналов ~0),
поэтому диаризация не нужна: каждый канал расшифровывается отдельно, роль берётся из канала.
Выход: turns [{id, spk, role, t, t_end, text}] и текст «Спикер N / MM:SS / текст» с заголовком `# operator=2`.

Запуск из консоли (диагностика без сервера):
  python backend/transcribe.py --warmup            скачать и загрузить модель, показать время (первый запуск качает 0,5–3 ГБ)
  python backend/transcribe.py запись.mp3          расшифровать файл, печатая прогресс
Настройки (переменные окружения): WHISPER_MODEL (tiny|base|small|medium|large-v3, по умолчанию small), WHISPER_DEVICE (auto|cpu|cuda),
WHISPER_BEAM (по умолчанию 5 на GPU и 1 на CPU), WHISPER_THREADS (по умолчанию число ядер), WHISPER_OPERATOR_CHANNEL (0 или 1 — ручной выбор оператора при сомнительном автоопределении)."""
import os, re, sys, time, subprocess, tempfile, pathlib

PROMPT = 'Телефонный разговор оператора интернет-провайдера SkyNet (СкайНэт) с клиентом: тариф, акция, Мбит/с, роутер, подключение, квартира.'
GAP = 0.55  # склеиваем только почти смежные фрагменты одного говорящего
MAX_TURN_SECONDS = 14.0  # не превращаем длинный монолог в одну карточку


def _say(progress, msg):
    print(f'[ASR] {msg}', flush=True)
    if progress: progress(msg)


def duration(mp3):
    out = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=nw=1:nk=1', str(mp3)],
                         capture_output=True, text=True).stdout.strip()
    return float(out or 0)


def channels(mp3):
    out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'a:0', '-show_entries', 'stream=channels', '-of', 'default=nw=1:nk=1', str(mp3)],
                         capture_output=True, text=True).stdout.strip()
    return int(out or 1)


def split_channels(mp3, out_dir):
    """Стерео -> два моно WAV 16 кГц. Моно -> один файл (роли тогда придётся определять по тексту)."""
    out_dir = pathlib.Path(out_dir); out_dir.mkdir(parents=True, exist_ok=True)
    n = channels(mp3); files = []
    for c in range(n):
        f = out_dir / f'ch{c}.wav'
        flt = f'pan=mono|c0=c{c}' if n > 1 else 'anull'
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(mp3), '-af', flt, '-ar', '16000', str(f)], check=True)
        files.append(f)
    return files


def check_tools():
    """Понятная ошибка, если ffmpeg не установлен (иначе анализ молча падает)."""
    for tool in ('ffmpeg', 'ffprobe'):
        try:
            subprocess.run([tool, '-version'], capture_output=True, check=True)
        except (FileNotFoundError, subprocess.CalledProcessError):
            raise RuntimeError(f'не найден {tool}: установите ffmpeg (Windows: winget install Gyan.FFmpeg) и откройте новое окно PowerShell')


def load_model(name=None, device=None, progress=None):
    try:
        from faster_whisper import WhisperModel   # импорт здесь: сайт работает и без whisper (демо по готовым текстам)
    except ImportError:
        raise RuntimeError('не установлен faster-whisper: pip install -r requirements-asr.txt')
    device = device or os.environ.get('WHISPER_DEVICE', 'auto')
    name = name or os.environ.get('WHISPER_MODEL', 'small')
    threads = int(os.environ.get('WHISPER_THREADS', os.cpu_count() or 4))
    _say(progress, f'Загрузка модели Whisper «{name}» (при первом запуске скачивается из интернета, это может занять несколько минут)')
    t0 = time.time()
    try:
        model = WhisperModel(name, device=device, compute_type='float16' if device == 'cuda' else 'int8', cpu_threads=threads)
    except Exception as e:
        raise RuntimeError(f'не удалось загрузить модель «{name}»: {e}. Проверьте интернет (модель качается с huggingface.co) и свободное место')
    _say(progress, f'Модель загружена за {time.time() - t0:.0f} с')
    return model


def _split_segment_by_words(segment):
    """Разбивает длинный сегмент Whisper на фразы по словам с реальными таймкодами.

    Если конкретная версия модели не вернула word timestamps, исходный сегмент сохраняется.
    """
    words = [w for w in (getattr(segment, 'words', None) or []) if (getattr(w, 'word', '') or '').strip()]
    if len(words) < 2:
        text = (getattr(segment, 'text', '') or '').strip()
        return [dict(start=float(segment.start), end=float(segment.end), text=text)] if text else []

    out, chunk = [], []
    def emit():
        if not chunk:
            return
        text = ''.join((getattr(w, 'word', '') or '') for w in chunk).strip()
        if text:
            out.append(dict(start=float(chunk[0].start), end=float(chunk[-1].end), text=text))
        chunk.clear()

    for word in words:
        if chunk:
            prev = chunk[-1]
            gap = float(word.start) - float(prev.end)
            elapsed = float(prev.end) - float(chunk[0].start)
            prev_text = (getattr(prev, 'word', '') or '').strip()
            sentence_end = bool(re.search(r'[.!?…][»”"]?$', prev_text))
            if gap >= 0.75 or elapsed >= MAX_TURN_SECONDS or sentence_end:
                emit()
        chunk.append(word)
    emit()
    return out


def transcribe_channel(model, wav, progress=None, label=''):
    beam = int(os.environ.get('WHISPER_BEAM', 5 if os.environ.get('WHISPER_DEVICE') == 'cuda' else 1))
    segs, info = model.transcribe(
        str(wav), language='ru', beam_size=beam, vad_filter=True,
        vad_parameters={'min_silence_duration_ms': 600, 'speech_pad_ms': 250},
        initial_prompt=PROMPT, condition_on_previous_text=False, temperature=0.0,
        word_timestamps=True,
    )
    total = max(float(getattr(info, 'duration', 0) or 0), 1.0); out = []; last = -1
    for s in segs:  # генератор: по ходу показываем прогресс
        if (getattr(s, 'text', '') or '').strip():
            out.extend(_split_segment_by_words(s))
        pct = min(99, int(100 * s.end / total))
        if pct >= last + 10: last = pct; _say(progress, f'{label}: {pct}%')
    return out


def merge_segments(segs):
    """Склеивает только почти смежные фразы; длинные реплики и законченные предложения сохраняет отдельно."""
    out = []
    for s in sorted(segs, key=lambda x: x['start']):
        can_merge = False
        if out:
            prev = out[-1]
            gap = float(s['start']) - float(prev['end'])
            span = float(s['end']) - float(prev['start'])
            sentence_end = bool(re.search(r'[.!?…][»”"]?$', prev['text'].strip()))
            can_merge = gap < GAP and span <= MAX_TURN_SECONDS and not sentence_end
        if can_merge:
            out[-1]['end'] = s['end']; out[-1]['text'] += ' ' + s['text']
        else:
            out.append(dict(s))
    return out


def pick_operator_details(per_channel, override=None):
    """Определяет канал оператора по представлению в начале звонка; при сомнении — по длительности речи."""
    if len(per_channel) < 2:
        raise ValueError('моно-запись: роли по каналу определить нельзя (нужна диаризация или расшифровка с ролями)')
    raw_override = override if override is not None else os.environ.get('WHISPER_OPERATOR_CHANNEL')
    if raw_override not in (None, ''):
        try:
            op = int(raw_override)
        except (TypeError, ValueError):
            raise ValueError('WHISPER_OPERATOR_CHANNEL должен быть номером канала с нуля: 0 или 1')
        if not 0 <= op < len(per_channel):
            raise ValueError(f'WHISPER_OPERATOR_CHANNEL={op}: в записи только {len(per_channel)} канал(а)')
        return op, 'manual_channel', 1.0

    cues = (
        (r'\bкомпани\w*', 2.0),
        (r'меня\s+зовут', 2.0),
        (r'\bskynet\b|\bскайне\w*', 1.5),
        (r'интернет[- ]провайдер', 1.5),
        (r'\bвам\s+звон', 1.0),
        (r'\bбеспокоим\b', 1.0),
        (r'\bслужба\s+поддержки\b', 1.0),
    )
    scores = []
    for segs in per_channel:
        opening = ' '.join(s['text'].lower() for s in segs if s['start'] < 35)
        scores.append(sum(weight for pattern, weight in cues for _ in re.finditer(pattern, opening, re.I)))
    ranked = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
    if scores[ranked[0]] >= 1.5 and scores[ranked[0]] >= scores[ranked[1]] + 1.0:
        confidence = min(0.98, 0.88 + 0.04 * (scores[ranked[0]] - scores[ranked[1]]))
        return ranked[0], 'opening_phrase', round(confidence, 2)

    talk = [sum(max(0, s['end'] - s['start']) for s in segs) for segs in per_channel]
    total = sum(talk)
    if not total:
        raise RuntimeError('не удалось определить роли: в обоих каналах нет распознанной речи; задайте WHISPER_OPERATOR_CHANNEL=0 или 1')
    op = talk.index(max(talk))
    share = talk[op] / total
    if share < 0.58:
        raise RuntimeError('не удалось надёжно определить канал оператора: длительность речи каналов близка. Задайте WHISPER_OPERATOR_CHANNEL=0 (первый) или 1 (второй)')
    return op, 'talk_time_fallback', round(min(0.78, share), 2)


def pick_operator(per_channel):
    """Совместимый интерфейс: возвращает индекс канала оператора."""
    return pick_operator_details(per_channel)[0]


def build_turns(per_channel, op=None):
    if len(per_channel) == 1:
        raise ValueError('моно-запись: роли по каналу определить нельзя (нужна диаризация или расшифровка с ролями)')
    if op is None:
        op, role_source, role_confidence = pick_operator_details(per_channel)
    else:
        if type(op) is not int or not 0 <= op < len(per_channel):
            raise ValueError('номер канала оператора вне диапазона')
        role_source, role_confidence = 'explicit_override', 1.0
    items = []
    for c, segs in enumerate(per_channel):
        for s in merge_segments(segs):
            items.append(dict(s, role='operator' if c == op else 'client', spk='2' if c == op else '1',
                              speaker_channel=c, role_source=role_source, role_confidence=role_confidence))
    items.sort(key=lambda x: x['start'])
    return [dict(id=i, spk=it['spk'], role=it['role'], t=int(it['start']), t_end=int(it['end']) + 1, text=it['text'],
                 speaker_channel=it['speaker_channel'], role_source=it['role_source'], role_confidence=it['role_confidence'])
            for i, it in enumerate(items)]


def transcribe_to_turns(mp3, model=None, progress=None, operator_channel=None):
    check_tools()
    t0 = time.time()
    with tempfile.TemporaryDirectory() as d:
        _say(progress, 'Разделение каналов записи')
        wavs = split_channels(mp3, d)
        model = model or load_model(progress=progress)
        per = []
        for i, w in enumerate(wavs, 1):
            per.append(transcribe_channel(model, w, progress, label=f'Расшифровка канала {i} из {len(wavs)}'))
        turns = build_turns(per, op=operator_channel)
    _say(progress, f'Готово за {time.time() - t0:.0f} с, реплик: {len(turns)}')
    return turns


def turns_to_text(turns):
    """Экспортирует роли и происхождение решения, чтобы сайт мог перепроверить их после импорта TXT."""
    op_turn = next((x for x in turns if x.get('role') == 'operator'), {})
    op_channel = op_turn.get('speaker_channel')
    source = op_turn.get('role_source')
    confidence = op_turn.get('role_confidence')
    lines = ['# operator=2']  # в экспортированном TXT оператор всегда обозначен как Спикер 2
    if op_channel is not None:
        lines.append(f'# operator_channel={int(op_channel)}')
    if source:
        lines.append(f'# role_source={source}')
    if confidence is not None:
        lines.append(f'# role_confidence={float(confidence):.2f}')
    for x in turns:
        lines += [f'Спикер {x["spk"]}', f'{x["t"] // 60:02d}:{x["t"] % 60:02d}', x['text']]
    return '\n'.join(lines) + '\n'


if __name__ == '__main__':
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    if '--warmup' in sys.argv:
        load_model(); print('Модель готова. Теперь расшифровка с сайта не будет ждать скачивания.')
    elif args:
        check_tools()
        print(f'каналов: {channels(args[0])}, длительность: {duration(args[0]):.0f} с')
        print(turns_to_text(transcribe_to_turns(args[0])))
    else:
        print(__doc__)
