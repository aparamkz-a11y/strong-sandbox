"""Расшифровка голосового сообщения локально (faster-whisper). Сети нет: юнит strong-voice
работает в отдельном сетевом пространстве без интерфейсов, модель лежит на диске.

Использование: transcribe.py <аудио> <папка модели> [язык]. Вывод — одна строка JSON:
{"text": "...", "seconds": длительность, "model": "имя папки"}.
"""
from __future__ import annotations

import json
import os
import sys


def main() -> int:
    audio, model_dir = sys.argv[1], sys.argv[2]
    language = sys.argv[3] if len(sys.argv) > 3 else "ru"
    from faster_whisper import WhisperModel

    threads = int(os.environ.get("OMP_NUM_THREADS", "2"))
    model = WhisperModel(model_dir, device="cpu", compute_type="int8", cpu_threads=threads, local_files_only=True)
    segments, info = model.transcribe(audio, language=language, beam_size=5, vad_filter=True,
                                      condition_on_previous_text=False)
    text = " ".join(s.text.strip() for s in segments).strip()
    print(json.dumps({"text": text, "seconds": round(float(info.duration), 1),
                      "model": os.path.basename(os.path.normpath(model_dir))}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
