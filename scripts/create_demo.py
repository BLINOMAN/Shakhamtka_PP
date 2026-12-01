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
import json

target = root / 'examples' / 'synthetic-source.pdf'
pdf = canvas.Canvas(str(target))
pages = [
    ('Температура', ['ГВС. Тестовая установка №1.', 'Учебная зона. Помещение Д-101.', 'Температура: 60 °C.', 'Погрешность температуры: 2 °C.']),
    ('Давление', ['ГВС. Тестовая установка №1.', 'Учебная зона. Помещение Д-101.', 'Давление: 0,4 МПа.', 'Погрешность давления: 0,02 МПа.']),
    ('Расход', ['ГВС. Тестовая установка №1.', 'Учебная зона. Помещение Д-101.', 'Предусмотрен контроль расхода воды.', 'Значение расхода и погрешность не указаны.'])
]
for number, (title, lines) in enumerate(pages, 1):
    pdf.setFont(fontname, 13)
    pdf.drawString(35, 790, 'СИНТЕТИЧЕСКИЙ ПРИМЕР. НЕ ТЕХНИЧЕСКИЙ НОРМАТИВ.')
    pdf.setFont(fontname, 11)
    pdf.drawString(35, 760, 'Демонстрация: ' + title)
    pdf.drawString(35, 735, 'Анализируется только правая нижняя четверть листа.')
    pdf.setFont(fontname, 9)
    pdf.rect(305, 45, 275, 250)
    for i, line in enumerate(['УЧЕБНЫЙ ШТАМП. ВСЕ ЗНАЧЕНИЯ ВЫМЫШЛЕНЫ.',
                            'ДЕМО-ГВС-2026. Лист ' + str(number), *lines,
                            'Только для демонстрации приложения.']):
        assert pdfmetrics.stringWidth(line, fontname, 9) < 255
        pdf.drawString(315, 275-i*28, line)
    pdf.showPage()
pdf.save()
works=[]
for i,(parameter,unit) in enumerate([('Температура','°C'),('Давление','МПа'),('Расход','м³/ч')],1):
    works.append(dict(external_id=f'demo-{i:03}',original_work_name='Контроль: '+parameter,
        engineering_system='ГВС',parameter_label=parameter,equipment='Тестовая установка №1',
        zone='Учебная зона',room='Д-101',cells=[dict(column_key=k,value=None,unit=unit)
        for k in ['normative_parameters','tolerance']]))
(root/'examples'/'checklist.json').write_text(json.dumps(dict(title='ДЕМО: ГВС · синтетические данные',works=works),ensure_ascii=False,indent=2),encoding='utf-8')
print(target)
