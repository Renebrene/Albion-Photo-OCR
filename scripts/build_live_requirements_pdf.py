"""Собрать live_projects_system_requirements.pdf (ReportLab, системный Python).

Запуск:
    /usr/bin/python3 scripts/build_live_requirements_pdf.py

Источники: docs/requirements.md, docs/technical_overview.md, docs/name_registry.md
и фактические конфигурации проектов. PDF описывает живые проекты Albion; актуальные
изменения PhotoBAse вынесены в отдельный раздел.
"""

from __future__ import annotations

from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "live_projects_system_requirements.pdf"
FONT_REGULAR = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def styles():
    pdfmetrics.registerFont(TTFont("DejaVu", FONT_REGULAR))
    pdfmetrics.registerFont(TTFont("DejaVu-Bold", FONT_BOLD))
    base = getSampleStyleSheet()
    return {
        "title": ParagraphStyle(
            "title",
            parent=base["Title"],
            fontName="DejaVu-Bold",
            fontSize=17,
            leading=21,
            alignment=TA_LEFT,
        ),
        "h2": ParagraphStyle(
            "h2",
            parent=base["Heading2"],
            fontName="DejaVu-Bold",
            fontSize=12,
            leading=15,
            spaceBefore=8,
        ),
        "body": ParagraphStyle(
            "body",
            parent=base["BodyText"],
            fontName="DejaVu",
            fontSize=8.5,
            leading=11,
        ),
        "cell": ParagraphStyle(
            "cell",
            parent=base["BodyText"],
            fontName="DejaVu",
            fontSize=7.5,
            leading=9.5,
        ),
    }


def table(data, widths, style):
    t = Table(data, colWidths=widths, repeatRows=1)
    t.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), "DejaVu"),
                ("FONTSIZE", (0, 0), (-1, -1), 7.5),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#dbe6f2")),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    return t


def main() -> None:
    s = styles()
    doc = SimpleDocTemplate(
        str(OUTPUT),
        pagesize=landscape(A4),
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=12 * mm,
        bottomMargin=12 * mm,
        title="Системные требования живых проектов (Albion)",
        author="PhotoBAse",
    )
    w = doc.width
    story = [
        Paragraph("Системные требования живых проектов (Albion)", s["title"]),
        Paragraph(
            "Дата: 2026-12-31 | Источник: docs/requirements.md, "
            "docs/technical_overview.md, docs/name_registry.md, конфигурации проектов",
            s["body"],
        ),
        Spacer(1, 5),
        Paragraph("1. albion-photobase (PhotoBAse / scene-fingerprint)", s["h2"]),
        Paragraph(
            "Назначение: каталог фото/видео, распознавание сцен/адресов "
            "(DINO/HYBRID/арбитраж), OCR/QWEN-описания, CLIP-поиск похожих, "
            "веб-интерфейс и воркеры.",
            s["body"],
        ),
        table(
            [
                ["Компонент", "Минимум", "Рекомендуется"],
                ["ОС", "Linux x86_64", "Ubuntu 24.04 (проверено)"],
                ["CPU", "4 ядра", "8+ ядер (воркеры ≈ половина ядер)"],
                ["RAM", "8 GB", "16–32 GB (эталон 31 GB)"],
                ["Диск", "40 GB + место под фото", "SSD/NVMe, превью ~18 GB на 57k фото"],
                ["GPU", "не нужен", "NVIDIA 6–12 GB VRAM (3060 12 GB проверена)"],
                ["Python/ПО", "3.12, PostgreSQL 15+, Node 18+", "3.12, PostgreSQL 16, Node 20, Ollama, ffmpeg"],
                ["QWEN", "Ollama + Qwen-VL на CPU", "qwen3-vl:4b-instruct (~3.3 GB) или 2B (~1.9 GB)"],
                ["CLIP", "faiss-cpu", "индекс data/clip (CPU, без GPU)"],
            ],
            [w * 0.16, w * 0.38, w * 0.46],
            s,
        ),
        Spacer(1, 6),
        Paragraph("Новые изменения (31.12.2026)", s["h2"]),
        Paragraph(
            "• Реестр канонических названий <b>name_registry</b>: MEGA OCR только по "
            "папкам-месяцам, запись в тестовую БД при dry-run и миграция в основную; "
            "источники mega_ocr / similar_unify / variant_fold. Уточнение использует "
            "реестр как ориентир client/brand.",
            s["body"],
        ),
        Paragraph(
            "• Уточнение: удаление юридических форм (ООО, АО, ЗАО, ПАО, ГМБХ, GmbH, "
            "Inc, …), канонизация одиночных кадров по реестру и жадное CLIP-объединение "
            "одиночных кадров (порог 0.8, параллельный CPU-поиск, greedy-исключение). "
            "История изменений обратима через photo_qwen_history.",
            s["body"],
        ),
        Paragraph(
            "• QWEN: один автоматический второй прогон для фото без описания "
            "(флаг qwen_second_pass_enqueued); ручной режим «только без описания» "
            "использует тот же предикат. Ручные правки manual-edit не заменяются.",
            s["body"],
        ),
        Paragraph(
            "• Интерфейс: фильтр слева «Без описания» (admin), скрытие коротких/"
            "односложных client/brand в правой панели, схлопывание юридических форм "
            "и вариантов имён через client_aliases (умный поиск по name_registry).",
            s["body"],
        ),
        Paragraph(
            "• Права: понятное сообщение 403 «Недостаточно прав: технический раздел "
            "вам недоступен. Обратитесь к системному администратору.»; технический "
            "раздел доступен только администратору.",
            s["body"],
        ),
        Paragraph(
            "• taken_at: при отсутствии EXIF-даты заполняется датой загрузки файла "
            "(mtime) — как при новом инспекте, так и в backfill для старых строк.",
            s["body"],
        ),
        PageBreak(),
        Paragraph("2. albion_dialogs (расшифровка диалогов)", s["h2"]),
        Paragraph(
            "Назначение: транскрибация аудио/видео (faster-whisper), диаризация, экспорт. "
            "Минимум: Linux, Python 3, ffmpeg, 2+ ядра, 8 GB RAM. Рекомендуется: "
            "Ubuntu 24.04/Docker CUDA 12.4, 4+ ядра, 16 GB+, large-v3-turbo/faster-whisper, "
            "GPU 8–12 GB VRAM. ASR/diarization работают и на CPU; pyannote требует HF token.",
            s["body"],
        ),
        Paragraph("3. albion-locator-autonom / offline_geo", s["h2"]),
        Paragraph(
            "Назначение: геолокатор/поиск ближайшей дороги (Ростовская обл.), FastAPI + "
            "Leaflet + SQLite/FTS5/RTree. Минимум: Linux, Python 3.11+, 1–2 ядра, 1–2 GB. "
            "Рекомендуется: 2+ ядра, 4 GB, SSD, systemd user unit (порт 8021). GPU не используется.",
            s["body"],
        ),
        Paragraph("4. adm_gen", s["h2"]),
        Paragraph(
            "Назначение: Gradio-приложение для обработки документов. Минимум: Docker/Python, "
            "доступ к Ollama, 2 ядра, 2–4 GB. Рекомендуется: 4 ядра, 8 GB, Ollama qwen3:8b "
            "(GPU preferred, CPU возможен).",
            s["body"],
        ),
        Paragraph(
            "Примечание: без GPU PhotoBAse работает полностью (медленнее); FAISS — faiss-cpu. "
            "Подробности — docs/requirements.md и docs/technical_overview.md.",
            s["body"],
        ),
    ]
    doc.build(story)
    print(f"Готово: {OUTPUT}")


if __name__ == "__main__":
    main()
