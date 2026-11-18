"""Generate an explicitly synthetic fixture, not an engineering norm."""
from pathlib import Path
from reportlab.pdfgen import canvas
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

root = Path(__file__).resolve().parents[1]
font = Path('C:/Windows/Fonts/arial.ttf')
fontname = 'Helvetica'
if font.exists():
    pdfmetrics.registerFont(TTFont('DemoArial', str(font)))
    fontname = 'DemoArial'
target = root / 'examples' / 'synthetic-source.pdf'
pdf = canvas.Canvas(str(target))
pdf.setFont(fontname, 16)
pdf.drawString(40, 790, 'СИНТЕТИЧЕСКИЙ ПРИМЕР. НЕ ТЕХНИЧЕСКИЙ НОРМАТИВ.')
pdf.setFont(fontname, 12)
pdf.drawString(40, 740, 'ГВС. Тестовая установка №1. Учебная зона.')
pdf.drawString(40, 715, 'Температура в демонстрационном документе: 60 °C.')
pdf.drawString(40, 690, 'Погрешность в демонстрационном документе: 2 °C.')
pdf.drawString(40, 640, 'Значения вымышлены и предназначены только для проверки приложения.')
pdf.showPage()
pdf.setFont(fontname, 12)
pdf.drawString(40, 760, 'ГВС. Дополнительный лист учебной установки.')
pdf.drawString(40, 730, 'Инженер должен проверить применимость источника вручную.')
pdf.save()
print(target)
